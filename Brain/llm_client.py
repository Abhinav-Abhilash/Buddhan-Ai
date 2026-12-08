"""
Unified LLM Client for BUDDHA.

Supports fast cloud free-tier inference via Google Gemini API (or OpenRouter)
with automatic fallback to local Ollama when offline or unconfigured.
Also handles multimodal image/screen analysis via Gemini Vision.
"""

from __future__ import annotations

import base64
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv()

from buddha_config import (
    DEEP_MODEL,
    FAST_MODEL,
    GEMINI_MODEL,
    GEMINI_VISION_MODEL,
    LLM_PROVIDER,
    OPENROUTER_MODEL,
)

if os.environ.get("OLLAMA_HOST", "").strip() in ("0.0.0.0", "0.0.0.0:11434"):
    os.environ["OLLAMA_HOST"] = "127.0.0.1:11434"

try:
    import ollama
    OLLAMA_AVAILABLE = True
except ImportError:
    ollama = None
    OLLAMA_AVAILABLE = False


@dataclass
class LLMResponse:
    content: str
    provider: str
    model: str
    thinking: str = ""
    error: Optional[str] = None


def _get_gemini_key() -> str:
    return (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()


def _get_openrouter_key() -> str:
    return (os.getenv("OPENROUTER_API_KEY") or "").strip()


def active_provider_name() -> str:
    """Return the preferred active LLM provider based on privacy mode, config, and API keys."""
    try:
        from Brain.guards import CloudGuard
        if CloudGuard.get_privacy_mode() == "local_only":
            return "ollama"
    except Exception:
        pass
    pref = (os.getenv("BUDDHA_LLM_PROVIDER", LLM_PROVIDER) or "auto").strip().lower()
    if pref == "gemini" and _get_gemini_key():
        return "gemini"
    if pref == "openrouter" and _get_openrouter_key():
        return "openrouter"
    if pref == "ollama":
        return "ollama"
    if _get_gemini_key():
        return "gemini"
    if _get_openrouter_key():
        return "openrouter"
    return "ollama"


def has_cloud_provider() -> bool:
    return active_provider_name() in ("gemini", "openrouter")


def is_any_llm_available() -> bool:
    if has_cloud_provider():
        return True
    return OLLAMA_AVAILABLE


def _call_gemini(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.4,
    max_tokens: int = 1000,
    json_mode: bool = False,
    image_bytes: Optional[bytes] = None,
    image_mime: str = "image/png",
    thinking: bool = False,
    timeout: int = 25,
) -> LLMResponse:
    api_key = _get_gemini_key()
    if not api_key:
        return LLMResponse("", "gemini", "", error="GEMINI_API_KEY not configured")

    target_model = model or (GEMINI_VISION_MODEL if image_bytes else GEMINI_MODEL)
    if target_model.startswith("models/"):
        target_model = target_model.split("/", 1)[1]

    system_parts = []
    contents = []
    for msg in messages:
        role = (msg.get("role") or "user").lower()
        text = msg.get("content") or ""
        if role == "system":
            if text.strip():
                system_parts.append({"text": text})
            continue
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({"role": gemini_role, "parts": [{"text": text}]})

    if not contents:
        contents = [{"role": "user", "parts": [{"text": "Hello"}]}]

    if image_bytes:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        contents[-1]["parts"].append({
            "inline_data": {
                "mime_type": image_mime,
                "data": b64,
            }
        })

    gen_cfg: Dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"
    if not thinking and "2.5" in target_model:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

    payload: Dict[str, Any] = {
        "contents": contents,
        "generationConfig": gen_cfg,
    }
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}

    url_base = "https://generativelanguage.googleapis.com/v1beta/models"
    fallback_candidates = list(dict.fromkeys([
        target_model,
        "gemini-flash-lite-latest",
        "gemini-3-flash-preview",
        "gemini-flash-latest",
    ]))

    last_err = "Unknown Gemini error"
    for cand_model in fallback_candidates:
        cfg = dict(gen_cfg)
        if not thinking and "2.5" in cand_model:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
        payload["generationConfig"] = cfg

        url = f"{url_base}/{cand_model}:generateContent"
        try:
            resp = requests.post(url, params={"key": api_key}, json=payload, timeout=timeout)
            if resp.status_code in (404, 429, 503):
                last_err = f"HTTP {resp.status_code} on {cand_model}: {resp.text[:200]}"
                continue
            if resp.status_code != 200:
                return LLMResponse("", "gemini", cand_model, error=f"HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return LLMResponse("", "gemini", cand_model, error="No candidates returned by Gemini")
            parts = candidates[0].get("content", {}).get("parts") or []
            text_chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")]
            thought_chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("thought")]
            content = "".join(text_chunks).strip()
            if not content and thought_chunks:
                content = "".join(thought_chunks).strip()
            return LLMResponse(
                content=content,
                provider="gemini",
                model=cand_model,
                thinking="".join(thought_chunks).strip(),
            )
        except Exception as exc:
            last_err = str(exc)
            continue

    return LLMResponse("", "gemini", target_model, error=last_err)


def _call_openrouter(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.4,
    max_tokens: int = 1000,
    json_mode: bool = False,
    image_bytes: Optional[bytes] = None,
    image_mime: str = "image/png",
    timeout: int = 25,
) -> LLMResponse:
    api_key = _get_openrouter_key()
    if not api_key:
        return LLMResponse("", "openrouter", "", error="OPENROUTER_API_KEY not configured")

    target_model = model or OPENROUTER_MODEL
    formatted_msgs: List[Dict[str, Any]] = []
    for i, m in enumerate(messages):
        if image_bytes and i == len(messages) - 1 and m.get("role") == "user":
            b64 = base64.b64encode(image_bytes).decode("ascii")
            formatted_msgs.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": m.get("content", "")},
                    {"type": "image_url", "image_url": {"url": f"data:{image_mime};base64,{b64}"}},
                ],
            })
        else:
            formatted_msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})

    payload: Dict[str, Any] = {
        "model": target_model,
        "messages": formatted_msgs,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    try:
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
        if resp.status_code != 200:
            return LLMResponse("", "openrouter", target_model, error=f"HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        content = (choice.get("message", {}).get("content") or "").strip()
        return LLMResponse(content=content, provider="openrouter", model=target_model)
    except Exception as exc:
        return LLMResponse("", "openrouter", target_model, error=str(exc))


def _call_ollama(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.4,
    max_tokens: int = 1000,
    json_mode: bool = False,
    num_ctx: Optional[int] = None,
    thinking: bool = False,
) -> LLMResponse:
    if not OLLAMA_AVAILABLE or ollama is None:
        return LLMResponse("", "ollama", "", error="ollama package unavailable")

    target_model = model or FAST_MODEL
    if not target_model or target_model.startswith("gemini") or "/" in target_model:
        target_model = FAST_MODEL

    options: Dict[str, Any] = {
        "temperature": temperature,
        "num_predict": max_tokens,
    }
    if num_ctx:
        options["num_ctx"] = num_ctx

    kwargs: Dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "options": options,
    }
    if json_mode:
        kwargs["format"] = "json"
    if "qwen3" in target_model.lower():
        kwargs["think"] = thinking

    try:
        resp = ollama.chat(**kwargs)
        if isinstance(resp, dict):
            msg = resp.get("message", {})
            content = (msg.get("content") or "").strip()
            thought = (msg.get("thinking") or "").strip()
        else:
            content = (resp.message.content or "").strip()
            thought = (getattr(resp.message, "thinking", "") or "").strip()
        return LLMResponse(content=content, provider="ollama", model=target_model, thinking=thought)
    except Exception as exc:
        return LLMResponse("", "ollama", target_model, error=str(exc))


def chat(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.4,
    max_tokens: int = 1000,
    json_mode: bool = False,
    num_ctx: Optional[int] = None,
    image_bytes: Optional[bytes] = None,
    image_mime: str = "image/png",
    thinking: bool = False,
    timeout: int = 25,
    allow_ollama_fallback: bool = True,
    task_type: Optional[str] = None,
    tier: Optional[str] = None,
) -> LLMResponse:
    """Call active provider cleanly via ModelRouter (when ladder/providers configured) or legacy chain with CloudGuard."""
    # Delegate to Stage 3 ModelRouter when explicit task_type/tier or extended providers are configured
    use_router = bool(
        task_type
        or tier
        or os.getenv("BUDDHA_PROVIDER_ORDER")
        or os.getenv("GROQ_API_KEY")
        or os.getenv("ANTHROPIC_API_KEY")
        or os.getenv("OPENAI_COMPAT_API_KEY")
        or os.getenv("GEMINI_MODEL_FAST")
        or os.getenv("GEMINI_MODEL_PRO")
    )
    if use_router and model is None:
        try:
            from Brain.router import get_model_router
            r_res = get_model_router().chat(
                messages,
                task_type=task_type,
                tier=tier,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=json_mode,
                thinking=thinking,
                timeout=min(15, int(timeout)),
                image_bytes=image_bytes,
                image_mime=image_mime,
                allow_ollama_fallback=allow_ollama_fallback,
            )
            if r_res.content and not r_res.error:
                return LLMResponse(
                    content=r_res.content,
                    provider=r_res.provider,
                    model=r_res.model,
                    thinking=r_res.thinking,
                )
        except Exception:
            pass

    provider = active_provider_name()

    cloud_messages = messages
    privacy_mode = "hybrid"
    try:
        from Brain.guards import CloudGuard
        privacy_mode = CloudGuard.get_privacy_mode()
        if privacy_mode == "cloud":
            allow_ollama_fallback = False
        if provider in ("gemini", "openrouter"):
            sanitized_msgs = []
            for m in messages:
                c_txt, _ = CloudGuard.sanitize_for_cloud(m.get("content", ""))
                sanitized_msgs.append({**m, "content": c_txt})
            cloud_messages = sanitized_msgs
    except Exception:
        pass

    if provider == "gemini":
        res = _call_gemini(
            cloud_messages,
            model=model if (model and "gemini" in model) else None,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
            image_bytes=image_bytes,
            image_mime=image_mime,
            thinking=thinking,
            timeout=timeout,
        )
        if not res.error and res.content:
            return res
        if _get_openrouter_key() and not image_bytes:
            or_res = _call_openrouter(cloud_messages, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode, timeout=timeout)
            if not or_res.error and or_res.content:
                return or_res
        if allow_ollama_fallback and not image_bytes:
            return _call_ollama(messages, model=FAST_MODEL, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode, num_ctx=num_ctx, thinking=thinking)
        return res

    if provider == "openrouter":
        res = _call_openrouter(
            cloud_messages,
            model=model if (model and "/" in model) else None,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
            image_bytes=image_bytes,
            image_mime=image_mime,
            timeout=timeout,
        )
        if not res.error and res.content:
            return res
        if allow_ollama_fallback and not image_bytes:
            return _call_ollama(messages, model=FAST_MODEL, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode, num_ctx=num_ctx, thinking=thinking)
        return res

    return _call_ollama(
        messages,
        model=model or FAST_MODEL,
        temperature=temperature,
        max_tokens=max_tokens,
        json_mode=json_mode,
        num_ctx=num_ctx,
        thinking=thinking,
    )


def generate(
    prompt: str,
    system: Optional[str] = None,
    **kwargs,
) -> LLMResponse:
    """Single-prompt helper backed by chat()."""
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return chat(messages, **kwargs)


def analyze_image(
    prompt: str,
    image_bytes: bytes,
    system: Optional[str] = None,
    image_mime: str = "image/jpeg",
    json_mode: bool = False,
    max_tokens: int = 500,
) -> LLMResponse:
    """Analyze a screenshot or image using cloud vision (Gemini / OpenRouter)."""
    messages: List[Dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return chat(
        messages,
        image_bytes=image_bytes,
        image_mime=image_mime,
        json_mode=json_mode,
        max_tokens=max_tokens,
        temperature=0.2,
        allow_ollama_fallback=False,
    )


def embed_text(text: str, timeout: int = 10) -> Optional[List[float]]:
    """Compute a semantic embedding vector via Gemini (returns None if unavailable)."""
    api_key = _get_gemini_key()
    clean = (text or "").strip()
    if not api_key or not clean:
        return None
    try:
        resp = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent",
            params={"key": api_key},
            json={
                "model": "models/gemini-embedding-001",
                "content": {"parts": [{"text": clean[:2000]}]},
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        values = (resp.json().get("embedding") or {}).get("values")
        if isinstance(values, list) and values:
            return [float(x) for x in values]
    except Exception:
        pass
    return None
