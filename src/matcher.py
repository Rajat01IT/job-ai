from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass

from src.llm import request_json
from src.models import JobPosting, MatchResult, UserProfile

MATCH_PROMPT = """Assess the job only against the supplied candidate profile (B.Tech IT fresher, 0-1 years experience, no full-time professional experience). Return JSON with:
fit_score (integer 0-100), matched_skills (string array), missing_skills (string array),
reasoning (brief factual explanation), cover_note (short tailored draft), and screening_answers
(object of question to answer). Do not invent experience, credentials, work authorization, or
personal facts. Reuse a profile screening answer only when it directly answers the question;
otherwise leave it unanswered (empty string). The cover note must be truthful and editable."""

KNOWN_TECH_SKILLS: tuple[str, ...] = (
    "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "Go", "Rust", "Ruby", "PHP",
    "SQL", "PostgreSQL", "MySQL", "SQLite", "MongoDB", "Redis", "Oracle",
    "React", "React.js", "Next.js", "Angular", "Vue", "Node.js", "Express.js",
    "FastAPI", "Django", "Flask", "Spring Boot", "GraphQL", "REST APIs", "REST",
    "HTML", "CSS", "Tailwind", "Bootstrap",
    "Docker", "Kubernetes", "AWS", "Azure", "GCP", "Terraform", "CI/CD", "Linux", "Git", "GitHub",
    "Pandas", "NumPy", "Matplotlib", "Seaborn", "Scikit-learn", "TensorFlow", "PyTorch",
    "Keras", "XGBoost", "LightGBM", "Machine Learning", "Deep Learning", "NLP",
    "Natural Language Processing", "Transformers", "LLM", "Generative AI", "RAG", "LangChain",
    "Computer Vision", "Data Analysis", "Data Analytics", "Data Science", "ETL", "Spark",
    "Airflow", "Power BI", "Tableau", "Excel", "Statistics", "Feature Engineering",
    "Microservices", "Kafka", "RabbitMQ", "Playwright", "Selenium", "Pytest",
)

_FRESHER_EXPLICIT_RE = re.compile(
    r"\b(?:fresher|freshers|fresh\s+graduate|fresh\s+graduates|new\s+grad|new\s+graduate|"
    r"campus\s+hire|university\s+grad|graduate\s+engineer\s+trainee|entry[\s-]+level|"
    r"0\s*(?:-|–|to)\s*1\s+years?|no\s+prior\s+experience)\b",
    re.IGNORECASE,
)

_PRIORITIZED_FRESHER_TITLE_RE = re.compile(
    r"\b(?:graduate\s+engineer\s+trainee|associate\s+(?:software|python|data|ml|ai)?\s*(?:engineer|developer|analyst|scientist)?|"
    r"junior\s+(?:software|python|data|ml|ai)?\s*(?:engineer|developer|analyst|scientist)?|"
    r"jr\.?\s+(?:software|python|data|ml|ai)|"
    r"software\s+(?:development\s+)?engineer\s*(?:i\b|1\b)|"
    r"sde[\s-]*(?:i\b|1\b)|entry[\s-]+level|trainee|fresher|new\s+grad|intern\b|internship)\b",
    re.IGNORECASE,
)

_SENIOR_TITLE_RE = re.compile(
    r"(?:\b(?:senior|sr\.?|staff|principal|lead|tech\s+lead|team\s+lead|architect|"
    r"manager|engineering\s+manager|director|vp|vice\s+president|head\s+of|chief)\b|"
    r"\b(?:sde[\s-]*(?:2|3|ii|iii)|software\s+(?:development\s+)?engineer\s*(?:2|3|4|ii|iii|iv)|"
    r"(?:engineer|developer|scientist|analyst)\s*(?:2|3|4|ii|iii|iv)|p2|p3|p4|l4|l5|l6)\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FresherEligibility:
    eligible: bool
    is_prioritized_fresher: bool
    extracted_experience: str
    reason: str


def _clean_text(raw: str) -> str:
    unescaped = html.unescape(raw or "")
    no_style = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", unescaped, flags=re.IGNORECASE | re.DOTALL)
    no_tags = re.sub(r"<[^>]+>", " ", no_style)
    return re.sub(r"\s+", " ", no_tags).strip()


def assess_fresher_eligibility(job: JobPosting) -> FresherEligibility:
    """
    Strictly evaluate whether a posting is eligible for a B.Tech IT fresher (0-1 years,
    no full-time experience), checking both title seniority and description experience clauses.
    """
    title = job.title.strip()
    clean_desc = _clean_text(job.description)
    combined_text = f"{title} {job.experience_requirements} {clean_desc}"
    explicit_fresher = bool(_FRESHER_EXPLICIT_RE.search(combined_text))
    prioritized_title = bool(_PRIORITIZED_FRESHER_TITLE_RE.search(title))

    # 1. Check title seniority (Senior, Staff, Principal, Manager, Lead, SDE 2/3, etc.)
    senior_match = _SENIOR_TITLE_RE.search(title)
    if senior_match and not explicit_fresher:
        return FresherEligibility(
            eligible=False,
            is_prioritized_fresher=False,
            extracted_experience=senior_match.group(0),
            reason=f"Senior/mid-level role title ('{senior_match.group(0)}') not suitable for freshers.",
        )

    # 2. Check explicit years-of-experience requirements in experience_requirements + description
    exp_text = f"{job.experience_requirements} {clean_desc}"
    # Range patterns like "2-5 years", "3 to 6 years", "1-3 years", "0-1 years"
    range_matches = list(
        re.finditer(
            r"\b(\d{1,2})\s*(?:-|–|to)\s*(\d{1,2})\s*\+?\s*years?\b(?:\s+of)?(?:\s+[a-z0-9/+&-]+){0,4}",
            exp_text,
            re.IGNORECASE,
        )
    )
    for m in range_matches:
        low, high = int(m.group(1)), int(m.group(2))
        snippet = m.group(0).strip()
        if low >= 20 or high >= 20 or high < low:
            continue
        context_window = exp_text[max(0, m.start() - 40) : min(len(exp_text), m.end() + 40)].casefold()
        if not any(w in context_window for w in ("experience", "exp", "background", "work", "industry", "relevant", "require", "minimum", "years")):
            continue
        if low >= 2 and not explicit_fresher:
            return FresherEligibility(
                eligible=False,
                is_prioritized_fresher=False,
                extracted_experience=snippet,
                reason=f"Requires {low}-{high} years of experience (fresher profile: 0-1 years).",
            )
        if low == 1 and high >= 3 and not explicit_fresher:
            return FresherEligibility(
                eligible=False,
                is_prioritized_fresher=False,
                extracted_experience=snippet,
                reason=f"Requires {low}-{high} years of experience (no full-time experience).",
            )

    # Single-value patterns like "2+ years of experience", "minimum 3 years", "at least 2 years", "3 years experience"
    single_patterns = (
        r"\b(?:minimum|min\.?|at\s+least|requires?|with)\s+(?:of\s+)?(\d{1,2})\s*\+?\s*years?\s+(?:of\s+)?(?:[a-z0-9/+&-]+\s+){0,3}?(?:experience|exp)\b",
        r"\b(\d{1,2})\s*\+\s*years?\s+(?:of\s+)?(?:[a-z0-9/+&-]+\s+){0,4}?(?:experience|exp|working|development|engineering|industry)\b",
        r"\b(\d{1,2})\s+years?\s+(?:of\s+)?(?:relevant|professional|industry|full[- ]time|hands[- ]on|software|production|work)\s+experience\b",
        r"(?:experience\s*[:\-]\s*)(\d{1,2})\s*\+?\s*years?\b",
    )
    for pat in single_patterns:
        for m in re.finditer(pat, exp_text, re.IGNORECASE):
            years = int(m.group(1))
            if years >= 20:
                continue
            snippet = m.group(0).strip()
            if years >= 2 and not explicit_fresher:
                return FresherEligibility(
                    eligible=False,
                    is_prioritized_fresher=False,
                    extracted_experience=snippet,
                    reason=f"Requires {years}+ years of experience (fresher profile: 0-1 years).",
                )
            if years == 1 and "+" in snippet and not explicit_fresher:
                return FresherEligibility(
                    eligible=False,
                    is_prioritized_fresher=False,
                    extracted_experience=snippet,
                    reason="Requires 1+ years of full-time experience.",
                )

    is_prioritized = prioritized_title or explicit_fresher
    return FresherEligibility(
        eligible=True,
        is_prioritized_fresher=is_prioritized,
        extracted_experience="0-1 years / Entry-level" if is_prioritized else "Unspecified",
        reason="Eligible for entry-level / 0-1 years fresher profile." if is_prioritized else "No 2+ year experience requirement found.",
    )


def score_job(job: JobPosting, profile: UserProfile) -> MatchResult:
    eligibility = assess_fresher_eligibility(job)
    fallback = deterministic_match(job, profile, eligibility=eligibility)
    if not eligibility.eligible:
        return fallback
    try:
        result = request_json(
            MATCH_PROMPT,
            "Candidate profile:\n"
            + json.dumps(profile.model_dump(mode="json"), ensure_ascii=False)
            + "\n\nJob:\n"
            + json.dumps(job.model_dump(mode="json"), ensure_ascii=False),
        )
        validated = MatchResult.model_validate(result)
        if validated.reasoning:
            if eligibility.is_prioritized_fresher and validated.fit_score < 95:
                validated.fit_score = min(100, validated.fit_score + 5)
            return validated
    except Exception:
        pass
    return fallback


def _tokens(value: str) -> set[str]:
    return {token.casefold() for token in re.findall(r"[a-z0-9+#.]+", value.casefold()) if len(token) > 1}


def _skill_in_text(skill: str, clean_lower: str, text_tokens: set[str]) -> bool:
    s_low = skill.strip().casefold()
    if not s_low:
        return False
    if " " in s_low or "." in s_low or "/" in s_low or "+" in s_low or "#" in s_low:
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(s_low)}(?![a-z0-9])", clean_lower))
    return s_low in text_tokens


def deterministic_match(
    job: JobPosting,
    profile: UserProfile,
    *,
    eligibility: FresherEligibility | None = None,
) -> MatchResult:
    eligibility = eligibility or assess_fresher_eligibility(job)

    profile_skill_names: dict[str, str] = {}
    for skill in profile.skills:
        cleaned = skill.strip()
        if cleaned:
            profile_skill_names[cleaned.casefold()] = cleaned
            if cleaned.casefold() == "react.js":
                profile_skill_names.setdefault("react", cleaned)
            elif cleaned.casefold() == "react":
                profile_skill_names.setdefault("react.js", cleaned)
            elif cleaned.casefold() == "data analytics":
                profile_skill_names.setdefault("data analysis", cleaned)

    clean_desc = _clean_text(job.description)
    clean_job_text = f"{job.title} {clean_desc} {' '.join(job.required_skills)}"
    clean_lower = clean_job_text.casefold()
    text_tokens = _tokens(clean_lower)

    extracted_job_skills: dict[str, str] = {}
    for raw_req in job.required_skills:
        item = raw_req.strip()
        if item and len(item) <= 40:
            extracted_job_skills[item.casefold()] = item
    for vocab in KNOWN_TECH_SKILLS:
        if _skill_in_text(vocab, clean_lower, text_tokens):
            extracted_job_skills.setdefault(vocab.casefold(), vocab)
    for prof_key, prof_display in profile_skill_names.items():
        if _skill_in_text(prof_key, clean_lower, text_tokens):
            extracted_job_skills.setdefault(prof_key, prof_display)

    matched: list[str] = []
    missing: list[str] = []
    for req_key, req_display in sorted(extracted_job_skills.items()):
        if req_key in profile_skill_names:
            matched.append(profile_skill_names[req_key])
        else:
            missing.append(req_display)
    matched = sorted(set(matched))
    missing = sorted(set(missing))

    if extracted_job_skills:
        coverage = len(matched) / max(min(len(extracted_job_skills), 8), 1)
        skill_score = min(100, round(100 * coverage))
    else:
        skill_score = 70 if profile.skills else 40

    education_text = " ".join(
        f"{item.degree} {item.institution} {item.details}" for item in profile.education
    ).casefold()
    education_score = 100 if ("b.tech" in education_text or "bachelor" in education_text or "information technology" in education_text) else 70

    if not eligibility.eligible:
        experience_score = 0
    elif eligibility.is_prioritized_fresher:
        experience_score = 100
    else:
        experience_score = 75

    title_tokens = _tokens(job.title) - {"remote", "full", "time", "part", "with", "for", "and", "the", "m/w/d", "f/m/d", "m/f/d"}
    profile_title_tokens = _tokens(
        " ".join(item.title for item in profile.experience)
        + " "
        + " ".join(profile.skills)
        + " "
        + (profile.summary or "")
        + " software developer engineer python data analyst scientist ai ml associate junior graduate trainee"
    )
    title_overlap = len(title_tokens.intersection(profile_title_tokens))
    title_score = min(100, round(100 * title_overlap / max(min(len(title_tokens), 4), 1))) if title_tokens else 60
    if not eligibility.eligible:
        title_score = min(title_score, 20)

    relevant_projects = [
        project.name for project in profile.projects
        if any(token in (project.name + " " + project.description + " " + " ".join(project.skills)).casefold() for token in title_tokens)
        or any(m.casefold() in (project.name + " " + project.description + " " + " ".join(project.skills)).casefold() for m in matched)
    ]
    project_score = 100 if len(relevant_projects) >= 2 else (85 if relevant_projects else (65 if profile.projects else 40))

    preferred_locations = {"jaipur", "gurgaon", "gurugram", "delhi", "ncr", "remote", "india", "anywhere"}
    location_text = (job.location + " " + job.work_mode).casefold()
    location_score = 100 if any(location in location_text for location in preferred_locations) else 65

    employment_text = job.employment_type.casefold()
    employment_score = 100 if any(k in employment_text for k in ("", "full", "intern")) or not employment_text else 80

    weighted = round(
        skill_score * 0.35
        + education_score * 0.15
        + experience_score * 0.15
        + title_score * 0.15
        + project_score * 0.10
        + location_score * 0.05
        + employment_score * 0.05
    )
    if eligibility.is_prioritized_fresher:
        weighted = min(100, weighted + 8)
    if not eligibility.eligible:
        # Strict experience gate: heavily penalize ineligible senior/experienced postings
        weighted = min(weighted, 25)
        reasons = f"Rejected due to experience: {eligibility.reason}"
    else:
        prefix = "Prioritized fresher/entry-level match. " if eligibility.is_prioritized_fresher else ""
        reasons = (
            f"{prefix}Matched {len(matched)} technical skills ({', '.join(matched[:6])}); "
            f"{len(relevant_projects)} relevant project(s)."
            if matched
            else f"{prefix}Limited direct technical skill overlap detected."
        )

    return MatchResult(
        fit_score=max(0, min(100, weighted)),
        matched_skills=matched,
        missing_skills=missing[:15],
        reasoning=reasons,
        cover_note=(
            f"I am interested in the {job.title} role at {job.company}. "
            f"My resume reflects relevant skills including {', '.join(matched[:8]) or 'Python and software engineering'}."
        ),
        screening_answers={},
        skill_score=skill_score,
        education_score=education_score,
        experience_score=experience_score,
        title_score=title_score,
        project_score=project_score,
        location_score=location_score,
        employment_score=employment_score,
        relevant_projects=relevant_projects,
    )
