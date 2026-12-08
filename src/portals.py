from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class PortalInfo:
    portal_type: str
    display_name: str
    automation_support: str  # "full_adapter", "assisted_fill", "assisted_only"
    auto_submit_permitted: bool
    requires_login: bool
    domains: tuple[str, ...]
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PORTAL_REGISTRY: tuple[PortalInfo, ...] = (
    PortalInfo(
        portal_type="greenhouse",
        display_name="Greenhouse ATS",
        automation_support="full_adapter",
        auto_submit_permitted=True,
        requires_login=False,
        domains=("boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io"),
        notes="Publicly hosted employer application forms. Supports full autofill, resume/cover letter upload, validation, and confirmation detection. Pauses automatically on reCAPTCHA/hCaptcha, email verification codes, or unmapped required questions.",
    ),
    PortalInfo(
        portal_type="lever",
        display_name="Lever ATS",
        automation_support="full_adapter",
        auto_submit_permitted=True,
        requires_login=False,
        domains=("jobs.lever.co", "jobs.eu.lever.co"),
        notes="Publicly hosted /apply forms. Supports full autofill, resume upload, cover note, custom cards, validation, and confirmation detection. Pauses automatically on hCaptcha or unmapped required questions.",
    ),
    PortalInfo(
        portal_type="ashby",
        display_name="Ashby ATS",
        automation_support="full_adapter",
        auto_submit_permitted=True,
        requires_login=False,
        domains=("jobs.ashbyhq.com",),
        notes="Public React application forms with accessible labels. Supports autofill, resume upload, validation, and confirmation detection. Pauses on Cloudflare Turnstile/reCAPTCHA or custom required fields.",
    ),
    PortalInfo(
        portal_type="generic",
        display_name="Company Career Form / Generic HTML",
        automation_support="assisted_fill",
        auto_submit_permitted=False,
        requires_login=False,
        domains=(),
        notes="Uses accessible-label form detection to autofill verified fields and upload resume in Assisted Apply. Auto-submit is blocked unless explicitly enabled for generic forms or a verified test portal.",
    ),
    PortalInfo(
        portal_type="linkedin",
        display_name="LinkedIn Easy Apply",
        automation_support="assisted_only",
        auto_submit_permitted=False,
        requires_login=True,
        domains=("linkedin.com", "www.linkedin.com"),
        notes="Automated submission is disabled due to platform Terms of Service and anti-bot protections. Use user-authenticated browser sessions or open listing manually.",
    ),
    PortalInfo(
        portal_type="indeed",
        display_name="Indeed",
        automation_support="assisted_only",
        auto_submit_permitted=False,
        requires_login=True,
        domains=("indeed.com", "in.indeed.com", "www.indeed.com"),
        notes="Protected by Cloudflare/anti-bot checks and account login. Assisted/manual review only; never bypasses verification.",
    ),
    PortalInfo(
        portal_type="naukri",
        display_name="Naukri.com",
        automation_support="assisted_only",
        auto_submit_permitted=False,
        requires_login=True,
        domains=("naukri.com", "www.naukri.com"),
        notes="Requires authenticated job-seeker session and OTP/CAPTCHA checks. Assisted/manual review only.",
    ),
    PortalInfo(
        portal_type="wellfound",
        display_name="Wellfound (AngelList)",
        automation_support="assisted_only",
        auto_submit_permitted=False,
        requires_login=True,
        domains=("wellfound.com", "angel.co"),
        notes="Requires user account login and protected APIs. Assisted/manual review only.",
    ),
    PortalInfo(
        portal_type="internshala",
        display_name="Internshala",
        automation_support="assisted_only",
        auto_submit_permitted=False,
        requires_login=True,
        domains=("internshala.com", "www.internshala.com"),
        notes="Requires student account login and platform-specific screening flow. Assisted/manual review only.",
    ),
)


def classify_portal(url: str) -> PortalInfo:
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower().split(":", 1)[0]
    path = parsed.path.lower()

    for portal in PORTAL_REGISTRY:
        if portal.domains and any(host == d or host.endswith(f".{d}") for d in portal.domains):
            return portal

    # Heuristic match for self-hosted / white-labeled or local mock ATS URLs
    if "greenhouse" in host or "/greenhouse/" in path:
        return PORTAL_REGISTRY[0]
    if "lever" in host or "/lever/" in path:
        return PORTAL_REGISTRY[1]
    if "ashby" in host or "/ashby/" in path:
        return PORTAL_REGISTRY[2]

    return PORTAL_REGISTRY[3]  # generic


def list_supported_portals() -> list[dict[str, Any]]:
    return [portal.to_dict() for portal in PORTAL_REGISTRY]
