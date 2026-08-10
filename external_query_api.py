"""Loopback-only synthetic query API with a fail-closed local ledger."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Collection
from urllib.parse import urlsplit

DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 8766
JOB_TTL, RATE_LIMIT, QUEUE_CAP = timedelta(hours=24), 5, 10
MAX_QUESTION_BYTES, MAX_REQUEST_BYTES = 100_000, 110_000
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_ISRAEL_PHONE = re.compile(r"(?<!\d)(?:\+972|00972|0)(?:[-\s]?\d){8,10}(?!\d)")
_NINE_DIGIT_ID = re.compile(r"(?<!\d)\d{9}(?!\d)")
_SAFE_ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_loopback_host(host: str) -> bool:
    return host.strip().lower() in {"localhost", "127.0.0.1", "::1"}


def _is_loopback_uri(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme in {"bolt", "neo4j"}
            and (parsed.hostname or "") in {"127.0.0.1", "::1"}
            and parsed.port is not None
        )
    except ValueError:
        return False


def _contains_identifier(text: str) -> bool:
    return bool(_EMAIL.search(text) or _ISRAEL_PHONE.search(text) or _NINE_DIGIT_ID.search(text))


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _question_hmac(value: str, key: bytes) -> str:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _as_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _canonical_v4(value: str) -> str | None:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return str(parsed) if parsed.version == 4 and str(parsed) == value else None


class ExternalQueryRejected(RuntimeError):
    """Carry one bounded machine-safe failure code across the worker boundary."""

    def __init__(self, safe_code: str) -> None:
        code = safe_code if _SAFE_ERROR_CODE.fullmatch(str(safe_code or "")) else "query_failed"
        super().__init__(code)
        self.safe_code = code


class ExternalQueryService:
    """One in-memory worker; persistent ledger deliberately excludes content."""

    def __init__(self, query_runner: Callable[[str], Any] | None = None,
                 storage_path: Path | str = Path("out/local_runtime/external_query_jobs.json"),
                 now: Callable[[], datetime] = _utc_now,
                 *, hash_key: bytes = b"test-only-ledger-key",
                 allowed_question_hashes: Collection[str] | None = None,
                 readiness_check: Callable[[], bool] | None = None) -> None:
        self.query_runner, self.storage_path, self.now = query_runner or production_query_runner, Path(storage_path), now
        self.jobs: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[str, str] = {}
        self.requests: deque[float] = deque()
        self._lock, self._wake, self._stopped = threading.RLock(), threading.Event(), False
        self._hash_key = hash_key
        self.allowed_question_hashes = frozenset(allowed_question_hashes or ())
        self.readiness_check = readiness_check or (lambda: True)
        self.storage_ready = True
        self._load()
        self._worker = threading.Thread(target=self._run, name="external-query-worker", daemon=True)
        self._worker.start()

    @property
    def worker_ready(self) -> bool:
        try:
            configured = bool(self.readiness_check())
        except Exception:
            configured = False
        return not self._stopped and self._worker.is_alive() and configured

    def close(self) -> None:
        with self._lock:
            self._stopped = True
            for job in self.jobs.values():
                if job.get("status") in {"queued", "running"}:
                    job.update(status="failed", error_code="service_stopped", completed_at=_as_iso(self.now()))
                    job.pop("question", None)
            self._persist()
            self._wake.set()
        self._worker.join(timeout=1)

    def _ledger_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return {key: job[key] for key in ("id", "idempotency_sha256", "question_sha256", "status", "created_at", "completed_at", "error_code", "result_metadata") if key in job}

    def _load(self) -> None:
        if not self.storage_path.exists():
            return
        try:
            saved = json.loads(self.storage_path.read_text(encoding="utf-8"))
            jobs = saved.get("jobs")
            if not isinstance(jobs, list):
                raise ValueError("invalid ledger")
            for record in jobs:
                if not isinstance(record, dict) or not _canonical_v4(record.get("id")):
                    raise ValueError("invalid ledger job")
                if self.now() - _from_iso(record["created_at"]) > JOB_TTL:
                    continue
                job = dict(record)
                if job.get("status") in {"queued", "running"}:
                    job["status"], job["error_code"], job["completed_at"] = "failed", "service_restarted", _as_iso(self.now())
                elif job.get("status") == "succeeded":
                    job["status"], job["error_code"] = "failed", "result_unavailable_after_restart"
                self.jobs[job["id"]] = job
                if isinstance(job.get("idempotency_sha256"), str):
                    self.idempotency[job["idempotency_sha256"]] = job["id"]
            self._persist()
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            # Preserve evidence verbatim and refuse all work until an operator repairs it.
            self.storage_ready = False
            self.jobs.clear()

    def _persist(self) -> bool:
        if not self.storage_ready:
            return False
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps({"jobs": [self._ledger_job(job) for job in self.jobs.values()]}, ensure_ascii=False, separators=(",", ":"))
            temp = self.storage_path.with_suffix(self.storage_path.suffix + ".tmp")
            temp.write_text(data, encoding="utf-8")
            os.replace(temp, self.storage_path)
            return True
        except OSError:
            self.storage_ready = False
            return False

    def _purge_expired(self) -> None:
        cutoff = self.now() - JOB_TTL
        expired = [key for key, job in self.jobs.items() if _from_iso(job["created_at"]) < cutoff]
        for job_id in expired:
            job = self.jobs.pop(job_id, None)
            if job:
                self.idempotency.pop(str(job.get("idempotency_sha256") or ""), None)
        if expired:
            self._persist()

    def submit(self, question: str, idempotency_key: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if not self.storage_ready:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "storage_unavailable"}
            self._purge_expired()
            key_hash = _sha256(idempotency_key)
            question_hash = _question_hmac(question, self._hash_key)
            if self.allowed_question_hashes and question_hash not in self.allowed_question_hashes:
                return HTTPStatus.BAD_REQUEST, {"error": "synthetic_question_not_allowlisted"}
            existing_id = self.idempotency.get(key_hash)
            if existing_id:
                job = self.jobs[existing_id]
                if job["question_sha256"] != question_hash:
                    return HTTPStatus.CONFLICT, {"error": "idempotency_key_reused"}
                return HTTPStatus.ACCEPTED, self._public_job(job)
            now = time.monotonic()
            while self.requests and now - self.requests[0] >= 60:
                self.requests.popleft()
            if len(self.requests) >= RATE_LIMIT:
                return HTTPStatus.TOO_MANY_REQUESTS, {"error": "rate_limited"}
            if sum(job["status"] in {"queued", "running"} for job in self.jobs.values()) >= QUEUE_CAP:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "queue_full"}
            job_id = str(uuid.uuid4())
            job = {"id": job_id, "idempotency_sha256": key_hash, "question_sha256": question_hash,
                   "question": question, "status": "queued", "created_at": _as_iso(self.now())}
            self.jobs[job_id], self.idempotency[key_hash] = job, job_id
            if not self._persist():
                self.jobs.pop(job_id, None)
                self.idempotency.pop(key_hash, None)
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "storage_unavailable"}
            self.requests.append(now)
            self._wake.set()
            return HTTPStatus.ACCEPTED, self._public_job(job)

    def get(self, job_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            if not self.storage_ready:
                return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "storage_unavailable"}
            self._purge_expired()
            job = self.jobs.get(job_id)
            return (HTTPStatus.OK, self._public_job(job)) if job else (HTTPStatus.NOT_FOUND, {"error": "not_found"})

    @staticmethod
    def _public_job(job: dict[str, Any]) -> dict[str, Any]:
        result = {"query_id": job["id"], "status": job["status"], "status_url": "/api/v1/queries/" + job["id"], "created_at": job["created_at"]}
        for key in ("completed_at", "error_code"):
            if key in job:
                result[key] = job[key]
        if job["status"] == "succeeded" and "answer" in job:
            result["answer"] = job["answer"]
            result.update(job.get("result_metadata", {}))
        return result

    def _run(self) -> None:
        while not self._stopped:
            with self._lock:
                job = next((item for item in self.jobs.values() if item["status"] == "queued"), None) if self.storage_ready else None
                if job:
                    question = job.pop("question", "")
                    job["status"] = "running"
                    if not self._persist():
                        job = None
            if not job:
                self._wake.wait(.25)
                self._wake.clear()
                continue
            try:
                output = self.query_runner(question)
                answer = output.get("answer_text", "") if isinstance(output, dict) else str(output)
                metadata = {key: output[key] for key in ("generation", "model", "quality_reviewed", "limitations") if isinstance(output, dict) and key in output}
                if not answer:
                    raise RuntimeError("empty_answer")
                with self._lock:
                    if self._stopped:
                        continue
                    job.update(status="succeeded", answer=answer, result_metadata=metadata, completed_at=_as_iso(self.now()))
                    self._persist()
            except ExternalQueryRejected as exc:
                with self._lock:
                    if self._stopped:
                        continue
                    job.update(status="failed", error_code=exc.safe_code, completed_at=_as_iso(self.now()))
                    self._persist()
            except Exception:
                with self._lock:
                    if self._stopped:
                        continue
                    job.update(status="failed", error_code="query_failed", completed_at=_as_iso(self.now()))
                    self._persist()


def production_config_ready() -> bool:
    uri = os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_URI", "")
    required = (
        os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_USER", ""),
        os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD", ""),
        os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_DATABASE", ""),
    )
    if os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED") != "true" or not _is_loopback_uri(uri) or not all(required):
        return False
    executor = None
    try:
        from model_router import PRO_MODEL_ID
        retriever, executor = _build_external_retriever()
        service = _build_external_ai_service()
        return retriever.health() and service.available and service.model == PRO_MODEL_ID
    except Exception:
        return False
    finally:
        if executor is not None:
            executor.driver.close()


def _build_external_ai_service() -> Any:
    from ai_assisted_answer import build_ai_service_from_environment
    return build_ai_service_from_environment()


def _build_external_retriever() -> tuple[Any, Any]:
    from canonical_local_retrieval import BoltQueryExecutor, CanonicalLocalRetriever
    executor = BoltQueryExecutor(
        uri=os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_URI", ""),
        username=os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_USER", ""),
        password=os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD", ""),
        database=os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_DATABASE") or None,
    )
    return CanonicalLocalRetriever(executor), executor


def _run_grounded_query(retriever: Any, question: str, ai_service: Any) -> tuple[int, dict[str, Any]]:
    from local_qa_app import handle_ask
    from model_router import PRO_MODEL_ID
    return handle_ask(
        retriever,
        {"question": question, "confirmed_no_patient_data": True, "use_ai": True, "ai_model": PRO_MODEL_ID},
        ai_service=ai_service,
    )


def production_query_runner(question: str) -> dict[str, Any]:
    """Use only dedicated external variables; never parse `.env` or persist a conversation."""
    uri = os.getenv("CLINICAL_AI_EXTERNAL_NEO4J_URI", "")
    if not production_config_ready():
        raise RuntimeError("local_read_only_neo4j_required")
    from model_router import FAST_MODEL_ID, PRO_MODEL_ID
    retriever, executor = _build_external_retriever()
    try:
        status, body = _run_grounded_query(retriever, question, _build_external_ai_service())
        generation = body.get("generation") if isinstance(body, dict) else None
        if int(status) != HTTPStatus.OK:
            raise ExternalQueryRejected("local_query_rejected")
        if body.get("ai_status") != "answered":
            category_code = {
                "authentication": "provider_authentication_failed",
                "credits": "provider_credits_unavailable",
                "data_policy": "provider_data_policy_unavailable",
                "model": "provider_model_unavailable",
                "rate_limit": "provider_rate_limited",
                "connection": "provider_connection_failed",
                "request": "provider_request_rejected",
                "response": "provider_response_invalid",
            }.get(str(body.get("ai_error_category") or ""))
            raise ExternalQueryRejected(category_code or str(body.get("ai_error_code") or "ai_unavailable"))
        if body.get("quality_reviewed") is not True:
            raise ExternalQueryRejected("quality_review_failed")
        if not body.get("answer_text"):
            raise ExternalQueryRejected("empty_answer")
        if not isinstance(generation, dict) or generation.get("stages") != 2:
            raise ExternalQueryRejected("generation_contract_failed")
        if generation.get("model") not in {PRO_MODEL_ID, FAST_MODEL_ID}:
            raise ExternalQueryRejected("model_not_approved")
        return body
    finally:
        executor.driver.close()


class _Handler(BaseHTTPRequestHandler):
    service: ExternalQueryService
    token: str
    def log_message(self, _format: str, *_args: Any) -> None: return
    def _send(self, status: int, payload: dict[str, Any], retry_after: bool = False) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status); self.send_header("Content-Type", "application/json; charset=utf-8"); self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Robots-Tag", "noindex, nofollow, nosnippet")
        if retry_after: self.send_header("Retry-After", "2")
        self.end_headers(); self.wfile.write(data)
    def _authorized(self) -> bool:
        return hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + self.token).encode())
    def _require_auth(self) -> bool:
        if self._authorized(): return True
        self._send(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"}); return False
    def do_GET(self) -> None:  # noqa: N802
        if not self._require_auth(): return
        if self.path == "/api/v1/health":
            status = HTTPStatus.OK if self.service.storage_ready and self.service.worker_ready else HTTPStatus.SERVICE_UNAVAILABLE
            self._send(status, {"status": "ok" if status == HTTPStatus.OK else "degraded"}, retry_after=status != HTTPStatus.OK); return
        match = re.fullmatch(r"/api/v1/queries/([0-9a-f-]{36})", self.path)
        job_id = _canonical_v4(match.group(1)) if match else None
        if not job_id: self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"}); return
        status, body = self.service.get(job_id); self._send(status, body, retry_after=status == HTTPStatus.SERVICE_UNAVAILABLE)
    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/api/v1/queries": self._send(HTTPStatus.NOT_FOUND, {"error": "not_found"}); return
        if not self._require_auth(): return
        key = _canonical_v4(self.headers.get("Idempotency-Key", ""))
        if not key: self._send(HTTPStatus.BAD_REQUEST, {"error": "invalid_idempotency_key"}); return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json": self._send(HTTPStatus.BAD_REQUEST, {"error": "content_type_required"}); return
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= MAX_REQUEST_BYTES: raise ValueError
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError): self._send(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"}); return
        if not isinstance(payload, dict) or set(payload) != {"question", "data_classification"}: self._send(HTTPStatus.BAD_REQUEST, {"error": "invalid_payload"}); return
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip() or len(question.encode("utf-8")) > MAX_QUESTION_BYTES or payload.get("data_classification") != "synthetic": self._send(HTTPStatus.BAD_REQUEST, {"error": "invalid_payload"}); return
        if _contains_identifier(question): self._send(HTTPStatus.BAD_REQUEST, {"error": "identifier_detected"}); return
        status, body = self.service.submit(question, key); self._send(status, body, retry_after=status in {HTTPStatus.ACCEPTED, HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE})
    def _unsupported(self) -> None:
        known = self.path == "/api/v1/health" or bool(re.fullmatch(r"/api/v1/queries(?:/[0-9a-f-]{36})?", self.path))
        if known and not self._require_auth(): return
        self._send(HTTPStatus.METHOD_NOT_ALLOWED if known else HTTPStatus.NOT_FOUND, {"error": "method_not_allowed" if known else "not_found"})
    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _unsupported


def create_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, token: str | None = None, query_runner: Callable[[str], Any] | None = None, storage_path: Path | str = Path("out/local_runtime/external_query_jobs.json")) -> ThreadingHTTPServer:
    if not _is_loopback_host(host): raise ValueError("host must be a loopback address")
    secret = token if token is not None else os.getenv("CLINICAL_AI_EXTERNAL_API_TOKEN", "")
    if len(secret) < 32: raise ValueError("CLINICAL_AI_EXTERNAL_API_TOKEN must be at least 32 characters")
    allowed = frozenset(filter(None, (item.strip() for item in os.getenv("CLINICAL_AI_EXTERNAL_ALLOWED_QUESTION_HMACS", "").split(","))))
    if query_runner is None and not allowed:
        raise ValueError("CLINICAL_AI_EXTERNAL_ALLOWED_QUESTION_HMACS is required")
    service = ExternalQueryService(
        query_runner,
        storage_path,
        hash_key=secret.encode("utf-8"),
        allowed_question_hashes=allowed,
        readiness_check=production_config_ready if query_runner is None else None,
    )
    class Handler(_Handler): pass
    Handler.service, Handler.token = service, secret
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except Exception:
        service.close()
        raise
    server.external_query_service = service  # type: ignore[attr-defined]
    return server


def serve() -> None:
    server = create_server()
    try: server.serve_forever()
    finally: server.external_query_service.close(); server.server_close()  # type: ignore[attr-defined]


def main() -> None:
    if sys.argv[1:] == ["--print-question-hmac"]:
        token = os.getenv("CLINICAL_AI_EXTERNAL_API_TOKEN", "")
        question = sys.stdin.read().strip()
        if len(token) < 32 or not question:
            raise SystemExit("API token and a synthetic question on stdin are required")
        print(_question_hmac(question, token.encode("utf-8")))
        return
    if sys.argv[1:]:
        raise SystemExit("unsupported arguments")
    serve()


if __name__ == "__main__": main()
