"""Decision Models hosted System One and Multimodal endpoints."""
from __future__ import annotations

import base64
import ipaddress
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config, openai_compat
from .corpus import JUDGMENT_POLICY, image_assets, public_input
from .errors import CallError

DEFAULT_BASE_URL = "https://api.decisionmodels.io/v1"


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def base_url() -> str:
    """Validated /v1 base URL (default: public Decision Models API; optional HTTPS or loopback override)."""
    raw = (config.env_value("DECISIONMODELS_BASE_URL") or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise CallError("Invalid DECISIONMODELS_BASE_URL", status="config_invalid") from None
    path = parsed.path.rstrip("/")
    if (not host or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or path not in ("", "/v1")
            or parsed.scheme not in ("http", "https")
            or (parsed.scheme == "http" and not _is_loopback(host))):
        raise CallError(
            "DECISIONMODELS_BASE_URL must use HTTPS or loopback HTTP, with path empty or /v1, "
            "without credentials or query",
            status="config_invalid",
        )
    return raw.rstrip("/") + ("" if path == "/v1" else "/v1")


def endpoint() -> str:
    """Default text endpoint URL used for network baseline probing and endpoint_id hashing."""
    return base_url() + "/systemone"


def api_key(url: str | None = None) -> str | None:
    """API key from DECISIONMODELS_API_KEY; required for remote endpoints, optional for loopback."""
    target = url or endpoint()
    key = config.env_value("DECISIONMODELS_API_KEY")
    host = urllib.parse.urlsplit(target).hostname
    if not key and not _is_loopback(host):
        raise CallError("DECISIONMODELS_API_KEY is not set; see .env.example", status="auth_missing")
    return key


def _parse_latency_ms(header_value: str | None) -> float | None:
    if header_value is None:
        return None
    try:
        val = float(header_value)
    except ValueError:
        return None
    return val if math.isfinite(val) and val >= 0 else None


def call(model, case, timeout, api_model=None):
    """Run one bench row against Decision Models /v1/systemone (text) or /v1/multimodal (image)."""
    from .adapters import stored_systemone_payload

    if api_model is not None and api_model != model["model"]:
        raise CallError(
            "Decision Models model overrides are not supported; configure a separate model entry",
            status="config_invalid",
        )

    base = base_url()
    images = image_assets(case) if model.get("vision") else []
    if len(images) > 1:
        raise CallError(
            f"Decision Models /v1/multimodal accepts at most one image per request (got {len(images)})",
            status="config_invalid",
        )
    url = base + ("/multimodal" if images else "/systemone")
    key = api_key(url)

    def redact(value):
        return openai_compat.redact(value, extra_secrets=(key,), extra_endpoints=(base, url))

    data = public_input(case)
    questions = {
        q["id"]: {
            "type": q["type"],
            "instructions": JUDGMENT_POLICY + q["instructions"],
            "criteria": q["options"],
        }
        for q in data["questions"]
    }
    payload = {"model": model["model"], "state": data["state"], "questions": questions}
    if images:
        payload["images"] = [
            f"data:{mime};base64,{base64.b64encode(blob).decode()}" for mime, blob in images
        ]

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "DecisionBench (classification evaluation)",
    }
    if key:
        headers["Authorization"] = f"Bearer {key}"
    region = (model.get("request") or {}).get("region")
    if region:
        headers["S1-Region"] = str(region)

    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    started = time.perf_counter()
    try:
        with urllib.request.build_opener(openai_compat.NoRedirect).open(req, timeout=timeout) as response:
            text = response.read().decode()
            status = response.status
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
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

    adapter_ms = (time.perf_counter() - started) * 1000
    try:
        original = json.loads(text)
        raw = redact(original)
        text = json.dumps(raw, ensure_ascii=False) if raw != original else redact(text)
    except ValueError:
        raise CallError("Decision Models returned non-JSON content", status="invalid_transport_output") from None
    if not isinstance(raw, dict):
        raise CallError("Decision Models returned JSON that is not an object", raw=raw, status="invalid_transport_output")

    fallback_from = raw.get("fallback_from") or resp_headers.get("s1-fallback-from")
    if fallback_from:
        raise CallError(
            "Decision Models returned a fallback model response; silent substitution is not allowed",
            raw=raw,
            retryable=False,
            status="model_fallback",
        )

    usage = raw.get("usage") or {}
    return {
        "raw": raw,
        "response": raw,
        "source": "native",
        "output_text": text,
        "resolved_model": resp_headers.get("s1-model") or raw.get("model"),
        "http_status": status,
        "provider_duration_ms": _parse_latency_ms(resp_headers.get("s1-latency-ms")),
        "adapter_duration_ms": adapter_ms,
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "cached_input_tokens": usage.get("cached_input_tokens"),
            "reasoning_output_tokens": None,
        },
        "cost_usd": None,
        "cost_basis": "unavailable",
        "payload": stored_systemone_payload(payload),
        "images_sent": len(images),
    }
