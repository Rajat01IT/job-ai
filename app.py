from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from src.applier import run_daily
from src.automation import (
    VALID_APPLICATION_STATUSES,
    VALID_MODES,
    execute_application,
    prepare_application,
    process_application_queue,
)
from src.browser import PlaywrightUnavailable, launch_user_login_session
from src.config import ROOT, load_config, save_config
from src.matcher import deterministic_match
from src.models import JobPosting
from src.parser import load_profile, parse_resume
from src.portals import list_supported_portals
from src.resume_manager import save_upload
from src.storage import (
    applied_today_count,
    delete_browser_session,
    get_application,
    get_job,
    is_emergency_stopped,
    list_applications,
    list_automation_logs,
    list_browser_sessions,
    list_notifications,
    list_resume_versions,
    list_source_status,
    mark_applied,
    mark_notification_read,
    report,
    save_preferences,
    set_emergency_stop,
    update_application,
    update_resume_profile,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    try:
        from src.scheduler import start_scheduler
        start_scheduler()
    except (RuntimeError, ValueError) as error:
        logger.info("In-app scheduler not started: %s", error)
    yield
    try:
        from src.scheduler import stop_scheduler
        stop_scheduler()
    except Exception:
        logger.exception("Could not stop scheduler cleanly")


app = FastAPI(title="Auto Job Applier", docs_url=None, redoc_url=None, lifespan=lifespan)
_run_lock = threading.Lock()
_run_state: dict[str, Any] = {"running": False, "status": "idle", "message": ""}


class ConfigUpdate(BaseModel):
    min_fit_score: int = Field(ge=0, le=100)
    daily_application_cap: int = Field(ge=1, le=100)


class ApplicationUpdate(BaseModel):
    status: str
    notes: str = ""
    confirmation: str = ""
    follow_up_at: str | None = None


class ApplicationAnswersUpdate(BaseModel):
    answers: dict[str, str]
    cover_letter: str | None = None


class BrowserLoginRequest(BaseModel):
    url: str


def _run_worker() -> None:
    try:
        summary = run_daily(progress_callback=lambda message: _run_state.update(message=message))
        _run_state.update(
            running=False,
            status=summary.status,
            message=summary.message,
            run_id=summary.run_id,
        )
    except Exception as error:
        logger.exception("Dashboard-triggered run failed")
        _run_state.update(running=False, status="failed", message=str(error))


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD_HTML


@app.get("/api/report")
def api_report(
    report_date: str | None = Query(default=None, alias="date"),
    all_time: bool = False,
) -> dict[str, Any]:
    try:
        selected_date = date.fromisoformat(report_date) if report_date else date.today()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from error
    result = report(None if all_time else selected_date)
    cfg = load_config()
    result["selected_date"] = "all" if all_time else selected_date.isoformat()
    result["dry_run"] = bool(cfg["dry_run"])
    result["automation_mode"] = cfg.get("automation_mode", "find_jobs")
    result["emergency_stop"] = is_emergency_stopped()
    result["applied_today"] = applied_today_count(date.today())
    result["daily_application_limit"] = int(cfg.get("daily_application_limit", 10))
    return result


@app.get("/api/config")
def api_config() -> dict[str, Any]:
    config = load_config()
    return {
        "min_fit_score": config["min_fit_score"],
        "daily_application_cap": config["daily_application_cap"],
        "daily_application_limit": config.get("daily_application_limit", 10),
        "dry_run": config["dry_run"],
        "automation_mode": config.get("automation_mode", "find_jobs"),
        "auto_submit_authorized": bool(config.get("auto_submit_authorized", False)),
        "allow_generic_auto_apply": bool(config.get("allow_generic_auto_apply", False)),
        "require_company_approval": bool(config.get("require_company_approval", True)),
        "require_application_type_approval": bool(config.get("require_application_type_approval", True)),
        "emergency_stop": is_emergency_stopped(),
        "allowed_companies": config.get("allowed_companies", []),
        "excluded_companies": config.get("excluded_companies", []),
    }


@app.post("/api/config")
def api_save_config(update: ConfigUpdate) -> dict[str, Any]:
    try:
        return save_config(update.model_dump())
    except (OSError, ValueError) as error:
        logger.exception("Could not save dashboard configuration")
        raise HTTPException(status_code=500, detail=str(error)) from error


@app.post("/api/run")
def api_run() -> dict[str, str]:
    with _run_lock:
        if _run_state["running"]:
            raise HTTPException(status_code=409, detail="A daily run is already in progress")
        _run_state.update(running=True, status="starting", message="Starting job discovery…")
        thread = threading.Thread(target=_run_worker, daemon=True)
        thread.start()
    return {"status": "started", "message": "Daily check started."}


@app.get("/api/status")
def api_status() -> dict[str, Any]:
    return dict(_run_state)


@app.post("/api/jobs/{job_id}/applied")
def api_mark_applied(job_id: int) -> dict[str, Any]:
    if not mark_applied(job_id):
        record = get_job(job_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Job not found")
        raise HTTPException(status_code=409, detail="Only queued jobs can be marked applied")
    return {"status": "applied", "job_id": job_id}


@app.post("/api/parse-resume")
def api_parse_resume() -> dict[str, Any]:
    try:
        profile = parse_resume()
        return {"status": "completed", "skills": profile.skills}
    except (FileNotFoundError, ValueError, RuntimeError) as error:
        logger.exception("Resume parsing failed")
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/api/resumes/upload")
async def api_upload_resume(file: UploadFile = File(...)) -> dict[str, Any]:
    try:
        result = save_upload(file.filename or "resume", file.file)
        return {"status": "completed", **result}
    except (ValueError, OSError, RuntimeError) as error:
        logger.exception("Resume upload failed")
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/resumes")
def api_resume_versions() -> dict[str, Any]:
    return {"versions": list_resume_versions()}


@app.put("/api/resumes/{version_id}/profile")
def api_update_resume_profile(version_id: int, profile: dict[str, Any]) -> dict[str, Any]:
    if not update_resume_profile(version_id, profile):
        raise HTTPException(status_code=404, detail="Resume version not found")
    profile_path = ROOT / "data" / "profile.json"
    profile_path.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"status": "saved", "version_id": version_id}


@app.put("/api/preferences")
def api_save_preferences(preferences: dict[str, Any]) -> dict[str, Any]:
    if "automation_mode" in preferences and preferences["automation_mode"] not in VALID_MODES:
        raise HTTPException(status_code=400, detail="Unknown automation mode")
    try:
        saved = save_config(preferences)
        return {"preferences": saved}
    except (ValueError, OSError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.get("/api/preferences")
def api_preferences() -> dict[str, Any]:
    return {"preferences": load_config()}


@app.get("/api/applications")
def api_applications(status: str | None = None) -> dict[str, Any]:
    if status and status not in VALID_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown application status")
    return {"applications": list_applications(status)}


@app.post("/api/applications/{application_id}/status")
def api_update_application(application_id: int, update: ApplicationUpdate) -> dict[str, Any]:
    if update.status not in VALID_APPLICATION_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown application status")
    if update.status in ("Applied", "Confirmation Received") and not update.confirmation.strip():
        update_confirmation = "Confirmed manually by user"
    else:
        update_confirmation = update.confirmation
    if not update_application(
        application_id,
        update.status,
        confirmation=update_confirmation,
        notes=update.notes,
        follow_up_at=update.follow_up_at,
    ):
        raise HTTPException(status_code=404, detail="Application not found")
    return {"status": "saved", "application_id": application_id}


@app.put("/api/applications/{application_id}/answers")
def api_update_application_answers(application_id: int, payload: ApplicationAnswersUpdate) -> dict[str, Any]:
    app_row = get_application(application_id)
    if app_row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    merged = dict(app_row.get("application_answers") or {})
    merged.update({k: v for k, v in payload.answers.items() if str(k).strip()})
    remaining_missing = [
        f for f in (app_row.get("missing_fields") or [])
        if not str(merged.get(f, "")).strip() or str(merged.get(f, "")).strip().upper() == "REQUIRES USER INPUT"
    ]
    new_status = "Ready to Apply" if not remaining_missing else app_row["status"]
    update_application(
        application_id,
        new_status,
        cover_letter=payload.cover_letter or "",
        application_answers=merged,
        missing_fields=remaining_missing,
        pause_reason="" if not remaining_missing else str(app_row.get("pause_reason") or ""),
    )
    return {"status": new_status, "application_id": application_id, "missing_fields": remaining_missing}


@app.post("/api/applications/{application_id}/prepare")
def api_prepare_application(application_id: int) -> dict[str, Any]:
    app_row = get_application(application_id)
    if app_row is None:
        raise HTTPException(status_code=404, detail="Application not found")
    record = get_job(int(app_row["job_id"]))
    if record is None:
        raise HTTPException(status_code=404, detail="Job not found")
    job = JobPosting(
        company=record.company,
        title=record.title,
        location=record.location,
        description=str(app_row.get("description") or ""),
        url=record.url,
        posted_at=record.posted_at or date.today(),
    )
    profile = load_profile()
    match = deterministic_match(job, profile)
    return prepare_application(job, match, profile)


@app.post("/api/applications/{application_id}/run")
def api_run_application(application_id: int, headless: bool = True) -> dict[str, Any]:
    try:
        return execute_application(application_id, headless=headless)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except PlaywrightUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/automation/status")
def api_automation_status() -> dict[str, Any]:
    cfg = load_config()
    apps = list_applications()
    return {
        "automation_mode": cfg.get("automation_mode", "find_jobs"),
        "auto_submit_authorized": bool(cfg.get("auto_submit_authorized", False)),
        "allow_generic_auto_apply": bool(cfg.get("allow_generic_auto_apply", False)),
        "require_company_approval": bool(cfg.get("require_company_approval", True)),
        "require_application_type_approval": bool(cfg.get("require_application_type_approval", True)),
        "dry_run": bool(cfg.get("dry_run", True)),
        "emergency_stop": is_emergency_stopped(),
        "applied_today": applied_today_count(date.today()),
        "daily_application_limit": int(cfg.get("daily_application_limit", 10)),
        "counts": {
            "shortlisted": sum(1 for a in apps if a["status"] == "Shortlisted"),
            "ready_to_apply": sum(1 for a in apps if a["status"] == "Ready to Apply"),
            "pending_review": sum(1 for a in apps if a["status"] == "Pending Review"),
            "submitted": sum(1 for a in apps if a["status"] in ("Applied", "Confirmation Received", "Interview", "Assessment")),
            "failed": sum(1 for a in apps if a["status"] == "Failed"),
        },
    }


@app.post("/api/automation/emergency-stop")
def api_emergency_stop() -> dict[str, Any]:
    set_emergency_stop(True)
    save_config({"emergency_stop": True})
    _run_state.update(message="Emergency STOP activated; automated submissions halted.")
    return {"emergency_stop": True, "message": "Emergency STOP activated."}


@app.post("/api/automation/emergency-reset")
def api_emergency_reset() -> dict[str, Any]:
    set_emergency_stop(False)
    save_config({"emergency_stop": False})
    return {"emergency_stop": False, "message": "Emergency STOP cleared."}


@app.post("/api/automation/process-queue")
def api_process_queue(headless: bool = True) -> dict[str, Any]:
    if is_emergency_stopped():
        raise HTTPException(status_code=409, detail="Emergency STOP is active. Clear it before running the queue.")
    try:
        return process_application_queue(headless=headless)
    except PlaywrightUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/api/automation/logs")
def api_automation_logs(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
    return {"logs": list_automation_logs(limit=limit)}


@app.get("/api/portals")
def api_portals() -> dict[str, Any]:
    return {"portals": list_supported_portals()}


@app.get("/api/browser/sessions")
def api_browser_sessions() -> dict[str, Any]:
    return {"sessions": list_browser_sessions()}


@app.post("/api/browser/sessions/login")
def api_browser_login(req: BrowserLoginRequest) -> dict[str, Any]:
    parsed = urlparse(req.url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(status_code=400, detail="Provide a valid http or https portal URL")
    try:
        return launch_user_login_session(req.url.strip())
    except PlaywrightUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.delete("/api/browser/sessions/{session_id}")
def api_delete_browser_session(session_id: int) -> dict[str, Any]:
    if not delete_browser_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"deleted": True, "session_id": session_id}


@app.get("/api/sources")
def api_sources() -> dict[str, Any]:
    return {"sources": list_source_status()}


@app.get("/api/notifications")
def api_notifications(unread_only: bool = False) -> dict[str, Any]:
    return {"notifications": list_notifications(unread_only)}


@app.post("/api/notifications/{notification_id}/read")
def api_read_notification(notification_id: int) -> dict[str, Any]:
    if not mark_notification_read(notification_id):
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"status": "read"}


@app.get("/api/files")
def api_download_file(path: str) -> FileResponse:
    root = ROOT.resolve()
    resolved = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if root not in resolved.parents and resolved != root:
        raise HTTPException(status_code=403, detail="Path is outside the project")
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(resolved, filename=resolved.name)


@app.get("/api/profile")
def api_profile() -> dict[str, Any]:
    try:
        return load_profile().model_dump(mode="json")
    except (OSError, ValueError) as error:
        logger.exception("Could not load profile")
        raise HTTPException(status_code=500, detail="Could not read profile.json") from error


DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Auto Job Applier</title>
<style>
:root{font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#20242c;background:#f7f8fa;font-synthesis:none}
*{box-sizing:border-box}body{margin:0}header{background:#fff;border-bottom:1px solid #e8ebef;padding:20px max(calc((100vw - 1200px)/2),24px);display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:21px;margin:0;font-weight:650;letter-spacing:-.4px}.sub{color:#7a818c;font-size:13px;margin-top:5px}
main{max-width:1200px;margin:26px auto;padding:0 24px}.toolbar,.card{background:#fff;border:1px solid #e8ebef;border-radius:16px;box-shadow:0 3px 14px #1e293b08}
.toolbar{padding:16px;display:flex;gap:12px;align-items:center;justify-content:space-between;margin-bottom:20px;flex-wrap:wrap}
button,select,input,textarea{font:inherit}button{border:0;border-radius:10px;padding:10px 15px;background:#1f6feb;color:#fff;font-weight:600;cursor:pointer}button.secondary{background:#f0f3f7;color:#333d4b}button.danger{background:#d1242f;color:#fff}button.danger-soft{background:#fff0ed;color:#b43b2c}button:disabled{opacity:.55;cursor:wait}
select,input[type=date],input[type=number],input[type=text],input[type=url],textarea{border:1px solid #dfe3e9;border-radius:9px;padding:9px 10px;background:white;color:#303844}
.badge{font-size:11px;font-weight:700;letter-spacing:.04em;border-radius:99px;padding:6px 10px;background:#fff2cf;color:#856006;display:inline-block}.badge.green{background:#e5f7ed;color:#167447}.badge.blue{background:#eaf1ff;color:#315fb2}.badge.red{background:#ffe8e6;color:#b42318}.badge.gray{background:#f1f4f8;color:#4b5664}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:20px}.card{padding:19px}.kpi-label{font-size:13px;color:#77808c}.kpi-value{font-size:29px;font-weight:650;letter-spacing:-1px;margin-top:10px}
.layout{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:18px}.tabs{display:flex;gap:6px;border-bottom:1px solid #edf0f3;margin:-2px 0 12px;flex-wrap:wrap}
.tab{border:0;background:transparent;color:#727b87;border-radius:0;padding:12px 14px;border-bottom:2px solid transparent}.tab.active{color:#1f6feb;border-bottom-color:#1f6feb}
.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;font-size:13px}th{text-align:left;color:#89919b;font-weight:550;padding:11px 9px;border-bottom:1px solid #edf0f3}td{padding:13px 9px;border-bottom:1px solid #f0f2f5;vertical-align:top}tr:last-child td{border-bottom:0}
.score{font-weight:700;color:#24764b;background:#e8f6ee;border-radius:8px;padding:5px 8px;display:inline-block}.score.low{color:#925714;background:#fff2db}
.actions{display:flex;gap:6px;flex-wrap:wrap}.actions button{font-size:11px;padding:7px 9px}.link{color:#1f6feb;text-decoration:none;white-space:nowrap}.empty{padding:38px 12px;text-align:center;color:#8a929d;font-size:14px}
.side h2,.card h2{font-size:15px;margin:0 0 14px}.skills{display:flex;gap:6px;flex-wrap:wrap}.skill{font-size:11px;border-radius:99px;background:#f1f4f8;color:#4b5664;padding:6px 9px}.config-row{margin-top:15px}.config-row label{display:flex;justify-content:space-between;font-size:12px;color:#68717c;margin-bottom:8px}.config-inputs{display:flex;gap:8px;align-items:center}.config-inputs input[type=range]{width:100%}.config-inputs input[type=number]{width:72px}
.statusline{font-size:12px;color:#717b86;margin-left:4px}.run-list{font-size:12px;color:#6b7480;line-height:1.8;margin-top:12px}.reason{color:#6e7782;max-width:300px;line-height:1.45}
.sidebar{position:fixed;left:0;top:0;bottom:0;width:220px;background:#fff;border-right:1px solid #e8ebef;padding:20px 14px;z-index:5}.brand{font-weight:700;padding:10px 12px 22px;font-size:15px}.nav{display:flex;flex-direction:column;gap:4px}.nav button{background:transparent;color:#69727f;text-align:left;padding:11px 12px;border-radius:9px}.nav button.active{background:#edf3ff;color:#245db1}.shell{margin-left:220px}header{padding-left:24px!important}.nav-note{position:absolute;bottom:18px;left:14px;right:14px;font-size:11px;color:#969da6;line-height:1.5}
#pageView h2{font-size:20px;margin:0 0 16px}#pageView h3{font-size:14px;margin:22px 0 10px}#pageView pre{background:#f7f8fa;border-radius:10px;padding:14px;max-height:420px;overflow:auto}.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.panel{border:1px solid #edf0f3;border-radius:12px;padding:16px;background:#fcfcfd}
.chk{display:flex;align-items:center;gap:8px;font-size:13px;margin:8px 0}
@media(max-width:850px){.layout,.grid2{grid-template-columns:1fr}.kpis{grid-template-columns:repeat(2,1fr)}}@media(max-width:520px){header{padding:18px}.kpis{gap:9px}.card{padding:14px}main{padding:0 12px}.toolbar{align-items:flex-start}}
@media(max-width:850px){.sidebar{position:static;width:auto;height:auto;border-right:0;border-bottom:1px solid #e8ebef}.shell{margin-left:0}.nav{flex-direction:row;overflow:auto}.nav button{white-space:nowrap}.nav-note{display:none}.brand{padding-bottom:10px}}
</style></head>
<body>
<aside class="sidebar"><div class="brand">Auto Job Applier</div><nav class="nav">
<button class="active" data-page="overview">Overview</button><button data-page="resume">My Resume</button><button data-page="discovery">Job Discovery</button><button data-page="matching">AI Matching</button><button data-page="applications">Applications</button><button data-page="automation">Automation</button><button data-page="settings">Settings</button></nav><div class="nav-note">Local mode · no public deployment<br>Personal data stays in this workspace</div></aside>
<div class="shell">
<header>
 <div><h1>Job Search Overview</h1><div class="sub">Automated discovery, explainable matching, and authorized application control</div></div>
 <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
  <span class="badge blue" id="dailyQuotaBadge">Applied Today: 0 / 10</span>
  <span class="badge" id="dryBadge">DRY RUN</span>
  <span class="badge red" id="stopBadge" hidden>EMERGENCY STOP ACTIVE</span>
  <button class="danger" id="emergencyStopBtn" onclick="triggerEmergencyStop()" style="padding:7px 12px;font-size:12px">Emergency STOP</button>
 </div>
</header>
<main>
<section class="toolbar">
 <div style="display:flex;gap:9px;align-items:center;flex-wrap:wrap"><label for="reportDate" class="sub">Report</label><input id="reportDate" type="date"><label style="font-size:13px"><input id="allTime" type="checkbox"> All time</label></div>
 <div style="display:flex;gap:9px;align-items:center;flex-wrap:wrap"><span id="runStatus" class="statusline"></span><button id="runBtn" onclick="runNow()">Run Daily Job Check Now</button></div>
</section>
<section class="kpis">
 <div class="card"><div class="kpi-label">Jobs Applied Today</div><div class="kpi-value" id="appliedCount">0</div></div>
 <div class="card"><div class="kpi-label">Queued for Manual Review</div><div class="kpi-value" id="queuedCount">0</div></div>
 <div class="card"><div class="kpi-label">Total Scanned</div><div class="kpi-value" id="scannedCount">0</div></div>
 <div class="card"><div class="kpi-label">Average Fit Score</div><div class="kpi-value" id="averageScore">—</div></div>
</section>
<section class="layout">
 <div class="card">
  <div class="tabs"><button class="tab active" data-tab="queued">Queued for Review</button><button class="tab" data-tab="applied">Applied Jobs</button><button class="tab" data-tab="skipped">Skipped Jobs</button></div>
  <div class="table-wrap"><table><thead id="tableHead"></thead><tbody id="jobRows"></tbody></table><div id="empty" class="empty" hidden>No jobs in this view yet.</div></div>
 </div>
 <aside>
  <div class="card side"><h2>Resume skills</h2><div class="skills" id="skills"><span class="sub">No parsed profile yet</span></div><button class="secondary" style="margin-top:15px;width:100%" onclick="parseResume()">Re-parse resume.pdf</button></div>
  <div class="card side" style="margin-top:16px"><h2>Daily settings</h2>
   <div class="config-row"><label for="fitRange">Minimum fit score <span id="fitVal"></span></label><div class="config-inputs"><input id="fitRange" type="range" min="0" max="100"><input id="fitNum" type="number" min="0" max="100"></div></div>
   <div class="config-row"><label for="capRange">Daily review queue cap <span id="capVal"></span></label><div class="config-inputs"><input id="capRange" type="range" min="1" max="100"><input id="capNum" type="number" min="1" max="100"></div></div>
   <button class="secondary" style="margin-top:15px;width:100%" onclick="saveSettings()">Save settings</button><div class="run-list" id="saveStatus"></div>
  </div>
  <div class="card side" style="margin-top:16px"><h2>Recent runs</h2><div class="run-list" id="runList">No runs yet.</div></div>
 </aside>
</section>
<section id="pageView" class="card" hidden></section>
</main>
</div>
<script>
let jobs=[],activeTab="queued",currentPage="overview",appFilter="all";
const today=new Date();document.getElementById("reportDate").value=new Date(today.getTime()-today.getTimezoneOffset()*60000).toISOString().slice(0,10);
function esc(v){return String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function safeJobLink(v){try{const u=new URL(v);return ["https:","http:"].includes(u.protocol)?esc(u.href):""}catch(e){return ""}}
function setRangePair(rangeId,numId,labelId){const r=document.getElementById(rangeId),n=document.getElementById(numId),l=document.getElementById(labelId);const update=v=>{r.value=v;n.value=v;l.textContent=v};r.oninput=()=>update(r.value);n.oninput=()=>update(n.value);return update}
const setFit=setRangePair("fitRange","fitNum","fitVal"),setCap=setRangePair("capRange","capNum","capVal");

async function loadAutomationHeader(){
 try{
  const s=await (await fetch("/api/automation/status")).json();
  document.getElementById("dailyQuotaBadge").textContent=`Applied Today: ${s.applied_today} / ${s.daily_application_limit}`;
  document.getElementById("dryBadge").textContent=s.dry_run?`${s.automation_mode.toUpperCase()} · DRY RUN`:`${s.automation_mode.toUpperCase()} · LIVE`;
  document.getElementById("dryBadge").className=s.dry_run?"badge":"badge green";
  document.getElementById("stopBadge").hidden=!s.emergency_stop;
 }catch(e){}
}

async function loadReport(){const d=document.getElementById("reportDate").value;const all=document.getElementById("allTime").checked;const r=await fetch(`/api/report?date=${encodeURIComponent(d)}&all_time=${all}`);const data=await r.json();jobs=data.jobs;document.getElementById("appliedCount").textContent=data.stats.applied;document.getElementById("queuedCount").textContent=data.stats.queued;document.getElementById("scannedCount").textContent=data.stats.total_scanned;document.getElementById("averageScore").textContent=data.stats.average_fit?`${data.stats.average_fit}%`:"—";renderJobs();document.getElementById("runList").innerHTML=data.runs.length?data.runs.map(x=>`${esc(x.run_date)} · ${esc(x.status)} · ${x.total_scanned} scanned`).join("<br>"):"No runs yet.";loadAutomationHeader()}
function renderJobs(){const selected=jobs.filter(j=>j.status===activeTab);const head=document.getElementById("tableHead"),body=document.getElementById("jobRows");head.innerHTML=activeTab==="skipped"?"<tr><th>Company / Role</th><th>Fit</th><th>Missing skills</th><th>Reason</th></tr>":activeTab==="applied"?"<tr><th>Company / Role</th><th>Location</th><th>Fit</th><th>Applied</th><th>Cover note</th></tr>":"<tr><th>Company / Role</th><th>Location</th><th>Fit</th><th>Actions</th></tr>";document.getElementById("empty").hidden=selected.length>0;
body.innerHTML=selected.map(j=>{const title=`<strong>${esc(j.company)}</strong><br>${esc(j.title)}`,score=`<span class="score ${j.fit_score<70?"low":""}">${esc(j.fit_score??"—")}%</span>`;if(activeTab==="skipped")return `<tr><td>${title}</td><td>${score}</td><td>${esc((j.missing_skills||[]).join(", "))}</td><td class="reason">${esc(j.reasoning||j.error||"")}</td></tr>`;if(activeTab==="applied")return `<tr><td>${title}</td><td>${esc(j.location)}</td><td>${score}</td><td>${esc(j.applied_at||"")}</td><td class="reason">${esc(j.cover_note)}</td></tr>`;const link=safeJobLink(j.url);return `<tr><td>${title}</td><td>${esc(j.location)}</td><td>${score}</td><td><div class="actions">${link?`<a class="link" href="${link}" target="_blank" rel="noopener noreferrer">Open Job Link</a>`:"<span>Link unavailable</span>"}<button class="secondary" onclick="copyNote(${j.id})">Copy Cover Note</button><button class="secondary" onclick="markApplied(${j.id})">Mark as Applied</button></div></td></tr>`}).join("")}
async function loadConfig(){const c=await (await fetch("/api/config")).json();setFit(c.min_fit_score);setCap(c.daily_application_cap);loadAutomationHeader()}
async function runNow(){const b=document.getElementById("runBtn");b.disabled=true;document.getElementById("runStatus").textContent="Starting daily check…";try{const r=await fetch("/api/run",{method:"POST"});const data=await r.json();if(!r.ok)throw Error(data.detail||"Could not start");pollStatus()}catch(e){document.getElementById("runStatus").textContent=e.message;b.disabled=false}}
async function pollStatus(){const s=await (await fetch("/api/status")).json();document.getElementById("runStatus").textContent=s.running?s.message:(s.status==="idle"?"":s.message);document.getElementById("runBtn").disabled=s.running;if(s.running)setTimeout(pollStatus,1600);else{loadReport();}}
async function markApplied(id){if(!confirm("Mark this job as applied? This records your confirmation; it does not submit an application."))return;const r=await fetch(`/api/jobs/${id}/applied`,{method:"POST"});if(!r.ok){alert((await r.json()).detail);return}loadReport()}
async function copyNote(id){const j=jobs.find(x=>x.id===id);if(j)await navigator.clipboard.writeText(j.cover_note||"")}
async function parseResume(){const s=document.getElementById("runStatus");s.textContent="Parsing resume…";const r=await fetch("/api/parse-resume",{method:"POST"});const data=await r.json();s.textContent=r.ok?"Resume profile updated.":data.detail;if(r.ok)document.getElementById("skills").innerHTML=data.skills.map(x=>`<span class="skill">${esc(x)}</span>`).join("")||"<span class='sub'>No skills extracted</span>"}
async function saveSettings(){const body={min_fit_score:Number(document.getElementById("fitNum").value),daily_application_cap:Number(document.getElementById("capNum").value)};const r=await fetch("/api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});document.getElementById("saveStatus").textContent=r.ok?"Settings saved.":(await r.json()).detail}
async function triggerEmergencyStop(){await fetch("/api/automation/emergency-stop",{method:"POST"});await loadAutomationHeader();if(currentPage==="automation")openPage("automation")}
async function clearEmergencyStop(){await fetch("/api/automation/emergency-reset",{method:"POST"});await loadAutomationHeader();if(currentPage==="automation")openPage("automation")}

document.querySelectorAll(".tab").forEach(b=>b.onclick=()=>{document.querySelectorAll(".tab").forEach(x=>x.classList.remove("active"));b.classList.add("active");activeTab=b.dataset.tab;renderJobs()});
document.getElementById("reportDate").onchange=loadReport;document.getElementById("allTime").onchange=loadReport;
const overviewNodes=[document.querySelector(".toolbar"),document.querySelector(".kpis"),document.querySelector(".layout")];

async function openPage(page){
 currentPage=page;
 document.querySelectorAll(".nav button").forEach(b=>b.classList.toggle("active",b.dataset.page===page));
 const view=document.getElementById("pageView");
 overviewNodes.forEach(node=>node.hidden=(page!=="overview"));
 if(page==="overview"){view.hidden=true;return} view.hidden=false;
 if(page==="resume"){
  const p=await(await fetch("/api/profile")).json(); const r=await(await fetch("/api/resumes")).json();
  view.innerHTML=`<h2>My Resume</h2><form onsubmit="return uploadResume(event)"><input id="resumeFile" type="file" accept=".pdf,.docx" required><button type="submit" class="secondary">Upload and parse</button></form><div style="margin-top:18px" class="sub" id="resumeUploadStatus"></div><h3 style="margin-top:24px">Extracted profile</h3><pre style="white-space:pre-wrap;font-size:12px">${esc(JSON.stringify(p,null,2))}</pre><h3>Resume versions</h3>${r.versions.length?r.versions.map(v=>`<div>${esc(v.name)} · ${v.is_active?"Active":"Inactive"} · ${esc(v.created_at)}</div>`).join(""):"<div class='sub'>No uploaded versions yet</div>"}`;
 } else if(page==="discovery"){
  view.innerHTML=`<h2>Job Discovery</h2><div id="sourceList" class="run-list">Loading sources…</div><div style="margin-top:16px">${jobs.length?jobs.map(j=>`<div style="padding:12px 0;border-bottom:1px solid #edf0f3"><strong>${esc(j.company)}</strong> · ${esc(j.title)} · ${esc(j.location)} · ${esc(j.fit_score??"—")}%</div>`).join(""):"<div class='empty'>No discovered jobs for this report.</div>"}</div>`;
  const s=await(await fetch("/api/sources")).json();document.getElementById("sourceList").innerHTML=s.sources.length?s.sources.map(x=>`${esc(x.source)} · ${esc(x.status)} · ${x.jobs_found} jobs`).join("<br>"):"No configured source activity.";
 } else if(page==="matching"){
  view.innerHTML=`<h2>AI Matching</h2>${jobs.length?jobs.map(j=>`<div style="padding:14px 0;border-bottom:1px solid #edf0f3"><strong>${esc(j.company)} · ${esc(j.title)}</strong><br><span class="score">${esc(j.fit_score??"—")}%</span><div class="reason" style="margin-top:8px">${esc(j.reasoning)}</div><div class="sub" style="margin-top:8px">Matched: ${esc((j.matched_skills||[]).join(", "))||"None"}<br>Missing: ${esc((j.missing_skills||[]).join(", "))||"None"}</div></div>`).join(""):"<div class='empty'>No matching results for this report.</div>"}`;
 } else if(page==="applications"){
  const a=await(await fetch("/api/applications")).json();
  const apps=a.applications||[];
  const buckets={
    all:apps,
    queue:apps.filter(x=>["Discovered","Shortlisted"].includes(x.status)),
    review:apps.filter(x=>["Ready to Apply","Pending Review"].includes(x.status)),
    submitted:apps.filter(x=>["Applied","Confirmation Received","Interview","Assessment"].includes(x.status)),
    failed:apps.filter(x=>x.status==="Failed"),
  };
  const visible=buckets[appFilter]||apps;
  view.innerHTML=`<h2>Applications</h2>
   <div class="tabs">
    <button class="tab ${appFilter==="all"?"active":""}" onclick="appFilter='all';openPage('applications')">All (${buckets.all.length})</button>
    <button class="tab ${appFilter==="queue"?"active":""}" onclick="appFilter='queue';openPage('applications')">Application Queue (${buckets.queue.length})</button>
    <button class="tab ${appFilter==="review"?"active":""}" onclick="appFilter='review';openPage('applications')">Ready for Review (${buckets.review.length})</button>
    <button class="tab ${appFilter==="submitted"?"active":""}" onclick="appFilter='submitted';openPage('applications')">Submitted (${buckets.submitted.length})</button>
    <button class="tab ${appFilter==="failed"?"active":""}" onclick="appFilter='failed';openPage('applications')">Failed (${buckets.failed.length})</button>
   </div>
   ${visible.length?visible.map(x=>{
    const link=safeJobLink(x.application_url||x.url);
    const shot=x.screenshot_path?`/api/files?path=${encodeURIComponent(x.screenshot_path)}`:"";
    const resumeLink=x.tailored_resume_path?`/api/files?path=${encodeURIComponent(x.tailored_resume_path)}`:"";
    const missing=Array.isArray(x.missing_fields)?x.missing_fields:[];
    const badgeCls=["Applied","Confirmation Received","Interview"].includes(x.status)?"green":(x.status==="Failed"?"red":"blue");
    return `<div class="panel" style="margin-bottom:12px">
     <div style="display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap">
      <div><strong>${esc(x.company)} · ${esc(x.title)}</strong> <span class="badge ${badgeCls}">${esc(x.status)}</span> <span class="badge gray">${esc(x.portal_type||"generic")}</span></div>
      <div class="sub">Fit: ${esc(x.fit_score??"—")}% · Resume: ${esc(x.resume_version_name||"default")}</div>
     </div>
     <div class="sub" style="margin-top:6px">URL: ${link?`<a class="link" href="${link}" target="_blank" rel="noopener">${link}</a>`:"—"} ${x.applied_at?` · Applied: ${esc(x.applied_at)}`:""}</div>
     ${x.confirmation_evidence||x.confirmation?`<div class="sub" style="color:#167447;margin-top:4px">Confirmation: ${esc(x.confirmation_evidence||x.confirmation)}</div>`:""}
     ${x.pause_reason?`<div class="sub" style="color:#925714;margin-top:4px">Paused: ${esc(x.pause_reason)}</div>`:""}
     ${x.execution_error?`<div class="sub" style="color:#b42318;margin-top:4px">Error: ${esc(x.execution_error)}</div>`:""}
     ${missing.length?`<div style="margin-top:8px;font-size:12px">Missing fields: <strong>${esc(missing.join(", "))}</strong><div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">${missing.map((f,idx)=>`<input type="text" id="ans_${x.id}_${idx}" placeholder="${esc(f)}" style="font-size:12px;padding:6px 8px">`).join("")}<button class="secondary" onclick="saveMissingAnswers(${x.id}, ${JSON.stringify(missing).replace(/"/g,'&quot;')})">Save Answers</button></div></div>`:""}
     <div class="actions" style="margin-top:10px">
      <button class="secondary" onclick="runSingleApp(${x.id})">Run Automation</button>
      <button class="secondary" onclick="manualConfirmApp(${x.id})">Mark Applied</button>
      ${resumeLink?`<a class="link" href="${resumeLink}" target="_blank">Tailored Resume</a>`:""}
      ${shot?`<a class="link" href="${shot}" target="_blank">View Screenshot</a>`:""}
     </div>
    </div>`;
   }).join(""):"<div class='empty'>No applications in this view.</div>"}`;
 } else if(page==="automation"){
  const [st, portals, sessions, logs]=await Promise.all([
    fetch("/api/automation/status").then(r=>r.json()),
    fetch("/api/portals").then(r=>r.json()),
    fetch("/api/browser/sessions").then(r=>r.json()),
    fetch("/api/automation/logs?limit=40").then(r=>r.json()),
  ]);
  view.innerHTML=`<h2>Automation Control Center</h2>
   <div class="grid2">
    <div class="panel">
     <h3>Mode & Authorization</h3>
     <label class="sub">Operating mode</label><br>
     <select id="modeSelect" style="margin:8px 0 12px;width:100%">
      <option value="find_jobs" ${st.automation_mode==="find_jobs"?"selected":""}>FIND JOBS (Default — discovery & matching only)</option>
      <option value="assisted_apply" ${st.automation_mode==="assisted_apply"?"selected":""}>ASSISTED APPLY (Fill & pause for manual submit)</option>
      <option value="authorized_auto_apply" ${st.automation_mode==="authorized_auto_apply"?"selected":""}>AUTHORIZED AUTO APPLY (Submit only if all rules pass)</option>
     </select>
     <label class="chk"><input type="checkbox" id="chkAutoSubmit" ${st.auto_submit_authorized?"checked":""}> Explicitly authorize automatic submission</label>
     <label class="chk"><input type="checkbox" id="chkCompanyApproval" ${st.require_company_approval?"checked":""}> Require manual company approval (blocks auto-submit until unchecked or allowed list)</label>
     <label class="chk"><input type="checkbox" id="chkTypeApproval" ${st.require_application_type_approval?"checked":""}> Require application type approval</label>
     <div class="actions" style="margin-top:12px">
      <button onclick="saveAutomationSettings()">Save Authorization Settings</button>
      <button class="secondary" onclick="processQueueNow()">Process Application Queue</button>
     </div>
     <div id="autoSaveMsg" class="sub" style="margin-top:8px"></div>
    </div>
    <div class="panel">
     <h3>Safety Controls & Daily Quota</h3>
     <div style="font-size:14px;margin-bottom:8px">Daily submission counter: <strong>${st.applied_today} / ${st.daily_application_limit}</strong></div>
     <div class="sub">Queue: ${st.counts.shortlisted} shortlisted · ${st.counts.ready_to_apply} ready · ${st.counts.pending_review} pending review · ${st.counts.submitted} submitted · ${st.counts.failed} failed</div>
     <div class="actions" style="margin-top:14px">
      <button class="danger" onclick="triggerEmergencyStop()">Emergency STOP</button>
      <button class="secondary" onclick="clearEmergencyStop()" ${st.emergency_stop?"":"disabled"}>Clear Emergency Stop</button>
     </div>
     <div class="sub" style="margin-top:10px">${st.emergency_stop?"<strong style='color:#b42318'>STOPPED: All automated submissions are halted.</strong>":"Active guard: never bypasses CAPTCHA, OTP, MFA, or invents answers."}</div>
    </div>
   </div>

   <h3>Browser Session Status</h3>
   <div class="panel">
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px">
     <input id="loginPortalUrl" type="url" placeholder="https://boards.greenhouse.io/... or https://www.linkedin.com" style="flex:1;min-width:240px">
     <button class="secondary" onclick="launchLogin()">Launch Login Browser</button>
    </div>
    ${sessions.sessions.length?`<table><thead><tr><th>Domain</th><th>Portal</th><th>Status</th><th>Verified</th><th>Action</th></tr></thead><tbody>${sessions.sessions.map(s=>`<tr><td>${esc(s.domain)}</td><td>${esc(s.portal_type)}</td><td><span class="badge green">${esc(s.status)}</span></td><td>${esc(s.last_verified_at||"—")}</td><td><button class="danger-soft" onclick="deleteSession(${s.id})">Remove</button></td></tr>`).join("")}</tbody></table>`:"<div class='sub'>No persistent browser sessions saved yet.</div>"}
   </div>

   <h3>Supported Portal Status</h3>
   <div class="panel table-wrap">
    <table><thead><tr><th>Portal</th><th>Automation Support</th><th>Auto-Submit</th><th>Login</th><th>Policy / Notes</th></tr></thead>
    <tbody>${portals.portals.map(p=>`<tr><td><strong>${esc(p.display_name)}</strong></td><td><span class="badge ${p.automation_support==="full_adapter"?"green":(p.automation_support==="assisted_fill"?"blue":"gray")}">${esc(p.automation_support)}</span></td><td>${p.auto_submit_permitted?"Permitted":"Disabled"}</td><td>${p.requires_login?"Required":"Public"}</td><td class="reason">${esc(p.notes)}</td></tr>`).join("")}</tbody></table>
   </div>

   <h3>Automation Execution Logs</h3>
   <div class="panel table-wrap">
    ${logs.logs.length?`<table><thead><tr><th>Time</th><th>Action</th><th>Status</th><th>Detail</th><th>Screenshot</th></tr></thead><tbody>${logs.logs.map(l=>`<tr><td>${esc(l.created_at)}</td><td>${esc(l.action)}</td><td><span class="badge ${l.status==="confirmed"||l.status==="ok"?"green":(l.status==="failed"||l.status==="stopped"?"red":"blue")}">${esc(l.status)}</span></td><td class="reason">${esc(l.detail)}</td><td>${l.screenshot_path?`<a class="link" href="/api/files?path=${encodeURIComponent(l.screenshot_path)}" target="_blank">Screenshot</a>`:"—"}</td></tr>`).join("")}</tbody></table>`:"<div class='sub'>No automation execution logs recorded yet.</div>"}
   </div>`;
 } else if(page==="settings"){
  const c=await(await fetch("/api/config")).json();
  view.innerHTML=`<h2>Settings</h2><div class="config-row"><label>Minimum fit score</label><input type="number" id="pageFit" min="0" max="100" value="${c.min_fit_score}"></div><div class="config-row"><label>Daily review queue cap</label><input type="number" id="pageCap" min="1" max="100" value="${c.daily_application_cap}"></div><div class="config-row"><label>Daily submission limit</label><input type="number" id="pageLimit" min="1" max="100" value="${c.daily_application_limit}"></div><button class="secondary" style="margin-top:12px" onclick="savePageSettings()">Save settings</button><div class="sub" style="margin-top:14px">LLM provider credentials are configured through the local .env file.</div>`;
 }
}
async function uploadResume(event){event.preventDefault();const file=document.getElementById("resumeFile").files[0];if(!file)return false;const form=new FormData();form.append("file",file);const r=await fetch("/api/resumes/upload",{method:"POST",body:form});const d=await r.json();document.getElementById("resumeUploadStatus").textContent=r.ok?"Resume parsed and saved.":d.detail;return false}
async function saveAutomationSettings(){
 const body={
  automation_mode:document.getElementById("modeSelect").value,
  auto_submit_authorized:document.getElementById("chkAutoSubmit").checked,
  require_company_approval:document.getElementById("chkCompanyApproval").checked,
  require_application_type_approval:document.getElementById("chkTypeApproval").checked,
 };
 const r=await fetch("/api/preferences",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
 document.getElementById("autoSaveMsg").textContent=r.ok?"Authorization settings saved.":((await r.json()).detail||"Failed to save");
 loadAutomationHeader();
}
async function processQueueNow(){const r=await fetch("/api/automation/process-queue",{method:"POST"});const d=await r.json();alert(r.ok?`Processed ${d.processed}: ${d.confirmed} confirmed, ${d.paused} paused, ${d.failed} failed.`:(d.detail||"Failed"));openPage("automation")}
async function runSingleApp(id){const r=await fetch(`/api/applications/${id}/run`,{method:"POST"});const d=await r.json();alert(r.ok?`Status: ${d.status}${d.reason?" — "+d.reason:""}`:(d.detail||"Failed"));openPage("applications")}
async function saveMissingAnswers(id,fields){const answers={};fields.forEach((f,idx)=>{const el=document.getElementById(`ans_${id}_${idx}`);if(el&&el.value.trim())answers[f]=el.value.trim()});const r=await fetch(`/api/applications/${id}/answers`,{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({answers})});if(!r.ok)alert("Could not save answers");openPage("applications")}
async function manualConfirmApp(id){if(!confirm("Confirm that you manually submitted this application?"))return;const r=await fetch(`/api/applications/${id}/status`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({status:"Applied",confirmation:"Confirmed manually by user"})});if(!r.ok)alert("Could not update status");openPage("applications")}
async function launchLogin(){const url=document.getElementById("loginPortalUrl").value.trim();if(!url){alert("Enter a portal URL");return}const r=await fetch("/api/browser/sessions/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url})});const d=await r.json();alert(r.ok?`Saved session for ${d.domain}`:(d.detail||"Login launch failed"));openPage("automation")}
async function deleteSession(id){await fetch(`/api/browser/sessions/${id}`,{method:"DELETE"});openPage("automation")}
async function savePageSettings(){const body={min_fit_score:Number(document.getElementById("pageFit").value),daily_application_cap:Number(document.getElementById("pageCap").value)};const r1=await fetch("/api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});const r2=await fetch("/api/preferences",{method:"PUT",headers:{"Content-Type":"application/json"},body:JSON.stringify({daily_application_limit:Number(document.getElementById("pageLimit").value)})});alert(r1.ok&&r2.ok?"Settings saved.":"Could not save settings");loadAutomationHeader()}
document.querySelectorAll(".nav button").forEach(b=>b.onclick=()=>openPage(b.dataset.page));
async function init(){await Promise.all([loadReport(),loadConfig()]);try{const r=await fetch("/api/profile");const p=await r.json();document.getElementById("skills").innerHTML=p.skills.length?p.skills.map(x=>`<span class="skill">${esc(x)}</span>`).join(""):"<span class='sub'>No parsed profile yet</span>"}catch(e){}pollStatus()}init();
</script></body></html>"""
