from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app as app_module
import src.ats_adapters as ats_adapters
import src.automation as automation
import src.browser as browser_mod
import src.config as config_mod
import src.parser as parser_mod
import src.resume_manager as resume_manager
import src.storage as storage
from src.models import Education, JobPosting, MatchResult, Project, UserProfile
from src.portals import classify_portal, list_supported_portals
from tests.mock_portals import MockPortalServer


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "test_jobs.sqlite"
    cfg_path = tmp_path / "config.yaml"
    profile_path = tmp_path / "profile.json"
    resumes_dir = tmp_path / "resumes"
    generated_dir = tmp_path / "generated"
    screenshots_dir = tmp_path / "screenshots"
    sessions_dir = tmp_path / "sessions"
    browser_profiles_dir = tmp_path / "browser_profiles"

    monkeypatch.setattr(storage, "DB_PATH", db_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(parser_mod, "PROFILE_PATH", profile_path)
    monkeypatch.setattr(resume_manager, "RESUME_DIR", resumes_dir)
    monkeypatch.setattr(resume_manager, "GENERATED_DIR", generated_dir)
    monkeypatch.setattr(ats_adapters, "GENERATED_DIR", generated_dir)
    monkeypatch.setattr(browser_mod, "SCREENSHOT_DIR", screenshots_dir)
    monkeypatch.setattr(browser_mod, "SESSIONS_DIR", sessions_dir)
    monkeypatch.setattr(browser_mod, "PROFILE_DIR", browser_profiles_dir)

    storage.initialize()
    profile = UserProfile(
        name="Rajat Surana",
        email="rajat@example.com",
        phone="+91 8949100126",
        summary="B.Tech IT fresher skilled in Python, FastAPI, and Machine Learning",
        skills=["Python", "FastAPI", "SQL", "Machine Learning", "Docker"],
        education=[Education(institution="P. P. Savani University", degree="B.Tech Information Technology", dates="2022-2026")],
        projects=[Project(name="AI Resume Screening System", description="Built ATS matching with FastAPI and NLP", skills=["Python", "FastAPI"])],
        screening_answers={"linkedin": "https://linkedin.com/in/rajat-test"},
    )
    profile_path.write_text(json.dumps(profile.model_dump(mode="json")), encoding="utf-8")
    storage.add_resume_version("base_resume", "resume.pdf", str(resumes_dir / "base.pdf"), "abc123", profile.model_dump(mode="json"), active=True)

    config_mod.save_config({
        "automation_mode": "find_jobs",
        "auto_submit_authorized": False,
        "require_company_approval": False,
        "require_application_type_approval": False,
        "emergency_stop": False,
        "daily_application_limit": 5,
        "min_fit_score": 70,
        "target_titles": ["Software Engineer", "Python Developer", "Junior ML Engineer", "ML Engineer"],
        "target_locations": ["Remote", "Jaipur", "Gurgaon", "Delhi NCR"],
    })
    return tmp_path


@pytest.fixture(scope="module")
def mock_portal():
    srv = MockPortalServer().start()
    yield srv
    srv.stop()


def _seed_job(company: str, title: str, url: str, fit_score: int = 88) -> int:
    job = JobPosting(
        company=company,
        title=title,
        location="Remote",
        description="Python FastAPI Machine Learning role",
        url=url,
        posted_at=datetime.now(timezone.utc),
        source="mock",
        work_mode="remote",
    )
    job_id = storage.add_job(job, date.today())
    assert job_id is not None
    match = MatchResult(
        fit_score=fit_score,
        matched_skills=["Python", "FastAPI"],
        missing_skills=[],
        reasoning="Strong skill match",
        cover_note="Interested in this role.",
    )
    storage.update_job(job_id, "queued", match)
    return job_id


def _enable_auto_apply() -> None:
    config_mod.save_config({
        "automation_mode": "authorized_auto_apply",
        "auto_submit_authorized": True,
        "require_company_approval": False,
        "require_application_type_approval": False,
        "emergency_stop": False,
        "dry_run": False,
    })


def test_portal_registry_identifies_permitted_and_restricted_portals() -> None:
    assert classify_portal("https://boards.greenhouse.io/acme/jobs/1").portal_type == "greenhouse"
    assert classify_portal("https://jobs.lever.co/beta/123").portal_type == "lever"
    assert classify_portal("https://jobs.ashbyhq.com/gamma/123").portal_type == "ashby"
    assert classify_portal("https://www.linkedin.com/jobs/view/1").automation_support == "assisted_only"
    assert classify_portal("https://in.indeed.com/viewjob?jk=1").auto_submit_permitted is False
    assert len(list_supported_portals()) >= 8


def test_greenhouse_lever_ashby_successful_authorized_submissions(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()

    cases = [
        ("Acme AI", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply", "GH-90421"),
        ("Beta Labs", "Python Developer", f"{mock_portal.base_url}/lever/apply", "LV-7731"),
        ("Gamma AI", "Junior ML Engineer", f"{mock_portal.base_url}/ashby/apply", "ASH-5510"),
    ]
    for company, title, url, expected_id in cases:
        job_id = _seed_job(company, title, url)
        result = automation.execute_application(job_id=job_id, headless=True)
        assert result["confirmed"] is True
        assert result["status"] == "Confirmation Received"
        assert result["confirmation_id"] == expected_id
        assert Path(result["screenshot_path"]).is_file()
        app_row = storage.get_application(result["application_id"])
        assert app_row is not None
        assert app_row["company"] == company
        assert app_row["title"] == title
        assert app_row["resume_version_name"] == "base_resume"
        assert expected_id in app_row["confirmation_evidence"]


def test_assisted_apply_fills_without_submitting(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    config_mod.save_config({"automation_mode": "assisted_apply", "auto_submit_authorized": False})
    before_count = len(mock_portal.submissions)
    job_id = _seed_job("Acme Assisted", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply")
    result = automation.execute_application(job_id=job_id, headless=True)
    assert result["confirmed"] is False
    assert result["status"] == "Ready to Apply"
    assert Path(result["screenshot_path"]).is_file()
    assert len(mock_portal.submissions) == before_count


def test_unauthorized_modes_never_submit(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    before_count = len(mock_portal.submissions)
    # 1. Default FIND JOBS mode
    job_id = _seed_job("Acme FindOnly", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply")
    res_find = automation.execute_application(job_id=job_id, mode="find_jobs", headless=True)
    assert res_find["confirmed"] is False

    # 2. authorized_auto_apply without explicit auto_submit_authorized
    config_mod.save_config({"automation_mode": "authorized_auto_apply", "auto_submit_authorized": False})
    res_unauth = automation.execute_application(job_id=job_id, mode="authorized_auto_apply", headless=True)
    assert res_unauth["confirmed"] is False
    assert res_unauth["status"] == "Pending Review"

    # 3. Low match score blocked
    _enable_auto_apply()
    low_job_id = _seed_job("Acme LowScore", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply?v=low", fit_score=55)
    res_low = automation.execute_application(job_id=low_job_id, headless=True)
    assert res_low["confirmed"] is False
    assert "minimum" in res_low["reason"].lower()

    # 4. LinkedIn portal blocked from auto-submit
    li_job_id = _seed_job("LinkedIn Co", "Software Engineer", "https://www.linkedin.com/jobs/view/999")
    res_li = automation.execute_application(job_id=li_job_id, headless=True)
    assert res_li["confirmed"] is False
    assert "assisted/manual" in res_li["reason"].lower()
    assert len(mock_portal.submissions) == before_count


def test_duplicate_prevention_across_sessions(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()
    url = f"{mock_portal.base_url}/greenhouse/apply?dup=1"
    job_id_1 = _seed_job("Dup Corp", "Software Engineer", url)
    first = automation.execute_application(job_id=job_id_1, headless=True)
    assert first["confirmed"] is True

    # Simulate a new session inserting the same role/company with slightly altered query
    job2 = JobPosting(
        company="Dup Corp",
        title="Software Engineer",
        location="Remote",
        url=f"{mock_portal.base_url}/greenhouse/apply?dup=2",
        posted_at=datetime.now(timezone.utc),
        source="mock",
        work_mode="remote",
    )
    assert storage.add_job(job2, date.today()) is None
    assert storage.has_applied_before(job2) is True

    # Same URL under a different location string is also recognized as already applied
    job_same_url = JobPosting(
        company="Dup Corp",
        title="Software Engineer",
        location="Jaipur",
        url=url,
        posted_at=datetime.now(timezone.utc),
        source="mock",
    )
    assert storage.has_applied_before(job_same_url) is True

    before_sub = len(mock_portal.submissions)
    second = automation.execute_application(job_id=job_id_1, headless=True)
    assert second["confirmed"] is False
    assert "duplicate" in second["reason"].lower()
    assert len(mock_portal.submissions) == before_sub


def test_daily_application_limit_enforced(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()
    config_mod.save_config({"daily_application_limit": 1})

    j1 = _seed_job("Limit One", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply?l=1")
    j2 = _seed_job("Limit Two", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply?l=2")

    r1 = automation.execute_application(job_id=j1, headless=True)
    assert r1["confirmed"] is True
    r2 = automation.execute_application(job_id=j2, headless=True)
    assert r2["confirmed"] is False
    assert "daily application submission limit" in r2["reason"].lower()


def test_pauses_for_missing_question_and_resumes_after_answer(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()
    job_id = _seed_job("Acme Missing", "ML Engineer", f"{mock_portal.base_url}/greenhouse/missing-question")
    paused = automation.execute_application(job_id=job_id, headless=True)
    assert paused["confirmed"] is False
    assert paused["status"] == "Pending Review"
    assert any("ctc" in field.lower() for field in paused["missing_fields"])

    # User supplies the missing answer via API
    client = TestClient(app_module.app)
    resp = client.put(
        f"/api/applications/{paused['application_id']}/answers",
        json={"answers": {"Expected CTC in LPA *": "8 LPA"}},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "Ready to Apply"

    resumed = automation.execute_application(application_id=paused["application_id"], headless=True)
    assert resumed["confirmed"] is True
    assert resumed["status"] == "Confirmation Received"


def test_pauses_for_captcha_otp_consent_and_emergency_stop(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()
    before_sub = len(mock_portal.submissions)

    j_cap = _seed_job("Acme Captcha", "Software Engineer", f"{mock_portal.base_url}/greenhouse/captcha")
    r_cap = automation.execute_application(job_id=j_cap, headless=True)
    assert r_cap["confirmed"] is False
    assert "captcha" in r_cap["reason"].lower()

    j_otp = _seed_job("Acme OTP", "Software Engineer", f"{mock_portal.base_url}/greenhouse/otp")
    r_otp = automation.execute_application(job_id=j_otp, headless=True)
    assert r_otp["confirmed"] is False
    assert "otp" in r_otp["reason"].lower()

    j_con = _seed_job("Acme Consent", "Software Engineer", f"{mock_portal.base_url}/greenhouse/consent")
    r_con = automation.execute_application(job_id=j_con, headless=True)
    assert r_con["confirmed"] is False
    assert "consent" in r_con["reason"].lower()

    # Emergency STOP
    storage.set_emergency_stop(True)
    j_stop = _seed_job("Acme Stopped", "Software Engineer", f"{mock_portal.base_url}/greenhouse/apply?stop=1")
    r_stop = automation.execute_application(job_id=j_stop, headless=True)
    assert r_stop["confirmed"] is False
    assert "emergency stop" in r_stop["reason"].lower()
    assert len(mock_portal.submissions) == before_sub


def test_failed_and_unconfirmed_submissions_never_marked_applied(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    _enable_auto_apply()

    j_err = _seed_job("Acme Fail500", "Software Engineer", f"{mock_portal.base_url}/greenhouse/fail-500")
    r_err = automation.execute_application(job_id=j_err, headless=True)
    assert r_err["confirmed"] is False
    assert r_err["status"] == "Failed"

    j_amb = _seed_job("Acme Ambiguous", "Software Engineer", f"{mock_portal.base_url}/greenhouse/silent-no-confirm")
    r_amb = automation.execute_application(job_id=j_amb, headless=True)
    assert r_amb["confirmed"] is False
    assert r_amb["status"] in ("Pending Review", "Failed")


def test_dashboard_api_smoke(isolated_env: Path, mock_portal: MockPortalServer) -> None:
    client = TestClient(app_module.app)
    assert client.get("/").status_code == 200
    assert client.get("/api/portals").status_code == 200
    assert client.get("/api/browser/sessions").status_code == 200
    assert client.get("/api/automation/status").status_code == 200
    assert client.get("/api/automation/logs").status_code == 200

    stop_resp = client.post("/api/automation/emergency-stop")
    assert stop_resp.status_code == 200
    assert stop_resp.json()["emergency_stop"] is True

    queue_blocked = client.post("/api/automation/process-queue")
    assert queue_blocked.status_code == 409

    reset_resp = client.post("/api/automation/emergency-reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["emergency_stop"] is False
