from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from src.config import ROOT
from src.models import UserProfile
from src.portals import classify_portal

logger = logging.getLogger(__name__)
GENERATED_DIR = ROOT / "data" / "generated"


@dataclass
class FormField:
    dom_id: str
    name: str
    label: str
    field_type: str  # text, email, tel, url, textarea, select, checkbox, radio, file, number
    required: bool
    placeholder: str = ""
    aria_label: str = ""
    current_value: str = ""
    options: list[str] = field(default_factory=list)
    selector: str = ""


@dataclass
class FormBlocker:
    kind: str  # captcha, otp_mfa, login_wall, consent_required, no_form
    detail: str


@dataclass
class DetectedForm:
    portal_type: str
    url: str
    fields: list[FormField] = field(default_factory=list)
    has_submit_button: bool = False
    submit_selector: str = ""
    blockers: list[FormBlocker] = field(default_factory=list)


@dataclass
class FillReport:
    filled_fields: dict[str, str] = field(default_factory=dict)
    uploaded_files: dict[str, str] = field(default_factory=dict)
    missing_required_fields: list[str] = field(default_factory=list)
    unmapped_questions: list[str] = field(default_factory=list)
    validation_errors: list[str] = field(default_factory=list)
    blockers: list[FormBlocker] = field(default_factory=list)
    ready_to_submit: bool = False


@dataclass
class SubmissionResult:
    submitted: bool = False
    confirmed: bool = False
    status: str = "Pending Review"
    confirmation_text: str = ""
    confirmation_id: str = ""
    final_url: str = ""
    screenshot_path: str = ""
    missing_fields: list[str] = field(default_factory=list)
    pause_reason: str = ""
    error: str = ""
    execution_logs: list[dict[str, str]] = field(default_factory=list)


def ensure_cover_letter_pdf(cover_letter_text: str, output_name: str) -> str:
    GENERATED_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in output_name if ch.isalnum() or ch in "-_")[:70] or "cover_letter"
    path = GENERATED_DIR / f"{safe}_cover_letter.pdf"
    pdf = canvas.Canvas(str(path), pagesize=letter)
    width, height = letter
    y = height - 60
    pdf.setTitle("Cover Letter")
    pdf.setFont("Helvetica", 11)
    for line in (cover_letter_text or "").splitlines() or [""]:
        chunks = [line[i : i + 90] for i in range(0, len(line), 90)] or [""]
        for chunk in chunks:
            pdf.drawString(55, y, chunk)
            y -= 16
            if y < 55:
                pdf.showPage()
                pdf.setFont("Helvetica", 11)
                y = height - 60
    pdf.save()
    return str(path)


_DOM_SCAN_JS = """
() => {
  const blockers = [];
  const bodyText = (document.body ? document.body.innerText : '').toLowerCase();

  // Detect CAPTCHA / Turnstile / hCaptcha / reCAPTCHA widgets
  const captchaSelectors = [
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    'iframe[src*="challenges.cloudflare.com"]',
    '.g-recaptcha',
    '.h-captcha',
    '.cf-turnstile',
    '[data-sitekey]',
    '#captcha',
    '[name*="captcha" i]'
  ];
  for (const sel of captchaSelectors) {
    const el = document.querySelector(sel);
    if (el) {
      const style = window.getComputedStyle(el);
      if (style.display !== 'none' && style.visibility !== 'hidden') {
        blockers.push({ kind: 'captcha', detail: `Detected verification widget (${sel})` });
        break;
      }
    }
  }

  // Detect OTP / MFA challenge
  const otpPattern = /(one-time password|enter otp|verification code|two-factor|2fa|mfa|authenticator code)/i;
  const otpInput = document.querySelector('input[name*="otp" i], input[id*="otp" i], input[autocomplete="one-time-code"], input[name*="mfa" i], input[name*="2fa" i]');
  if (otpInput || otpPattern.test(bodyText)) {
    blockers.push({ kind: 'otp_mfa', detail: 'Detected OTP or multi-factor verification prompt' });
  }

  // Detect login wall (password field without application form fields)
  const passwordInputs = Array.from(document.querySelectorAll('input[type="password"]')).filter(el => {
    const st = window.getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden';
  });
  const fileInputs = document.querySelectorAll('input[type="file"]');
  if (passwordInputs.length > 0 && fileInputs.length === 0) {
    blockers.push({ kind: 'login_wall', detail: 'Portal requires user sign-in before accessing the application form' });
  }

  const form = document.querySelector('form#application_form, form.application-form, form[action*="apply"], form') || document.body;
  const controls = Array.from(form.querySelectorAll('input, textarea, select'));
  const fields = [];
  let idx = 0;

  function resolveLabel(el) {
    const parts = [];
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl) parts.push(lbl.innerText.trim());
    }
    const parentLabel = el.closest('label');
    if (parentLabel) parts.push(parentLabel.innerText.trim());
    const ariaLabel = el.getAttribute('aria-label');
    if (ariaLabel) parts.push(ariaLabel.trim());
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      for (const lid of labelledBy.split(/\\s+/)) {
        const ref = document.getElementById(lid);
        if (ref) parts.push(ref.innerText.trim());
      }
    }
    const container = el.closest('.field, .application-field, .custom-question, .form-group, .question, div');
    if (parts.length === 0 && container) {
      const lblEl = container.querySelector('label, .application-label, .field-label, legend, .question-label');
      if (lblEl) parts.push(lblEl.innerText.trim());
    }
    return parts.find(p => p.length > 0) || el.getAttribute('placeholder') || el.getAttribute('name') || el.id || '';
  }

  for (const el of controls) {
    const tag = el.tagName.toLowerCase();
    const type = tag === 'select' ? 'select' : (tag === 'textarea' ? 'textarea' : (el.getAttribute('type') || 'text').toLowerCase());
    if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') continue;

    const label = resolveLabel(el).replace(/\\s+/g, ' ').trim();
    const name = el.getAttribute('name') || '';
    const domId = el.id || '';
    const req = el.hasAttribute('required') || el.getAttribute('aria-required') === 'true' || label.includes('*');

    let selector = '';
    if (domId) selector = `#${CSS.escape(domId)}`;
    else if (name) selector = `${tag}[name="${name.replace(/"/g, '\\"')}"]`;
    else selector = `${tag}:nth-of-type(${idx + 1})`;
    idx += 1;

    let options = [];
    if (tag === 'select') {
      options = Array.from(el.options).map(o => o.text.trim() || o.value.trim()).filter(Boolean);
    }

    let currentValue = '';
    if (type === 'checkbox' || type === 'radio') {
      currentValue = el.checked ? (el.value || 'true') : '';
    } else if (type === 'file') {
      currentValue = el.files && el.files.length > 0 ? el.files[0].name : '';
    } else {
      currentValue = el.value || '';
    }

    fields.push({
      dom_id: domId,
      name,
      label,
      field_type: type,
      required: req,
      placeholder: el.getAttribute('placeholder') || '',
      aria_label: el.getAttribute('aria-label') || '',
      current_value: currentValue,
      options,
      selector,
    });
  }

  const submitBtn = form.querySelector('button[type="submit"], input[type="submit"], button#submit_app, button.postings-btn-submit, button[data-qa="btn-submit"]');
  let submitSelector = '';
  if (submitBtn) {
    if (submitBtn.id) submitSelector = `#${CSS.escape(submitBtn.id)}`;
    else if (submitBtn.getAttribute('name')) submitSelector = `button[name="${submitBtn.getAttribute('name')}"]`;
    else submitSelector = 'button[type="submit"], input[type="submit"]';
  } else {
    const anyBtn = Array.from(form.querySelectorAll('button')).find(b => /submit|apply/i.test(b.innerText));
    if (anyBtn) submitSelector = 'button';
  }

  return {
    fields,
    has_submit_button: Boolean(submitBtn || submitSelector),
    submit_selector: submitSelector,
    blockers,
  };
}
"""


_VALIDATION_JS = """
() => {
  const errors = [];
  const form = document.querySelector('form#application_form, form.application-form, form[action*="apply"], form');
  if (form) {
    const controls = Array.from(form.querySelectorAll('input, textarea, select'));
    for (const el of controls) {
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      if (!el.checkValidity()) {
        errors.push(`${el.getAttribute('name') || el.id || 'field'}: ${el.validationMessage || 'invalid value'}`);
      }
    }
  }
  const errorEls = document.querySelectorAll('[aria-invalid="true"], .field-error, .error-message, .invalid-feedback, [role="alert"]');
  for (const el of errorEls) {
    const st = window.getComputedStyle(el);
    if (st.display !== 'none' && st.visibility !== 'hidden') {
      const txt = (el.innerText || '').trim();
      if (txt) errors.push(txt);
    }
  }
  return errors;
}
"""


def _split_name(full_name: str) -> tuple[str, str]:
    parts = [p for p in full_name.strip().split() if p]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _normalize_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _lookup_answer(label: str, name: str, answers: dict[str, Any]) -> str:
    candidates = [_normalize_key(label), _normalize_key(name)]
    for ans_key, ans_val in answers.items():
        val_str = str(ans_val or "").strip()
        if not val_str or val_str.upper() == "REQUIRES USER INPUT":
            continue
        norm_ans = _normalize_key(str(ans_key))
        if not norm_ans:
            continue
        if any(c == norm_ans or norm_ans in c or c in norm_ans for c in candidates if c):
            return val_str
    return ""


class BaseATSAdapter:
    portal_type: str = "generic"

    def matches(self, url: str) -> bool:
        return True

    def detect_form(self, page: Any) -> DetectedForm:
        raw = page.evaluate(_DOM_SCAN_JS)
        fields = [FormField(**item) for item in raw.get("fields", [])]
        blockers = [FormBlocker(**b) for b in raw.get("blockers", [])]
        if not fields and not any(b.kind == "login_wall" for b in blockers):
            blockers.append(FormBlocker("no_form", "No application form controls detected on this page"))
        return DetectedForm(
            portal_type=self.portal_type,
            url=str(page.url),
            fields=fields,
            has_submit_button=bool(raw.get("has_submit_button")),
            submit_selector=str(raw.get("submit_selector") or ""),
            blockers=blockers,
        )

    def _resolve_verified_value(
        self,
        field: FormField,
        profile: UserProfile,
        answers: dict[str, Any],
        cover_letter: str,
    ) -> tuple[str | None, bool]:
        """
        Return (value, is_consent_field).
        Only returns verified profile data or explicit user answers; never invents facts.
        """
        key = _normalize_key(f"{field.label} {field.name} {field.placeholder} {field.aria_label}")
        first_name, last_name = _split_name(profile.name)

        if field.field_type == "checkbox":
            if any(word in key for word in ("consent", "agree", "privacy", "terms", "acknowledge", "authorize")):
                explicit = _lookup_answer(field.label, field.name, answers)
                if explicit.casefold() in {"yes", "true", "1", "agree", "checked"}:
                    return "true", True
                return None, True
            explicit = _lookup_answer(field.label, field.name, answers)
            return (explicit or None), False

        if any(tok in key for tok in ("first name", "firstname", "given name")):
            return (first_name or None), False
        if any(tok in key for tok in ("last name", "lastname", "family name", "surname")):
            return (last_name or None), False
        if re.search(r"\b(full name|your name|candidate name)\b", key) or _normalize_key(field.label) == "name" or field.name in {"name", "_systemfield_name"}:
            return (profile.name.strip() or None), False
        if "email" in key or field.field_type == "email":
            return (profile.email.strip() or None), False
        if any(tok in key for tok in ("phone", "mobile", "contact number", "telephone")) or field.field_type == "tel":
            return (profile.phone.strip() or None), False
        if "linkedin" in key:
            val = profile.screening_answers.get("linkedin", "") or _lookup_answer(field.label, field.name, answers)
            return (val.strip() or None), False
        if "github" in key:
            val = profile.screening_answers.get("github", "") or _lookup_answer(field.label, field.name, answers)
            return (val.strip() or None), False
        if any(tok in key for tok in ("portfolio", "website", "personal url")):
            val = profile.screening_answers.get("portfolio", "") or _lookup_answer(field.label, field.name, answers)
            return (val.strip() or None), False
        if any(tok in key for tok in ("current location", "city", "location")) and "relocat" not in key:
            val = profile.screening_answers.get("location", "") or _lookup_answer(field.label, field.name, answers)
            return (val.strip() or None), False
        if any(tok in key for tok in ("current company", "current org", "organization", "org")):
            if profile.experience:
                return (profile.experience[0].company.strip() or None), False
            explicit = _lookup_answer(field.label, field.name, answers)
            return (explicit or None), False
        if any(tok in key for tok in ("cover letter", "cover note", "additional information", "comments")):
            return (cover_letter.strip() or None), False
        if any(tok in key for tok in ("education", "degree", "qualification")):
            if profile.education:
                deg = f"{profile.education[0].degree} {profile.education[0].institution}".strip()
                return (deg or None), False
        if any(tok in key for tok in ("skills", "technical skills")):
            if profile.skills:
                return ", ".join(profile.skills[:15]), False

        # Fallback to explicit verified screening answers ONLY
        merged_answers = dict(profile.screening_answers)
        merged_answers.update(answers)
        explicit = _lookup_answer(field.label, field.name, merged_answers)
        return (explicit or None), False

    def fill_form(
        self,
        page: Any,
        detected: DetectedForm,
        profile: UserProfile,
        *,
        resume_path: str,
        cover_letter: str,
        cover_letter_path: str = "",
        answers: dict[str, Any] | None = None,
    ) -> FillReport:
        report = FillReport(blockers=list(detected.blockers))
        ans = answers or {}

        for field in detected.fields:
            locator = self._locate_field(page, field)
            if locator is None:
                if field.required:
                    report.missing_required_fields.append(field.label or field.name or field.selector)
                continue

            if field.field_type == "file":
                key = _normalize_key(f"{field.label} {field.name}")
                is_cover = "cover" in key
                target_file = cover_letter_path if is_cover else resume_path
                if target_file and Path(target_file).is_file():
                    locator.set_input_files(str(Path(target_file).resolve()))
                    report.uploaded_files[field.label or field.name or "file"] = target_file
                elif field.required:
                    report.missing_required_fields.append(field.label or field.name or "file_upload")
                continue

            value, is_consent = self._resolve_verified_value(field, profile, ans, cover_letter)
            if is_consent and field.required and value is None:
                report.blockers.append(
                    FormBlocker("consent_required", f"Required consent checkbox must be reviewed by user: {field.label}")
                )
                report.missing_required_fields.append(field.label or field.name)
                continue

            if value is None:
                if field.required and not field.current_value:
                    label_name = field.label or field.name or field.selector
                    report.missing_required_fields.append(label_name)
                    report.unmapped_questions.append(label_name)
                continue

            if field.field_type == "select":
                matched_opt = next(
                    (opt for opt in field.options if value.casefold() in opt.casefold() or opt.casefold() in value.casefold()),
                    None,
                )
                if matched_opt:
                    locator.select_option(label=matched_opt)
                    report.filled_fields[field.label or field.name] = matched_opt
                elif field.required:
                    report.missing_required_fields.append(field.label or field.name)
            elif field.field_type == "checkbox":
                if value.casefold() in {"true", "yes", "1", "checked"}:
                    locator.check()
                    report.filled_fields[field.label or field.name] = "checked"
            elif field.field_type == "radio":
                locator.check()
                report.filled_fields[field.label or field.name] = value
            else:
                locator.fill(value)
                report.filled_fields[field.label or field.name] = value

        report.validation_errors = self.validate_before_submit(page, detected, report)
        report.ready_to_submit = (
            not report.blockers
            and not report.missing_required_fields
            and not report.validation_errors
            and detected.has_submit_button
        )
        return report

    def _locate_field(self, page: Any, field: FormField) -> Any | None:
        # Accessible selectors first: label, aria-label, placeholder, then DOM selector
        if field.label:
            clean_label = field.label.replace("*", "").strip()
            if clean_label:
                loc = page.get_by_label(clean_label, exact=False)
                if loc.count() == 1:
                    return loc.first
        if field.aria_label:
            loc = page.get_by_label(field.aria_label, exact=False)
            if loc.count() == 1:
                return loc.first
        if field.selector:
            loc = page.locator(field.selector)
            if loc.count() >= 1:
                return loc.first
        return None

    def validate_before_submit(self, page: Any, detected: DetectedForm, report: FillReport) -> list[str]:
        errors = list(page.evaluate(_VALIDATION_JS) or [])
        if not detected.has_submit_button:
            errors.append("Submit button not detected on application form.")
        return errors

    def submit_and_confirm(self, page: Any, detected: DetectedForm) -> tuple[bool, str, str, str]:
        """
        Click submit button and verify reliable confirmation.
        Returns (confirmed, confirmation_text, confirmation_id, error_message).
        """
        if not detected.submit_selector:
            return False, "", "", "No submit button selector available."

        http_errors: list[int] = []

        def on_response(resp: Any) -> None:
            try:
                if resp.request.resource_type in {"document", "fetch", "xhr"} and resp.status >= 400:
                    http_errors.append(int(resp.status))
            except Exception:
                pass

        page.on("response", on_response)
        try:
            submit_btn = page.locator(detected.submit_selector).first
            submit_btn.click(timeout=10000)
            page.wait_for_load_state("domcontentloaded", timeout=10000)
            page.wait_for_timeout(400)
        except Exception as error:
            return False, "", "", f"Submission click/navigation failed: {error}"
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

        if http_errors:
            return False, "", "", f"Portal returned HTTP error status(es): {http_errors}"

        # Re-check for CAPTCHA / OTP triggered on submit
        post_scan = page.evaluate(_DOM_SCAN_JS)
        post_blockers = [FormBlocker(**b) for b in post_scan.get("blockers", [])]
        if any(b.kind in {"captcha", "otp_mfa", "login_wall"} for b in post_blockers):
            return False, "", "", f"Verification gate triggered after submit: {post_blockers[0].detail}"

        post_errors = list(page.evaluate(_VALIDATION_JS) or [])
        if post_errors:
            return False, "", "", f"Form validation/server errors after submit: {'; '.join(post_errors)}"

        final_url = str(page.url).casefold()
        body_text = str(page.evaluate("() => document.body ? document.body.innerText : ''") or "")
        body_lower = body_text.casefold()

        error_phrases = (
            "submission failed",
            "unable to submit",
            "internal server error",
            "error submitting",
            "please fix the errors",
        )
        if any(phrase in body_lower for phrase in error_phrases):
            return False, "", "", "Portal displayed an error message instead of confirmation."

        url_confirmed = any(tok in final_url for tok in ("/confirmation", "/thank", "/thanks", "/submitted", "/success"))
        conf_patterns = (
            r"thank you for applying",
            r"application has been submitted",
            r"application submitted",
            r"we have received your application",
            r"application received",
            r"your application was submitted",
            r"successfully submitted",
        )
        text_confirmed = any(re.search(pat, body_lower) for pat in conf_patterns)

        if not (url_confirmed or text_confirmed):
            return False, "", "", "No reliable confirmation page or confirmation message detected."

        id_match = re.search(
            r"(?:confirmation|reference|application)\s*(?:id|number|code|#)\s*[:#-]?\s*([A-Za-z0-9_-]{4,40})",
            body_text,
            re.IGNORECASE,
        )
        conf_id = id_match.group(1) if id_match else ""
        snippet = " ".join(body_text.split())[:300]
        return True, snippet, conf_id, ""


class GreenhouseAdapter(BaseATSAdapter):
    portal_type = "greenhouse"

    def matches(self, url: str) -> bool:
        return classify_portal(url).portal_type == "greenhouse"


class LeverAdapter(BaseATSAdapter):
    portal_type = "lever"

    def matches(self, url: str) -> bool:
        return classify_portal(url).portal_type == "lever"


class AshbyAdapter(BaseATSAdapter):
    portal_type = "ashby"

    def matches(self, url: str) -> bool:
        return classify_portal(url).portal_type == "ashby"


class GenericFormAdapter(BaseATSAdapter):
    portal_type = "generic"


def select_adapter(url: str) -> BaseATSAdapter:
    portal = classify_portal(url)
    if portal.portal_type == "greenhouse":
        return GreenhouseAdapter()
    if portal.portal_type == "lever":
        return LeverAdapter()
    if portal.portal_type == "ashby":
        return AshbyAdapter()
    return GenericFormAdapter()
