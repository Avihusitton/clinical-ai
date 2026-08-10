# -*- coding: utf-8 -*-
"""Fail-closed local D4 evidence adapter for trusted desktop agents.

The process accepts one JSON object on stdin and returns structured canonical
evidence only.  It never calls an LLM, writes a cache, or opens a non-loopback
connection.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sys
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from canonical_local_retrieval import (
    DICTIONARY_RELEASE_ID,
    LIST_ENTRIES_QUERY,
    BoltQueryExecutor,
    CanonicalLocalRetriever,
)


MAX_STDIN_BYTES = 102_400
MAX_QUESTION_BYTES = 100_000
MAX_OUTPUT_BYTES = 32_000
MAX_ENTRIES = 10
MAX_RELATIONS = 36
MAX_SOURCES = 36
SCHEMA_VERSION = "1.0"
MODE = "LOCAL_AGENT_D4_CONTEXT_ONLY"
EXPECTED_DATABASE = "clinical-api-staging"
ALLOWED_PURPOSES = frozenset({"method_knowledge", "marketing_content"})
EXPECTED_FIELDS = frozenset({"question", "data_classification", "purpose"})

_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_ISRAEL_PHONE = re.compile(r"(?<!\d)(?:\+972|00972|0)(?:[-\s]?\d){8,10}(?!\d)")
_NINE_DIGIT_IDENTIFIER = re.compile(r"(?<!\d)\d{9}(?!\d)")

_ENV_URI = "CLINICAL_AI_EXTERNAL_NEO4J_URI"
_ENV_USER = "CLINICAL_AI_EXTERNAL_NEO4J_USER"
_ENV_PASSWORD = "CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD"
_ENV_DATABASE = "CLINICAL_AI_EXTERNAL_NEO4J_DATABASE"
_ENV_READ_ONLY = "CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED"


class _DuplicateJsonField(ValueError):
    pass


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonField("duplicate_field")
        result[key] = value
    return result


def _envelope(
    status: str,
    *,
    request_sha256: str | None = None,
    purpose: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "mode": MODE,
        "dictionary_release_id": DICTIONARY_RELEASE_ID,
        "request_sha256": request_sha256,
        "generation": {
            "performed": False,
            "provider": None,
            "openrouter_calls": 0,
        },
    }
    if purpose is not None:
        payload["purpose"] = purpose
    if code is not None:
        payload["code"] = code
    return payload


def _blocked(
    code: str,
    *,
    request_sha256: str | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    return _envelope(
        "blocked",
        request_sha256=request_sha256,
        purpose=purpose,
        code=code,
    )


def _contains_identifier(value: str) -> bool:
    return bool(
        _EMAIL.search(value)
        or _ISRAEL_PHONE.search(value)
        or _NINE_DIGIT_IDENTIFIER.search(value)
    )


def _validate_request(value: Any) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    if not isinstance(value, dict) or frozenset(value) != EXPECTED_FIELDS:
        return None, _blocked("invalid_contract")
    question = value.get("question")
    classification = value.get("data_classification")
    purpose = value.get("purpose")
    if not isinstance(question, str) or not question.strip():
        return None, _blocked("invalid_contract")
    if len(question.encode("utf-8")) > MAX_QUESTION_BYTES:
        return None, _blocked("request_too_large")
    if classification != "synthetic" or purpose not in ALLOWED_PURPOSES:
        return None, _blocked("invalid_contract")
    if _contains_identifier(question):
        return None, _blocked("privacy_rejected")
    return {
        "question": question.strip(),
        "data_classification": classification,
        "purpose": purpose,
    }, None


def _is_strict_loopback_uri(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        return False
    return bool(
        parsed.scheme in {"bolt", "neo4j"}
        and parsed.hostname in {"127.0.0.1", "::1"}
        and port is not None
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
    )


def _runtime_config(environ: Mapping[str, str]) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    uri = environ.get(_ENV_URI, "").strip()
    username = environ.get(_ENV_USER, "").strip()
    password = environ.get(_ENV_PASSWORD, "")
    database = environ.get(_ENV_DATABASE, "").strip()
    confirmed = environ.get(_ENV_READ_ONLY, "")
    if (
        not _is_strict_loopback_uri(uri)
        or username != "clinical_api_reader"
        or not password
        or database != EXPECTED_DATABASE
        or confirmed != "true"
    ):
        return None, _blocked("configuration_rejected")
    return {
        "uri": uri,
        "username": username,
        "password": password,
        "database": database,
    }, None


def _text(value: Any, limit: int = 2_400) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _text_list(value: Any, *, limit: int = 8) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [_text(item, 350) for item in value[:limit] if item is not None]


def _entry(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": _text(row.get("entry_name"), 500),
        "type": _text(row.get("entry_type"), 160),
        "definition": _text(row.get("definition")),
        "source_based_definition": _text(row.get("source_based_definition")),
        "exact_source": _text(row.get("exact_source"), 1_000),
        "short_example": _text(row.get("short_example"), 1_200),
        "common_mistakes": _text(row.get("common_mistakes"), 1_200),
        "editorial_note": _text(row.get("editorial_note"), 1_200),
        "therapeutic_contexts": _text_list(row.get("therapeutic_contexts")),
        "certainty": _text(row.get("certainty"), 160),
    }


def _relation(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_name": _text(row.get("source_name"), 500),
        "relation_type": _text(row.get("relation_type"), 160),
        "relation_label": _text(row.get("relation_label"), 300),
        "target_name": _text(row.get("target_name"), 500),
        "target_definition": _text(row.get("target_definition"), 1_200),
        "target_source_based_definition": _text(
            row.get("target_source_based_definition"), 1_200
        ),
        "direction": _text(row.get("direction"), 80),
        "evidence_locator": _text(row.get("evidence_locator"), 500),
        "certainty": _text(row.get("certainty"), 160),
    }


def _source(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "entry_name": _text(row.get("entry_name"), 500),
        "source_type": _text(row.get("source_type"), 160),
        "source_authority": _text(row.get("source_authority"), 160),
        "evidence_locator": _text(row.get("evidence_locator"), 500),
        "evidence_type": _text(row.get("evidence_type"), 160),
        "certainty": _text(row.get("certainty"), 160),
    }


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _fit_output(payload: dict[str, Any]) -> dict[str, Any]:
    evidence = payload["evidence"]
    removed = False
    for key in ("sources", "relations"):
        while evidence[key] and len(_json_bytes(payload)) > MAX_OUTPUT_BYTES:
            evidence[key].pop()
            removed = True
    while len(evidence["entries"]) > 1 and len(_json_bytes(payload)) > MAX_OUTPUT_BYTES:
        evidence["entries"].pop()
        removed = True
    if len(_json_bytes(payload)) > MAX_OUTPUT_BYTES:
        for entry in evidence["entries"]:
            for key, value in list(entry.items()):
                if isinstance(value, str):
                    entry[key] = value[:400]
                elif isinstance(value, list):
                    entry[key] = [item[:160] for item in value[:3]]
        removed = True
    payload["counts"] = {key: len(value) for key, value in evidence.items()}
    if removed:
        payload["truncated"] = True
    if len(_json_bytes(payload)) > MAX_OUTPUT_BYTES:
        return _blocked(
            "response_too_large",
            request_sha256=payload.get("request_sha256"),
            purpose=payload.get("purpose"),
        )
    return payload


def build_local_context(
    request: Any,
    *,
    environ: Mapping[str, str] | None = None,
    executor_factory: Callable[..., Any] | None = None,
    retriever_factory: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Validate first, then retrieve bounded evidence from local Neo4j."""

    validated, error = _validate_request(request)
    if error is not None:
        return error
    request_sha256 = hashlib.sha256(
        json.dumps(
            validated,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    config, error = _runtime_config(environ if environ is not None else os.environ)
    if error is not None:
        return _blocked(
            error["code"],
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        )
    executor_factory = executor_factory or BoltQueryExecutor
    retriever_factory = retriever_factory or CanonicalLocalRetriever

    executor = None
    try:
        executor = executor_factory(**config)
        retriever = retriever_factory(executor)
        # The shared executor currently emits diagnostic tracebacks on failure.
        # Suppress them here so this adapter keeps its strict JSON-only contract.
        with contextlib.redirect_stderr(io.StringIO()):
            if not retriever.health():
                return _envelope(
                    "database_unavailable",
                    request_sha256=request_sha256,
                    purpose=validated["purpose"],
                )
            canonical_rows = executor.run(
                LIST_ENTRIES_QUERY,
                {"release_id": DICTIONARY_RELEASE_ID},
            )
            if not canonical_rows:
                return _envelope(
                    "graph_not_ready",
                    request_sha256=request_sha256,
                    purpose=validated["purpose"],
                )
            result = retriever.answer(validated["question"])
    except Exception:
        return _envelope(
            "database_unavailable",
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        )
    finally:
        if executor is not None:
            try:
                executor.driver.close()
            except Exception:
                pass

    status = result.get("status") if isinstance(result, dict) else None
    if status == "not_found":
        return _envelope(
            "not_found",
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        )
    if status == "database_unavailable":
        return _envelope(
            "database_unavailable",
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        )
    if status != "answered":
        return _envelope(
            "graph_not_ready",
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        )

    payload = {
        **_envelope(
            "ready",
            request_sha256=request_sha256,
            purpose=validated["purpose"],
        ),
        "evidence": {
            "entries": [_entry(row) for row in result.get("matches", [])[:MAX_ENTRIES]],
            "relations": [
                _relation(row)
                for row in result.get("canonical_relations", [])[:MAX_RELATIONS]
            ],
            "sources": [
                _source(row)
                for row in result.get("approved_source_evidence", [])[:MAX_SOURCES]
            ],
        },
        "limitations": [
            _text(item, 500) for item in result.get("limitations", [])[:6]
        ],
    }
    return _fit_output(payload)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            response = _blocked("request_too_large")
        else:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
            response = build_local_context(value)
    except (UnicodeDecodeError, json.JSONDecodeError, _DuplicateJsonField, ValueError):
        response = _blocked("invalid_json")
    except Exception:
        response = _blocked("internal_error")
    sys.stdout.buffer.write(_json_bytes(response) + b"\n")
    return 0 if response.get("status") in {"ready", "not_found"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
