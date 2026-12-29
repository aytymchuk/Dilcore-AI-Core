"""Authentication dependencies using Clerk."""

from __future__ import annotations

import logging
from typing import Annotated, Any

import jwt
from fastapi import Depends, HTTPException, Security, status
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2AuthorizationCodeBearer
from jwt import PyJWKClient

from application.abstractions.abc_user_context_provider import (
    AbcCurrentUserResolver,
    AbcUserContextProvider,
    AbcUserIdProvider,
)
from application.domain.current_user import CurrentUser
from infrastructure.user_provider import set_user_id
from shared.config import Settings, get_settings
from shared.config.settings import ClerkSettings
from shared.exceptions import AuthenticationError, ConfigurationError

logger = logging.getLogger(__name__)


_ACCESS_TOKEN_TYPE = "at+jwt"

# To avoid recreating the JWK client on every request, we can cache it
_jwks_clients: dict[str, PyJWKClient] = {}


def get_jwks_client(issuer: str) -> PyJWKClient:
    """Get or create a cached JWKS client for the given Clerk issuer."""
    if issuer not in _jwks_clients:
        _jwks_clients[issuer] = PyJWKClient(f"{issuer}/.well-known/jwks.json")
    return _jwks_clients[issuer]


def _decode_access_token(token: str, clerk: ClerkSettings) -> dict[str, Any]:
    """Return the claims of a valid Clerk OAuth access token."""
    signing_key = get_jwks_client(clerk.issuer).get_signing_key_from_jwt(token)
    payload = jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        audience=clerk.audience,
        issuer=clerk.issuer,
        options={"require": ["exp", "aud", "iss", "sub"]},
    )

    # Session and ID tokens carry the same signature, so only the type tells them apart.
    if jwt.get_unverified_header(token).get("typ") != _ACCESS_TOKEN_TYPE:
        raise jwt.InvalidTokenError("Not an access token.")

    return payload


class ClerkUserContextProvider(AbcUserContextProvider):
    """Clerk implementation of AbcUserContextProvider."""

    def __init__(self, token: str, settings: Settings):
        self._token = token
        self.settings = settings
        self._resolved_user: CurrentUser | None = None

    def get_user_id(self) -> str:
        """Parse token to get user ID without verification.

        WARNING: Use only for optional ambient context lookup.
        """
        try:
            payload = jwt.decode(self._token, options={"verify_signature": False})
            return str(payload.get("sub", "UNKNOWN"))
        except jwt.PyJWTError:
            return "UNKNOWN"

    def resolve_current_user(self) -> CurrentUser:
        """Verify the Clerk token and extract user claims."""
        if self._resolved_user:
            return self._resolved_user

        if self.settings.authentication.clerk is None:
            raise ConfigurationError("Clerk settings are missing.")

        try:
            payload = _decode_access_token(self._token, self.settings.authentication.clerk)

            user_id = payload.get("sub")
            if not user_id:
                logger.warning("JWT validation error: missing 'sub' claim in token")
                raise AuthenticationError("Invalid token: missing subject.")
            set_user_id(user_id)

            self._resolved_user = CurrentUser(
                user_id=user_id,
                email=payload.get("email"),
                full_name=payload.get("name"),
            )
            return self._resolved_user
        except jwt.ExpiredSignatureError as e:
            logger.warning("JWT validation error: token has expired")
            raise AuthenticationError("Token has expired.") from e
        except jwt.PyJWTError as e:
            logger.warning("JWT validation error [%s]: %s", type(e).__name__, e)
            raise AuthenticationError("Invalid token.") from e


def get_oauth2_scheme() -> OAuth2AuthorizationCodeBearer:
    """Build an OAuth2 scheme dependency that FastAPI can inspect for OpenAPI."""
    clerk = get_settings().authentication.clerk
    if clerk is None:
        # Fallback for local development
        return OAuth2AuthorizationCodeBearer(
            authorizationUrl="/authorize",
            tokenUrl="/token",
        )

    return OAuth2AuthorizationCodeBearer(
        authorizationUrl=f"{clerk.issuer}/oauth/authorize",
        tokenUrl=f"{clerk.issuer}/oauth/token",
    )


# Instantiate the scheme dependency at module level
AUTH_SCHEME = get_oauth2_scheme()
oauth2_scheme = AUTH_SCHEME


async def get_active_user_context_provider(
    token: Annotated[str, Security(AUTH_SCHEME)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AbcCurrentUserResolver:
    """Dependency to provide the AbcCurrentUserResolver (e.g. Clerk)."""
    return ClerkUserContextProvider(token, settings)


async def verify_token(
    user_resolver: Annotated[AbcCurrentUserResolver, Depends(get_active_user_context_provider)],
) -> None:
    """Verify the token is present and valid. Can be used as a simple endpoint protector."""
    try:
        # resolve_current_user is synchronous and blocks the event loop;
        # offload it to a threadpool.
        current_user = await run_in_threadpool(user_resolver.resolve_current_user)

        # Re-populate the context for the current async thread/task
        # so that get_user_context_provider() can retrieve it.
        set_user_id(current_user.user_id)
    except AuthenticationError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


async def get_user_context_provider(
    _verify: Annotated[None, Depends(verify_token)],
) -> AbcUserIdProvider:
    """Dependency to provide the AbcUserIdProvider (Ambient Context)."""
    from infrastructure.user_provider import ContextUserProvider

    return ContextUserProvider()


UserContextDep = Annotated[AbcUserIdProvider, Depends(get_user_context_provider)]
CurrentUserResolverDep = Annotated[AbcCurrentUserResolver, Depends(get_active_user_context_provider)]
