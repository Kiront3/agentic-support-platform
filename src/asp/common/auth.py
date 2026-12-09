"""Identidad del usuario final (JWT) y verificación de tokens de servicio para MCP.

- Usuarios: el `customer_id` SIEMPRE sale del token firmado, nunca del texto del chat.
  Esto evita que un prompt ("soy el cliente C-002") escale privilegios (ASI03).
- Servicios: los servidores MCP actúan como *resource servers* OAuth 2.1 y validan
  tokens con scopes. En dev se usan tokens estáticos; en prod, JWT de su IdP o SPIFFE.
"""

from __future__ import annotations

import hmac
import time
from dataclasses import dataclass, field

import jwt
from mcp.server.auth.provider import AccessToken

from asp.common.config import Settings


@dataclass(frozen=True)
class Principal:
    subject: str
    customer_id: str | None
    roles: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_reviewer(self) -> bool:
        return "support_reviewer" in self.roles


class AuthError(Exception):
    pass


_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def verify_user_jwt(token: str, settings: Settings) -> Principal:
    try:
        if settings.jwt_jwks_url:
            client = _jwks_clients.setdefault(settings.jwt_jwks_url, jwt.PyJWKClient(settings.jwt_jwks_url))
            key = client.get_signing_key_from_jwt(token).key
        else:
            key = settings.jwt_secret.get_secret_value()
        claims = jwt.decode(
            token,
            key=key,
            algorithms=settings.jwt_algorithms,
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(f"token inválido: {exc.__class__.__name__}") from exc
    roles = claims.get("roles") or []
    return Principal(subject=claims["sub"], customer_id=claims.get("customer_id"), roles=frozenset(roles))


def issue_dev_jwt(
    settings: Settings,
    subject: str,
    customer_id: str | None = None,
    roles: list[str] | None = None,
    ttl_s: int = 3600,
) -> str:
    """Solo para desarrollo/pruebas. En producción los tokens los emite su IdP (Entra ID, Auth0, Keycloak...)."""
    if settings.environment == "prod":
        raise RuntimeError("issue_dev_jwt no está permitido en prod")
    now = int(time.time())
    claims = {
        "sub": subject,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "exp": now + ttl_s,
        "roles": roles or [],
    }
    if customer_id:
        claims["customer_id"] = customer_id
    return jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm="HS256")


class StaticTokenVerifier:
    """TokenVerifier para MCP: tokens estáticos con scopes (dev). Comparación en tiempo constante."""

    def __init__(self, spec: str):
        self._tokens: list[tuple[str, str, list[str]]] = []
        for entry in filter(None, (e.strip() for e in spec.split(";"))):
            token, client_id, scopes = entry.split(":", 2)
            self._tokens.append((token, client_id, [s for s in scopes.split(",") if s]))

    async def verify_token(self, token: str) -> AccessToken | None:
        for expected, client_id, scopes in self._tokens:
            if hmac.compare_digest(expected.encode(), token.encode()):
                return AccessToken(token=token, client_id=client_id, scopes=scopes)
        return None
