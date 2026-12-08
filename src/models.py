from __future__ import annotations

from datetime import date, datetime
from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Experience(StrictModel):
    title: str = ""
    company: str = ""
    dates: str = ""
    description: str = ""


class Education(StrictModel):
    institution: str = ""
    degree: str = ""
    dates: str = ""
    details: str = ""


class Project(StrictModel):
    name: str = ""
    description: str = ""
    skills: list[str] = Field(default_factory=list)


class UserProfile(StrictModel):
    name: str = ""
    summary: str = ""
    email: str = ""
    phone: str = ""
    skills: list[str] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    experience: list[Experience] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    screening_answers: dict[str, str] = Field(default_factory=dict)
    certifications: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)


class JobPosting(StrictModel):
    company: str
    title: str
    location: str = ""
    description: str = ""
    url: str = ""
    posted_at: datetime
    source: str = ""
    required_skills: list[str] = Field(default_factory=list)
    experience_requirements: str = ""
    salary: str = ""
    employment_type: str = ""
    work_mode: str = ""


class MatchResult(StrictModel):
    fit_score: int = Field(ge=0, le=100)
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    reasoning: str
    cover_note: str
    screening_answers: dict[str, str] = Field(default_factory=dict)
    skill_score: int = 0
    education_score: int = 0
    experience_score: int = 0
    title_score: int = 0
    project_score: int = 0
    location_score: int = 0
    employment_score: int = 0
    relevant_projects: list[str] = Field(default_factory=list)


class ApplicationRecord(StrictModel):
    id: int
    company: str
    title: str
    location: str
    url: str
    status: str
    fit_score: int | None = None
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    reasoning: str = ""
    cover_note: str = ""
    screening_answers: dict[str, str] = Field(default_factory=dict)
    posted_at: datetime | None = None
    scanned_at: datetime
    applied_at: datetime | None = None
    run_date: date


class DailyRunSummary(StrictModel):
    id: int | None = None
    run_id: str
    run_date: date
    started_at: datetime
    finished_at: datetime | None = None
    total_scanned: int = 0
    queued_for_review: int = 0
    applied: int = 0
    skipped: int = 0
    failed: int = 0
    dry_run: bool = True
    status: str = "running"
    message: str = ""
