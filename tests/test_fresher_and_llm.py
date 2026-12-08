from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
import requests

import src.llm as llm_mod
from src.matcher import assess_fresher_eligibility, deterministic_match, score_job
from src.models import Education, JobPosting, Project, UserProfile


def _profile() -> UserProfile:
    return UserProfile(
        name="Rajat Surana",
        email="rajat@example.com",
        phone="+91 8949100126",
        skills=["Python", "FastAPI", "SQL", "Machine Learning", "Pandas", "Scikit-learn", "React"],
        education=[Education(institution="P. P. Savani University", degree="B.Tech Information Technology", dates="2022-2026")],
        projects=[Project(name="AI Resume Screening System", description="Python FastAPI NLP Scikit-learn", skills=["Python", "FastAPI"])],
        experience=[],
    )


def _job(title: str, description: str = "Build Python and SQL pipelines.", exp_req: str = "") -> JobPosting:
    return JobPosting(
        company="TestCorp",
        title=title,
        location="Bengaluru, India",
        description=description,
        experience_requirements=exp_req,
        url=f"https://example.com/jobs/{title.lower().replace(' ', '-')}",
        posted_at=datetime.now(timezone.utc),
        source="test",
    )


@pytest.mark.parametrize(
    "title",
    [
        "Graduate Engineer Trainee",
        "Associate Software Engineer",
        "Junior Software Engineer",
        "Software Engineer I",
        "Entry Level Python Developer",
        "Junior Data Analyst",
        "Junior Data Scientist",
        "ML Engineer - Entry Level",
        "AI Engineer - Entry Level",
    ],
)
def test_prioritized_fresher_titles_are_eligible_and_boosted(title: str) -> None:
    job = _job(title, "Fresher role (0-1 years) using Python, SQL, FastAPI, Machine Learning.")
    elig = assess_fresher_eligibility(job)
    assert elig.eligible is True
    assert elig.is_prioritized_fresher is True

    result = deterministic_match(job, _profile())
    assert result.experience_score == 100
    assert result.fit_score >= 70


@pytest.mark.parametrize(
    "title",
    [
        "Senior Software Engineer",
        "Staff Engineer",
        "Principal Engineer",
        "Engineering Manager",
        "Tech Lead - Python",
        "SDE 2",
        "SDE-3",
        "Software Development Engineer 2",
        "Software Engineer II",
        "Machine Learning Engineer 4",
        "Developer Software Engineer, P2",
    ],
)
def test_senior_and_midlevel_titles_are_rejected(title: str) -> None:
    job = _job(title, "Python, FastAPI, SQL, Machine Learning")
    elig = assess_fresher_eligibility(job)
    assert elig.eligible is False

    result = score_job(job, _profile())
    assert result.experience_score == 0
    assert result.fit_score <= 25
    assert "rejected due to experience" in result.reasoning.casefold()


def test_sde2_explicitly_open_to_fresh_graduates_is_allowed() -> None:
    job = _job("SDE 2 (Fresh Graduate Program)", "Open to fresh graduates with 0-1 years experience in Python.")
    elig = assess_fresher_eligibility(job)
    assert elig.eligible is True
    assert elig.is_prioritized_fresher is True


@pytest.mark.parametrize(
    "description",
    [
        "Must have 3+ years of experience in Python and FastAPI.",
        "We require 2-5 years of software engineering experience.",
        "Minimum 2 years of experience building data pipelines.",
        "Candidate should have 4 years of industry experience with AWS and SQL.",
        "1-3 years of relevant experience in backend development.",
    ],
)
def test_neutral_titles_with_experienced_descriptions_are_rejected(description: str) -> None:
    job = _job("Python Developer", description)
    elig = assess_fresher_eligibility(job)
    assert elig.eligible is False

    result = score_job(job, _profile())
    assert result.fit_score <= 25
    assert "rejected due to experience" in result.reasoning.casefold()


def test_neutral_title_with_0_to_1_year_requirement_is_eligible() -> None:
    job = _job("Python Developer", "0-1 years of experience in Python and SQL. Fresh graduates welcome.")
    elig = assess_fresher_eligibility(job)
    assert elig.eligible is True
    assert elig.is_prioritized_fresher is True


def test_gemini_native_and_safe_403_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_CONSENT", "true")
    monkeypatch.setenv("LLM_API_KEY", "SECRET_TEST_KEY_DO_NOT_LEAK")
    monkeypatch.setenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash")

    class FakeResponse:
        def __init__(self, status_code: int, payload: dict[str, Any]):
            self.status_code = status_code
            self._payload = payload
            self.reason = "Forbidden" if status_code == 403 else "OK"

        def json(self) -> dict[str, Any]:
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

    # 1. Native Gemini success
    captured: dict[str, Any] = {}

    def fake_ok(url: str, headers: dict[str, str], json: dict[str, Any], timeout: int):
        captured["url"] = url
        captured["headers"] = headers
        return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]})

    monkeypatch.setattr(llm_mod.requests, "post", fake_ok)
    conn = llm_mod.test_llm_connection()
    assert conn["ok"] is True
    assert conn["native_gemini_mode"] is True
    assert ":generateContent" in captured["url"]
    assert captured["headers"].get("x-goog-api-key") == "SECRET_TEST_KEY_DO_NOT_LEAK"

    # 2. Safe 403 reporting without leaking key
    def fake_403(url: str, headers: dict[str, str], json: dict[str, Any], timeout: int):
        return FakeResponse(403, {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Billing required"}})

    monkeypatch.setattr(llm_mod.requests, "post", fake_403)
    conn_fail = llm_mod.test_llm_connection()
    assert conn_fail["ok"] is False
    assert conn_fail["status_code"] == 403
    assert "PERMISSION_DENIED" in conn_fail["error"]
    assert "SECRET_TEST_KEY" not in conn_fail["error"]
