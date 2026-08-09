# -*- coding: utf-8 -*-
"""Policy-bound runtime model routing for the Clinical AI application."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from copy import deepcopy
from typing import Any, Callable


OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
PRO_MODEL_ID = "deepseek/deepseek-v4-pro"
FAST_MODEL_ID = "deepseek/deepseek-v4-flash"
APPROVED_MODEL_IDS = frozenset({PRO_MODEL_ID, FAST_MODEL_ID})

_DEFAULT_MODELS: dict[str, dict[str, Any]] = {
    "fast": {
        "id": FAST_MODEL_ID,
        "name": "DeepSeek V4 Flash",
        "tier": "fast",
        "context_length": None,
        "input_price_per_million": None,
        "output_price_per_million": None,
        "estimated_two_stage_cost_usd": None,
    },
    "pro": {
        "id": PRO_MODEL_ID,
        "name": "DeepSeek V4 Pro",
        "tier": "pro",
        "context_length": None,
        "input_price_per_million": None,
        "output_price_per_million": None,
        "estimated_two_stage_cost_usd": None,
    },
}


def is_approved_model(model_id: str | None) -> bool:
    return str(model_id or "").strip() in APPROVED_MODEL_IDS


def approved_model_or_default(model_id: str | None, *, default: str) -> str:
    candidate = str(model_id or "").strip()
    return candidate if candidate in APPROVED_MODEL_IDS else default


def fallback_models(primary_model: str) -> tuple[str, ...]:
    """Return the policy-approved retry order for one generation stage."""
    if primary_model == PRO_MODEL_ID:
        return (PRO_MODEL_ID, FAST_MODEL_ID)
    if primary_model == FAST_MODEL_ID:
        return (FAST_MODEL_ID,)
    raise ValueError("model is not approved")


def _fetch_catalog(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _price_per_million(value: Any) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    if price < 0:
        return None
    return price * 1_000_000


class ModelRouter:
    """Expose only owner-approved models and refresh metadata when opted in."""

    def __init__(
        self,
        refresh_interval_seconds: int = 86400,
        *,
        allow_network_refresh: bool = False,
        fetch_catalog: Callable[[str, float], dict[str, Any]] = _fetch_catalog,
    ):
        self.refresh_interval_seconds = max(60, int(refresh_interval_seconds))
        self.allow_network_refresh = bool(allow_network_refresh)
        self._fetch_catalog = fetch_catalog
        self._cache: dict[str, Any] = {
            **deepcopy(_DEFAULT_MODELS),
            "last_updated": 0.0,
        }
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start_background_refresh(self) -> None:
        if not self.allow_network_refresh:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        try:
            self.update_models()
        except Exception:
            pass
        self._thread = threading.Thread(target=self._refresh_loop, daemon=True)
        self._thread.start()

    def stop_background_refresh(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _refresh_loop(self) -> None:
        while not self._stop_event.wait(self.refresh_interval_seconds):
            try:
                self.update_models()
            except Exception:
                pass

    def get_current_models(self) -> dict[str, Any]:
        with self._lock:
            return {
                "fast": deepcopy(self._cache["fast"]),
                "pro": deepcopy(self._cache["pro"]),
            }

    def get_model_id(self, category: str) -> str:
        tier = "fast" if category == "fast" else "pro"
        with self._lock:
            return str(self._cache[tier]["id"])

    def update_models(self) -> None:
        """Refresh metadata for approved IDs without changing the allowlist."""
        data = self._fetch_catalog(OPENROUTER_MODELS_URL, 15.0)
        models = {
            str(item.get("id") or ""): item
            for item in list(data.get("data") or [])
            if isinstance(item, dict)
        }
        updates: dict[str, dict[str, Any]] = {}
        for tier, configured in _DEFAULT_MODELS.items():
            model_id = str(configured["id"])
            item = models.get(model_id)
            if not item:
                continue
            pricing = item.get("pricing") or {}
            input_price = _price_per_million(pricing.get("prompt"))
            output_price = _price_per_million(pricing.get("completion"))
            estimated_cost = None
            if input_price is not None and output_price is not None:
                # Two stages, each estimated at 8K input and 2K output tokens.
                estimated_cost = round(
                    2 * ((input_price * 8_000) + (output_price * 2_000)) / 1_000_000,
                    8,
                )
            updates[tier] = {
                **deepcopy(configured),
                "name": str(item.get("name") or configured["name"]),
                "context_length": int(item.get("context_length") or 0) or None,
                "input_price_per_million": input_price,
                "output_price_per_million": output_price,
                "estimated_two_stage_cost_usd": estimated_cost,
            }
        if not updates:
            return
        with self._lock:
            self._cache.update(updates)
            self._cache["last_updated"] = time.time()
