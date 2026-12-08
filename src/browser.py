from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from src.ats_adapters import SubmissionResult, ensure_cover_letter_pdf, select_adapter
from src.config import ROOT
from src.models import UserProfile
from src.portals import classify_portal
from src.storage import get_browser_session, is_emergency_stopped, upsert_browser_session

logger = logging.getLogger(__name__)
PROFILE_DIR = ROOT / "data" / "browser_profiles"
SESSIONS_DIR = ROOT / "data" / "browser_sessions"
SCREENSHOT_DIR = ROOT / "data" / "screenshots"


class PlaywrightUnavailable(RuntimeError):
    pass


def _safe_slug(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in text)[:60].strip("_") or "portal"


def _screenshot_path(label: str) -> str:
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return str(SCREENSHOT_DIR / f"{stamp}_{_safe_slug(label)}.png")


def _session_file(domain: str) -> Path:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    return SESSIONS_DIR / f"{_safe_slug(domain)}.json"


class BrowserAutomation:
    """Safe Playwright infrastructure: persistent context, fill, screenshot, and explicit-consent submit."""

    def __init__(self, profile_name: str = "default", headless: bool = False) -> None:
        self.profile_dir = PROFILE_DIR / profile_name
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        self.browser: Any | None = None
        self.context: Any | None = None

    async def start(self) -> None:
        try:
            from playwright.async_api import async_playwright
        except ImportError as error:
            raise PlaywrightUnavailable(
                "Install Playwright and run playwright install chromium."
            ) from error
        self._playwright = await async_playwright().start()
        self.context = await self._playwright.chromium.launch_persistent_context(
            str(self.profile_dir),
            headless=self.headless,
            accept_downloads=True,
        )

    async def open_job(self, url: str) -> str:
        if not self.context:
            raise PlaywrightUnavailable("Browser context is not started.")
        page = await self.context.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        return str(page.url)

    async def stop(self) -> None:
        if self.context:
            await self.context.close()
        if hasattr(self, "_playwright"):
            await self._playwright.stop()


def launch_user_login_session(url: str, *, timeout_seconds: int = 120) -> dict[str, Any]:
    """
    Open a visible Chromium window for user-controlled login.
    Saves persistent storage_state once the user closes the browser page/window or timeout elapses.
    Never automates passwords, OTP, or CAPTCHA.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise PlaywrightUnavailable("Playwright is not installed.") from error

    parsed = urlparse(url)
    domain = parsed.netloc.lower() or "default"
    portal = classify_portal(url)
    state_path = _session_file(domain)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        context_kwargs: dict[str, Any] = {"accept_downloads": True}
        if state_path.is_file():
            context_kwargs["storage_state"] = str(state_path)
        context = browser.new_context(**context_kwargs)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_event("close", timeout=timeout_seconds * 1000)
        except Exception:
            pass
        context.storage_state(path=str(state_path))
        context.close()
        browser.close()

    session_id = upsert_browser_session(
        domain=domain,
        portal_type=portal.portal_type,
        session_path=str(state_path),
        status="active",
        notes="User-authenticated session saved.",
    )
    return {
        "session_id": session_id,
        "domain": domain,
        "portal_type": portal.portal_type,
        "session_path": str(state_path),
        "status": "active",
    }


def run_portal_application(
    *,
    url: str,
    company: str,
    title: str,
    profile: UserProfile,
    resume_path: str,
    cover_letter: str,
    answers: dict[str, Any] | None = None,
    authorize_submit: bool = False,
    headless: bool = True,
) -> SubmissionResult:
    """
    Execute the Playwright form detection, autofill, validation, and (only if explicitly authorized)
    submission + confirmation check for a target job URL.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise PlaywrightUnavailable("Playwright is not installed.") from error

    result = SubmissionResult()
    logs: list[dict[str, str]] = []

    def log_step(action: str, status: str, detail: str) -> None:
        logs.append({"action": action, "status": status, "detail": detail})

    if is_emergency_stopped():
        log_step("emergency_guard", "stopped", "Emergency STOP is active; aborted browser run.")
        result.status = "Pending Review"
        result.pause_reason = "Emergency STOP is active."
        result.execution_logs = logs
        return result

    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    adapter = select_adapter(url)
    cover_letter_pdf = ""
    if cover_letter.strip():
        cover_letter_pdf = ensure_cover_letter_pdf(cover_letter, f"{company}_{title}")

    existing_session = get_browser_session(domain)
    storage_state = (
        existing_session["session_path"]
        if existing_session and existing_session.get("session_path") and Path(existing_session["session_path"]).is_file()
        else None
    )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        ctx_kwargs: dict[str, Any] = {"accept_downloads": True}
        if storage_state:
            ctx_kwargs["storage_state"] = storage_state
            log_step("session_load", "ok", f"Loaded persistent session for {domain}")
        context = browser.new_context(**ctx_kwargs)
        page = context.new_page()
        try:
            log_step("navigate", "info", f"Opening {url} using {adapter.portal_type} adapter")
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response is not None and response.status >= 400:
                shot = _screenshot_path(f"{company}_{title}_http_error")
                page.screenshot(path=shot, full_page=True)
                result.screenshot_path = shot
                result.final_url = str(page.url)
                result.status = "Failed"
                result.error = f"Portal returned HTTP {response.status}"
                log_step("navigate", "failed", result.error)
                result.execution_logs = logs
                return result

            detected = adapter.detect_form(page)
            log_step(
                "detect_form",
                "ok" if detected.fields else "warning",
                f"Detected {len(detected.fields)} fields and {len(detected.blockers)} blocker(s).",
            )

            # Check immediate blockers (login wall, captcha, otp_mfa, no_form)
            if detected.blockers:
                shot = _screenshot_path(f"{company}_{title}_blocker")
                page.screenshot(path=shot, full_page=True)
                result.screenshot_path = shot
                result.final_url = str(page.url)
                result.status = "Pending Review"
                result.pause_reason = "; ".join(f"{b.kind}: {b.detail}" for b in detected.blockers)
                log_step("blocker_detected", "paused", result.pause_reason)
                result.execution_logs = logs
                return result

            fill_report = adapter.fill_form(
                page,
                detected,
                profile,
                resume_path=resume_path,
                cover_letter=cover_letter,
                cover_letter_path=cover_letter_pdf,
                answers=answers,
            )
            log_step(
                "fill_form",
                "ok" if fill_report.ready_to_submit else "paused",
                f"Filled {len(fill_report.filled_fields)} field(s), uploaded {len(fill_report.uploaded_files)} file(s), missing={fill_report.missing_required_fields}",
            )

            # Save pre-submit / assisted screenshot
            shot = _screenshot_path(f"{company}_{title}_filled")
            page.screenshot(path=shot, full_page=True)
            result.screenshot_path = shot
            result.final_url = str(page.url)
            result.missing_fields = list(dict.fromkeys(fill_report.missing_required_fields))

            if fill_report.blockers:
                result.status = "Pending Review"
                result.pause_reason = "; ".join(f"{b.kind}: {b.detail}" for b in fill_report.blockers)
                log_step("consent_or_blocker", "paused", result.pause_reason)
                result.execution_logs = logs
                return result

            if fill_report.missing_required_fields or fill_report.validation_errors:
                reasons = []
                if fill_report.missing_required_fields:
                    reasons.append(f"Missing required answers: {', '.join(fill_report.missing_required_fields)}")
                if fill_report.validation_errors:
                    reasons.append(f"Validation errors: {'; '.join(fill_report.validation_errors)}")
                result.status = "Pending Review"
                result.pause_reason = " | ".join(reasons)
                log_step("validation", "paused", result.pause_reason)
                result.execution_logs = logs
                return result

            if not authorize_submit:
                result.status = "Ready to Apply"
                result.pause_reason = "Form filled and validated; waiting for user review/manual submission."
                log_step("assisted_pause", "paused", result.pause_reason)
                result.execution_logs = logs
                return result

            # Final emergency stop check immediately before clicking Submit
            if is_emergency_stopped():
                result.status = "Pending Review"
                result.pause_reason = "Emergency STOP activated right before submission."
                log_step("emergency_guard", "stopped", result.pause_reason)
                result.execution_logs = logs
                return result

            confirmed, conf_text, conf_id, err = adapter.submit_and_confirm(page, detected)
            post_shot = _screenshot_path(f"{company}_{title}_{'confirmed' if confirmed else 'submit_result'}")
            page.screenshot(path=post_shot, full_page=True)
            result.screenshot_path = post_shot
            result.final_url = str(page.url)
            result.submitted = True

            if confirmed:
                result.confirmed = True
                result.status = "Confirmation Received" if conf_id else "Applied"
                result.confirmation_text = conf_text
                result.confirmation_id = conf_id
                log_step("submit", "confirmed", f"Confirmed submission ({result.status}): {conf_id or conf_text[:120]}")
            else:
                result.confirmed = False
                result.status = "Failed" if ("HTTP error" in err or "error message" in err) else "Pending Review"
                result.error = err
                result.pause_reason = err
                log_step("submit", "unconfirmed", err)

            # Persist updated cookies/session for domain
            try:
                state_path = _session_file(domain)
                context.storage_state(path=str(state_path))
                upsert_browser_session(
                    domain=domain,
                    portal_type=adapter.portal_type,
                    session_path=str(state_path),
                    status="active",
                    notes=f"Last used on {company} - {title}",
                )
            except Exception as sess_err:
                logger.debug("Could not persist session state for %s: %s", domain, sess_err)

        except Exception as exc:
            logger.exception("Browser automation error for %s", url)
            try:
                err_shot = _screenshot_path(f"{company}_{title}_exception")
                page.screenshot(path=err_shot, full_page=True)
                result.screenshot_path = err_shot
            except Exception:
                pass
            result.status = "Failed"
            result.error = str(exc)
            log_step("exception", "failed", str(exc))
        finally:
            context.close()
            browser.close()

    result.execution_logs = logs
    return result
