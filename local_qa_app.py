# -*- coding: utf-8 -*-
"""Local, dependency-free web UI for read-only D4 dictionary questions."""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from ai_assisted_answer import (
    AiAssistedAnswerService,
    build_ai_service_from_environment,
)
from canonical_local_retrieval import (
    CanonicalLocalRetriever,
    ReadOnlyNeo4jHttpClient,
    BoltQueryExecutor,
)
from clinical_workspace_ui import render_workspace_html
from conversation_store import (
    ConversationNotFound,
    LocalConversationStore,
    MAX_MESSAGE_CHARS,
    Neo4jConversationStore,
    PatientNotFound,
)
from model_router import ModelRouter, is_approved_model


_EMAIL_PATTERN = re.compile(r"\b[^@\s]+@[^@\s]+\.[^@\s]+\b")
_PHONE_PATTERN = re.compile(r"(?<!\d)(?:\+?972[-\s]?|0)5\d[-\s]?\d{3}[-\s]?\d{4}(?!\d)")
_NINE_DIGIT_PATTERN = re.compile(r"(?<!\d)\d{9}(?!\d)")
_VISIBLE_CARD_ID_PATTERN = re.compile(
    r"(?<![\w-])(?:\(\s*)?(?:[A-Z]\d{3}|D4-[A-Z0-9-]+)(?:\s*\))?",
    flags=re.IGNORECASE,
)
_ALLOWED_NEO4J_SETTINGS = {
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "NEO4J_HTTP_URI",
    "NEO4J_URI",
    "NEO4J_DATABASE",
}
DEFAULT_WORKSPACE_PATH = (
    Path(__file__).with_name("out") / "local_runtime" / "conversation_workspace.json"
)
MAX_UPLOAD_REQUEST_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_FILE_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_FILES = 10


def _env_true(value: str | None) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def _is_loopback_host(host: str) -> bool:
    return str(host or "").strip().casefold() in {
        "127.0.0.1",
        "::1",
        "localhost",
    }


def _validated_access_token(host: str) -> str:
    token = str(os.getenv("CLINICAL_AI_ACCESS_TOKEN") or "").strip()
    require_auth = _env_true(os.getenv("CLINICAL_AI_REQUIRE_AUTH")) or not _is_loopback_host(host)
    if require_auth and len(token) < 24:
        raise RuntimeError(
            "CLINICAL_AI_ACCESS_TOKEN with at least 24 characters is required outside loopback"
        )
    return token


class RequestRateLimiter:
    def __init__(self, *, limit: int, window_seconds: float = 60.0):
        self.limit = max(1, int(limit))
        self.window_seconds = max(1.0, float(window_seconds))
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else float(now)
        cutoff = current - self.window_seconds
        with self._lock:
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self.limit:
                return False
            events.append(current)
            return True


def _valid_uploaded_file(filename: str, data: bytes) -> bool:
    suffix = Path(filename).suffix.casefold()
    if not data or len(data) > MAX_UPLOAD_FILE_BYTES:
        return False
    if suffix == ".pdf":
        return data.startswith(b"%PDF-")
    if suffix == ".docx":
        return data.startswith(b"PK\x03\x04")
    if suffix == ".doc":
        return data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    if suffix == ".txt":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return True
    return False


def _contains_direct_identifier(text: str) -> bool:
    return any(
        pattern.search(text or "")
        for pattern in (_EMAIL_PATTERN, _PHONE_PATTERN, _NINE_DIGIT_PATTERN)
    )


def _without_visible_card_ids(text: str) -> str:
    clean = _VISIBLE_CARD_ID_PATTERN.sub("", str(text or ""))
    clean = re.sub(r"[ \t]+([,.;:!?])", r"\1", clean)
    clean = re.sub(r"\(\s*\)", "", clean)
    clean = re.sub(r"[ \t]{2,}", " ", clean)
    return clean.strip()


def _parse_neo4j_env_lines(lines: list[str]) -> dict[str, str]:
    settings: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in _ALLOWED_NEO4J_SETTINGS:
            continue
        settings[key] = value.strip().strip('"').strip("'")
    return settings


def _build_retrieval_question(
    question: str,
    conversation_history: list[dict[str, Any]] | None,
) -> str:
    """Ground follow-ups in recent user-provided facts, not only the last turn."""
    recent_user_updates = [
        str(message.get("content") or "").strip()
        for message in list(conversation_history or [])[-8:]
        if message.get("role") == "user"
        and str(message.get("content") or "").strip()
    ][-3:]
    current_question = str(question or "").strip()
    history_text = "\n".join(recent_user_updates)
    remaining = max(0, MAX_MESSAGE_CHARS - len(current_question) - 1)
    if history_text and remaining:
        return f"{history_text[-remaining:]}\n{current_question}"
    return current_question[-MAX_MESSAGE_CHARS:]


def handle_ask(
    retriever: CanonicalLocalRetriever,
    payload: dict[str, Any],
    *,
    ai_service: AiAssistedAnswerService | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    conversation_summary: str = "",
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[int, dict[str, Any]]:
    started_at = time.perf_counter()
    if payload.get("confirmed_no_patient_data") is not True:
        return HTTPStatus.BAD_REQUEST, {
            "status": "privacy_confirmation_required",
            "answer_text": (
                "יש לאשר שהשאלה עוסקת בשיטה בלבד ואינה כוללת מידע על מטופל "
                "או אדם מזוהה."
            ),
        }
    question = str(payload.get("question") or "").strip()
    if not question:
        return HTTPStatus.BAD_REQUEST, {
            "status": "missing_question",
            "answer_text": "Question is required.",
        }
    if len(question) > MAX_MESSAGE_CHARS:
        return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {
            "status": "question_too_long",
            "max_characters": MAX_MESSAGE_CHARS,
            "answer_text": "Question exceeds the supported length.",
        }
    if _contains_direct_identifier(question):
        return HTTPStatus.BAD_REQUEST, {
            "status": "identifier_detected",
            "answer_text": (
                "השאלה נחסמה משום שנמצא בה פרט מזהה אפשרי. "
                "יש להסיר פרטים על אנשים ולשאול רק על מושגי השיטה."
            ),
        }
    requested_model = str(payload.get("ai_model") or "").strip()
    if payload.get("use_ai") is True and requested_model and not is_approved_model(requested_model):
        return HTTPStatus.BAD_REQUEST, {
            "status": "model_not_approved",
            "answer_text": "The requested AI model is not approved.",
        }
    retrieval_question = (
        _build_retrieval_question(question, conversation_history)
        if payload.get("use_ai") is True
        else question
    )
    
    if progress_callback:
        progress_callback("שולף ידע רלוונטי מהמאגר (ייתכן עיכוב קל לטובת חיבור)...")
        
    result = retriever.answer(retrieval_question)
    
    if payload.get("use_ai") is True:
        if progress_callback:
            progress_callback("מנתח את ההקשר ומייצר תשובה (מודל ה-AI עובד)...")
            
        service = ai_service or AiAssistedAnswerService()
        result = service.enhance(
            question,
            result,
            requested_model=requested_model,
            conversation_history=conversation_history,
            conversation_summary=conversation_summary,
        )
    result["answer_text"] = _without_visible_card_ids(
        str(result.get("answer_text") or "")
    )
    result.setdefault("response_type", "answer")
    result.setdefault(
        "generation",
        {
            "elapsed_ms": round((time.perf_counter() - started_at) * 1000),
            "cost_usd": 0.0,
            "cost_ils": 0.0,
            "usd_to_ils_rate": 3.058,
            "usd_to_ils_rate_date": "2026-07-28",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "model": "מענה מקומי",
        },
    )
    return HTTPStatus.OK, result


def render_app_html() -> str:
    return render_workspace_html()

def build_retriever_from_environment() -> CanonicalLocalRetriever:
    file_settings: dict[str, str] = {}
    env_path = Path(__file__).with_name(".env")
    if env_path.exists():
        file_settings = _parse_neo4j_env_lines(
            env_path.read_text(encoding="utf-8").splitlines()
        )
    username = (
        os.getenv("NEO4J_USER")
        or os.getenv("NEO4J_USERNAME")
        or file_settings.get("NEO4J_USER")
        or "neo4j"
    )
    password = (os.getenv("NEO4J_PASSWORD") or file_settings.get("NEO4J_PASSWORD", "")).strip()
    
    # If a Bolt/neo4j+s URI is provided, use the BoltQueryExecutor (required for Aura)
    bolt_uri = (
        os.getenv("NEO4J_URI") 
        or file_settings.get("NEO4J_URI")
    )
    
    database = (
        os.getenv("NEO4J_DATABASE")
        or file_settings.get("NEO4J_DATABASE")
        or None
    )
    
    if bolt_uri and (
        bolt_uri.startswith("bolt://") 
        or bolt_uri.startswith("neo4j://") 
        or bolt_uri.startswith("neo4j+s://")
        or bolt_uri.startswith("neo4j+ssc://")
        or bolt_uri.startswith("bolt+ssc://")
    ):
        executor = BoltQueryExecutor(
            uri=bolt_uri,
            username=username,
            password=password,
            database=database,
        )
    else:
        http_uri = (
            os.getenv("NEO4J_HTTP_URI")
            or file_settings.get("NEO4J_HTTP_URI")
            or "http://127.0.0.1:7474"
        )
        executor = ReadOnlyNeo4jHttpClient(
            username=username,
            password=password,
            http_uri=http_uri,
            database=database,
        )
        
    return CanonicalLocalRetriever(executor)


def build_workspace_store() -> LocalConversationStore | Neo4jConversationStore:
    """Use local storage unless a distinct workspace database is explicit."""
    backend = str(os.getenv("CLINICAL_AI_WORKSPACE_BACKEND") or "local").strip().casefold()
    configured_path = str(os.getenv("CLINICAL_AI_WORKSPACE_PATH") or "").strip()
    if backend == "local":
        return LocalConversationStore(
            Path(configured_path) if configured_path else DEFAULT_WORKSPACE_PATH
        )
    if backend != "neo4j":
        raise RuntimeError("CLINICAL_AI_WORKSPACE_BACKEND must be local or neo4j")

    uri = str(os.getenv("CLINICAL_AI_WORKSPACE_NEO4J_URI") or "").strip()
    username = str(os.getenv("CLINICAL_AI_WORKSPACE_NEO4J_USER") or "").strip()
    password = str(os.getenv("CLINICAL_AI_WORKSPACE_NEO4J_PASSWORD") or "").strip()
    database = str(os.getenv("CLINICAL_AI_WORKSPACE_NEO4J_DATABASE") or "").strip()
    if not all((uri, username, password, database)):
        raise RuntimeError("Dedicated workspace Neo4j settings are incomplete")

    knowledge_uri = str(os.getenv("NEO4J_URI") or "").strip()
    knowledge_database = str(os.getenv("NEO4J_DATABASE") or "neo4j").strip()
    if uri == knowledge_uri and database == knowledge_database:
        raise RuntimeError("Workspace storage must not use the canonical knowledge database")
    return Neo4jConversationStore(
        uri=uri,
        username=username,
        password=password,
        database=database,
    )


class LocalQaRequestHandler(BaseHTTPRequestHandler):
    retriever: CanonicalLocalRetriever
    ai_service: AiAssistedAnswerService
    workspace_store: LocalConversationStore | Neo4jConversationStore
    model_router: ModelRouter
    access_token = ""
    request_rate_limiter = RequestRateLimiter(limit=120)
    ai_rate_limiter = RequestRateLimiter(limit=10)
    server_version = "ClinicalAiLocalQa/1.0"

    def _is_authorized(self) -> bool:
        expected = type(self).access_token
        if not expected:
            return True
        header = str(self.headers.get("Authorization") or "").strip()
        supplied = ""
        if header.startswith("Bearer "):
            supplied = header[7:].strip()
        elif header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
                _username, supplied = decoded.split(":", 1)
            except (ValueError, UnicodeDecodeError):
                supplied = ""
        return bool(supplied) and hmac.compare_digest(supplied, expected)

    def _send_unauthorized(self) -> None:
        body = json.dumps({"status": "authentication_required"}).encode("utf-8")
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("WWW-Authenticate", 'Basic realm="Clinical AI", charset="UTF-8"')
        self.end_headers()
        self.wfile.write(body)

    def _guard_request(self, *, ai_request: bool = False) -> bool:
        if not self._is_authorized():
            self._send_unauthorized()
            return False
        client = str(self.client_address[0] if self.client_address else "unknown")
        limiter = self.ai_rate_limiter if ai_request else self.request_rate_limiter
        if not limiter.allow(client):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"status": "rate_limited"},
            )
            return False
        return True

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _parse_multipart(self) -> tuple[list[dict[str, Any]], int]:
        import re as _re
        content_type = self.headers.get('Content-Type', '')
        boundary_match = _re.search(r'boundary=([^\s;]+)', content_type)
        if not boundary_match:
            raise ValueError('No boundary')
        boundary = boundary_match.group(1).encode()
        length = int(self.headers.get('Content-Length', '0'))
        if length <= 0 or length > MAX_UPLOAD_REQUEST_BYTES:
            raise ValueError('Invalid content length for upload')
        body = self.rfile.read(length)
        
        parts = body.split(b'--' + boundary)
        files = []
        order = 1
        for part in parts:
            if b'Content-Disposition' not in part:
                continue
            headers_end = part.find(b'\r\n\r\n')
            if headers_end < 0:
                continue
            header_section = part[:headers_end].decode('utf-8', errors='replace')
            file_data = part[headers_end + 4:]
            if file_data.endswith(b'\r\n'):
                file_data = file_data[:-2]
            
            name_match = _re.search(r'name="([^"]+)"', header_section)
            filename_match = _re.search(r'filename="([^"]+)"', header_section)
            
            if not name_match:
                continue
            field_name = name_match.group(1)
            
            if field_name == 'order':
                order = int(file_data.decode().strip())
            elif filename_match:
                files.append({
                    'filename': filename_match.group(1),
                    'data': file_data
                })
                if len(files) > MAX_UPLOAD_FILES:
                    raise ValueError('Too many files')
        return files, order

    def _read_json_payload(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 5 * 1024 * 1024:  # 5MB limit
            raise ValueError("invalid content length")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        return payload

    def do_GET(self) -> None:
        if not self._guard_request():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/":
            body = render_app_html().encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self';")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/health":
            type(self).ai_service = build_ai_service_from_environment()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "neo4j_running": self.retriever.health(),
                    "mode": "D4_CANONICAL_LOCAL_READ_ONLY",
                    "ai_available": self.ai_service.available,
                    "ai_model": self.ai_service.model,
                },
            )
            return
        if parsed.path == "/api/therapists":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "therapists": self.workspace_store.list_therapists(),
                },
            )
            return
            
        if parsed.path == "/api/models":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "models": self.model_router.get_current_models(),
                },
            )
            return
        
        if parsed.path == "/api/inbox/files":
            import datetime
            inbox_dir = Path("docs_inbox")
            files_list = []
            if inbox_dir.exists() and inbox_dir.is_dir():
                for filename in os.listdir(inbox_dir):
                    if filename.endswith(".meta.json") or filename == ".gitkeep":
                        continue
                    file_path = inbox_dir / filename
                    if not file_path.is_file():
                        continue
                    size_kb = os.path.getsize(file_path) / 1024
                    meta_path = inbox_dir / (filename.rsplit('.', 1)[0] + ".meta.json")
                    has_meta = meta_path.exists()
                    meta_status = "unknown"
                    if has_meta:
                        try:
                            with open(meta_path, "r", encoding="utf-8") as f:
                                meta_status = json.load(f).get("status", "unknown")
                        except Exception:
                            pass
                    
                    created_at = datetime.datetime.fromtimestamp(os.path.getmtime(file_path)).isoformat()
                    files_list.append({
                        "filename": filename,
                        "size_kb": round(size_kb, 2),
                        "has_meta": has_meta,
                        "meta_status": meta_status,
                        "created_at": created_at
                    })
            self._send_json(HTTPStatus.OK, {"status": "ok", "files": files_list})
            return
        
        patients_match = re.match(r"^/api/therapists/([^/]+)/patients$", parsed.path)
        if patients_match:
            therapist_id = patients_match.group(1)
            try:
                patients = self.workspace_store.list_patients(therapist_id)
            except KeyError:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "therapist_not_found"})
                return
            self._send_json(
                HTTPStatus.OK,
                {"status": "ok", "patients": patients},
            )
            return

        conversations_match = re.match(r"^/api/therapists/([^/]+)/patients/([^/]+)/conversations$", parsed.path)
        if conversations_match:
            therapist_id = conversations_match.group(1)
            patient_id = conversations_match.group(2)
            try:
                conversations = self.workspace_store.list_conversations(therapist_id, patient_id)
            except (KeyError, PatientNotFound):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"status": "patient_not_found"},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"status": "ok", "conversations": conversations},
            )
            return
        if parsed.path == "/api/conversation":
            therapist_id = str((query.get("therapist_id") or [""])[0])
            patient_id = str((query.get("patient_id") or [""])[0])
            conversation_id = str(
                (query.get("conversation_id") or [""])[0]
            )
            try:
                conversation = self.workspace_store.get_conversation(
                    therapist_id,
                    patient_id,
                    conversation_id,
                )
            except (KeyError, PatientNotFound, ConversationNotFound):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"status": "conversation_not_found"},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"status": "ok", "conversation": conversation},
            )
            return
            
        if parsed.path == "/api/inbox/progress":
            base_dir = Path(__file__).parent
            progress_path = base_dir / "out" / "local_runtime" / "progress.json"
            if not progress_path.exists():
                self._send_json(HTTPStatus.OK, {"status": "idle"})
                return
            try:
                with open(progress_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._send_json(HTTPStatus.OK, data)
            except Exception:
                self._send_json(HTTPStatus.OK, {"status": "idle"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._guard_request(ai_request=parsed.path == "/api/ask"):
            return
        post_patients_match = re.match(r"^/api/therapists/([^/]+)/patients$", parsed.path)
        post_conversations_match = re.match(r"^/api/therapists/([^/]+)/patients/([^/]+)/conversations$", parsed.path)
        
        if parsed.path not in {
            "/api/therapists",
            "/api/ask",
            "/api/intake",
            "/api/intake/upload",
            "/api/inbox/process",
        } and not post_conversations_match and not post_patients_match:
            self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})
            return
            
        if parsed.path == "/api/intake/upload":
            try:
                files, order = self._parse_multipart()
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "invalid_request", "answer_text": str(e)})
                return
            
            if not files or any(
                not _valid_uploaded_file(str(item.get("filename") or ""), item.get("data") or b"")
                for item in files
            ):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "invalid_upload"},
                )
                return

            import uuid
            inbox_dir = Path("docs_inbox")
            os.makedirs(inbox_dir, exist_ok=True)
            
            authority = "UNKNOWN"
            if order == 1:
                authority = "METHOD_PRIMARY"
            elif order == 2:
                authority = "SECONDARY_INTERPRETIVE"
            elif order == 3:
                authority = "UNVERIFIED"

            ids = []
            count = 0
            for file_info in files:
                orig_name = file_info['filename']
                ext = ""
                if '.' in orig_name:
                    ext = "." + orig_name.rsplit('.', 1)[-1].lower()
                
                material_id = str(uuid.uuid4())
                file_name = f"material_{material_id}{ext}"
                file_path = inbox_dir / file_name
                meta_path = inbox_dir / f"material_{material_id}.meta.json"
                
                with open(file_path, "wb") as f:
                    f.write(file_info['data'])
                
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump({
                        "id": material_id,
                        "order": order,
                        "authority": authority,
                        "status": "pending",
                        "original_filename": orig_name
                    }, f, ensure_ascii=False, indent=2)
                
                ids.append(material_id)
                count += 1
            
            self._send_json(HTTPStatus.CREATED, {"status": "created", "count": count, "ids": ids})
            return

        try:
            payload = self._read_json_payload()
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"status": "invalid_request", "answer_text": "בקשה לא תקינה."},
            )
            return
        if parsed.path == "/api/therapists":
            try:
                therapist = self.workspace_store.create_therapist(
                    str(payload.get("name") or "")
                )
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "invalid_therapist_name"},
                )
                return
            self._send_json(
                HTTPStatus.CREATED,
                {"status": "created", "therapist": therapist},
            )
            return

        if post_patients_match:
            therapist_id = post_patients_match.group(1)
            try:
                patient = self.workspace_store.create_patient(
                    therapist_id,
                    str(payload.get("name") or "")
                )
            except KeyError:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"status": "therapist_not_found"},
                )
                return
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "invalid_patient_name"},
                )
                return
            self._send_json(
                HTTPStatus.CREATED,
                {"status": "created", "patient": patient},
            )
            return
        if post_conversations_match:
            therapist_id = post_conversations_match.group(1)
            patient_id = post_conversations_match.group(2)
            try:
                conversation = self.workspace_store.create_conversation(
                    therapist_id=therapist_id,
                    patient_id=patient_id,
                    title=str(payload.get("title") or "שיחה חדשה"),
                )
            except (KeyError, PatientNotFound):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"status": "patient_not_found"},
                )
                return
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "invalid_conversation"},
                )
                return
            self._send_json(
                HTTPStatus.CREATED,
                {"status": "created", "conversation": conversation},
            )
            return

        if parsed.path == "/api/intake":
            content_text = str(payload.get("content") or "")
            order = payload.get("order", 1)
            if not content_text:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "missing_content"})
                return
            if len(content_text) > MAX_MESSAGE_CHARS:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"status": "content_too_long", "max_characters": MAX_MESSAGE_CHARS},
                )
                return
            
            import uuid
            material_id = str(uuid.uuid4())
            
            authority = "UNKNOWN"
            if order == 1:
                authority = "METHOD_PRIMARY"
            elif order == 2:
                authority = "SECONDARY_INTERPRETIVE"
            elif order == 3:
                authority = "UNVERIFIED"
            
            inbox_dir = Path("docs_inbox")
            os.makedirs(inbox_dir, exist_ok=True)
            
            file_path = os.path.join(inbox_dir, f"material_{material_id}.txt")
            meta_path = os.path.join(inbox_dir, f"material_{material_id}.meta.json")
            
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(content_text)
                
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({
                    "id": material_id,
                    "order": order,
                    "authority": authority,
                    "status": "pending"
                }, f, ensure_ascii=False, indent=2)
                
            self._send_json(
                HTTPStatus.CREATED,
                {"status": "queued", "id": material_id},
            )
            return

        if parsed.path == "/api/inbox/process":
            # No active ingestion worker is attached to this local workspace.
            # Fail closed instead of claiming that protected graph processing ran.
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "status": "processing_unavailable",
                    "answer_text": "The ingestion worker is not enabled in this workspace.",
                },
            )
            return

        therapist_id = str(payload.get("therapist_id") or "")
        patient_id = str(payload.get("patient_id") or "")
        conversation_id = str(payload.get("conversation_id") or "")
        conversation: dict[str, Any] | None = None
        if therapist_id and patient_id and conversation_id:
            try:
                conversation = self.workspace_store.get_conversation(
                    therapist_id,
                    patient_id,
                    conversation_id,
                )
            except (KeyError, PatientNotFound, ConversationNotFound):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {
                        "status": "conversation_or_patient_not_found",
                        "message": "השיחה או המטופל לא נמצאו (ייתכן שהשרת הופעל מחדש). רענן את העמוד כדי להתחיל מחדש."
                    },
                )
                return
        if payload.get("use_ai") is True:
            type(self).ai_service = build_ai_service_from_environment()
            
            if payload.get("auto_route") is True:
                payload["ai_model"] = self.model_router.get_model_id("pro")
                
        if parsed.path == "/api/ask":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def progress_callback(msg: str) -> None:
                try:
                    line = json.dumps({"progress": msg}, ensure_ascii=False) + "\n"
                    self.wfile.write(line.encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    pass

            status, response = handle_ask(
                self.retriever,
                payload,
                ai_service=self.ai_service,
                conversation_history=(
                    list(conversation.get("messages") or [])
                    if conversation is not None
                    else None
                ),
                conversation_summary=(
                    str(conversation.get("summary") or "")
                    if conversation is not None
                    else ""
                ),
                progress_callback=progress_callback,
            )
            
            if status == HTTPStatus.OK and conversation is not None:
                question = str(payload.get("question") or "").strip()
                self.workspace_store.append_message(
                    therapist_id=therapist_id,
                    patient_id=patient_id,
                    conversation_id=conversation_id,
                    role="user",
                    content=question,
                )
                assistant_metadata = {
                    "generation": response.get("generation") or {},
                    "response_type": response.get("response_type") or "answer",
                    "ai_model": response.get("ai_model"),
                    "mode": response.get("mode"),
                    "release_id": response.get("release_id"),
                    "quality_reviewed": bool(
                        response.get("quality_reviewed")
                    ),
                    "retrieval_stats": response.get("ai_context") or {},
                    "evidence": {
                        "matches": list(response.get("matches") or [])[:12],
                        "canonical_relations": list(
                            response.get("canonical_relations") or []
                        )[:24],
                        "approved_source_evidence": list(
                            response.get("approved_source_evidence") or []
                        )[:24],
                    },
                }
                self.workspace_store.append_message(
                    therapist_id=therapist_id,
                    patient_id=patient_id,
                    conversation_id=conversation_id,
                    role="assistant",
                    content=str(response.get("answer_text") or ""),
                    metadata=assistant_metadata,
                )
                if response.get("conversation_summary") is not None:
                    self.workspace_store.update_summary(
                        therapist_id=therapist_id,
                        patient_id=patient_id,
                        conversation_id=conversation_id,
                        summary=str(response.get("conversation_summary") or ""),
                    )
                if conversation.get("title") == "שיחה חדשה":
                    if self.ai_service and self.ai_service.available:
                        new_title = self.ai_service.generate_title(question, requested_model=payload.get("ai_model"))
                        if new_title and new_title != "שיחה חדשה":
                            self.workspace_store.update_title(
                                therapist_id=therapist_id,
                                patient_id=patient_id,
                                conversation_id=conversation_id,
                                title=new_title
                            )
                    else:
                        self.workspace_store.set_title_from_first_question(
                            therapist_id=therapist_id,
                            patient_id=patient_id,
                            conversation_id=conversation_id,
                            question=question,
                        )
            response["conversation_id"] = conversation_id
            
            # Send the final payload as the last NDJSON line
            try:
                # If there was an error in handle_ask, status might be 400. We pass it in response.
                if status != HTTPStatus.OK:
                    response["status_code"] = int(status)
                line = json.dumps(response, ensure_ascii=False) + "\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except Exception:
                pass
            return
            
        # Fallback for any unknown paths that somehow reached here
        self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})

    def do_DELETE(self) -> None:
        if not self._guard_request():
            return
        parsed = urlparse(self.path)
        delete_therapist_match = re.match(r"^/api/therapists/([^/]+)$", parsed.path)
        
        if delete_therapist_match:
            therapist_id = delete_therapist_match.group(1)
            try:
                self.workspace_store.delete_therapist(therapist_id)
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            except KeyError:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})
            return

        if parsed.path == "/api/conversation":
            query = parse_qs(parsed.query)
            therapist_id = query.get("therapist_id", [""])[0]
            patient_id = query.get("patient_id", [""])[0]
            conversation_id = query.get("conversation_id", [""])[0]
            if not therapist_id or not patient_id or not conversation_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "missing_parameters"})
                return
            try:
                self.workspace_store.delete_conversation(therapist_id, patient_id, conversation_id)
                self._send_json(HTTPStatus.OK, {"status": "ok"})
            except KeyError:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})

    def do_PUT(self) -> None:
        if not self._guard_request():
            return
        parsed = urlparse(self.path)
        put_therapist_match = re.match(r"^/api/therapists/([^/]+)$", parsed.path)
        put_patient_match = re.match(r"^/api/therapists/([^/]+)/patients/([^/]+)$", parsed.path)
        
        if not put_therapist_match and not put_patient_match:
            self._send_json(HTTPStatus.NOT_FOUND, {"status": "not_found"})
            return
            
        try:
            payload = self._read_json_payload()
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"status": "invalid_request", "answer_text": "שגיאה בפורמט הבקשה."},
            )
            return

        if put_therapist_match:
            therapist_id = put_therapist_match.group(1)
            try:
                therapist = self.workspace_store.rename_therapist(
                    therapist_id,
                    str(payload.get("name") or "")
                )
            except KeyError:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "therapist_not_found"})
                return
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "invalid_therapist_name"})
                return
            self._send_json(HTTPStatus.OK, {"status": "ok", "therapist": therapist})
            return

        if put_patient_match:
            therapist_id = put_patient_match.group(1)
            patient_id = put_patient_match.group(2)
            try:
                patient = self.workspace_store.rename_patient(
                    therapist_id,
                    patient_id,
                    str(payload.get("name") or "")
                )
            except (KeyError, PatientNotFound):
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "patient_or_therapist_not_found"})
                return
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "invalid_patient_name"})
                return
            self._send_json(HTTPStatus.OK, {"status": "ok", "patient": patient})
            return

    def log_message(self, _format: str, *args: Any) -> None:
        return


def main() -> None:
    # Support standard PaaS environments (like Render) which inject PORT
    host = os.getenv("LOCAL_QA_HOST", "0.0.0.0" if os.getenv("PORT") else "127.0.0.1")
    port = int(os.getenv("LOCAL_QA_PORT", os.getenv("PORT", "8765")))
    LocalQaRequestHandler.access_token = _validated_access_token(host)
    LocalQaRequestHandler.retriever = build_retriever_from_environment()
    LocalQaRequestHandler.ai_service = build_ai_service_from_environment()
    LocalQaRequestHandler.workspace_store = build_workspace_store()
    
    router = ModelRouter(
        allow_network_refresh=_env_true(
            os.getenv("CLINICAL_AI_REFRESH_MODEL_CATALOG")
        )
    )
    router.start_background_refresh()
    LocalQaRequestHandler.model_router = router
    
    server = ThreadingHTTPServer((host, port), LocalQaRequestHandler)
    print(f"שרת Clinical AI הופעל בהצלחה!")
    print(f"היכנס לדפדפן בכתובת: http://{host if host != '0.0.0.0' else 'localhost'}:{port}/")
    print(f"לחץ על Ctrl+C כדי לכבות את השרת.")
    server.serve_forever()


if __name__ == "__main__":
    main()
