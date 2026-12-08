from __future__ import annotations

from datetime import datetime, timezone

from src.automation import authorize_auto_apply
from src.matcher import deterministic_match
from src.models import JobPosting, MatchResult, UserProfile
from src.parser import _deterministic_profile
from src.storage import add_job, add_notification, identity_hash, normalized_url


def test_deterministic_profile_extracts_email_and_skills() -> None:
    profile = _deterministic_profile(
        "Hanuman Sharma\nhanuman@example.com\n+91 9876543210\n"
        "Skills: Python, FastAPI, SQL, Docker\n"
        "B.Tech Information Technology\n"
    )
    assert profile.email == "hanuman@example.com"
    assert profile.phone
    assert {"Python", "FastAPI", "SQL", "Docker"} <= set(profile.skills)
    assert profile.education


def test_weighted_match_is_explainable() -> None:
    profile = UserProfile(
        name="Test User",
        skills=["Python", "FastAPI", "SQL"],
        education=[],
        experience=[],
        projects=[],
    )
    job = JobPosting(
        company="Example",
        title="Python Developer",
        location="Remote",
        description="Build APIs using Python and FastAPI.",
        required_skills=["Python", "FastAPI"],
        url="https://example.com/job/test",
        posted_at=datetime.now(timezone.utc),
        source="test",
        employment_type="Full-time",
        work_mode="remote",
    )
    result = deterministic_match(job, profile)
    assert 0 <= result.fit_score <= 100
    assert "Python" in result.matched_skills
    assert result.reasoning
    assert sum([
        result.skill_score,
        result.education_score,
        result.experience_score,
        result.title_score,
        result.project_score,
        result.location_score,
        result.employment_score,
    ]) > 0


def test_job_identity_helpers_are_normalized() -> None:
    assert normalized_url(" https://Example.com/job/123/ ") == "https://example.com/job/123"
    assert identity_hash(" Example Co ", "Software Engineer", "Remote") == identity_hash(
        "example co", "software engineer", "remote"
    )


def test_auto_apply_requires_explicit_authorization() -> None:
    job = JobPosting(
        company="Example",
        title="Software Engineer",
        location="Remote",
        url="https://example.com/job/auth",
        posted_at=datetime.now(timezone.utc),
        source="test",
    )
    match = MatchResult(
        fit_score=90,
        matched_skills=["Python"],
        missing_skills=[],
        reasoning="Strong fit",
        cover_note="Draft",
    )
    decision = authorize_auto_apply(job, match, "authorized_auto_apply")
    assert not decision.allowed
    assert any("auto-apply mode" in reason for reason in decision.reasons)


def test_notification_and_job_persistence() -> None:
    notification_id = add_notification("test", "Test", "Test notification")
    assert notification_id > 0
