"""Фоновые задачи разбора выгрузки для UI-индикации прогресса.

Хранение — in-memory dict (job-store) в памяти процесса: стадии
queued -> analyzing -> importing -> done | error. Этого достаточно,
т.к. задача живёт в одном процессе uvicorn и не переживает рестарт.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

#: Сколько держать завершённые задачи в памяти (секунды)
JOB_TTL = 3600

#: Сколько задач хранить максимум (защита от роста памяти)
MAX_JOBS = 500

_jobs: dict[str, dict] = {}


def _prune() -> None:
    now = time.monotonic()
    expired = [jid for jid, job in _jobs.items() if now - job["ts"] > JOB_TTL]
    for jid in expired:
        _jobs.pop(jid, None)
    # если всё ещё перебор — выкидываем самые старые
    while len(_jobs) > MAX_JOBS:
        oldest = min(_jobs, key=lambda jid: _jobs[jid]["ts"])
        _jobs.pop(oldest, None)


def create_job(site_id: int, filename: str) -> dict:
    _prune()
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "site_id": site_id,
        "filename": filename,
        "stage": "queued",          # queued | analyzing | importing | done | error
        "progress": 0,              # 0..100
        "message": "В очереди",
        "report": None,
        "error": None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ts": time.monotonic(),
    }
    _jobs[job_id] = job
    return job


def get_job(site_id: int, job_id: str) -> dict | None:
    job = _jobs.get(job_id)
    if job is None or job["site_id"] != site_id:
        return None
    return job


def list_jobs(site_id: int) -> list[dict]:
    return [j for j in _jobs.values() if j["site_id"] == site_id]


#: каталоги, в которых прямо сейчас идёт синхронный импорт (readfile/import)
_importing: set[int] = set()


def busy(site_id: int) -> bool:
    """Каталог уже разбирается: фоновая задача или синхронный импорт."""
    if site_id in _importing:
        return True
    return any(
        job["site_id"] == site_id and job["stage"] in ("queued", "analyzing", "importing")
        for job in _jobs.values()
    )


def begin(site_id: int) -> bool:
    """Захватывает каталог для импорта. False — он уже занят другой задачей."""
    if busy(site_id):
        return False
    _importing.add(site_id)
    return True


def finish(site_id: int) -> None:
    _importing.discard(site_id)


def update_job(job: dict, **kwargs) -> None:
    job.update(kwargs)
    job["ts"] = time.monotonic()


async def run_analysis(job: dict, parse_fn, import_fn) -> None:
    """Выполняет разбор и импорт, обновляя стадии задачи.

    parse_fn()  -> ParsedFeed (вызывается в потоке, т.к. тяжёлый I/O/CPU)
    import_fn(parsed) -> dict-отчёт импорта
    """
    try:
        update_job(job, stage="analyzing", progress=10, message="Анализ файла…")
        parsed = await parse_fn()
        update_job(
            job,
            progress=50,
            message=f"Найдено товаров: {len(parsed.items)}, параметров: {len(parsed.fields)}",
        )
        if not parsed.items:
            update_job(job, stage="error", progress=100,
                       error="В файле не найдено ни одного товара")
            return

        update_job(job, stage="importing", progress=60, message="Импорт товаров…")
        report = await import_fn(parsed)
        update_job(
            job,
            stage="done",
            progress=100,
            message="Готово",
            report={"parsed": len(parsed.items), "fields": parsed.fields,
                    "warnings": parsed.warnings, **report},
        )
    except asyncio.CancelledError:
        update_job(job, stage="error", progress=100, error="Задача отменена")
        raise
    except Exception as exc:  # noqa: BLE001 — задача должна завершиться стадией error
        logger.exception("Ошибка разбора выгрузки %s", job.get("filename"))
        update_job(job, stage="error", progress=100, error=str(exc) or type(exc).__name__)


def start_job(job: dict, parse_fn, import_fn) -> None:
    """Запускает задачу в фоне (fire-and-forget)."""
    asyncio.create_task(run_analysis(job, parse_fn, import_fn))
