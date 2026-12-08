"""Groq client wrapper. One place to swap providers, mock, or cache.

With FIREWALL_URL set, every call goes through the LLM Firewall instead of
straight to Groq. The firewall holds the Groq key, scans each request for prompt
injection, masks personal data in replies, and throttles users who keep sending
attacks. A refusal surfaces here as FirewallBlocked, never as a crash.
"""
from __future__ import annotations
import asyncio
import json
from typing import Any, Optional
from groq import AsyncGroq
from .config import get_settings

_clients: dict[bool, AsyncGroq] = {}


class FirewallBlocked(Exception):
    """The firewall refused the request: an attack (`policy_block`) or a user
    cooling off after repeated attacks (`strike_throttled`)."""

    def __init__(self, code: str, retry_after_s: Optional[int] = None):
        super().__init__(code)
        self.code = code
        self.retry_after_s = retry_after_s


def client(via_firewall: bool = True) -> AsyncGroq:
    s = get_settings()
    use_fw = via_firewall and bool(s.firewall_url)
    if use_fw not in _clients:
        if use_fw:
            # The Groq SDK appends /openai/v1/chat/completions, which the firewall serves.
            _clients[use_fw] = AsyncGroq(api_key=s.firewall_key, base_url=s.firewall_url.rstrip("/"))
        else:
            _clients[use_fw] = AsyncGroq(api_key=s.groq_api_key)
    return _clients[use_fw]


def build_messages(system: str, user: str, context: Optional[dict[str, str]] = None) -> list[dict]:
    """Chat messages for one call. `context` holds retrieved or tool-produced text,
    by name. It goes in as tool results, not pasted into the user message, so the
    firewall treats it as data: a planted instruction in a document is cut out
    (quarantined) instead of the whole question being blocked."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    if context:
        calls = [
            {"id": f"ctx_{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
            for i, name in enumerate(context)
        ]
        messages.append({"role": "assistant", "content": None, "tool_calls": calls})
        for call, text in zip(calls, context.values()):
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
    return messages


def firewall_refusal(e: Exception) -> Optional[FirewallBlocked]:
    """Map the firewall's 403 / strike 429 to FirewallBlocked; None for anything else."""
    body = getattr(e, "body", None)
    err = body.get("error", body) if isinstance(body, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    if code not in ("policy_block", "strike_throttled"):
        return None
    response = getattr(e, "response", None)
    retry = response.headers.get("retry-after") if response is not None else None
    return FirewallBlocked(code, int(retry) if retry and retry.isdigit() else None)


async def complete(
    system: str,
    user: str,
    *,
    model: Optional[str] = None,
    temperature: float = 0.0,
    max_tokens: int = 1024,
    json_mode: bool = False,
    context: Optional[dict[str, str]] = None,
    user_id: Optional[str] = None,
    via_firewall: bool = True,
) -> str:
    """One-shot chat completion. Returns raw text.

    user_id: the end user (Slack id), so the firewall can rate-limit and track
    strikes per person. via_firewall=False skips the firewall (eval judges).
    """
    s = get_settings()
    model = model or s.generator_model
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": build_messages(system, user, context),
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    # gpt-oss models reason before answering; keep it short so small
    # max_tokens budgets (router, judges) aren't spent before the answer.
    if "gpt-oss" in model:
        kwargs["extra_body"] = {"reasoning_effort": "low"}
    if user_id and via_firewall and s.firewall_url:
        kwargs["extra_headers"] = {"X-Firewall-User": user_id}

    # Lightweight retry on rate limits — Groq free tier bursts.
    for attempt in range(3):
        try:
            resp = await client(via_firewall).chat.completions.create(**kwargs)
            return resp.choices[0].message.content or ""
        except Exception as e:  # noqa: BLE001
            refused = firewall_refusal(e)
            if refused is not None:
                raise refused from e
            msg = str(e).lower()
            if "rate" in msg and attempt < 2:
                await asyncio.sleep(2 ** attempt)
                continue
            raise
    raise RuntimeError("LLM retries exhausted")


async def complete_json(system: str, user: str, **kwargs) -> dict:
    """Return parsed JSON. Raises on invalid JSON."""
    raw = await complete(system, user, json_mode=True, **kwargs)
    return json.loads(raw)
