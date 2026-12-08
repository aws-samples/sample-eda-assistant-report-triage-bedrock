"""
ChipAssist - Bedrock prompt-caching helpers shared by the RAG pipeline and
the classifier.

A cache point marks the end of a prompt prefix that Bedrock may reuse on the
next call (lower input cost and faster time-to-first-token). Bedrock only
caches a prefix once it reaches the model's minimum size (about 1,024 tokens
for Claude Sonnet), so short prefixes simply aren't cached; the request still
succeeds.

Env var
  CHIPASSIST_PROMPT_CACHE  on (default) | off
"""

from __future__ import annotations

import copy
import logging
import os

logger = logging.getLogger("chipassist.cache")

CACHE_POINT = {"cachePoint": {"type": "default"}}

# Models that rejected a cache point in this process; we stop sending them one.
_UNSUPPORTED: set[str] = set()


def prompt_cache_enabled(model_id: str | None = None) -> bool:
    if os.getenv("CHIPASSIST_PROMPT_CACHE", "on").lower() in ("off", "false", "0", "no"):
        return False
    return model_id not in _UNSUPPORTED


def mark_unsupported(model_id: str) -> None:
    _UNSUPPORTED.add(model_id)
    logger.warning("Prompt caching not accepted for %s; continuing without it", model_id)


def has_cache_points(req: dict) -> bool:
    blocks = list(req.get("system") or [])
    for m in req.get("messages") or []:
        blocks += m.get("content") or []
    return any("cachePoint" in b for b in blocks)


def strip_cache_points(req: dict) -> dict:
    """Return a copy of a Converse request with every cache point removed."""
    out = copy.deepcopy(req)
    if out.get("system"):
        out["system"] = [b for b in out["system"] if "cachePoint" not in b]
    for m in out.get("messages") or []:
        m["content"] = [b for b in m.get("content", []) if "cachePoint" not in b]
    return out


def is_cache_rejection(exc: Exception) -> bool:
    """True if the error is about the cache point itself (model or SDK too old)."""
    text = str(exc).lower()
    return "cachepoint" in text or "cache point" in text or "prompt caching" in text


def converse_with_cache_fallback(client, req: dict, stream: bool = False):
    """Call Converse / ConverseStream; if the cache point is rejected, retry once
    without it and remember that this model doesn't take one."""
    call = client.converse_stream if stream else client.converse
    try:
        return call(**req)
    except Exception as exc:  # noqa: BLE001 - ClientError or ParamValidationError
        if has_cache_points(req) and is_cache_rejection(exc):
            mark_unsupported(req.get("modelId", ""))
            return call(**strip_cache_points(req))
        raise


def usage_summary(usage: dict | None) -> dict:
    """Normalize Bedrock token usage, including cache reads and writes."""
    u = usage or {}
    return {
        "input_tokens": u.get("inputTokens", 0),
        "output_tokens": u.get("outputTokens", 0),
        "cache_read_tokens": u.get("cacheReadInputTokens", 0),
        "cache_write_tokens": u.get("cacheWriteInputTokens", 0),
    }
