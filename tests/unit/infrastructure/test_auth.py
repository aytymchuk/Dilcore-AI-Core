"""Clerk access token validation and documentation sign-in."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared.config import Settings
from shared.exceptions import AuthenticationError, ConfigurationError

AUTHORITY = "https://clerk.example.com"
AUDIENCE = "https://api.example.com"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_settings(authentication: dict[str, Any]) -> Settings:
    return Settings(
        _env_file=None,
        OpenRouterSettings={"ApiKey": "test-key"},
        AuthenticationSettings=authentication,
    )


def clerk_settings(**overrides: str) -> Settings:
    clerk = {"Authority": AUTHORITY, "Audience": AUDIENCE, **overrides}
    return make_settings({"Clerk": clerk})


def make_token(key: Any = SIGNING_KEY, token_type: str = "at+jwt", **claims: Any) -> str:
    payload = {
        "iss": AUTHORITY,
        "aud": AUDIENCE,
        "sub": "user_123",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        **claims,
    }
    payload = {name: value for name, value in payload.items() if value is not None}
    return jwt.encode(payload, key, algorithm="RS256", headers={"typ": token_type})


@pytest.fixture(autouse=True)
def local_jwks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Serve the test public key instead of fetching Clerk's key set."""
    from infrastructure import auth

    requested: list[str] = []
    signing_key = SimpleNamespace(key=SIGNING_KEY.public_key())

    def fake_client(url: str) -> SimpleNamespace:
        requested.append(url)
        return SimpleNamespace(get_signing_key_from_jwt=lambda _: signing_key)

    monkeypatch.setattr(auth, "PyJWKClient", fake_client)
    monkeypatch.setattr(auth, "_jwks_clients", {})
    # The user id is a context variable, which would leak into later tests.
    monkeypatch.setattr(auth, "set_user_id", lambda _: None)
    return requested


def resolve(token: str, settings: Settings | None = None):
    from infrastructure import auth

    return auth.ClerkUserContextProvider(token, settings or clerk_settings()).resolve_current_user()


def test_valid_token_resolves_user(local_jwks: list[str]) -> None:
    user = resolve(make_token(email="user@example.com", name="Test User"))

    assert (user.user_id, user.email, user.full_name) == ("user_123", "user@example.com", "Test User")
    assert local_jwks == [f"{AUTHORITY}/.well-known/jwks.json"]


def test_trailing_slash_of_authority_is_ignored() -> None:
    assert resolve(make_token(), clerk_settings(Authority=f"{AUTHORITY}/")).user_id == "user_123"


@pytest.mark.parametrize(
    "token",
    [
        make_token(exp=datetime.now(UTC) - timedelta(minutes=1)),
        make_token(aud="https://other.example.com"),
        make_token(aud=None),
        make_token(iss="https://test.auth0.com/"),
        make_token(sub=None),
        make_token(sub=""),
        make_token(key=OTHER_KEY),
        make_token(token_type="JWT"),
        "not-a-token",
    ],
    ids=["expired", "audience", "no-audience", "issuer", "no-subject", "empty-subject", "key", "type", "malformed"],
)
def test_invalid_token_is_rejected(token: str) -> None:
    with pytest.raises(AuthenticationError):
        resolve(token)


def test_missing_clerk_settings_is_a_configuration_error() -> None:
    settings = make_settings({"Auth0": {"Domain": "test.auth0.com", "Audience": AUDIENCE}})

    with pytest.raises(ConfigurationError):
        resolve(make_token(), settings)


def test_oauth2_scheme_points_at_clerk(monkeypatch: pytest.MonkeyPatch) -> None:
    from infrastructure import auth

    monkeypatch.setattr(auth, "get_settings", clerk_settings)

    flow = auth.get_oauth2_scheme().model.flows.authorizationCode

    assert flow.authorizationUrl == f"{AUTHORITY}/oauth/authorize"
    assert flow.tokenUrl == f"{AUTHORITY}/oauth/token"


def render_docs(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> str:
    from api.openapi import setup_openapi

    monkeypatch.setattr("api.openapi.get_settings", lambda: settings)
    app = FastAPI()
    setup_openapi(app)
    return TestClient(app).get("/scalar").text


def test_docs_sign_in_as_public_client_with_pkce(monkeypatch: pytest.MonkeyPatch) -> None:
    html = render_docs(monkeypatch, clerk_settings(DocsClientId="docs-client-id"))

    assert "docs-client-id" in html
    assert '"x-usePkce": "SHA-256"' in html
    assert f'"x-scalar-security-query": {{"resource": "{AUDIENCE}"}}' in html
    assert f'"x-scalar-security-body": {{"resource": "{AUDIENCE}"}}' in html
    assert "clientSecret" not in html


def test_docs_without_docs_client_offer_no_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    html = render_docs(monkeypatch, clerk_settings())

    assert "x-scalar-client-id" not in html
