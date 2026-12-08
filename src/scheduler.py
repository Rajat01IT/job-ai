from __future__ import annotations

import logging
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from src.applier import run_daily
from src.config import load_config
from src.storage import add_notification

logger = logging.getLogger(__name__)
_scheduler: BackgroundScheduler | None = None


def _scheduled_run() -> None:
    summary = run_daily(dry_run=True)
    add_notification(
        "daily_summary",
        "Daily job discovery completed",
        f"{summary.total_scanned} jobs scanned; {summary.queued_for_review} queued; {summary.applied} applied.",
    )
    logger.info("Scheduled run complete: %s", summary.status)


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    config = load_config()
    if not bool(config.get("daily_schedule_enabled", True)):
        raise RuntimeError("Daily scheduling is disabled in configuration.")
    if _scheduler is not None:
        return _scheduler
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        _scheduled_run,
        CronTrigger(
            hour=int(config.get("daily_schedule_hour", 9)),
            minute=int(config.get("daily_schedule_minute", 0)),
        ),
        id="daily_job_discovery",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=1800,
    )
    scheduler.start()
    _scheduler = scheduler
    return scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
