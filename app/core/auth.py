import hashlib
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import config
from app.core.database import get_db
from app.user.models import User, AuthToken

_bearer_scheme = HTTPBearer(auto_error=False)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_expired(created_at: datetime) -> bool:
    return created_at < datetime.utcnow() - timedelta(days=config.TOKEN_TTL_DAYS)


async def _resolve_user(
        credentials: HTTPAuthorizationCredentials | None,
        db: AsyncSession,
) -> tuple[User | None, str | None]:
    if credentials is None:
        return None, "Требуется авторизация"
    token_row = await db.execute(
        select(AuthToken).where(AuthToken.token == hash_token(credentials.credentials))
    )
    token_row = token_row.scalar_one_or_none()
    if token_row is None:
        return None, "Неверный или просроченный токен"

    if token_expired(token_row.created_at):
        await db.delete(token_row)
        await db.commit()
        return None, "Сессия истекла, войдите заново"

    user = await db.get(User, token_row.user_id)
    if user is None or not user.is_activate:
        return None, "Пользователь не найден или заблокирован"
    return user, None


async def get_current_user(
        credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),
        db: AsyncSession = Depends(get_db),
) -> User:
    user, error = await _resolve_user(credentials, db)
    if user is None:
        raise HTTPException(status_code=401, detail=error)
    return user


async def get_current_user_optional(
        credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme),
        db: AsyncSession = Depends(get_db),
) -> User | None:
    user, _ = await _resolve_user(credentials, db)
    return user

async def resolve_user_by_token(token: str, db: AsyncSession) -> User | None:
    user, _ = await _resolve_user(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token), db
    )
    return user


async def require_moderator(user: User = Depends(get_current_user)) -> User:
    if not user.is_moderator:
        raise HTTPException(status_code=403, detail="Требуются права модератора")
    return user

