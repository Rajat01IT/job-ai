from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from src.browser import run_portal_application
from src.config import load_config
from src.models import JobPosting, MatchResult, UserProfile
from src.parser import load_profile
from src.portals import classify_portal
from src.resume_manager import generate_resume_docx, generate_resume_pdf, generate_tailored_materials
from src.storage import (
    add_automation_log,
    add_notification,
    applied_today_count,
    ensure_application,
    get_active_resume_version,
    get_application,
    get_application_by_job,
    get_job,
    get_resume_version,
    has_applied_before,
    is_emergency_stopped,
    list_ready_applications,
    update_application,
)

logger = logging.getLogger(__name__)

VALID_MODES = {"find_jobs", "assisted_apply", "authorized_auto_apply"}
VALID_APPLICATION_STATUSES = {
    "Discovered", "Shortlisted", "Ready to Apply", "Pending Review",
    "Applied", "Confirmation Received", "Interview", "Assessment",
    "Rejected", "Withdrawn", "Failed",
}


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    reasons: list[str]


def authorize_auto_apply(
    job: JobPosting,
    match: MatchResult,
    automation_mode: str,
    config: dict[str, Any] | None = None,
) -> AuthorizationDecision:
    reasons: list[str] = []
    config = config or load_config()

    if bool(config.get("emergency_stop", False)) or is_emergency_stopped():
        reasons.append("Emergency STOP is active.")

    mode = str(config.get("automation_mode", "find_jobs"))
    if automation_mode != "authorized_auto_apply" or mode != "authorized_auto_apply":
        reasons.append("Authorized auto-apply mode is not enabled.")

    if not bool(config.get("auto_submit_authorized", False)):
        reasons.append("Explicit auto-submission authorization is not enabled.")

    if bool(config.get("dry_run", True)):
        reasons.append("Dry-run safety mode is active.")

    if match.fit_score < int(config.get("min_fit_score", 70)):
        reasons.append("Match score is below the configured minimum.")

    daily_limit = int(config.get("daily_application_limit", 10))
    if applied_today_count(date.today()) >= daily_limit:
        reasons.append("Daily application submission limit has been reached.")

    if bool(config.get("duplicate_prevention_enabled", True)) and has_applied_before(job):
        reasons.append("Duplicate application prevented: already applied in an earlier session.")

    allowed_locations = [str(value).casefold() for value in config.get("target_locations", [])]
    location_text = f"{job.location} {job.work_mode}".casefold()
    if allowed_locations and location_text.strip() and not any(location in location_text for location in allowed_locations):
        reasons.append("Job location is outside the allowed locations.")

    allowed_companies = [str(value).casefold() for value in config.get("allowed_companies", []) if str(value).strip()]
    if allowed_companies and job.company.casefold() not in allowed_companies:
        reasons.append("Company is not in the allowed companies list.")

    if job.company.casefold() in {str(value).casefold() for value in config.get("excluded_companies", [])}:
        reasons.append("Company is excluded.")

    allowed_roles = [str(value).casefold() for value in config.get("target_titles", [])]
    if allowed_roles and not any(role in job.title.casefold() for role in allowed_roles):
        reasons.append("Role is outside the allowed titles.")

    allowed_sources = [str(value).casefold() for value in config.get("allowed_sources", []) if str(value).strip()]
    if allowed_sources and job.source.casefold() not in allowed_sources:
        reasons.append("Job source is not in allowed sources.")

    portal = classify_portal(job.url)
    if portal.automation_support == "assisted_only":
        reasons.append(f"Portal '{portal.display_name}' only permits assisted/manual applications.")
    elif portal.portal_type == "generic" and not bool(config.get("allow_generic_auto_apply", False)):
        reasons.append("Generic career portals require Assisted Apply unless explicitly allowed.")

    if bool(config.get("require_company_approval", True)):
        reasons.append("Company approval is required.")
    if bool(config.get("require_application_type_approval", True)):
        reasons.append("Application type approval is required.")

    if not reasons:
        return AuthorizationDecision(True, [])
    return AuthorizationDecision(False, reasons)


def prepare_application(
    job: JobPosting,
    match: MatchResult,
    profile: UserProfile,
    resume_version_id: int | None = None,
    format: str = "pdf",
) -> dict[str, str | int]:
    active_version = get_resume_version(resume_version_id) if resume_version_id else get_active_resume_version()
    resolved_version_id = int(active_version["id"]) if active_version else resume_version_id
    resolved_version_name = str(active_version["name"]) if active_version else "default"

    materials = generate_tailored_materials(profile, job, job.company, job.title)
    job_id = _job_id(job)
    application_id = ensure_application(job_id=job_id, resume_version_id=resolved_version_id)
    existing = get_application(application_id)

    safe_base = f"{job.company}-{job.title}".lower()
    if format.casefold() == "docx":
        resume_path = generate_resume_docx(profile, job, safe_base)
    else:
        resume_path = generate_resume_pdf(profile, job, safe_base)

    answers: dict[str, str] = {}
    if existing and isinstance(existing.get("application_answers"), dict):
        for k, v in existing["application_answers"].items():
            if str(v).strip():
                answers[str(k)] = str(v)

    for key, value in match.screening_answers.items():
        if key not in answers:
            answers[key] = str(value).strip() if str(value).strip() else "REQUIRES USER INPUT"

    for key in ("salary expectation", "work authorization", "sponsorship required", "demographic information"):
        if key not in {answer.casefold() for answer in answers}:
            # Preserve verified profile screening answers if present
            matched_profile = next(
                (v for pk, v in profile.screening_answers.items() if pk.casefold() == key and str(v).strip()),
                "",
            )
            answers[key] = matched_profile or "REQUIRES USER INPUT"

    needs_input = int(any(str(v).strip().upper() == "REQUIRES USER INPUT" for v in answers.values()))
    portal = classify_portal(job.url)
    update_application(
        application_id,
        "Ready to Apply",
        cover_letter=materials["cover_letter"],
        recruiter_message=materials["recruiter_message"],
        introduction=materials["introduction"],
        application_answers=answers,
        tailored_resume_path=resume_path,
        application_url=job.url,
        portal_type=portal.portal_type,
        resume_version_id=resolved_version_id,
        resume_version_name=resolved_version_name,
    )
    return {
        "application_id": application_id,
        "tailored_resume_path": resume_path,
        "cover_letter": materials["cover_letter"],
        "recruiter_message": materials["recruiter_message"],
        "introduction": materials["introduction"],
        "needs_user_input": needs_input,
    }


def _job_id(job: JobPosting) -> int:
    from src.storage import connect
    with connect() as db:
        row = db.execute(
            "SELECT id FROM jobs WHERE normalized_url=? OR (company=? AND title=? AND location=?) LIMIT 1",
            (
                job.url.strip().rstrip("/").lower(),
                job.company,
                job.title,
                job.location,
            ),
        ).fetchone()
    if not row:
        raise ValueError("Job must be stored in SQLite before preparing application materials.")
    return int(row["id"])


def _job_posting_from_record(job_id: int) -> tuple[JobPosting, MatchResult]:
    record = get_job(job_id)
    if record is None:
        raise ValueError(f"Job {job_id} not found")
    from src.storage import connect
    with connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    job = JobPosting(
        company=record.company,
        title=record.title,
        location=record.location,
        description=str(row["description"] if row else ""),
        url=record.url,
        posted_at=record.posted_at or datetime.now(timezone.utc),
        source=str(row["source"] if row else ""),
    )
    match = MatchResult(
        fit_score=int(record.fit_score or 0),
        matched_skills=record.matched_skills,
        missing_skills=record.missing_skills,
        reasoning=record.reasoning or "Stored match score",
        cover_note=record.cover_note or "",
        screening_answers=record.screening_answers,
    )
    return job, match


def execute_application(
    application_id: int | None = None,
    *,
    job_id: int | None = None,
    mode: str | None = None,
    headless: bool = True,
    run_id: str = "",
) -> dict[str, Any]:
    """
    Execute Assisted Apply or Authorized Auto Apply for a single application/job.
    Never invents answers, never bypasses CAPTCHA/OTP/MFA, and never marks Applied without confirmation.
    """
    effective_run_id = run_id or str(uuid.uuid4())
    config = load_config()
    effective_mode = mode or str(config.get("automation_mode", "find_jobs"))
    if effective_mode not in VALID_MODES:
        raise ValueError(f"Unknown automation mode: {effective_mode}")

    if application_id is not None:
        app_row = get_application(application_id)
        if app_row is None:
            raise ValueError(f"Application {application_id} not found")
        resolved_job_id = int(app_row["job_id"])
    elif job_id is not None:
        app_row = get_application_by_job(job_id)
        resolved_job_id = job_id
        if app_row is None:
            application_id = ensure_application(job_id)
            app_row = get_application(application_id)
    else:
        raise ValueError("Provide either application_id or job_id")

    assert app_row is not None
    application_id = int(app_row["id"])
    job, match = _job_posting_from_record(resolved_job_id)
    portal = classify_portal(job.url)

    if is_emergency_stopped():
        msg = "Emergency STOP is active; execution halted before opening browser."
        add_automation_log(effective_run_id, "emergency_stop_block", "stopped", msg, job_id=resolved_job_id)
        update_application(
            application_id,
            "Pending Review",
            pause_reason=msg,
            application_url=job.url,
            portal_type=portal.portal_type,
        )
        return {"application_id": application_id, "status": "Pending Review", "confirmed": False, "reason": msg}

    if bool(config.get("duplicate_prevention_enabled", True)) and has_applied_before(job):
        msg = "Duplicate application prevented: already submitted for this role/URL in an earlier session."
        add_automation_log(effective_run_id, "duplicate_check", "skipped", msg, job_id=resolved_job_id)
        update_application(
            application_id,
            "Pending Review",
            pause_reason=msg,
            application_url=job.url,
            portal_type=portal.portal_type,
        )
        return {"application_id": application_id, "status": "Pending Review", "confirmed": False, "reason": msg}

    profile = load_profile()
    if not app_row.get("tailored_resume_path") or not Path(str(app_row["tailored_resume_path"])).is_file():
        prepare_application(job, match, profile)
        app_row = get_application(application_id) or app_row

    if effective_mode == "find_jobs":
        msg = "Operating mode is FIND JOBS; application kept in Ready to Apply without launching portal submission."
        add_automation_log(effective_run_id, "mode_guard", "skipped", msg, job_id=resolved_job_id)
        return {"application_id": application_id, "status": app_row["status"], "confirmed": False, "reason": msg}

    authorize_submit = False
    if effective_mode == "authorized_auto_apply":
        decision = authorize_auto_apply(job, match, effective_mode, config)
        if not decision.allowed:
            reason = "; ".join(decision.reasons)
            add_automation_log(effective_run_id, "authorization_check", "blocked", reason, job_id=resolved_job_id)
            update_application(
                application_id,
                "Pending Review",
                pause_reason=f"Auto-submission blocked: {reason}",
                application_url=job.url,
                portal_type=portal.portal_type,
            )
            add_notification("automation_paused", f"Auto-apply blocked: {job.company}", reason)
            return {"application_id": application_id, "status": "Pending Review", "confirmed": False, "reason": reason}
        authorize_submit = True

    active_ver = get_active_resume_version()
    resume_ver_id = app_row.get("resume_version_id") or (active_ver["id"] if active_ver else None)
    resume_ver_name = app_row.get("resume_version_name") or (active_ver["name"] if active_ver else "default")

    result = run_portal_application(
        url=job.url,
        company=job.company,
        title=job.title,
        profile=profile,
        resume_path=str(app_row.get("tailored_resume_path") or ""),
        cover_letter=str(app_row.get("cover_letter") or match.cover_note),
        answers=app_row.get("application_answers") if isinstance(app_row.get("application_answers"), dict) else {},
        authorize_submit=authorize_submit,
        headless=headless,
    )

    for entry in result.execution_logs:
        add_automation_log(
            effective_run_id,
            entry["action"],
            entry["status"],
            f"[{job.company} - {job.title}] {entry['detail']}",
            screenshot_path=result.screenshot_path,
            job_id=resolved_job_id,
        )

    if result.confirmed:
        evidence = result.confirmation_id or result.confirmation_text or f"Confirmed at {result.final_url}"
        update_application(
            application_id,
            result.status,
            confirmation=result.confirmation_id or "Confirmed via portal response",
            confirmation_evidence=evidence,
            application_url=result.final_url or job.url,
            portal_type=portal.portal_type,
            screenshot_path=result.screenshot_path,
            missing_fields=result.missing_fields,
            resume_version_id=resume_ver_id,
            resume_version_name=resume_ver_name,
            notes=f"Automated submission confirmed at {result.final_url}",
            require_confirmation_evidence=True,
        )
        add_notification(
            "application_submitted",
            f"Applied: {job.company} — {job.title}",
            f"Confirmation recorded ({result.status}). Evidence: {evidence[:140]}",
        )
    elif result.status == "Failed":
        update_application(
            application_id,
            "Failed",
            application_url=result.final_url or job.url,
            portal_type=portal.portal_type,
            screenshot_path=result.screenshot_path,
            missing_fields=result.missing_fields,
            execution_error=result.error,
            pause_reason=result.pause_reason,
            resume_version_id=resume_ver_id,
            resume_version_name=resume_ver_name,
        )
        add_notification(
            "application_failed",
            f"Application failed: {job.company} — {job.title}",
            result.error or "Submission could not be completed.",
        )
    else:
        target_status = "Ready to Apply" if (result.status == "Ready to Apply" and not result.missing_fields) else "Pending Review"
        update_application(
            application_id,
            target_status,
            application_url=result.final_url or job.url,
            portal_type=portal.portal_type,
            screenshot_path=result.screenshot_path,
            missing_fields=result.missing_fields,
            pause_reason=result.pause_reason,
            execution_error=result.error,
            resume_version_id=resume_ver_id,
            resume_version_name=resume_ver_name,
        )
        if result.missing_fields or result.pause_reason:
            add_notification(
                "automation_paused",
                f"Review needed: {job.company} — {job.title}",
                result.pause_reason or f"Missing fields: {', '.join(result.missing_fields)}",
            )

    return {
        "application_id": application_id,
        "job_id": resolved_job_id,
        "status": result.status if result.confirmed or result.status == "Failed" else (
            "Ready to Apply" if (result.status == "Ready to Apply" and not result.missing_fields) else "Pending Review"
        ),
        "confirmed": result.confirmed,
        "confirmation_id": result.confirmation_id,
        "confirmation_text": result.confirmation_text,
        "screenshot_path": result.screenshot_path,
        "missing_fields": result.missing_fields,
        "reason": result.pause_reason or result.error,
        "final_url": result.final_url,
    }


def process_application_queue(
    *,
    mode: str | None = None,
    limit: int | None = None,
    headless: bool = True,
    run_id: str = "",
) -> dict[str, Any]:
    """Process ready/shortlisted applications according to the active automation mode and daily limits."""
    effective_run_id = run_id or str(uuid.uuid4())
    config = load_config()
    effective_mode = mode or str(config.get("automation_mode", "find_jobs"))
    daily_limit = int(config.get("daily_application_limit", 10))
    max_items = limit if limit is not None else daily_limit

    if is_emergency_stopped():
        return {"processed": 0, "confirmed": 0, "paused": 0, "failed": 0, "stopped": True, "results": []}

    queue = list_ready_applications()
    results: list[dict[str, Any]] = []
    confirmed = paused = failed = 0

    for item in queue[:max_items]:
        if is_emergency_stopped():
            add_automation_log(effective_run_id, "queue_halted", "stopped", "Emergency STOP triggered mid-queue.")
            break
        if effective_mode == "authorized_auto_apply" and applied_today_count(date.today()) >= daily_limit:
            add_automation_log(effective_run_id, "daily_limit", "paused", f"Reached daily limit of {daily_limit}.")
            break
        outcome = execute_application(
            int(item["id"]),
            mode=effective_mode,
            headless=headless,
            run_id=effective_run_id,
        )
        results.append(outcome)
        if outcome.get("confirmed"):
            confirmed += 1
        elif outcome.get("status") == "Failed":
            failed += 1
        else:
            paused += 1

    return {
        "processed": len(results),
        "confirmed": confirmed,
        "paused": paused,
        "failed": failed,
        "stopped": is_emergency_stopped(),
        "results": results,
    }
