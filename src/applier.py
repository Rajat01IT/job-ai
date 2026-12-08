from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Callable

from src.automation import execute_application, prepare_application
from src.config import load_config
from src.fetcher import JobFetcher
from src.matcher import assess_fresher_eligibility, score_job
from src.models import DailyRunSummary
from src.parser import load_profile
from src.storage import (
    add_automation_log,
    add_job,
    finish_run,
    is_emergency_stopped,
    queued_count_for_date,
    start_run,
    update_job,
    utc_now,
)

logger = logging.getLogger(__name__)


def run_daily(
    dry_run: bool | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> DailyRunSummary:
    config = load_config()
    effective_dry_run = bool(config["dry_run"]) if dry_run is None else dry_run
    run = DailyRunSummary(
        run_id=str(uuid.uuid4()),
        run_date=date.today(),
        started_at=utc_now(),
        dry_run=effective_dry_run,
        status="running",
    )
    start_run(run)
    try:
        if progress_callback:
            progress_callback("Loading candidate profile…")
        profile = load_profile()
        if not profile.skills and not profile.experience and not profile.projects:
            raise ValueError("No parsed resume profile found. Add resume.pdf and run --parse-resume first.")
        if progress_callback:
            progress_callback("Checking configured public job sources…")
        jobs = JobFetcher().fetch_new_jobs()
        run.total_scanned = len(jobs)
        cap = int(config["daily_application_cap"])
        mode = str(config.get("automation_mode", "find_jobs"))
        for index, job in enumerate(jobs, 1):
            if progress_callback:
                progress_callback(f"Scoring listing {index} of {len(jobs)}…")
            job_id = add_job(job, run.run_date)
            if job_id is None:
                continue
            try:
                eligibility = assess_fresher_eligibility(job)
                result = score_job(job, profile)
                if not eligibility.eligible:
                    update_job(job_id, "skipped", result, eligibility.reason)
                    run.skipped += 1
                elif result.fit_score < int(config["min_fit_score"]):
                    update_job(job_id, "skipped", result)
                    run.skipped += 1
                elif queued_count_for_date(run.run_date) >= cap:
                    update_job(job_id, "skipped", result, "Daily review queue cap reached")
                    run.skipped += 1
                else:
                    update_job(job_id, "queued", result)
                    prepare_application(job, result, profile)
                    run.queued_for_review += 1
                    if mode in {"assisted_apply", "authorized_auto_apply"} and not is_emergency_stopped():
                        outcome = execute_application(job_id=job_id, mode=mode, run_id=run.run_id)
                        if outcome.get("confirmed"):
                            run.applied += 1
                        elif outcome.get("status") == "Failed":
                            run.failed += 1
            except Exception as error:
                logger.exception("Could not score job %s at %s", job.title, job.url)
                update_job(job_id, "failed", error=str(error))
                run.failed += 1
        run.status = "completed"
        if mode == "authorized_auto_apply" and run.applied > 0:
            run.message = f"Run complete: {run.queued_for_review} shortlisted, {run.applied} submitted with confirmation."
        else:
            run.message = "High-fit jobs are queued for manual review; no applications were submitted."
        add_automation_log(run.run_id, "daily_run", run.status, run.message)
        if progress_callback:
            progress_callback("Daily check complete.")
    except Exception as error:
        logger.exception("Daily run failed")
        run.status = "failed"
        run.message = str(error)
    finally:
        run.finished_at = utc_now()
        finish_run(run)
    return run
