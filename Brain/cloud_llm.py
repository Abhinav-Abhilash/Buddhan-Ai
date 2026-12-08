"""
Cloud LLM helper for BUDDHA email composition and editing.

Reads GEMINI_API_KEY and GEMINI_MODEL strictly from environment / .env
(no hardcoded model ID). Uses requests with a strict 20-second timeout
and thinking disabled for low-latency composition.
"""

from __future__ import annotations

import os
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_TIMEOUT_SECONDS = 20


class CloudLLMError(RuntimeError):
    """Raised when cloud LLM configuration or API invocation fails."""


def generate_text(
    prompt: str,
    system_instruction: Optional[str] = None,
    temperature: float = 0.4,
    max_output_tokens: int = 900,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    task_type: Optional[str] = "email_compose",
) -> str:
    """
    Generate text using Google Gemini REST API (preferring GEMINI_MODEL_PRO when set
    for strong tasks, else GEMINI_MODEL) with CloudGuard redaction and privacy checks.
    Raises CloudLLMError with a clear message if unconfigured, timed out, or failed.
    """
    load_dotenv(override=False)
    try:
        from Brain.guards import CloudGuard
        if not CloudGuard.cloud_allowed():
            raise CloudLLMError("Cloud LLM calls are disabled under BUDDHA_PRIVACY_MODE=local_only.")
        prompt, _ = CloudGuard.sanitize_for_cloud(prompt)
        if system_instruction:
            system_instruction, _ = CloudGuard.sanitize_for_cloud(system_instruction)
    except CloudLLMError:
        raise
    except Exception:
        pass

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    pro_model = (os.getenv("GEMINI_MODEL_PRO") or "").strip()
    base_model = (os.getenv("GEMINI_MODEL") or "").strip()
    model = (pro_model if (task_type in ("email_compose", "deep_research_write", "plan") and pro_model and "YOUR_" not in pro_model) else base_model)

    if not api_key or api_key == "YOUR_GEMINI_API_KEY_HERE":
        raise CloudLLMError("GEMINI_API_KEY is not set in .env.")
    if not model or model == "YOUR_GEMINI_MODEL_HERE":
        raise CloudLLMError("GEMINI_MODEL is not set in .env (for example: GEMINI_MODEL=gemini-flash-lite-latest).")

    if model.startswith("models/"):
        model = model.split("/", 1)[1]

    gen_cfg = {
        "temperature": temperature,
        "maxOutputTokens": max_output_tokens,
    }
    if "2.5" in model:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        resp = requests.post(url, params={"key": api_key}, json=payload, timeout=timeout)
    except requests.exceptions.Timeout as exc:
        raise CloudLLMError(f"Cloud LLM request timed out after {timeout}s.") from exc
    except requests.exceptions.RequestException as exc:
        raise CloudLLMError(f"Cloud LLM network error: {exc}") from exc

    if resp.status_code != 200:
        detail = ""
        try:
            detail = (resp.json().get("error") or {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        raise CloudLLMError(f"Gemini API HTTP {resp.status_code}: {detail}")

    try:
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            raise CloudLLMError("Gemini API returned no candidates.")
        parts = candidates[0].get("content", {}).get("parts") or []
        chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")]
        text = "".join(chunks).strip()
        if not text:
            raise CloudLLMError("Gemini API returned empty text.")
        return text
    except CloudLLMError:
        raise
    except Exception as exc:
        raise CloudLLMError(f"Failed parsing Gemini API response: {exc}") from exc
