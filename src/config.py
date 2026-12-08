from __future__ import annotations

from pathlib import Path
from typing import Any
import sqlite3

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"

DEFAULT_CONFIG: dict[str, Any] = {
    "target_titles": [
        "Software Engineer", "Software Developer", "Python Developer", "Data Analyst",
        "Data Scientist", "AI Engineer", "Machine Learning Engineer", "Junior ML Engineer",
    ],
    "target_locations": ["Jaipur", "Gurgaon", "Delhi NCR", "Remote", "Anywhere in India"],
    "remote_preference": True,
    "min_fit_score": 70,
    "daily_application_cap": 50,
    "daily_discovery_target": 40,
    "daily_application_limit": 10,
    "daily_schedule_enabled": True,
    "daily_schedule_hour": 9,
    "daily_schedule_minute": 0,
    "education": "B.Tech Information Technology",
    "experience_level": "Fresher / 0-1 years",
    "employment_types": ["Full-time", "Internship"],
    "internships_enabled": False,
    "automation_mode": "find_jobs",
    "auto_submit_authorized": False,
    "allow_generic_auto_apply": False,
    "emergency_stop": False,
    "resume_tailoring_enabled": True,
    "cover_letter_enabled": True,
    "duplicate_prevention_enabled": True,
    "allowed_companies": [],
    "excluded_companies": [],
    "minimum_salary": None,
    "allowed_sources": [],
    "require_company_approval": True,
    "require_application_type_approval": True,
    "dry_run": True,
    "rate_limit_delay_seconds": 1.0,
    "request_timeout_seconds": 20,
    "freshness_hours": 168,
    "public_apis": {"arbeitnow": True, "himalayas": True, "jobicy": True, "remotive": False},
    "feeds": [],
    "greenhouse_boards": [],
    "lever_boards": [],
    "ashby_boards": [],
}


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        config = DEFAULT_CONFIG.copy()
    else:
        with CONFIG_PATH.open("r", encoding="utf-8") as file:
            loaded = yaml.safe_load(file) or {}
        config = {**DEFAULT_CONFIG, **loaded}
    try:
        from src.storage import get_preferences
        preferences = get_preferences()
    except (ImportError, OSError, sqlite3.Error):
        preferences = {}
    return {**config, **preferences}


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    config = load_config()
    if "min_fit_score" in updates:
        score = int(updates["min_fit_score"])
        if not 0 <= score <= 100:
            raise ValueError("min_fit_score must be between 0 and 100")
        config["min_fit_score"] = score
    if "daily_application_cap" in updates:
        cap = int(updates["daily_application_cap"])
        if not 1 <= cap <= 100:
            raise ValueError("daily_application_cap must be between 1 and 100")
        config["daily_application_cap"] = cap
    for key in (
        "target_titles", "target_locations", "employment_types", "education",
        "experience_level", "internships_enabled", "daily_discovery_target",
        "daily_application_limit", "daily_schedule_enabled", "daily_schedule_hour",
        "daily_schedule_minute", "automation_mode", "auto_submit_authorized",
        "allow_generic_auto_apply", "emergency_stop", "resume_tailoring_enabled",
        "cover_letter_enabled", "duplicate_prevention_enabled", "allowed_companies",
        "excluded_companies", "minimum_salary", "allowed_sources",
        "require_company_approval", "require_application_type_approval",
        "remote_preference", "dry_run",
    ):
        if key in updates:
            config[key] = updates[key]
    if str(config.get("automation_mode", "find_jobs")) != "authorized_auto_apply" or not bool(
        config.get("auto_submit_authorized", False)
    ):
        config["dry_run"] = True
    elif "dry_run" not in updates:
        config["dry_run"] = False
    with CONFIG_PATH.open("w", encoding="utf-8") as file:
        yaml.safe_dump(config, file, sort_keys=False, allow_unicode=True)
    try:
        from src.storage import save_preferences
        save_preferences(updates)
    except (ImportError, OSError, sqlite3.Error):
        pass
    return config
