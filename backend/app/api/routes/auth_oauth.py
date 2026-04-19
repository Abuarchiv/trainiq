import json
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, quote

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from jose import JWTError, jwt
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models.user import User
from app.services.jwt_service import jwt_service

router = APIRouter()

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

GITHUB_AUTH_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USERINFO_URL = "https://api.github.com/user"
GITHUB_EMAILS_URL = "https://api.github.com/user/emails"


class ExchangeRequest(BaseModel):
    code: str
    state: str


def _callback_url(provider: str) -> str:
    return f"{settings.frontend_url}/api/auth/oauth/{provider}/callback"


def _sign_state(provider: str) -> str:
    payload = {
        "p": provider,
        "n": secrets.token_hex(16),
        "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def _verify_state(state: str, provider: str) -> bool:
    try:
        payload = jwt.decode(state, settings.jwt_secret, algorithms=["HS256"])
        return payload.get("p") == provider
    except JWTError:
        return False


def _error_redirect(msg: str) -> RedirectResponse:
    return RedirectResponse(f"{settings.frontend_url}/login?error={quote(msg)}")


async def _find_or_create_user(
    db: AsyncSession,
    email: str,
    name: str,
    provider: str,
    provider_id: str,
    avatar_url: str | None = None,
) -> User:
    oauth_key = f"{provider}:{provider_id}"

    result = await db.execute(select(User).where(User.keycloak_id == oauth_key))
    user = result.scalar_one_or_none()

    if not user:
        result = await db.execute(select(User).where(User.email == email))
        user = result.scalar_one_or_none()

    if not user:
        user = User(
            email=email,
            name=name or email.split("@")[0],
            email_verified=True,
            keycloak_id=oauth_key,
            avatar_url=avatar_url,
        )
        db.add(user)
        await db.flush()
    else:
        if not user.keycloak_id:
            user.keycloak_id = oauth_key
        if avatar_url and not user.avatar_url:
            user.avatar_url = avatar_url

    await db.commit()
    await db.refresh(user)
    return user


def _build_token_response(user: User) -> dict:
    token = jwt_service.create_access_token({"sub": str(user.id), "email": user.email})
    return {
        "token": token,
        "user": {"id": str(user.id), "email": user.email, "name": user.name},
    }


# ── Google ─────────────────────────────────────────────────────────────────

@router.get("/google/login")
async def google_login():
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google OAuth nicht konfiguriert.")
    state = _sign_state("google")
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _callback_url("google"),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    return {"auth_url": f"{GOOGLE_AUTH_URL}?{urlencode(params)}"}


@router.post("/google/exchange")
async def google_exchange(body: ExchangeRequest, db: AsyncSession = Depends(get_db)):
    if not _verify_state(body.state, "google"):
        raise HTTPException(status_code=400, detail="Ungültiger State.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        token_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": body.code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": _callback_url("google"),
                "grant_type": "authorization_code",
            },
        )
        if token_resp.status_code != 200:
            logger.error(f"Google token exchange failed: {token_resp.text}")
            raise HTTPException(status_code=400, detail="Google OAuth fehlgeschlagen.")

        tokens = token_resp.json()
        user_resp = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )

    if user_resp.status_code != 200:
        raise HTTPException(status_code=400, detail="Google-Profil nicht abrufbar.")

    info = user_resp.json()
    if not info.get("email"):
        raise HTTPException(status_code=400, detail="Keine E-Mail von Google erhalten.")

    user = await _find_or_create_user(
        db,
        email=info["email"],
        name=info.get("name", ""),
        provider="google",
        provider_id=info["sub"],
        avatar_url=info.get("picture"),
    )
    return _build_token_response(user)


# ── GitHub ──────────────────────────────────────────────────────────────────

@router.get("/github/login")
async def github_login():
    if not settings.github_client_id:
        raise HTTPException(status_code=503, detail="GitHub OAuth nicht konfiguriert.")
    state = _sign_state("github")
    params = {
        "client_id": settings.github_client_id,
        "redirect_uri": _callback_url("github"),
        "scope": "user:email",
        "state": state,
    }
    return {"auth_url": f"{GITHUB_AUTH_URL}?{urlencode(params)}"}


@router.post("/github/exchange")
async def github_exchange(body: ExchangeRequest, db: AsyncSession = Depends(get_db)):
    if not _verify_state(body.state, "github"):
        raise HTTPException(status_code=400, detail="Ungültiger State.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        token_resp = await client.post(
            GITHUB_TOKEN_URL,
            data={
                "client_id": settings.github_client_id,
                "client_secret": settings.github_client_secret,
                "code": body.code,
                "redirect_uri": _callback_url("github"),
            },
            headers={"Accept": "application/json"},
        )
        tokens = token_resp.json()
        if "access_token" not in tokens:
            raise HTTPException(status_code=400, detail="GitHub OAuth fehlgeschlagen.")

        gh_headers = {
            "Authorization": f"Bearer {tokens['access_token']}",
            "Accept": "application/json",
        }
        user_resp = await client.get(GITHUB_USERINFO_URL, headers=gh_headers)
        emails_resp = await client.get(GITHUB_EMAILS_URL, headers=gh_headers)

    if user_resp.status_code != 200:
        raise HTTPException(status_code=400, detail="GitHub-Profil nicht abrufbar.")

    info = user_resp.json()
    email = info.get("email")
    if not email and emails_resp.status_code == 200:
        primary = next(
            (e for e in emails_resp.json() if e.get("primary") and e.get("verified")), None
        )
        email = primary["email"] if primary else None

    if not email:
        raise HTTPException(
            status_code=400,
            detail="Keine E-Mail von GitHub. Bitte E-Mail in GitHub öffentlich machen.",
        )

    user = await _find_or_create_user(
        db,
        email=email,
        name=info.get("name") or info.get("login", ""),
        provider="github",
        provider_id=str(info["id"]),
        avatar_url=info.get("avatar_url"),
    )
    return _build_token_response(user)
