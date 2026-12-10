import asyncio
import logging
import re
import smtplib
from email.mime.text import MIMEText

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import config
from app.user.models import User

logger = logging.getLogger(__name__)

_pending_email_tasks: set = set()


def _send_email_sync(to_addr: str, subject: str, body: str) -> None:
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = config.EMAIL_FROM
    msg["To"] = to_addr
    port = config.SMTP_PORT
    if port == 465:
        server = smtplib.SMTP_SSL(config.SMTP_SERVER, port, timeout=15)
    else:
        server = smtplib.SMTP(config.SMTP_SERVER, port, timeout=15)
        server.starttls()
    try:
        if config.SMTP_USER:
            server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        server.send_message(msg)
    finally:
        server.quit()


async def _send_email_async(to_addr: str, subject: str, body: str) -> None:
    try:
        await asyncio.to_thread(_send_email_sync, to_addr, subject, body)
    except Exception as exc:
        logger.warning("Не удалось отправить письмо на %s: %s", to_addr, exc)


def _schedule_email(to_addr: str, subject: str, body: str) -> None:
    task = asyncio.create_task(_send_email_async(to_addr, subject, body))
    _pending_email_tasks.add(task)
    task.add_done_callback(_pending_email_tasks.discard)


def send_verification_email(to_addr: str, link: str) -> None:
    if not config.EMAIL_ENABLED:
        return
    body = (
        "Здравствуйте!\n\n"
        "Подтвердите регистрацию на AUTOLOADfeed, перейдя по ссылке:\n"
        f"{link}\n\n"
        "Ссылка одноразовая. Если вы не регистрировались — просто "
        "проигнорируйте это письмо.\n"
    )
    _schedule_email(to_addr, "AUTOLOADfeed — подтверждение email", body)


def send_password_reset_email(to_addr: str, link: str) -> None:
    if not config.EMAIL_ENABLED:
        return
    body = (
        "Здравствуйте!\n\n"
        "Вы запросили востановление пароля на AUTOLOADfeed. Чтобы задать "
        "новый пароль, перейдите по ссылке: \n"
        f"{link}\n\n"
        "Ссылка одноразовая и действует ограниченное время. Если вы "
        "не запрашивали восстановление — просто проигнорируйте это "
        "пписьмо, пароль останется преждним.\n"
    )
    _schedule_email(to_addr, "AUTOLOADfeed — восстановление пароля", body)
