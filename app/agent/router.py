"""Intent classifier using the small LLM."""
from __future__ import annotations
from typing import cast
from ..config import get_settings
from ..llm import FirewallBlocked, complete_json
from ..types import Route
from .prompts import ROUTER_SYSTEM

_VALID: tuple[Route, ...] = ("policy", "tool", "compound", "sensitive", "out_of_scope")


async def classify(question: str, user_id: str | None = None) -> tuple[Route, str]:
    s = get_settings()
    try:
        out = await complete_json(
            ROUTER_SYSTEM,
            f"QUESTION: {question}",
            model=s.router_model,
            max_tokens=120,
            user_id=user_id,
        )
        route = out.get("route", "").strip().lower()
        if route in _VALID:
            return cast(Route, route), out.get("reason", "")
    except FirewallBlocked:
        raise                     # an attack: don't fall back to answering it
    except Exception:
        pass
    # Fail safe: when uncertain, treat as policy so retrieval still runs.
    return "policy", "router fallback"
