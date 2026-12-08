from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        parts = text.split("\n", 1)
        if len(parts) > 1:
            text = parts[1].rsplit("```", 1)[0].strip()
    try:
        value = json.loads(text)
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("LLM response must be a JSON object")
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("LLM response must be a JSON object")
    return value


def _safe_error_detail(response: requests.Response | None) -> str:
    if response is None:
        return "No response received"
    try:
        payload = response.json()
        if isinstance(payload, list) and payload:
            payload = payload[0]
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            err = payload["error"]
            status = err.get("status") or response.status_code
            msg = str(err.get("message") or "").strip()
            return f"HTTP {response.status_code} ({status}): {msg[:240]}"
    except ValueError:
        pass
    return f"HTTP {response.status_code}: {response.reason or 'Error'}"


def _is_gemini_native(base_url: str) -> bool:
    provider = os.getenv("LLM_PROVIDER", "").strip().casefold()
    if provider == "gemini":
        return True
    return "generativelanguage.googleapis.com" in base_url.casefold() and "/openai" not in base_url.casefold()


def _post_openai_compatible(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> requests.Response:
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    return requests.post(url, headers=headers, json=body, timeout=60)


def _post_gemini_native(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> requests.Response:
    clean_model = model.removeprefix("models/").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    return requests.post(url, headers=headers, json=body, timeout=60)


def request_json(system_prompt: str, user_prompt: str) -> dict[str, Any]:
    if os.getenv("LLM_API_CONSENT", "false").strip().casefold() not in {"1", "true", "yes"}:
        raise RuntimeError("LLM API consent is disabled; set LLM_API_CONSENT=true only after reviewing provider privacy.")
    api_key = (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("LLM_API_KEY", "").strip())
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    model = os.getenv("LLM_MODEL", "").strip()
    if not api_key or not model:
        raise RuntimeError("Set LLM_API_KEY (or GEMINI_API_KEY) and LLM_MODEL in your environment or .env file")

    use_native_gemini = _is_gemini_native(base_url)
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            if use_native_gemini:
                response = _post_gemini_native(
                    api_key=api_key,
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                )
            else:
                response = _post_openai_compatible(
                    api_key=api_key,
                    base_url=base_url,
                    model=model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                )
            response.raise_for_status()
            payload = response.json()
            if use_native_gemini:
                content = payload["candidates"][0]["content"]["parts"][0]["text"]
            else:
                content = payload["choices"][0]["message"]["content"]
            return _extract_json(str(content))
        except requests.HTTPError as error:
            last_error = error
            status_code = error.response.status_code if error.response is not None else 0
            detail = _safe_error_detail(error.response)
            logger.warning("LLM HTTP error (attempt %s/3): %s", attempt + 1, detail)
            if status_code in (400, 401, 403, 404):
                raise RuntimeError(f"LLM API rejected request: {detail}") from error
            if attempt < 2:
                time.sleep(2**attempt)
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as error:
            last_error = error
            logger.warning("LLM request failed (attempt %s/3): %s", attempt + 1, type(error).__name__)
            if attempt < 2:
                time.sleep(2**attempt)
    raise RuntimeError("LLM request failed after 3 attempts") from last_error


def test_llm_connection() -> dict[str, Any]:
    """Run a real non-fabricated connectivity check against the configured LLM endpoint without exposing secrets."""
    api_key = (os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("LLM_API_KEY", "").strip())
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    model = os.getenv("LLM_MODEL", "").strip()
    consent = os.getenv("LLM_API_CONSENT", "false").strip().casefold() in {"1", "true", "yes"}

    result: dict[str, Any] = {
        "configured": bool(api_key and model),
        "consent_enabled": consent,
        "base_url": base_url,
        "model": model,
        "native_gemini_mode": _is_gemini_native(base_url),
        "ok": False,
        "status_code": None,
        "error": "",
    }
    if not consent:
        result["error"] = "LLM_API_CONSENT is not enabled."
        return result
    if not api_key or not model:
        result["error"] = "LLM_API_KEY or LLM_MODEL is missing."
        return result

    try:
        if result["native_gemini_mode"]:
            resp = _post_gemini_native(
                api_key=api_key,
                model=model,
                system_prompt="Respond only with valid JSON.",
                user_prompt='Return {"ok": true}',
            )
        else:
            resp = _post_openai_compatible(
                api_key=api_key,
                base_url=base_url,
                model=model,
                system_prompt="Respond only with valid JSON.",
                user_prompt='Return {"ok": true}',
            )
        result["status_code"] = resp.status_code
        if resp.status_code == 200:
            payload = resp.json()
            text = (
                payload["candidates"][0]["content"]["parts"][0]["text"]
                if result["native_gemini_mode"]
                else payload["choices"][0]["message"]["content"]
            )
            parsed = _extract_json(str(text))
            result["ok"] = True
            result["response"] = parsed
        else:
            result["error"] = _safe_error_detail(resp)
    except Exception as error:
        result["error"] = str(error)
    return result
