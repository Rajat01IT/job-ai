from __future__ import annotations

import logging
import time
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import requests

from src.config import load_config
from src.models import JobPosting
from src.storage import is_seen, update_source_status

logger = logging.getLogger(__name__)


def _date(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)) or (
        isinstance(value, str) and value.isdigit()
    ):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000
        try:
            result = datetime.fromtimestamp(timestamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif value:
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            try:
                result = parsedate_to_datetime(str(value))
            except (TypeError, ValueError, OverflowError):
                return None
    else:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


class JobFetcher:
    def __init__(self) -> None:
        self.config = load_config()
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "auto-job-applier/1.0 (public job listing reader)"})
        self.delay = max(0.0, float(self.config["rate_limit_delay_seconds"]))
        self.timeout = int(self.config["request_timeout_seconds"])
        self._last_request = 0.0
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _allowed(self, url: str) -> bool:
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if root not in self._robots:
            parser = urllib.robotparser.RobotFileParser()
            try:
                resp = self.session.get(f"{root}/robots.txt", timeout=min(self.timeout, 10))
                if resp.status_code == 200:
                    parser.parse([line.strip() for line in resp.text.splitlines()])
                elif resp.status_code == 404:
                    parser.parse([])
                else:
                    # API endpoints (e.g. api.ashbyhq.com) may not serve robots.txt cleanly
                    logger.info("robots.txt returned HTTP %s for %s; allowing public API path", resp.status_code, root)
                    parser.parse([])
            except requests.RequestException as error:
                logger.warning("Could not read robots.txt for %s: %s", root, error)
                return False
            self._robots[root] = parser
        return self._robots[root].can_fetch("auto-job-applier", url)

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        if not self._allowed(url):
            raise PermissionError(f"robots.txt does not allow fetching {url}")
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = self.session.get(url, timeout=self.timeout, **kwargs)
                self._last_request = time.monotonic()
                response.raise_for_status()
                return response
            except requests.RequestException as error:
                last_error = error
                logger.warning("Job source request failed (attempt %s/3) %s: %s", attempt + 1, url, error)
                if attempt < 2:
                    time.sleep(2**attempt)
        raise RuntimeError(f"Could not fetch {url}") from last_error

    def _matches_filters(self, job: JobPosting) -> bool:
        titles = [str(value).casefold() for value in self.config["target_titles"]]
        locations = [str(value).casefold() for value in self.config["target_locations"]]
        title_text = job.title.casefold()
        title_match = not titles or any(value in title_text for value in titles) or any(
            kw in title_text
            for kw in (
                "software", "python", "developer", "data analyst", "data scientist",
                "machine learning", "ai engineer", "ml engineer", "graduate engineer trainee",
                "backend", "full stack", "fullstack", "sde 1", "sde-1", "sde i",
            )
        )
        loc_text = f"{job.location} {job.work_mode}".casefold()
        india_tokens = (
            "india", "jaipur", "gurgaon", "gurugram", "delhi", "ncr", "noida",
            "bengaluru", "bangalore", "hyderabad", "pune", "mumbai", "chennai",
            "ahmedabad", "worldwide", "global", "anywhere", "apac",
        )
        foreign_only_markers = (
            "united states", "usa", "u.s.", "canada", "united kingdom", "uk",
            "germany", "france", "spain", "ireland", "poland", "brazil",
            "netherlands", "amsterdam", "switzerland", "serbia", "australia",
            "japan", "singapore", "mexico", "argentina", "colombia", "chile",
            "amer", "emea", "latam", "pst", "est", "mst", "cst",
            "san francisco", "new york", "london", "berlin", "zurich", "zürich",
        )
        has_india_or_global = any(tok in loc_text for tok in india_tokens)
        is_foreign_restricted = (
            any(m in loc_text for m in foreign_only_markers)
            and not has_india_or_global
        )
        is_generic_remote = (
            any(word in loc_text for word in ("remote", "work from home", "distributed"))
            and not is_foreign_restricted
        )
        location_match = not locations
        if locations:
            for loc in locations:
                if loc == "anywhere in india":
                    if has_india_or_global:
                        location_match = True
                        break
                elif loc in loc_text and not is_foreign_restricted:
                    location_match = True
                    break
        remote_ok = bool(self.config.get("remote_preference", True)) and is_generic_remote
        return title_match and (location_match or remote_ok)

    def _fresh(self, job: JobPosting) -> bool:
        now = datetime.now(timezone.utc)
        hours = max(1, int(self.config.get("freshness_hours", 168)))
        return now - timedelta(hours=hours) <= job.posted_at <= now + timedelta(minutes=10)

    @staticmethod
    def _job(data: dict[str, Any], source: str) -> JobPosting | None:
        posted = _date(
            data.get("posted_at")
            or data.get("created_at")
            or data.get("first_published")
            or data.get("publishedAt")
            or data.get("createdAt")
            or data.get("updated_at")
            or data.get("publication_date")
            or data.get("date")
            or data.get("published")
        )
        title = str(data.get("title") or data.get("text") or "").strip()
        company = str(data.get("company") or data.get("company_name") or data.get("_company") or "").strip()
        if not posted or not title or not company:
            return None
        location_value = data.get("location") or data.get("categories", {}).get("location", "")
        if isinstance(location_value, dict):
            location_value = location_value.get("name", "")
        if data.get("isRemote") and "remote" not in str(location_value).casefold():
            location_value = f"{location_value} (Remote)".strip() if location_value else "Remote"
        description = str(
            data.get("content")
            or data.get("description")
            or data.get("descriptionPlain")
            or data.get("descriptionHtml")
            or ""
        )
        url = str(
            data.get("absolute_url")
            or data.get("applyUrl")
            or data.get("hostedUrl")
            or data.get("jobUrl")
            or data.get("url")
            or ""
        )
        required_value = data.get("required_skills") or data.get("categories", {}).get("skills", [])
        if isinstance(required_value, str):
            required_skills = [item.strip() for item in required_value.split(",") if item.strip()]
        elif isinstance(required_value, list):
            required_skills = [
                str(item.get("name") if isinstance(item, dict) else item).strip()
                for item in required_value
                if str(item.get("name") if isinstance(item, dict) else item).strip()
            ]
        else:
            required_skills = []
        workplace = str(data.get("workplaceType") or "").casefold()
        location_text = str(location_value or "").casefold()
        if data.get("isRemote") or workplace == "remote" or "remote" in location_text or "distributed" in location_text:
            work_mode = "remote"
        elif workplace == "hybrid" or "hybrid" in location_text:
            work_mode = "hybrid"
        else:
            work_mode = "onsite"
        employment = str(
            data.get("employment_type")
            or data.get("employmentType")
            or (data.get("categories") or {}).get("commitment", "")
            or data.get("type")
            or ""
        )
        return JobPosting(
            company=company,
            title=title,
            location=str(location_value or ""),
            description=description,
            url=url,
            posted_at=posted,
            source=source,
            required_skills=required_skills,
            experience_requirements=str(data.get("experience") or data.get("experience_requirements") or ""),
            salary=str(data.get("salary") or data.get("compensation") or ""),
            employment_type=employment,
            work_mode=work_mode,
        )

    def _read_json_source(self, url: str, source: str) -> list[JobPosting]:
        try:
            data = self._get(url).json()
        except (requests.RequestException, ValueError, PermissionError, RuntimeError) as error:
            logger.error("Skipping source %s: %s", source, error)
            return []
        if isinstance(data, dict):
            data = data.get("jobs", data.get("data", []))
        if not isinstance(data, list):
            logger.error("Unexpected response from source %s", source)
            return []
        result = []
        for entry in data:
            if isinstance(entry, dict):
                enriched = dict(entry)
                enriched.setdefault("_company", source)
                job = self._job(enriched, source)
                if job:
                    result.append(job)
        return result

    def _rss(self, url: str) -> list[JobPosting]:
        try:
            root = ET.fromstring(self._get(url).content)
        except (requests.RequestException, ET.ParseError, PermissionError, RuntimeError) as error:
            logger.error("Skipping RSS feed %s: %s", url, error)
            return []
        results = []
        for item in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            values = {
                child.tag.rsplit("}", 1)[-1]: child.text or ""
                for child in list(item)
            }
            link_node = item.find("link")
            if link_node is not None:
                values["link"] = link_node.text or link_node.attrib.get("href", "")
            data = {
                "title": values.get("title", ""),
                "company": values.get("company", values.get("author", "")),
                "location": values.get("location", values.get("region", "")),
                "description": values.get("description", values.get("content", "")),
                "url": values.get("link", ""),
                "published": values.get("pubDate", values.get("published", values.get("updated", ""))),
            }
            if not data["company"] and ":" in data["title"]:
                maybe_company, maybe_title = data["title"].split(":", 1)
                if maybe_company.strip() and maybe_title.strip():
                    data["company"] = maybe_company.strip()
                    data["title"] = maybe_title.strip()
            job = self._job(data, url)
            if job:
                results.append(job)
        return results

    def _fetch_remotive(self) -> list[JobPosting]:
        url = "https://remotive.com/api/remote-jobs?limit=60"
        try:
            payload = self._get(url).json()
        except Exception as error:
            logger.warning("Remotive API skipped: %s", error)
            update_source_status("remotive", "public_api", "error", 0, str(error))
            return []
        jobs: list[JobPosting] = []
        for item in payload.get("jobs", []):
            if not isinstance(item, dict):
                continue
            job = self._job(
                {
                    "title": item.get("title", ""),
                    "company": item.get("company_name", ""),
                    "location": item.get("candidate_required_location") or "Remote",
                    "description": item.get("description", ""),
                    "url": item.get("url", ""),
                    "publication_date": item.get("publication_date", ""),
                    "salary": item.get("salary", ""),
                    "employment_type": item.get("job_type", "Full-time"),
                    "required_skills": item.get("tags", []),
                },
                "remotive",
            )
            if job:
                jobs.append(job)
        update_source_status("remotive", "public_api", "ok" if jobs else "empty", len(jobs))
        return jobs

    def _fetch_arbeitnow(self) -> list[JobPosting]:
        url = "https://www.arbeitnow.com/api/job-board-api"
        try:
            payload = self._get(url).json()
        except Exception as error:
            logger.warning("Arbeitnow API skipped: %s", error)
            update_source_status("arbeitnow", "public_api", "error", 0, str(error))
            return []
        jobs: list[JobPosting] = []
        for item in payload.get("data", []):
            if not isinstance(item, dict):
                continue
            loc = item.get("location", "")
            if item.get("remote") and "remote" not in str(loc).casefold():
                loc = f"{loc} (Remote)".strip()
            job = self._job(
                {
                    "title": item.get("title", ""),
                    "company": item.get("company_name", ""),
                    "location": loc or "Remote",
                    "description": item.get("description", ""),
                    "url": item.get("url", ""),
                    "created_at": item.get("created_at"),
                    "employment_type": ", ".join(item.get("job_types") or []) or "Full-time",
                    "required_skills": item.get("tags", []),
                },
                "arbeitnow",
            )
            if job:
                jobs.append(job)
        update_source_status("arbeitnow", "public_api", "ok" if jobs else "empty", len(jobs))
        return jobs

    def _fetch_himalayas(self) -> list[JobPosting]:
        url = "https://himalayas.app/jobs/api?limit=50"
        try:
            payload = self._get(url).json()
        except Exception as error:
            logger.warning("Himalayas API skipped: %s", error)
            update_source_status("himalayas", "public_api", "error", 0, str(error))
            return []
        jobs: list[JobPosting] = []
        for item in payload.get("jobs", []):
            if not isinstance(item, dict):
                continue
            loc_restrictions = item.get("locationRestrictions") or []
            loc_str = ", ".join(str(x) for x in loc_restrictions) if loc_restrictions else "Remote"
            if "remote" not in loc_str.casefold():
                loc_str = f"{loc_str} (Remote)"
            job = self._job(
                {
                    "title": item.get("title", ""),
                    "company": item.get("companyName", ""),
                    "location": loc_str,
                    "description": item.get("description") or item.get("excerpt") or "",
                    "url": item.get("applicationLink") or item.get("guid") or "",
                    "posted_at": item.get("pubDate"),
                    "employment_type": item.get("employmentType", "Full-time"),
                    "required_skills": item.get("categories", []),
                },
                "himalayas",
            )
            if job:
                jobs.append(job)
        update_source_status("himalayas", "public_api", "ok" if jobs else "empty", len(jobs))
        return jobs

    def _fetch_jobicy(self) -> list[JobPosting]:
        url = "https://jobicy.com/api/v2/remote-jobs?count=50"
        try:
            payload = self._get(url).json()
        except Exception as error:
            logger.warning("Jobicy API skipped: %s", error)
            update_source_status("jobicy", "public_api", "error", 0, str(error))
            return []
        jobs: list[JobPosting] = []
        for item in payload.get("jobs", []):
            if not isinstance(item, dict):
                continue
            geo = str(item.get("jobGeo") or "Remote")
            if "remote" not in geo.casefold():
                geo = f"{geo} (Remote)"
            job = self._job(
                {
                    "title": item.get("jobTitle", ""),
                    "company": item.get("companyName", ""),
                    "location": geo,
                    "description": item.get("jobDescription") or item.get("jobExcerpt") or "",
                    "url": item.get("url", ""),
                    "publication_date": item.get("pubDate", ""),
                    "employment_type": ", ".join(item.get("jobType") or []) if isinstance(item.get("jobType"), list) else str(item.get("jobType") or "Full-time"),
                },
                "jobicy",
            )
            if job:
                jobs.append(job)
        update_source_status("jobicy", "public_api", "ok" if jobs else "empty", len(jobs))
        return jobs

    def fetch_new_jobs(self) -> list[JobPosting]:
        candidates: list[JobPosting] = []
        public_apis = self.config.get("public_apis") or {}
        if public_apis.get("remotive", False):
            candidates.extend(self._fetch_remotive())
        if public_apis.get("arbeitnow", True):
            candidates.extend(self._fetch_arbeitnow())
        if public_apis.get("himalayas", True):
            candidates.extend(self._fetch_himalayas())
        if public_apis.get("jobicy", True):
            candidates.extend(self._fetch_jobicy())
        for url in self.config["feeds"]:
            feed_jobs = self._rss(str(url))
            candidates.extend(feed_jobs)
            update_source_status(str(url), "rss", "ok" if feed_jobs else "empty", len(feed_jobs))
        for board in self.config["greenhouse_boards"]:
            board = str(board).strip()
            if board.startswith("http"):
                url, label = board, board
            else:
                label = board
                url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
            board_jobs = self._read_json_source(url, label)
            candidates.extend(board_jobs)
            update_source_status(label, "greenhouse", "ok" if board_jobs else "empty", len(board_jobs))
        for board in self.config["lever_boards"]:
            board = str(board).strip()
            if board.startswith("http"):
                url, label = board, board
            else:
                label = board
                url = f"https://api.lever.co/v0/postings/{board}?mode=json"
            board_jobs = self._read_json_source(url, label)
            candidates.extend(board_jobs)
            update_source_status(label, "lever", "ok" if board_jobs else "empty", len(board_jobs))
        for board in self.config.get("ashby_boards", []):
            board = str(board).strip()
            if board.startswith("http"):
                url, label = board, board
            else:
                label = board
                url = f"https://api.ashbyhq.com/posting-api/job-board/{board}"
            board_jobs = self._read_json_source(url, label)
            candidates.extend(board_jobs)
            update_source_status(label, "ashby", "ok" if board_jobs else "empty", len(board_jobs))

        fresh = []
        for job in candidates:
            if self._fresh(job) and self._matches_filters(job) and not is_seen(job):
                fresh.append(job)
        return fresh
