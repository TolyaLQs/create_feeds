from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.database import get_db
from app.user.models import User, AuthToken
from app.user.schemas import (
    UserLogin, UserRegister, PasswordChange, AccountDelete, EmailResend,
    EmailVerify, PasswordResetConfirm, PasswordResetRequest,
)
from app.core.auth import get_current_user, get_current_user_optional, hash_token
from app.core.config import config
from app.core.utils import client_ip
from app.core.notifications import send_verification_email, send_password_reset_email
from datetime import datetime, timedelta
import logging
import secrets
import time

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["users"])


_logout_bearer = HTTPBearer(auto_error=False)

_login_attempts: dict[str, list[float]] = {}


def _check_login_rate_limit(email: str) -> bool:
    now = time.time()
    window = config.LOGIN_WINDOW_SECONDS
    key = email.lower()
    attempts = [t for t in _login_attempts.get(key, []) if now - t < window]
    if len(attempts) >= config.LOGIN_MAX_ATTEMPTS:
        _login_attempts[key] = attempts
        return False
    attempts.append(now)
    _login_attempts[key] = attempts
    return True


def _client_ip(request: Request) -> str:
    return client_ip(request)


def _hash_password(password: str) -> str:
    import bcrypt
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=config.BCRYPT_ROUNDS)).decode()


def _verify_password(password: str, hashed: str) -> bool:
    import bcrypt
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:
        return False


def _verify_link(request: Request, token: str) -> str:
    return str(request.base_url).rstrip("/") + f"/auth/verify?token={token}"


def _reset_link(request: Request, token: str) -> str:
    return str(request.base_url).rstrip("/") + f"/auth/password/reset?token={token}"


@router.post("/register")
async def register(data: UserRegister, request: Request, db: AsyncSession = Depends(get_db)):
    if not _check_login_rate_limit(f"ip:{_client_ip(request)}"):
        raise HTTPException(
            status_code=429,
            detail="Слишком много регистраций с этого адреса. Попробуйте позже.",
        )

    existing_email = await db.execute(select(User).where(User.email == data.email))
    if existing_email.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Email уже зарегистрирован")

    existing_username = await db.execute(select(User).where(User.username == data.username))
    if existing_username.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Имя пользователя уже занято")

    is_verified = config.AUTO_VERIFY_EMAIL
    verify_raw = None if is_verified else secrets.token_urlsafe(32)
    user = User(
        email=data.email,
        username=data.username,
        password_hash=_hash_password(data.password),
        is_verified=is_verified,
        verification_token=None if is_verified else hash_token(verify_raw),
        verification_token_expires=None if is_verified else (
            datetime.utcnow() + timedelta(hours=config.VERIFY_TOKEN_TTL_HOURS)
        ),
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # гонка: email/username заняли между проверкой и коммитом
        await db.rollback()
        raise HTTPException(status_code=409, detail="Email или имя пользователя уже заняты")

    if is_verified:
        return {
            "message": "Регистрация успешна. Теперь можно войти.",
            "auto_verified": True,
        }
    link = _verify_link(request, verify_raw)
    send_verification_email(user.email, link)
    logger.info("Письмо со ссылкой отправлено на %s", user.email)
    return {
        "message": "Регистрация успешна. Проверьте почту: мы отправили письмо со ссылкой подтверждения.",
        "auto_verified": False,
    }


@router.post("/verify-email")
async def verify_email(data: EmailVerify, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(User).where(User.verification_token == hash_token(data.token))
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=400, detail="Ссылка недействительна или уже использована")
    if user.verification_token_expires and user.verification_token_expires < datetime.utcnow():
        user.verification_token = None
        user.verification_token_expires = None
        await db.commit()
        raise HTTPException(
            status_code=400,
            detail="Срок действия ссылки истёк. Войдите — письмо отправится заново.",
        )
    user.is_verified = True
    user.verification_token = None
    user.verification_token_expires = None
    await db.commit()
    return {"message": "Email подтверждён. Теперь можно войти.", "username": user.username}


@router.post("/resend-verification")
async def resend_verification(data: EmailResend, request: Request, db: AsyncSession = Depends(get_db)):
    if not _check_login_rate_limit(data.email):
        raise HTTPException(
            status_code=429,
            detail="Слишком много запросов. Попробуйте позже.",
        )
    result = await db.execute(select(User).where(User.email == data.email))
    user = result.scalar_one_or_none()
    if user is not None and not user.is_verified:
        raw = secrets.token_urlsafe(32)
        user.verification_token = hash_token(raw)
        user.verification_token_expires = datetime.utcnow() + timedelta(
            hours=config.VERIFY_TOKEN_TTL_HOURS
        )
        await db.commit()
        link = _verify_link(request, raw)
        send_verification_email(user.email, link)
        logger.info("Повторное письмо со ссылкой подтверждения отправлено на %s",
                    user.email)
    return {"message": "Если email зарегистрирован и не подтверждён, письмо отправлено"}


@router.post("/login")
async def login(data: UserLogin, request: Request, db: AsyncSession = Depends(get_db)):
    if not _check_login_rate_limit(data.email):
        raise HTTPException(
            status_code=429,
            detail="Слишком много попыток входа. Попробуйте позже.",
        )
    result = await db.execute(select(User).where(User.email == data.email))
    user = result.scalar_one_or_none()

    if not user or not _verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Неверный email или пароль")

    if not user.is_verified:
        raw = secrets.token_urlsafe(32)
        user.verification_token = hash_token(raw)
        user.verification_token_expires = datetime.utcnow() + timedelta(
            hours=config.VERIFY_TOKEN_TTL_HOURS
        )
        await db.commit()
        link = _verify_link(request, raw)
        send_verification_email(user.email, link)
        logger.info("Письмо со ссылкой подтверждения (вход в неподтверждённый "
                    "аккаунт) отправлени на %s", user.email)
        raise HTTPException(
            status_code=403,
            detail=(
                "Email не подтверждён. Мы отправили письмо со ссылкой "
                "подтвердения на вашу почту — перейдите по ней и повторите вход. "
                "Если письма нет, проверьте папку «Спам»."
            ),
        )
    if not user.is_activate:
        raise HTTPException(status_code=403, detail="Аккаунт заблокирован")

    _login_attempts.pop(data.email.lower(), None)

    expired = await db.execute(
        select(AuthToken).where(AuthToken.created_at < datetime.utcnow() - timedelta(days=config.TOKEN_TTL_DAYS))
    )
    for token_row in expired.scalars():
        await db.delete(token_row)

    token = secrets.token_urlsafe(32)
    db.add(AuthToken(token=hash_token(token), user_id=user.id))
    await db.commit()
    return {
        "token": token,
        "user": {
            "id": user.id,
            "email": user.email,
            "username": user.username,
            "is_moderator": user.is_moderator,
        },
    }


@router.post("/logout")
async def logout(
        credentials: HTTPAuthorizationCredentials = Depends(_logout_bearer),
        db: AsyncSession = Depends(get_db)
):
    if credentials is not None:
        await db.execute(
            delete(AuthToken).where(AuthToken.token == hash_token(credentials.credentials))
        )
        await db.commit()
    return {"message": "Выход выполнен"}


@router.post("/password/reset")
async def password_reset_request(
        data: PasswordResetRequest,
        request: Request,
        db: AsyncSession = Depends(get_db),
):
    if _check_login_rate_limit(data.email):
        result = await db.execute(select(User).where(User.email == data.email))
        user = result.scalar_one_or_none()
        if user is not None:
            raw = secrets.token_urlsafe(32)
            user.reset_token = hash_token(raw)
            user.reset_token_expires = datetime.utcnow() + timedelta(
                hours=config.RESET_TOKEN_TTL_HOURS
            )
            await db.commit()
            link = _reset_link(request, raw)
            send_password_reset_email(user.email, link)
            logger.info("Письмо со ссылкой востановления пароля отправленно на %s",
                        user.email)
    return {"message": "Если email зарегистрирован, письмо отправлено"}


@router.post("/password/reset/confirm")
async def password_reset_confirm(
        data: PasswordResetConfirm,
        db: AsyncSession = Depends(get_db)
):
    result = await db.execute(
        select(User).where(User.reset_token == hash_token(data.token))
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=400, detail="Ссылка недействительна или уже использована"
        )
    if user.reset_token_expires and user.reset_token_expires < datetime.utcnow():
        user.reset_token = None
        user.reset_token_expires = None
        await db.commit()
        raise HTTPException(
            status_code=400, detail="Срок действия ссылки истёк. Запросите новую."
        )
    user.password_hash = _hash_password(data.new_password)
    user.reset_token = None
    user.reset_token_expires = None
    await db.execute(delete(AuthToken).where(AuthToken.user_id == user.id))
    await db.commit()
    return {"message": "Пароль оновлён. Теперь можно войти с новым паролем."}


@router.post("/password/change")
async def password_change(
        data: PasswordChange,
        user: User = Depends(get_current_user),
        credentials: HTTPAuthorizationCredentials = Depends(_logout_bearer),
        db: AsyncSession = Depends(get_db),
):
    if not _verify_password(data.old_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Неверный текущий пароль")

    user.password_hash = _hash_password(data.new_password)
    query = delete(AuthToken).where(AuthToken.user_id == user.id)
    if credentials is not None:
        query = query.where(AuthToken.token != hash_token(credentials.credentials))
    await db.execute(query)
    await db.commit()
    return {"message": "Пароль успешно изменён"}


@router.get("/profile")
async def profile(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "is_moderator": user.is_moderator,
        "created_at": user.created_at,
    }

