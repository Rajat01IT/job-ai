from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pymupdf
import pdfplumber
from docx import Document

from src.config import ROOT
from src.llm import request_json
from src.models import Education, Experience, Project, UserProfile

logger = logging.getLogger(__name__)
RESUME_PATH = ROOT / "data" / "resume.pdf"
PROFILE_PATH = ROOT / "data" / "profile.json"

PROFILE_PROMPT = """Extract a factual candidate profile from the resume text.
Return only JSON matching this shape:
{"name":"","summary":"","skills":[],"projects":[{"name":"","description":"","skills":[]}],
"experience":[{"title":"","company":"","dates":"","description":""}],
"education":[{"institution":"","degree":"","dates":"","details":""}],
"screening_answers":{}}
Do not infer or invent facts. Leave unknown fields empty and screening_answers empty unless
the resume explicitly contains a reliable answer."""


def parse_resume() -> UserProfile:
    return parse_resume_file(str(RESUME_PATH))


def _extract_pdf_links(path: Path) -> list[str]:
    links: list[str] = []
    try:
        with pymupdf.open(str(path)) as doc:
            for page in doc:
                for link in page.get_links():
                    uri = str(link.get("uri") or "").strip()
                    if uri and uri not in links:
                        links.append(uri)
    except Exception as error:
        logger.debug("Could not extract PDF hyperlinks from %s: %s", path, error)
    return links


def parse_resume_file(path: str | Path) -> UserProfile:
    resume_path = Path(path)
    if not resume_path.is_file():
        raise FileNotFoundError(
            f"Resume not found at {resume_path}. Upload a PDF or DOCX resume."
        )
    links: list[str] = []
    suffix = resume_path.suffix.casefold()
    if suffix == ".pdf":
        with pdfplumber.open(resume_path) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages).strip()
        links = _extract_pdf_links(resume_path)
    elif suffix == ".docx":
        document = Document(resume_path)
        text = "\n".join(
            paragraph.text for paragraph in document.paragraphs
            if paragraph.text.strip()
        ).strip()
        if not text:
            text = "\n".join(
                cell.text for table in document.tables for row in table.rows for cell in row.cells
            ).strip()
    else:
        raise ValueError("Resume format must be PDF or DOCX.")
    if not text:
        raise ValueError("No selectable text found in resume; provide a text-based PDF or DOCX.")
    fallback = _deterministic_profile(text, links=links)
    try:
        profile = UserProfile.model_validate(
            request_json(PROFILE_PROMPT, f"Resume text:\n{text[:40000]}")
        )
    except Exception as error:
        logger.warning("LLM resume parsing unavailable; using deterministic extraction: %s", error)
        profile = fallback
    profile = _merge_missing(profile, fallback)
    PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PROFILE_PATH.write_text(
        json.dumps(profile.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    logger.info("Parsed resume profile saved to %s", PROFILE_PATH)
    return profile


def load_profile() -> UserProfile:
    if not PROFILE_PATH.exists():
        return UserProfile()
    return UserProfile.model_validate_json(PROFILE_PATH.read_text(encoding="utf-8"))


def extract_resume_text(path: str | Path) -> str:
    resume_path = Path(path)
    suffix = resume_path.suffix.casefold()
    if suffix == ".pdf":
        with pdfplumber.open(resume_path) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages).strip()
    if suffix == ".docx":
        document = Document(resume_path)
        return "\n".join(
            paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()
        ).strip()
    raise ValueError("Resume format must be PDF or DOCX.")


def _extract_section(text: str, section_names: tuple[str, ...]) -> str:
    lines = text.splitlines()
    all_headers = {
        "professional summary", "summary", "profile", "objective",
        "technical skills", "skills", "experience", "work experience", "internships",
        "projects", "personal projects", "academic projects",
        "education", "certifications", "achievements", "awards",
    }
    capturing = False
    collected: list[str] = []
    for line in lines:
        stripped = line.strip()
        norm = stripped.casefold().rstrip(":")
        if norm in section_names:
            capturing = True
            continue
        if capturing and norm in all_headers:
            break
        if capturing:
            collected.append(stripped)
    return "\n".join(collected).strip()


def _deterministic_profile(text: str, links: list[str] | None = None) -> UserProfile:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    links = links or []
    email = next(
        (
            match.group(0)
            for line in lines
            if (match := re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", line))
        ),
        "",
    )
    if not email:
        for uri in links:
            if uri.casefold().startswith("mailto:"):
                email = uri.split(":", 1)[1].split("?", 1)[0].strip()
                break

    screening_answers: dict[str, str] = {}
    for uri in links:
        low = uri.casefold()
        if "linkedin.com" in low and "linkedin" not in screening_answers:
            screening_answers["linkedin"] = uri
        elif "github.com" in low and "github" not in screening_answers:
            screening_answers["github"] = uri

    phone_match = re.search(r"(?:\+?\d[\d\s().-]{8,}\d)", text)
    known_skills = [
        "Python", "JavaScript", "TypeScript", "Java", "C++", "C#", "SQL", "PostgreSQL",
        "MySQL", "MongoDB", "React", "Node.js", "Express.js", "FastAPI", "Django", "Flask",
        "Docker", "Kubernetes", "AWS", "Azure", "GCP", "Git", "GitHub", "Linux", "Pandas",
        "NumPy", "Matplotlib", "Seaborn", "Scikit-learn", "TensorFlow", "PyTorch",
        "Machine Learning", "Deep Learning", "NLP", "Transformers", "Data Analysis",
        "Data Analytics", "Power BI", "Tableau", "Excel", "REST APIs", "HTML", "CSS",
    ]
    lower = text.casefold()
    skills = [skill for skill in known_skills if skill.casefold() in lower]

    summary = _extract_section(text, ("professional summary", "summary", "profile", "objective"))

    education: list[Education] = []
    edu_block = _extract_section(text, ("education",))
    if edu_block:
        edu_lines = [l for l in edu_block.splitlines() if l and not l.startswith("–") and not l.startswith("-")]
        deg_line = next((l for l in edu_lines if re.search(r"(B\.?\s*Tech|Bachelor|B\.?E\.?|M\.?Tech|Master|Diploma)", l, re.I)), "")
        inst_line = edu_lines[0] if edu_lines and edu_lines[0] != deg_line else ""
        dates_line = next((l for l in edu_lines if re.search(r"\b20\d{2}\b", l)), "")
        if deg_line or inst_line:
            education.append(Education(institution=inst_line, degree=deg_line, dates=dates_line, details=""))
    if not education:
        education_pattern = re.compile(
            r"(B\.?\s*Tech|Bachelor|B\.?E\.?|M\.?Tech|Master|Diploma)",
            re.IGNORECASE,
        )
        for line in lines:
            if education_pattern.search(line):
                education.append(Education(institution="", degree=line[:160], dates="", details=""))
                if len(education) >= 4:
                    break

    experience: list[Experience] = []
    exp_block = _extract_section(text, ("experience", "work experience", "internships"))
    if exp_block:
        for line in exp_block.splitlines():
            if line and not line.startswith(("–", "-", "•")):
                experience.append(Experience(title=line[:160], company="", dates="", description=""))
                if len(experience) >= 6:
                    break

    projects: list[Project] = []
    proj_block = _extract_section(text, ("projects", "personal projects", "academic projects"))
    if proj_block:
        current_name = ""
        current_desc: list[str] = []
        for line in proj_block.splitlines():
            if "|" in line and not line.startswith(("–", "-", "•")):
                if current_name:
                    projects.append(Project(name=current_name[:120], description="\n".join(current_desc)[:800], skills=[]))
                current_name = line.split("|", 1)[0].strip()
                current_desc = [line]
            elif current_name:
                current_desc.append(line)
        if current_name:
            projects.append(Project(name=current_name[:120], description="\n".join(current_desc)[:800], skills=[]))

    cert_block = _extract_section(text, ("certifications",))
    certifications = [line for line in cert_block.splitlines() if line][:10] if cert_block else []

    ach_block = _extract_section(text, ("achievements", "awards"))
    achievements = [line for line in ach_block.splitlines() if line][:10] if ach_block else []

    name = lines[0][:120] if lines and len(lines[0]) < 120 else ""
    return UserProfile(
        name=name,
        summary=summary[:1000],
        email=email,
        phone=phone_match.group(0).strip() if phone_match else "",
        skills=skills,
        projects=projects,
        experience=experience,
        education=education,
        screening_answers=screening_answers,
        certifications=certifications,
        achievements=achievements,
    )


def _merge_missing(profile: UserProfile, fallback: UserProfile) -> UserProfile:
    profile.name = profile.name or fallback.name
    profile.summary = profile.summary or fallback.summary
    profile.email = profile.email or fallback.email
    profile.phone = profile.phone or fallback.phone
    profile.skills = list(dict.fromkeys(profile.skills or fallback.skills))
    if not profile.education:
        profile.education = fallback.education
    if not profile.experience:
        profile.experience = fallback.experience
    if not profile.projects:
        profile.projects = fallback.projects
    if not profile.certifications:
        profile.certifications = fallback.certifications
    if not profile.achievements:
        profile.achievements = fallback.achievements
    if fallback.screening_answers:
        merged = dict(fallback.screening_answers)
        merged.update({k: v for k, v in profile.screening_answers.items() if str(v).strip()})
        profile.screening_answers = merged
    return profile
