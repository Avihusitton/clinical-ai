from __future__ import annotations

import ast
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import local_agent_context as adapter


ROOT = Path(__file__).resolve().parents[1]
VALID_ENV = {
    "CLINICAL_AI_EXTERNAL_NEO4J_URI": "bolt://127.0.0.1:7687",
    "CLINICAL_AI_EXTERNAL_NEO4J_USER": "clinical_api_reader",
    "CLINICAL_AI_EXTERNAL_NEO4J_PASSWORD": "test-secret",
    "CLINICAL_AI_EXTERNAL_NEO4J_DATABASE": "clinical-api-staging",
    "CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED": "true",
}
VALID_REQUEST = {
    "question": "מהי עצמאות רגשית?",
    "data_classification": "synthetic",
    "purpose": "marketing_content",
}


class FakeDriver:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeExecutor:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.driver = FakeDriver()
        self.__class__.instances.append(self)

    def run(self, _query, _parameters=None):
        return [{"status": "APPROVED"}]


class FakeRetriever:
    result = {
        "status": "answered",
        "matches": [{
            "card_id": "MUST-NOT-LEAK",
            "entry_name": "עצמאות רגשית",
            "entry_type": "concept",
            "definition": "הגדרה מאושרת",
            "source_based_definition": "הגדרת מקור",
            "exact_source": "מקור מאושר",
            "short_example": "דוגמה",
            "common_mistakes": "טעות",
            "editorial_note": "הערה",
            "therapeutic_contexts": ["הקשר"],
            "related_techniques": ["MUST-NOT-LEAK"],
            "related_exercises": ["MUST-NOT-LEAK"],
            "certainty": "high",
        }],
        "canonical_relations": [{
            "source_id": "MUST-NOT-LEAK",
            "source_name": "עצמאות רגשית",
            "relation_type": "SEE_ALSO",
            "relation_label": "ראו גם",
            "target_id": "MUST-NOT-LEAK",
            "target_name": "נזקקות",
            "target_definition": "הגדרה",
            "direction": "OUTGOING",
            "evidence_locator": "עמוד מאושר",
            "certainty": "high",
        }],
        "approved_source_evidence": [{
            "source_document_id": "MUST-NOT-LEAK",
            "entry_name": "עצמאות רגשית",
            "source_type": "book",
            "source_authority": "METHOD_PRIMARY",
            "evidence_locator": "עמוד מאושר",
            "evidence_type": "definition",
            "certainty": "high",
        }],
        "quarantined_context": ["MUST-NOT-LEAK"],
        "answer_text": "MUST-NOT-LEAK",
        "limitations": ["מידע קנוני בלבד"],
    }

    def __init__(self, executor):
        self.executor = executor

    def health(self):
        return True

    def answer(self, _question):
        return self.result


def _run(request=VALID_REQUEST, *, env=VALID_ENV, retriever=FakeRetriever, executor=FakeExecutor):
    FakeExecutor.instances.clear()
    return adapter.build_local_context(
        dict(request),
        environ=dict(env),
        executor_factory=executor,
        retriever_factory=retriever,
    )


class LocalAgentContextTests(unittest.TestCase):
    def test_ready_output_is_bounded_structured_evidence_without_forbidden_content(self):
        result = _run()
        self.assertEqual("ready", result["status"])
        self.assertEqual("1.0", result["schema_version"])
        self.assertEqual("LOCAL_AGENT_D4_CONTEXT_ONLY", result["mode"])
        self.assertEqual(adapter.DICTIONARY_RELEASE_ID, result["dictionary_release_id"])
        self.assertRegex(result["request_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            {"performed": False, "provider": None, "openrouter_calls": 0},
            result["generation"],
        )
        self.assertEqual("marketing_content", result["purpose"])
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(encoded), adapter.MAX_OUTPUT_BYTES)
        self.assertNotIn("מהי עצמאות רגשית?", encoded.decode("utf-8"))
        self.assertNotIn("MUST-NOT-LEAK", encoded.decode("utf-8"))
        self.assertNotIn("answer_text", encoded.decode("utf-8"))
        self.assertNotIn("quarantined", encoded.decode("utf-8"))
        self.assertTrue(FakeExecutor.instances[0].driver.closed)

    def test_privacy_and_contract_rejections_happen_before_database_construction(self):
        for unsafe in (
            "כתבו אל test@example.com",
            "התקשרו ל-050-1234567",
            "מספר 123456789",
        ):
            request = dict(VALID_REQUEST, question=unsafe)
            self.assertEqual("privacy_rejected", _run(request)["code"])
            self.assertEqual([], FakeExecutor.instances)
        for request in (
            {**VALID_REQUEST, "extra": "field"},
            dict(VALID_REQUEST, data_classification="clinical"),
            dict(VALID_REQUEST, purpose="patient_advice"),
            dict(VALID_REQUEST, question=""),
        ):
            self.assertEqual("blocked", _run(request)["status"])
            self.assertEqual([], FakeExecutor.instances)

    def test_configuration_is_loopback_explicit_reader_and_confirmed_read_only(self):
        rejected = (
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_URI="bolt://localhost:7687"),
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_URI="bolt://127.0.0.1"),
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_URI="neo4j+s://example.com:7687"),
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_USER="neo4j"),
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_DATABASE="neo4j"),
            dict(VALID_ENV, CLINICAL_AI_EXTERNAL_NEO4J_READ_ONLY_CONFIRMED="false"),
        )
        for env in rejected:
            self.assertEqual("configuration_rejected", _run(env=env)["code"])
            self.assertEqual([], FakeExecutor.instances)
        self.assertTrue(adapter._is_strict_loopback_uri("neo4j://[::1]:7687"))

    def test_every_status_uses_the_safe_contract_envelope(self):
        blocked = _run(dict(VALID_REQUEST, data_classification="clinical"))

        class NotFound(FakeRetriever):
            result = {"status": "not_found"}

        for result in (blocked, _run(retriever=NotFound)):
            self.assertEqual("1.0", result["schema_version"])
            self.assertEqual("LOCAL_AGENT_D4_CONTEXT_ONLY", result["mode"])
            self.assertEqual(adapter.DICTIONARY_RELEASE_ID, result["dictionary_release_id"])
            self.assertFalse(result["generation"]["performed"])
            self.assertEqual(0, result["generation"]["openrouter_calls"])
        self.assertIsNone(blocked["request_sha256"])

    def test_status_mapping_and_driver_close(self):
        class NotFound(FakeRetriever):
            result = {"status": "not_found"}

        class Unavailable(FakeRetriever):
            def health(self):
                return False

        class EmptyGraph(FakeExecutor):
            def run(self, _query, _parameters=None):
                return []

        self.assertEqual("not_found", _run(retriever=NotFound)["status"])
        self.assertTrue(FakeExecutor.instances[0].driver.closed)
        self.assertEqual("database_unavailable", _run(retriever=Unavailable)["status"])
        self.assertTrue(FakeExecutor.instances[0].driver.closed)
        self.assertEqual("graph_not_ready", _run(executor=EmptyGraph)["status"])
        self.assertTrue(EmptyGraph.instances[0].driver.closed)

    def test_caps_entries_relations_and_response_size(self):
        class Huge(FakeRetriever):
            result = dict(FakeRetriever.result)
            result["matches"] = [
                {"entry_name": f"entry-{index}", "definition": "א" * 10000}
                for index in range(30)
            ]
            result["canonical_relations"] = [
                {"source_name": "א", "target_name": "ב", "target_definition": "ג" * 5000}
                for _ in range(80)
            ]
            result["approved_source_evidence"] = [
                {"entry_name": "א", "evidence_locator": "ב" * 5000}
                for _ in range(80)
            ]

        result = _run(retriever=Huge)
        self.assertEqual("ready", result["status"])
        self.assertLessEqual(len(result["evidence"]["entries"]), 10)
        self.assertLessEqual(len(result["evidence"]["relations"]), 36)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode("utf-8")), 32000)

    def test_cli_is_json_only_and_does_not_emit_tracebacks(self):
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(VALID_REQUEST).encode("utf-8")))
        stdout_bytes = io.BytesIO()
        stdout = io.TextIOWrapper(stdout_bytes, write_through=True)
        with patch.object(adapter.sys, "stdin", stdin), patch.object(adapter.sys, "stdout", stdout), patch.dict(os.environ, VALID_ENV, clear=True), patch.object(adapter, "BoltQueryExecutor", FakeExecutor), patch.object(adapter, "CanonicalLocalRetriever", FakeRetriever):
            self.assertEqual(0, adapter.main())
        response = json.loads(stdout_bytes.getvalue().decode("utf-8"))
        self.assertEqual("ready", response["status"])

    def test_adapter_has_no_llm_http_logging_or_cache_dependency(self):
        source = (ROOT / "local_agent_context.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertTrue({"requests", "httpx", "urllib3"}.isdisjoint(imported))
        lowered = source.lower()
        self.assertNotIn("openrouter_endpoint", lowered)
        self.assertNotIn("ai_assisted_answer", lowered)
        self.assertNotIn("model_router", lowered)
        self.assertNotIn("logging", lowered)
        self.assertNotIn("write_text", lowered)

    def test_windows_launcher_and_skill_are_secret_safe_and_registered(self):
        launcher = (ROOT / "invoke_local_agent_context.ps1").read_text(encoding="utf-8")
        self.assertIn("'User'", launcher)
        self.assertIn("'Process'", launcher)
        self.assertNotIn("OPENROUTER", launcher)
        self.assertNotIn("[string]$PythonPath", launcher)
        self.assertIn("System.Text.UTF8Encoding", launcher)
        self.assertNotIn("Write-Host $value", launcher)
        manifest = json.loads((ROOT / ".agents" / "skills.json").read_text(encoding="utf-8"))
        self.assertIn(
            {"path": "skills/clinical-ai-local-knowledge"},
            manifest["entries"],
        )


if __name__ == "__main__":
    unittest.main()
