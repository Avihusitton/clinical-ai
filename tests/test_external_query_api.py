from __future__ import annotations

import ast
import io
import json
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from external_query_api import (
    ExternalQueryRejected,
    ExternalQueryService,
    _Handler,
    _is_loopback_uri,
    _question_hmac,
    create_server,
    production_config_ready,
    production_query_runner,
)

TOKEN = "t" * 32


class FakeRunner:
    def __init__(self): self.questions = []
    def __call__(self, question):
        self.questions.append(question)
        return {"answer_text": "UNIQUE_PRIVATE_ANSWER", "generation": {"model": "fake"}, "quality_reviewed": True, "limitations": []}


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.path = Path(self.temp.name) / "jobs.json"; self.runner = FakeRunner()
        self.service = ExternalQueryService(self.runner, self.path, hash_key=TOKEN.encode())
    def tearDown(self): self.service.close(); self.temp.cleanup()
    def test_ledger_excludes_content_and_success_is_memory_only(self):
        key = str(uuid.uuid4()); question = "UNIQUE_PRIVATE_QUESTION"
        status, job = self.service.submit(question, key)
        self.assertEqual(202, status); self.assertEqual(job["query_id"], job["status_url"].rsplit("/", 1)[1])
        deadline = time.time() + 2
        while self.service.get(job["query_id"])[1]["status"] != "succeeded" and time.time() < deadline: time.sleep(.02)
        public = self.service.get(job["query_id"])[1]
        self.assertEqual("UNIQUE_PRIVATE_ANSWER", public["answer"]); self.assertTrue(public["quality_reviewed"])
        ledger = self.path.read_text(encoding="utf-8")
        self.assertNotIn(question, ledger); self.assertNotIn("UNIQUE_PRIVATE_ANSWER", ledger)
        self.assertIn("question_sha256", ledger); self.assertIn("result_metadata", ledger)  # metadata key is intentionally absent when only volatile result exists
        self.assertNotIn("question", self.service.jobs[job["query_id"]])
    def test_idempotency_rate_and_queue(self):
        key = str(uuid.uuid4()); self.assertEqual(202, self.service.submit("q", key)[0])
        self.assertEqual(202, self.service.submit("q", key)[0]); self.assertEqual(409, self.service.submit("other", key)[0])
        for _ in range(4): self.assertEqual(202, self.service.submit("q", str(uuid.uuid4()))[0])
        self.assertEqual(429, self.service.submit("q", str(uuid.uuid4()))[0])
        self.service.close(); self.service = ExternalQueryService(lambda _q: time.sleep(.5), Path(self.temp.name) / "queue.json", hash_key=TOKEN.encode())
        for _ in range(10):
            self.assertEqual(202, self.service.submit("q", str(uuid.uuid4()))[0]); self.service.requests.clear()
        self.assertEqual(503, self.service.submit("q", str(uuid.uuid4()))[0])
    def test_restart_fails_pending_and_corrupt_cache_degrades(self):
        self.service.close()
        running, queued = str(uuid.uuid4()), str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        self.path.write_text(json.dumps({"jobs": [
            {"id": running, "idempotency_sha256": "a", "question_sha256": "b", "status": "running", "created_at": now},
            {"id": queued, "idempotency_sha256": "c", "question_sha256": "d", "status": "queued", "created_at": now},
        ]}), encoding="utf-8")
        self.service = ExternalQueryService(self.runner, self.path, hash_key=TOKEN.encode())
        self.assertEqual("service_restarted", self.service.get(running)[1]["error_code"])
        self.assertEqual("failed", self.service.get(queued)[1]["status"]); self.assertNotIn("q", self.runner.questions)
        self.service.close(); self.path.write_text("{broken", encoding="utf-8")
        self.service = ExternalQueryService(self.runner, self.path, hash_key=TOKEN.encode())
        self.assertFalse(self.service.storage_ready); self.assertEqual(503, self.service.submit("q", str(uuid.uuid4()))[0])
        self.assertEqual("{broken", self.path.read_text(encoding="utf-8"))

    def test_ttl_removes_idempotency_mapping_and_restart_hides_completed_result(self):
        self.service.close()
        current = [datetime.now(timezone.utc)]
        self.service = ExternalQueryService(self.runner, self.path, now=lambda: current[0], hash_key=TOKEN.encode())
        key = str(uuid.uuid4())
        status, job = self.service.submit("ttl question", key)
        self.assertEqual(202, status)
        deadline = time.time() + 2
        while self.service.get(job["query_id"])[1]["status"] != "succeeded" and time.time() < deadline: time.sleep(.02)
        self.service.close()
        self.service = ExternalQueryService(self.runner, self.path, now=lambda: current[0], hash_key=TOKEN.encode())
        self.assertEqual("result_unavailable_after_restart", self.service.get(job["query_id"])[1]["error_code"])
        current[0] += timedelta(hours=25)
        self.assertEqual(404, self.service.get(job["query_id"])[0])
        self.assertEqual(202, self.service.submit("ttl question", key)[0])

    def test_allowlist_hmac_accepts_only_preapproved_synthetic_question(self):
        self.service.close()
        approved = "approved synthetic question"
        digest = _question_hmac(approved, TOKEN.encode())
        self.service = ExternalQueryService(
            self.runner,
            self.path,
            hash_key=TOKEN.encode(),
            allowed_question_hashes={digest},
        )
        self.assertEqual(202, self.service.submit(approved, str(uuid.uuid4()))[0])
        status, body = self.service.submit("unapproved question", str(uuid.uuid4()))
        self.assertEqual(400, status)
        self.assertEqual("synthetic_question_not_allowlisted", body["error"])

    def test_close_during_runner_prevents_late_success_update(self):
        self.service.close()
        started, release = Event(), Event()
        def blocking_runner(_question):
            started.set(); release.wait(2); return {"answer_text": "late answer"}
        self.service = ExternalQueryService(blocking_runner, self.path, hash_key=TOKEN.encode())
        _, job = self.service.submit("safe", str(uuid.uuid4()))
        self.assertTrue(started.wait(1))
        self.service.close()
        release.set(); time.sleep(.05)
        record = self.service.jobs[job["query_id"]]
        self.assertEqual("failed", record["status"])
        self.assertEqual("service_stopped", record["error_code"])
        self.assertNotIn("answer", record)

    def test_worker_persists_only_bounded_safe_failure_code(self):
        self.service.close()

        def rejected(_question):
            raise ExternalQueryRejected("http_401")

        self.service = ExternalQueryService(rejected, self.path, hash_key=TOKEN.encode())
        _, job = self.service.submit("safe", str(uuid.uuid4()))
        deadline = time.time() + 2
        while self.service.get(job["query_id"])[1]["status"] != "failed" and time.time() < deadline:
            time.sleep(.02)
        self.assertEqual("http_401", self.service.get(job["query_id"])[1]["error_code"])
        self.assertEqual("query_failed", ExternalQueryRejected("unsafe detail: secret").safe_code)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.service = ExternalQueryService(FakeRunner(), Path(self.temp.name) / "jobs.json", hash_key=TOKEN.encode())
    def tearDown(self): self.service.close(); self.temp.cleanup()
    def handler(self, path, data=b"", headers=None):
        handler = object.__new__(_Handler); handler.path, handler.rfile, handler.headers, handler.service, handler.token = path, io.BytesIO(data), headers or {}, self.service, TOKEN
        handler.responses = []; handler._send = lambda status, body, retry_after=False: handler.responses.append((int(status), body, retry_after))
        return handler
    def post(self, payload, **extra):
        data = json.dumps(payload).encode(); headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", "Content-Length": str(len(data)), "Idempotency-Key": str(uuid.uuid4()), **extra}
        return self.handler("/api/v1/queries", data, headers)
    def test_auth_privacy_limits_uuid_and_retry(self):
        h = self.handler("/api/v1/health"); h.do_GET(); self.assertEqual(401, h.responses[-1][0])
        h = self.post({"question": "safe", "data_classification": "synthetic"}); h.do_POST(); self.assertEqual((202, True), (h.responses[-1][0], h.responses[-1][2]))
        h = self.post({"question": "x@example.com", "data_classification": "synthetic"}); h.do_POST(); self.assertEqual("identifier_detected", h.responses[-1][1]["error"])
        h = self.post({"question": "safe", "data_classification": "synthetic"}, **{"Idempotency-Key": str(uuid.uuid1())}); h.do_POST(); self.assertEqual(400, h.responses[-1][0])
        h = self.post({"question": "safe", "data_classification": "synthetic"}, **{"Content-Type": "text/plain"}); h.do_POST(); self.assertEqual("content_type_required", h.responses[-1][1]["error"])
        huge = "x" * 100001; h = self.post({"question": huge, "data_classification": "synthetic"}); h.do_POST(); self.assertEqual(400, h.responses[-1][0])
    def test_routes_methods_and_degraded_health(self):
        health = self.handler("/api/v1/health", headers={"Authorization": "Bearer " + TOKEN}); health.do_GET(); self.assertEqual(200, health.responses[-1][0])
        unknown = self.handler("/nope"); unknown.do_OPTIONS(); self.assertEqual(404, unknown.responses[-1][0])
        known = self.handler("/api/v1/queries"); known.do_DELETE(); self.assertEqual(401, known.responses[-1][0])
        known = self.handler("/api/v1/queries", headers={"Authorization": "Bearer " + TOKEN}); known.do_DELETE(); self.assertEqual(405, known.responses[-1][0])
        self.service.storage_ready = False
        health = self.handler("/api/v1/health", headers={"Authorization": "Bearer " + TOKEN}); health.do_GET(); self.assertEqual((503, True), (health.responses[-1][0], health.responses[-1][2]))
    def test_loopback_and_static_forbidden_imports(self):
        with self.assertRaises(ValueError): create_server("0.0.0.0", 0, token=TOKEN)
        with self.assertRaises(ValueError): create_server(token="short")
        with self.assertRaises(ValueError): create_server(token=TOKEN)
        tree = ast.parse(Path("external_query_api.py").read_text(encoding="utf-8")); forbidden = {"requests", "neo4j", "socket", "subprocess"}
        imports = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
        self.assertFalse(imports & forbidden)

    def test_strict_loopback_uri_and_bind_failure_cleanup(self):
        self.assertTrue(_is_loopback_uri("bolt://127.0.0.1:7687"))
        self.assertTrue(_is_loopback_uri("neo4j://[::1]:7687"))
        for uri in ("bolt://localhost:7687", "http://127.0.0.1:7474", "bolt://127.0.0.1", "neo4j+s://example.com:7687"):
            self.assertFalse(_is_loopback_uri(uri))
        with patch.dict("os.environ", {"CLINICAL_AI_EXTERNAL_ALLOWED_QUESTION_HMACS": "digest"}, clear=False), \
                patch("external_query_api.ThreadingHTTPServer", side_effect=OSError("bind failed")), \
                patch("external_query_api.ExternalQueryService.close") as close:
            with self.assertRaises(OSError):
                create_server(token=TOKEN, query_runner=FakeRunner())
            close.assert_called_once()


class ProductionRunnerTests(unittest.TestCase):
    def env(self):
        return patch.dict("os.environ", {
            "CLINICAL_AI_EXTERNAL_NEO4J_URI": "bolt://127.0.0.1:7687",
            "CLINICAL_AI_EXTERNAL_NEO4J_USER": "external-reader",
            "CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD": "not-a-real-secret",
            "CLINICAL_AI_EXTERNAL_NEO4J_DATABASE": "neo4j",
            "CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED": "true",
        }, clear=True)

    def test_production_readiness_pings_and_closes_local_retriever(self):
        retriever, executor, ai_service = Mock(), Mock(), Mock()
        retriever.health.return_value = True
        ai_service.available, ai_service.model = True, "deepseek/deepseek-v4-pro"
        with self.env(), patch("external_query_api._build_external_retriever", return_value=(retriever, executor)), \
                patch("external_query_api._build_external_ai_service", return_value=ai_service):
            self.assertTrue(production_config_ready())
        executor.driver.close.assert_called_once()

    def test_production_runner_requires_two_stage_quality_and_closes_driver(self):
        retriever, executor, ai_service = Mock(), Mock(), Mock()
        valid = {
            "answer_text": "answer", "ai_status": "answered", "quality_reviewed": True,
            "generation": {"model": "deepseek/deepseek-v4-pro", "stages": 2},
        }
        with self.env(), patch("external_query_api.production_config_ready", return_value=True), \
                patch("external_query_api._build_external_retriever", return_value=(retriever, executor)), \
                patch("external_query_api._build_external_ai_service", return_value=ai_service), \
                patch("external_query_api._run_grounded_query", return_value=(200, valid)):
            self.assertEqual("answer", production_query_runner("safe")["answer_text"])
        executor.driver.close.assert_called_once()

        for invalid in (
            {**valid, "quality_reviewed": False},
            {**valid, "generation": {"model": "deepseek/deepseek-v4-pro", "stages": 1}},
            {**valid, "generation": {"model": "unapproved", "stages": 2}},
        ):
            executor = Mock()
            with self.env(), patch("external_query_api.production_config_ready", return_value=True), \
                    patch("external_query_api._build_external_retriever", return_value=(retriever, executor)), \
                    patch("external_query_api._build_external_ai_service", return_value=ai_service), \
                    patch("external_query_api._run_grounded_query", return_value=(200, invalid)):
                with self.assertRaises(ExternalQueryRejected):
                    production_query_runner("safe")
            executor.driver.close.assert_called_once()

    def test_production_runner_surfaces_only_safe_ai_error_code(self):
        retriever, executor, ai_service = Mock(), Mock(), Mock()
        unavailable = {"answer_text": "local", "ai_status": "unavailable", "ai_error_code": "http_402"}
        with self.env(), patch("external_query_api.production_config_ready", return_value=True), \
                patch("external_query_api._build_external_retriever", return_value=(retriever, executor)), \
                patch("external_query_api._build_external_ai_service", return_value=ai_service), \
                patch("external_query_api._run_grounded_query", return_value=(200, unavailable)):
            with self.assertRaisesRegex(ExternalQueryRejected, "http_402"):
                production_query_runner("safe")
        executor.driver.close.assert_called_once()

        executor = Mock()
        unavailable["ai_error_category"] = "data_policy"
        with self.env(), patch("external_query_api.production_config_ready", return_value=True), \
                patch("external_query_api._build_external_retriever", return_value=(retriever, executor)), \
                patch("external_query_api._build_external_ai_service", return_value=ai_service), \
                patch("external_query_api._run_grounded_query", return_value=(200, unavailable)):
            with self.assertRaisesRegex(ExternalQueryRejected, "provider_data_policy_unavailable"):
                production_query_runner("safe")
        executor.driver.close.assert_called_once()
