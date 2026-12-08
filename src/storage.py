from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from src.config import ROOT
from src.models import ApplicationRecord, DailyRunSummary, JobPosting, MatchResult

DB_PATH = ROOT / "data" / "seen_jobs.sqlite"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalized_url(url: str) -> str:
    return url.strip().rstrip("/").lower().split("#", 1)[0]


def identity_hash(company: str, title: str, location: str) -> str:
    value = "|".join(part.strip().casefold() for part in (company, title, location))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.close()


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=15, factory=_ClosingConnection)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


def _ensure_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def initialize() -> None:
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS preferences (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS resume_versions (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                original_name TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                sha256 TEXT NOT NULL UNIQUE,
                profile_json TEXT NOT NULL DEFAULT '{}',
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY,
                normalized_url TEXT NOT NULL UNIQUE,
                identity_hash TEXT NOT NULL UNIQUE,
                company TEXT NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                posted_at TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                run_date TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('scanned','queued','skipped','applied','failed')),
                fit_score INTEGER,
                matched_skills TEXT NOT NULL DEFAULT '[]',
                missing_skills TEXT NOT NULL DEFAULT '[]',
                reasoning TEXT NOT NULL DEFAULT '',
                cover_note TEXT NOT NULL DEFAULT '',
                screening_answers TEXT NOT NULL DEFAULT '{}',
                applied_at TEXT,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_run_date_status ON jobs(run_date, status);
            CREATE TABLE IF NOT EXISTS daily_runs (
                id INTEGER PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                run_date TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                total_scanned INTEGER NOT NULL DEFAULT 0,
                queued_for_review INTEGER NOT NULL DEFAULT 0,
                applied INTEGER NOT NULL DEFAULT 0,
                skipped INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                dry_run INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY,
                job_id INTEGER NOT NULL UNIQUE,
                status TEXT NOT NULL,
                resume_version_id INTEGER,
                cover_letter TEXT NOT NULL DEFAULT '',
                recruiter_message TEXT NOT NULL DEFAULT '',
                introduction TEXT NOT NULL DEFAULT '',
                application_answers TEXT NOT NULL DEFAULT '{}',
                tailored_resume_path TEXT NOT NULL DEFAULT '',
                confirmation TEXT NOT NULL DEFAULT '',
                confirmation_received_at TEXT,
                applied_at TEXT,
                follow_up_at TEXT,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
                FOREIGN KEY(resume_version_id) REFERENCES resume_versions(id)
            );
            CREATE TABLE IF NOT EXISTS application_status_history (
                id INTEGER PRIMARY KEY,
                application_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(application_id) REFERENCES applications(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS source_status (
                source TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'unknown',
                last_success_at TEXT,
                last_error TEXT NOT NULL DEFAULT '',
                jobs_found INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS automation_logs (
                id INTEGER PRIMARY KEY,
                run_id TEXT,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                screenshot_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS browser_sessions (
                id INTEGER PRIMARY KEY,
                domain TEXT NOT NULL UNIQUE,
                portal_type TEXT NOT NULL DEFAULT 'generic',
                session_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'unauthenticated',
                last_verified_at TEXT,
                notes TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            """
        )
        for col_name, col_def in (
            ("application_url", "TEXT NOT NULL DEFAULT ''"),
            ("portal_type", "TEXT NOT NULL DEFAULT ''"),
            ("screenshot_path", "TEXT NOT NULL DEFAULT ''"),
            ("confirmation_evidence", "TEXT NOT NULL DEFAULT ''"),
            ("missing_fields", "TEXT NOT NULL DEFAULT '[]'"),
            ("execution_error", "TEXT NOT NULL DEFAULT ''"),
            ("pause_reason", "TEXT NOT NULL DEFAULT ''"),
            ("resume_version_name", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(db, "applications", col_name, col_def)
        _ensure_column(db, "automation_logs", "job_id", "INTEGER")


def is_seen(job: JobPosting) -> bool:
    url_key = normalized_url(job.url) or identity_hash(job.company, job.title, job.location)
    key = identity_hash(job.company, job.title, job.location)
    with connect() as db:
        return db.execute(
            "SELECT 1 FROM jobs WHERE normalized_url = ? OR identity_hash = ? LIMIT 1",
            (url_key, key),
        ).fetchone() is not None


def add_job(job: JobPosting, run_date: date) -> int | None:
    url_key = normalized_url(job.url) or identity_hash(job.company, job.title, job.location)
    key = identity_hash(job.company, job.title, job.location)
    with connect() as db:
        cursor = db.execute(
            """INSERT OR IGNORE INTO jobs
            (normalized_url, identity_hash, company, title, location, description, url,
             source, posted_at, scanned_at, run_date, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'scanned')""",
            (
                url_key,
                key,
                job.company,
                job.title,
                job.location,
                job.description,
                job.url,
                job.source,
                job.posted_at.isoformat(),
                utc_now().isoformat(),
                run_date.isoformat(),
            ),
        )
        return int(cursor.lastrowid) if cursor.rowcount else None


def update_job(job_id: int, status: str, result: MatchResult | None = None, error: str = "") -> None:
    fields: tuple[Any, ...]
    if result:
        fields = (
            status,
            result.fit_score,
            json.dumps(result.matched_skills),
            json.dumps(result.missing_skills),
            result.reasoning,
            result.cover_note,
            json.dumps(result.screening_answers),
            error,
            job_id,
        )
        statement = """UPDATE jobs SET status=?, fit_score=?, matched_skills=?, missing_skills=?,
            reasoning=?, cover_note=?, screening_answers=?, error=? WHERE id=?"""
    else:
        fields = (status, error, job_id)
        statement = "UPDATE jobs SET status=?, error=? WHERE id=?"
    with connect() as db:
        db.execute(statement, fields)


def start_run(run: DailyRunSummary) -> None:
    with connect() as db:
        db.execute(
            """INSERT INTO daily_runs
            (run_id, run_date, started_at, dry_run, status, message)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (
                run.run_id,
                run.run_date.isoformat(),
                run.started_at.isoformat(),
                int(run.dry_run),
                run.status,
                run.message,
            ),
        )


def finish_run(run: DailyRunSummary) -> None:
    with connect() as db:
        db.execute(
            """UPDATE daily_runs SET finished_at=?, total_scanned=?, queued_for_review=?,
            applied=?, skipped=?, failed=?, status=?, message=? WHERE run_id=?""",
            (
                run.finished_at.isoformat() if run.finished_at else None,
                run.total_scanned,
                run.queued_for_review,
                run.applied,
                run.skipped,
                run.failed,
                run.status,
                run.message,
                run.run_id,
            ),
        )


def queued_count_for_date(run_date: date) -> int:
    with connect() as db:
        row = db.execute(
            "SELECT COUNT(*) AS count FROM jobs WHERE run_date=? AND status IN ('queued','applied')",
            (run_date.isoformat(),),
        ).fetchone()
        return int(row["count"])


def mark_applied(job_id: int) -> bool:
    with connect() as db:
        cursor = db.execute(
            "UPDATE jobs SET status='applied', applied_at=? WHERE id=? AND status='queued'",
            (utc_now().isoformat(), job_id),
        )
        return cursor.rowcount == 1


def _record(row: sqlite3.Row) -> ApplicationRecord:
    def parsed(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value) if value else None

    return ApplicationRecord(
        id=row["id"],
        company=row["company"],
        title=row["title"],
        location=row["location"],
        url=row["url"],
        status=row["status"],
        fit_score=row["fit_score"],
        matched_skills=json.loads(row["matched_skills"]),
        missing_skills=json.loads(row["missing_skills"]),
        reasoning=row["reasoning"],
        cover_note=row["cover_note"],
        screening_answers=json.loads(row["screening_answers"]),
        posted_at=parsed(row["posted_at"]),
        scanned_at=parsed(row["scanned_at"]),
        applied_at=parsed(row["applied_at"]),
        run_date=date.fromisoformat(row["run_date"]),
    )


def report(run_date: date | None = None) -> dict[str, Any]:
    with connect() as db:
        where = "WHERE run_date=?" if run_date else ""
        params = (run_date.isoformat(),) if run_date else ()
        rows = db.execute(f"SELECT * FROM jobs {where} ORDER BY scanned_at DESC", params).fetchall()
        stats = db.execute(
            f"""SELECT COUNT(*) AS total,
                SUM(CASE WHEN status='applied' THEN 1 ELSE 0 END) AS applied,
                SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued,
                AVG(fit_score) AS average_fit
                FROM jobs {where}""",
            params,
        ).fetchone()
        runs = db.execute(
            f"SELECT * FROM daily_runs {where} ORDER BY started_at DESC LIMIT 25", params
        ).fetchall()
        return {
            "jobs": [_record(row).model_dump(mode="json") for row in rows],
            "stats": {
                "total_scanned": stats["total"] or 0,
                "applied": stats["applied"] or 0,
                "queued": stats["queued"] or 0,
                "average_fit": round(stats["average_fit"] or 0, 1),
            },
            "runs": [dict(row) for row in runs],
        }


def get_job(job_id: int) -> ApplicationRecord | None:
    with connect() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return _record(row) if row else None


def save_preferences(updates: dict[str, Any]) -> dict[str, Any]:
    now = utc_now().isoformat()
    with connect() as db:
        for key, value in updates.items():
            if isinstance(value, (dict, list)):
                encoded = json.dumps(value, ensure_ascii=False)
            else:
                encoded = json.dumps(value) if not isinstance(value, str) else value
            db.execute(
                """INSERT INTO preferences(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, encoded, now),
            )
    return get_preferences()


def get_preferences() -> dict[str, Any]:
    with connect() as db:
        rows = db.execute("SELECT key,value FROM preferences").fetchall()
    result: dict[str, Any] = {}
    for row in rows:
        try:
            result[row["key"]] = json.loads(row["value"])
        except json.JSONDecodeError:
            result[row["key"]] = row["value"]
    return result


def add_resume_version(
    name: str,
    original_name: str,
    stored_path: str,
    digest: str,
    profile: dict[str, Any],
    active: bool = True,
) -> int:
    now = utc_now().isoformat()
    with connect() as db:
        if active:
            db.execute("UPDATE resume_versions SET is_active=0")
        cursor = db.execute(
            """INSERT OR IGNORE INTO resume_versions
            (name,original_name,stored_path,sha256,profile_json,is_active,created_at)
            VALUES(?,?,?,?,?,?,?)""",
            (
                name,
                original_name,
                stored_path,
                digest,
                json.dumps(profile, ensure_ascii=False),
                int(active),
                now,
            ),
        )
        if cursor.rowcount:
            return int(cursor.lastrowid)
        row = db.execute("SELECT id FROM resume_versions WHERE sha256=?", (digest,)).fetchone()
        if active:
            db.execute("UPDATE resume_versions SET is_active=0")
            db.execute("UPDATE resume_versions SET is_active=1 WHERE id=?", (row["id"],))
        return int(row["id"])


def list_resume_versions() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT id,name,original_name,stored_path,sha256,is_active,created_at FROM resume_versions ORDER BY created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def update_resume_profile(version_id: int, profile: dict[str, Any]) -> bool:
    with connect() as db:
        cursor = db.execute(
            "UPDATE resume_versions SET profile_json=? WHERE id=?",
            (json.dumps(profile, ensure_ascii=False), version_id),
        )
    return cursor.rowcount == 1


def activate_resume_version(version_id: int) -> bool:
    with connect() as db:
        db.execute("UPDATE resume_versions SET is_active=0")
        cursor = db.execute(
            "UPDATE resume_versions SET is_active=1 WHERE id=?",
            (version_id,),
        )
    return cursor.rowcount == 1


def update_source_status(
    source: str,
    source_type: str,
    status: str,
    jobs_found: int = 0,
    error: str = "",
) -> None:
    now = utc_now().isoformat()
    with connect() as db:
        db.execute(
            """INSERT INTO source_status(source,source_type,status,last_success_at,last_error,jobs_found,updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET
                source_type=excluded.source_type,status=excluded.status,
                last_success_at=CASE WHEN excluded.status='ok' THEN excluded.last_success_at ELSE source_status.last_success_at END,
                last_error=excluded.last_error,jobs_found=excluded.jobs_found,updated_at=excluded.updated_at""",
            (
                source,
                source_type,
                status,
                now if status == "ok" else None,
                error,
                jobs_found,
                now,
            ),
        )


def list_source_status() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM source_status ORDER BY source"
        ).fetchall()
    return [dict(row) for row in rows]


def add_notification(kind: str, title: str, message: str) -> int:
    with connect() as db:
        cursor = db.execute(
            "INSERT INTO notifications(kind,title,message,created_at) VALUES(?,?,?,?)",
            (kind, title, message, utc_now().isoformat()),
        )
        return int(cursor.lastrowid)


def list_notifications(unread_only: bool = False) -> list[dict[str, Any]]:
    with connect() as db:
        if unread_only:
            rows = db.execute(
                "SELECT * FROM notifications WHERE is_read=0 ORDER BY created_at DESC"
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM notifications ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
    return [dict(row) for row in rows]


def mark_notification_read(notification_id: int) -> bool:
    with connect() as db:
        cursor = db.execute(
            "UPDATE notifications SET is_read=1 WHERE id=?",
            (notification_id,),
        )
    return cursor.rowcount == 1


def ensure_application(job_id: int, resume_version_id: int | None = None) -> int:
    now = utc_now().isoformat()
    with connect() as db:
        cursor = db.execute(
            """INSERT OR IGNORE INTO applications
            (job_id,status,resume_version_id,created_at,updated_at)
            VALUES(?, 'Pending Review', ?, ?, ?)""",
            (job_id, resume_version_id, now, now),
        )
        if cursor.rowcount:
            application_id = int(cursor.lastrowid)
        else:
            row = db.execute(
                "SELECT id FROM applications WHERE job_id=?",
                (job_id,),
            ).fetchone()
            application_id = int(row["id"])
    return application_id


def update_application(
    application_id: int,
    status: str,
    cover_letter: str = "",
    recruiter_message: str = "",
    introduction: str = "",
    application_answers: dict[str, Any] | None = None,
    tailored_resume_path: str = "",
    confirmation: str = "",
    notes: str = "",
    follow_up_at: str | None = None,
    *,
    application_url: str = "",
    portal_type: str = "",
    screenshot_path: str = "",
    confirmation_evidence: str = "",
    missing_fields: list[str] | None = None,
    execution_error: str = "",
    pause_reason: str = "",
    resume_version_id: int | None = None,
    resume_version_name: str = "",
    require_confirmation_evidence: bool = False,
) -> bool:
    now = utc_now().isoformat()
    with connect() as db:
        row = db.execute(
            "SELECT status, job_id, confirmation, confirmation_evidence FROM applications WHERE id=?",
            (application_id,),
        ).fetchone()
        if not row:
            return False
        if require_confirmation_evidence and status in ("Applied", "Confirmation Received"):
            has_evidence = bool(
                confirmation.strip()
                or confirmation_evidence.strip()
                or str(row["confirmation"] or "").strip()
                or str(row["confirmation_evidence"] or "").strip()
            )
            if not has_evidence:
                raise ValueError(
                    "Cannot mark application as Applied/Confirmation Received without reliable confirmation evidence."
                )
        previous_status = row["status"]
        db.execute(
            """UPDATE applications SET
                status=?, cover_letter=CASE WHEN ?<>'' THEN ? ELSE cover_letter END,
                recruiter_message=CASE WHEN ?<>'' THEN ? ELSE recruiter_message END,
                introduction=CASE WHEN ?<>'' THEN ? ELSE introduction END,
                application_answers=CASE WHEN ?<>'' THEN ? ELSE application_answers END,
                tailored_resume_path=CASE WHEN ?<>'' THEN ? ELSE tailored_resume_path END,
                confirmation=CASE WHEN ?<>'' THEN ? ELSE confirmation END,
                notes=CASE WHEN ?<>'' THEN ? ELSE notes END,
                follow_up_at=COALESCE(?, follow_up_at),
                application_url=CASE WHEN ?<>'' THEN ? ELSE application_url END,
                portal_type=CASE WHEN ?<>'' THEN ? ELSE portal_type END,
                screenshot_path=CASE WHEN ?<>'' THEN ? ELSE screenshot_path END,
                confirmation_evidence=CASE WHEN ?<>'' THEN ? ELSE confirmation_evidence END,
                missing_fields=CASE WHEN ?<>'' THEN ? ELSE missing_fields END,
                execution_error=?,
                pause_reason=?,
                resume_version_id=COALESCE(?, resume_version_id),
                resume_version_name=CASE WHEN ?<>'' THEN ? ELSE resume_version_name END,
                applied_at=CASE WHEN ? IN ('Applied','Confirmation Received') THEN COALESCE(applied_at, ?) ELSE applied_at END,
                confirmation_received_at=CASE WHEN ?='Confirmation Received' THEN COALESCE(confirmation_received_at, ?) ELSE confirmation_received_at END,
                updated_at=?
            WHERE id=?""",
            (
                status,
                cover_letter, cover_letter,
                recruiter_message, recruiter_message,
                introduction, introduction,
                json.dumps(application_answers) if application_answers is not None else "",
                json.dumps(application_answers) if application_answers is not None else "",
                tailored_resume_path, tailored_resume_path,
                confirmation, confirmation,
                notes, notes,
                follow_up_at,
                application_url, application_url,
                portal_type, portal_type,
                screenshot_path, screenshot_path,
                confirmation_evidence, confirmation_evidence,
                json.dumps(missing_fields) if missing_fields is not None else "",
                json.dumps(missing_fields) if missing_fields is not None else "",
                execution_error,
                pause_reason,
                resume_version_id,
                resume_version_name, resume_version_name,
                status, now,
                status, now,
                now,
                application_id,
            ),
        )
        # Synchronize jobs table when an application is actually submitted
        if status in ("Applied", "Confirmation Received"):
            db.execute(
                "UPDATE jobs SET status='applied', applied_at=COALESCE(applied_at, ?) WHERE id=?",
                (now, row["job_id"]),
            )
        elif status == "Failed" and execution_error:
            db.execute(
                "UPDATE jobs SET error=? WHERE id=?",
                (execution_error, row["job_id"]),
            )
        if previous_status != status:
            db.execute(
                "INSERT INTO application_status_history(application_id,status,note,created_at) VALUES(?,?,?,?)",
                (application_id, status, notes or pause_reason or execution_error, now),
            )
    return True


def _hydrate_application(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    for json_col, default in (("application_answers", {}), ("missing_fields", [])):
        raw = item.get(json_col)
        if isinstance(raw, str):
            try:
                item[json_col] = json.loads(raw) if raw else default
            except json.JSONDecodeError:
                item[json_col] = default
    return item


def list_applications(status: str | None = None) -> list[dict[str, Any]]:
    with connect() as db:
        if status:
            rows = db.execute(
                """SELECT a.*, j.company,j.title,j.location,j.url,j.fit_score,j.run_date,j.source
                FROM applications a JOIN jobs j ON j.id=a.job_id
                WHERE a.status=? ORDER BY a.updated_at DESC""",
                (status,),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT a.*, j.company,j.title,j.location,j.url,j.fit_score,j.run_date,j.source
                FROM applications a JOIN jobs j ON j.id=a.job_id
                ORDER BY a.updated_at DESC"""
            ).fetchall()
    return [_hydrate_application(row) for row in rows]


def get_application(application_id: int) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute(
            """SELECT a.*, j.company,j.title,j.location,j.url,j.description,j.fit_score,j.run_date,j.source,
            j.matched_skills,j.missing_skills,j.screening_answers
            FROM applications a JOIN jobs j ON j.id=a.job_id
            WHERE a.id=?""",
            (application_id,),
        ).fetchone()
    return _hydrate_application(row) if row else None


def get_application_by_job(job_id: int) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute(
            """SELECT a.*, j.company,j.title,j.location,j.url,j.description,j.fit_score,j.run_date,j.source
            FROM applications a JOIN jobs j ON j.id=a.job_id
            WHERE a.job_id=?""",
            (job_id,),
        ).fetchone()
    return _hydrate_application(row) if row else None


def get_active_resume_version() -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM resume_versions WHERE is_active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def get_resume_version(version_id: int) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute("SELECT * FROM resume_versions WHERE id=?", (version_id,)).fetchone()
    return dict(row) if row else None


def has_applied_before(job: JobPosting) -> bool:
    """Prevent duplicate applications across sessions using normalized URL, identity hash, and submitted statuses."""
    url_key = normalized_url(job.url) or identity_hash(job.company, job.title, job.location)
    key = identity_hash(job.company, job.title, job.location)
    submitted_statuses = ("Applied", "Confirmation Received", "Interview", "Assessment")
    placeholders = ",".join("?" for _ in submitted_statuses)
    with connect() as db:
        row = db.execute(
            f"""SELECT 1
            FROM jobs j
            LEFT JOIN applications a ON a.job_id = j.id
            WHERE (j.normalized_url = ? OR j.identity_hash = ?)
              AND (j.status = 'applied' OR a.status IN ({placeholders}))
            LIMIT 1""",
            (url_key, key, *submitted_statuses),
        ).fetchone()
    return row is not None


def applied_today_count(target_date: date | None = None) -> int:
    day_prefix = (target_date or date.today()).isoformat()
    submitted_statuses = ("Applied", "Confirmation Received", "Interview", "Assessment")
    placeholders = ",".join("?" for _ in submitted_statuses)
    with connect() as db:
        row = db.execute(
            f"""SELECT COUNT(*) AS count FROM (
                SELECT j.id FROM jobs j
                LEFT JOIN applications a ON a.job_id = j.id
                WHERE (
                    (a.status IN ({placeholders}) AND substr(COALESCE(a.applied_at, a.updated_at), 1, 10) = ?)
                    OR (j.status = 'applied' AND substr(COALESCE(j.applied_at, j.scanned_at), 1, 10) = ?)
                )
            )""",
            (*submitted_statuses, day_prefix, day_prefix),
        ).fetchone()
    return int(row["count"]) if row else 0


def is_emergency_stopped() -> bool:
    prefs = get_preferences()
    if "emergency_stop" in prefs:
        return bool(prefs["emergency_stop"])
    from src.config import load_config
    return bool(load_config().get("emergency_stop", False))


def set_emergency_stop(stopped: bool) -> bool:
    save_preferences({"emergency_stop": bool(stopped)})
    add_automation_log(
        None,
        "emergency_stop" if stopped else "emergency_reset",
        "stopped" if stopped else "cleared",
        "Emergency STOP activated; all automated submissions halted." if stopped else "Emergency STOP cleared by user.",
    )
    return bool(stopped)


def add_automation_log(
    run_id: str | None,
    action: str,
    status: str,
    detail: str = "",
    screenshot_path: str = "",
    job_id: int | None = None,
) -> int:
    with connect() as db:
        cursor = db.execute(
            """INSERT INTO automation_logs (run_id, job_id, action, status, detail, screenshot_path, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (run_id, job_id, action, status, detail, screenshot_path, utc_now().isoformat()),
        )
        return int(cursor.lastrowid)


def list_automation_logs(limit: int = 200, run_id: str | None = None) -> list[dict[str, Any]]:
    with connect() as db:
        if run_id:
            rows = db.execute(
                "SELECT * FROM automation_logs WHERE run_id=? ORDER BY id DESC LIMIT ?",
                (run_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM automation_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def upsert_browser_session(
    domain: str,
    portal_type: str,
    session_path: str,
    status: str = "active",
    notes: str = "",
) -> int:
    now = utc_now().isoformat()
    clean_domain = domain.strip().lower()
    with connect() as db:
        db.execute(
            """INSERT INTO browser_sessions (domain, portal_type, session_path, status, last_verified_at, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain) DO UPDATE SET
                portal_type=excluded.portal_type,
                session_path=excluded.session_path,
                status=excluded.status,
                last_verified_at=excluded.last_verified_at,
                notes=excluded.notes,
                updated_at=excluded.updated_at""",
            (clean_domain, portal_type, session_path, status, now if status == "active" else None, notes, now),
        )
        row = db.execute("SELECT id FROM browser_sessions WHERE domain=?", (clean_domain,)).fetchone()
    return int(row["id"])


def list_browser_sessions() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute("SELECT * FROM browser_sessions ORDER BY updated_at DESC").fetchall()
    return [dict(row) for row in rows]


def get_browser_session(domain: str) -> dict[str, Any] | None:
    with connect() as db:
        row = db.execute("SELECT * FROM browser_sessions WHERE domain=?", (domain.strip().lower(),)).fetchone()
    return dict(row) if row else None


def delete_browser_session(session_id: int) -> bool:
    with connect() as db:
        row = db.execute("SELECT session_path FROM browser_sessions WHERE id=?", (session_id,)).fetchone()
        if not row:
            return False
        path_str = str(row["session_path"] or "")
        if path_str:
            Path(path_str).unlink(missing_ok=True)
        db.execute("DELETE FROM browser_sessions WHERE id=?", (session_id,))
    return True


def list_ready_applications() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            """SELECT a.*, j.company, j.title, j.location, j.url, j.description, j.fit_score,
            j.matched_skills, j.missing_skills, j.reasoning, j.cover_note, j.screening_answers,
            j.source, j.run_date
            FROM applications a JOIN jobs j ON j.id = a.job_id
            WHERE a.status IN ('Shortlisted', 'Ready to Apply', 'Pending Review')
            ORDER BY COALESCE(j.fit_score, 0) DESC, a.updated_at ASC"""
        ).fetchall()
    return [_hydrate_application(row) for row in rows]


initialize()
