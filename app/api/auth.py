"""Local shared-secret identity for the synthetic-data POC.

Two kinds of bearer token are signed here: a person's session (sign-in) and an application's service token
(POST /api/v1/context/token, role context_client). A route a person uses depends on require_user, which refuses a
service token, so a leaked client secret opens the contract routes and the read routes of the context graphs only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from jwt import PyJWTError as JWTError

from shared.config import signing_key

POC_ISSUER = "http://rpg-neuralmesh-poc.local"
API_AUDIENCE = "neuralmesh-api"
POC_TOKEN_ALGORITHM = "HS256"
APPLICATION_ROLE = "context_client"  # the role of a registered application's service identity (config/applications)
APPLICATION_SCOPE = "neuralmesh.context"
_bearer = HTTPBearer(auto_error=True)


def issue_poc_token(claims: dict, *, audience: str = API_AUDIENCE, hours: float = 12) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        **claims,
        "iss": POC_ISSUER,
        "aud": audience,
        "iat": now,
        "exp": now + timedelta(hours=hours),
    }
    return jwt.encode(payload, signing_key(), algorithm=POC_TOKEN_ALGORITHM)


def is_application(claims: dict) -> bool:
    """A service token of an application, not a person's session: it carries the application role or the contract
    scope, or its subject is a service identity (svc:...)."""
    return (APPLICATION_ROLE in (claims.get("roles") or []) or claims.get("scope") == APPLICATION_SCOPE
            or str(claims.get("sub", "")).startswith("svc:"))


def require_role(role: str):
    """A dependency that needs one role in the token, for example mesh_admin on graph refresh and import."""
    async def check(user: dict = Depends(require_user)) -> dict:
        if role not in user.get("roles", []):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"This action needs the {role} role")
        return user
    return check


def _claims(creds: HTTPAuthorizationCredentials) -> dict:
    try:
        return jwt.decode(
            creds.credentials,
            signing_key(),
            algorithms=[POC_TOKEN_ALGORITHM],
            issuer=POC_ISSUER,
            audience=API_AUDIENCE,
            options={"require": ["exp", "sub"]},
        )
    except JWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session") from exc


async def require_user(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> dict:
    """A signed-in person's claims. An application's service token is refused: it reaches /api/v1/context and the read
    routes of /api/v1/context-graphs only."""
    claims = _claims(creds)
    if is_application(claims):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This route is for a signed-in person. An application's service "
                                                       "token reaches /api/v1/context and the read routes of /api/v1/context-graphs.")
    return claims


async def require_reader(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> dict:
    """A signed-in person's claims or an application's service token, for the routes that read context graphs. An
    application's company is "group", so it sees the graphs shared with the group only."""
    return _claims(creds)
