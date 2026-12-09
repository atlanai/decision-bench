"""Inola native Decisions API (/v1/infer) adapter."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from . import openai_compat
from .config import env_value
from .corpus import JUDGMENT_POLICY, public_input
from .errors import CallError

URL = "https://api.inola.ai/v1/infer"


def api_key():
    key = env_value("INOLA_API_KEY")
    if not key:
        raise CallError("INOLA_API_KEY is not set; see .env.example", status="auth_missing")
    return key


def completion(model, case, timeout, api_model=None):
    key = api_key()
    data = public_input(case)
    questions = {
        q["id"]: {
            "type": q["type"],
            "instructions": JUDGMENT_POLICY + q["instructions"],
            "criteria": q["options"],
        }
        for q in data["questions"]
    }
    payload = {
        "model": api_model or model["model"],
        "input": {"state": data["state"], "questions": questions},
    }
    version = (model.get("request") or {}).get("version")
    if version:
        payload["version"] = version

    def redact(value):
        return openai_compat.redact(value, extra_secrets=(key,), extra_endpoints=(URL,))

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "User-Agent": "DecisionBench (Inola classification evaluation)",
    }
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers=headers)
    started = time.perf_counter()
    try:
        with urllib.request.build_opener(openai_compat.NoRedirect).open(req, timeout=timeout) as response:
            text = response.read().decode()
            status = response.status
    except urllib.error.HTTPError as e:
        try:
            body = redact(e.read().decode(errors="replace"))
        finally:
            e.close()
        raise CallError(
            f"HTTP {e.code}: {body[:500]}",
            raw={"status": e.code, "body": body},
            retryable=e.code in openai_compat.RETRYABLE,
            status=e.code,
        ) from e
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise CallError(redact(str(e)), retryable=True, status="transport_error") from e

    try:
        original = json.loads(text)
        raw = redact(original)
        answers = raw["output"]["answers"]
        if not isinstance(answers, dict):
            raise TypeError("answers must be an object")
    except (ValueError, KeyError, TypeError) as e:
        raise CallError("Inola returned malformed transport output", status="invalid_transport_output") from e

    if raw.get("model") != payload["model"]:
        raise CallError("Inola returned a different model", status="model_mismatch")
    if version and raw.get("version") != version:
        raise CallError("Inola returned a different version", status="model_mismatch")

    usage = raw.get("usage") or {}
    resolved_model = raw.get("model")
    if resolved_model and raw.get("version"):
        resolved_model = f"{resolved_model}@{raw['version']}"
    provider_ms = usage.get("latency_ms")
    if not isinstance(provider_ms, (int, float)) or isinstance(provider_ms, bool):
        provider_ms = None

    return {
        "raw": raw,
        "response": {"answers": answers},
        "source": "native",
        "output_text": json.dumps({"answers": answers}, ensure_ascii=False),
        "resolved_model": resolved_model,
        "http_status": status,
        "provider_duration_ms": provider_ms,
        "adapter_duration_ms": (time.perf_counter() - started) * 1000,
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "reasoning_output_tokens": None,
        },
        "cost_usd": None,
        "cost_basis": "unavailable",
        "payload": payload,
        "images_sent": 0,
    }
