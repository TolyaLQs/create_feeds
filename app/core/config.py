import os
import sys
from dotenv import load_dotenv

load_dotenv()

REQUIRED_VARS = [
    "SECRET_KEY",
    "DATABASE_URL",
    "SMTP_SERVER",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "BCRYPT_ROUNDS",
    "EMAIL_FROM",
]

_missing = [var for var in REQUIRED_VARS if not os.getenv(var)]
if _missing:
    print(f"[CONFIG ERROR] Отсутствуют обязательные переменные окружения: {', '.join(_missing)}")
    print("[CONFIG ERROR] Проверьте файл .env")
    sys.exit(1)


def _env_bool(name: str, default: str = "False") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


class Config:
    SECRET_KEY: str = os.getenv("SECRET_KEY")
    DATABASE_URL: str = os.getenv("DATABASE_URL")
    SQLITE_FALLBACK_URL: str = os.getenv(
        "SQLITE_FALLBACK_URL", "sqlite+aiosqlite:///./avito_fallback.db"
    )
    SMTP_SERVER: str = os.getenv("SMTP_SERVER")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT"))
    SMTP_USER: str = os.getenv("SMTP_USER")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD")
    EMAIL_FROM: str = os.getenv("EMAIL_FROM")
    BCRYPT_ROUNDS: int = int(os.getenv("BCRYPT_ROUNDS"))
    EMAIL_ENABLED: bool = _env_bool("EMAIL_ENABLED", "True")

    DEBUG: bool = _env_bool("DEBUG")

    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30

    TOKEN_TTL_DAYS: int = int(os.getenv("TOKEN_TTL_DAYS", "7"))
    LOGIN_MAX_ATTEMPTS: int = int(os.getenv("LOGIN_MAX_ATTEMPTS", "5"))
    LOGIN_WINDOW_SECONDS: int = int(os.getenv("LOGIN_WINDOW_SECONDS", "60"))
    RESET_TOKEN_TTL_HOURS: int = int(os.getenv("RESET_TOKEN_TTL_HOURS", "2"))
    VERIFY_TOKEN_TTL_HOURS: int = int(os.getenv("VERIFY_TOKEN_TTL_HOURS", "48"))
    AUTO_VERIFY_EMAIL: bool = _env_bool("AUTO_VERIFY_EMAIL")

    RATE_LIMIT_PER_MINUTE: int = int(os.getenv("RATE_LIMIT_PER_MINUTE", "600"))
    ALLOWED_HOSTS: str = os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost")
    SQL_ECHO: bool = _env_bool("SQL_ECHO")
    UPLOAD_DIR: str = os.getenv("UPLOAD_DIR", "uploads")


config = Config()
