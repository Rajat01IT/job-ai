from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import BinaryIO

from docx import Document
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from src.config import ROOT
from src.models import JobPosting, UserProfile
from src.parser import parse_resume_file
from src.storage import add_resume_version

RESUME_DIR = ROOT / "data" / "resumes"
GENERATED_DIR = ROOT / "data" / "generated"


def save_upload(file_name: str, file: BinaryIO) -> dict[str, object]:
    suffix = Path(file_name).suffix.casefold()
    if suffix not in {".pdf", ".docx"}:
        raise ValueError("Only PDF and DOCX resumes are supported.")
    file.seek(0)
    content = file.read()
    if len(content) > 10 * 1024 * 1024:
        raise ValueError("Resume must be smaller than 10 MB.")
    digest = hashlib.sha256(content).hexdigest()
    RESUME_DIR.mkdir(parents=True, exist_ok=True)
    destination = RESUME_DIR / f"{digest[:16]}{suffix}"
    destination.write_bytes(content)
    profile = parse_resume_file(destination)
    version_id = add_resume_version(
        name=Path(file_name).stem,
        original_name=Path(file_name).name,
        stored_path=str(destination),
        digest=digest,
        profile=profile.model_dump(mode="json"),
        active=True,
    )
    return {
        "id": version_id,
        "name": Path(file_name).stem,
        "original_name": Path(file_name).name,
        "sha256": digest,
        "profile": profile.model_dump(mode="json"),
    }


def generate_tailored_materials(
    profile: UserProfile,
    job: JobPosting,
    company: str,
    role: str,
) -> dict[str, str]:
    skills = [skill for skill in profile.skills if skill.casefold() in (job.description + " " + " ".join(job.required_skills)).casefold()]
    skill_text = ", ".join(skills[:12]) or "analytical and software development"
    project_text = (
        profile.projects[0].name
        if profile.projects
        else "academic and personal projects"
    )
    cover_letter = (
        f"Dear {company} Hiring Team,\n\n"
        f"I am interested in the {role} position. My background includes experience with "
        f"{skill_text}, along with work on {project_text}. "
        f"I would welcome the opportunity to contribute to {company} and discuss how my "
        f"skills align with this role.\n\nSincerely,\n{profile.name or 'Candidate'}"
    )
    recruiter_message = (
        f"Hi {company} team, I am interested in the {role} role and would be glad to discuss "
        f"how my experience with {skill_text} aligns with the position."
    )
    introduction = (
        f"I am a {profile.summary or 'candidate'} with skills in {skill_text}. "
        f"My work includes {project_text}."
    )
    return {
        "cover_letter": cover_letter,
        "recruiter_message": recruiter_message,
        "introduction": introduction,
    }


def generate_resume_pdf(profile: UserProfile, job: JobPosting, output_name: str) -> str:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(character for character in output_name if character.isalnum() or character in "-_")[:80]
    path = GENERATED_DIR / f"{safe_name}.pdf"
    pdf = canvas.Canvas(str(path), pagesize=letter)
    width, height = letter
    y = height - 50
    pdf.setTitle(f"{profile.name or 'Candidate'} - {job.title}")
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(50, y, profile.name or "Candidate")
    y -= 24
    pdf.setFont("Helvetica", 10)
    pdf.drawString(50, y, " | ".join(value for value in (profile.email, profile.phone) if value))
    y -= 28
    sections = [
        ("Summary", profile.summary or "Candidate profile grounded in the uploaded resume."),
        ("Skills", ", ".join(profile.skills)),
        ("Education", "\n".join(
            f"{item.degree} - {item.institution} {item.dates}".strip()
            for item in profile.education
        )),
        ("Experience", "\n".join(
            f"{item.title} - {item.company} {item.dates}: {item.description}".strip()
            for item in profile.experience
        )),
        ("Projects", "\n".join(
            f"{item.name}: {item.description}" for item in profile.projects
        )),
    ]
    for heading, body in sections:
        pdf.setFont("Helvetica-Bold", 12)
        pdf.drawString(50, y, heading)
        y -= 17
        pdf.setFont("Helvetica", 9)
        for line in str(body).splitlines() or [""]:
            for chunk in (line[i:i + 95] for i in range(0, len(line), 95)):
                pdf.drawString(55, y, chunk)
                y -= 12
                if y < 55:
                    pdf.showPage()
                    y = height - 50
        y -= 10
    pdf.save()
    return str(path)


def generate_resume_docx(profile: UserProfile, job: JobPosting, output_name: str) -> str:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(character for character in output_name if character.isalnum() or character in "-_")[:80]
    path = GENERATED_DIR / f"{safe_name}.docx"
    document = Document()
    document.add_heading(profile.name or "Candidate", 0)
    contact = " | ".join(value for value in (profile.email, profile.phone) if value)
    if contact:
        document.add_paragraph(contact)
    if profile.summary:
        document.add_heading("Summary", 1)
        document.add_paragraph(profile.summary)
    if profile.skills:
        document.add_heading("Skills", 1)
        document.add_paragraph(", ".join(profile.skills))
    if profile.education:
        document.add_heading("Education", 1)
        for item in profile.education:
            document.add_paragraph(f"{item.degree} - {item.institution} {item.dates}".strip())
    if profile.experience:
        document.add_heading("Experience", 1)
        for item in profile.experience:
            document.add_paragraph(f"{item.title} - {item.company} {item.dates}: {item.description}".strip())
    if profile.projects:
        document.add_heading("Projects", 1)
        for item in profile.projects:
            document.add_paragraph(f"{item.name}: {item.description}")
    document.save(path)
    return str(path)
