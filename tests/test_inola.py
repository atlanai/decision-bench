import io
import json
import unittest
from unittest import mock

from decision_bench import adapters, inola, scoring
from decision_bench.errors import CallError
from test_adapters import CASE

import fixtures


class _FakeHTTPResponse:
    def __init__(self, body, status=200):
        self._body = json.dumps(body).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class InolaAdapter(unittest.TestCase):
    def test_inola_request_and_native_scoring(self):
        case = CASE
        q = case["questions"][0]
        opts = list(q["options"].keys())
        probs = {k: (0.9 if i == 0 else 0.1 / max(1, len(opts) - 1)) for i, k in enumerate(opts)}
        if len(opts) == 1:
            probs = {opts[0]: 1.0}
        body = {
            "model": "decider-mini",
            "version": "1.3.0",
            "output": {
                "answers": {
                    q["id"]: {
                        "type": "choice",
                        "choice": opts[0],
                        "probabilities": probs,
                        "allow_unsure": False,
                    }
                }
            },
            "usage": {"input_tokens": 123, "output_tokens": 0, "latency_ms": 180},
        }
        seen = {}

        class _Opener:
            def open(self, req, timeout):
                seen["url"] = req.full_url
                seen["auth"] = req.get_header("Authorization")
                seen["payload"] = json.loads(req.data.decode())
                seen["timeout"] = timeout
                return _FakeHTTPResponse(body)

        model = {
            "id": "inola-decider-mini-1.3.0",
            "provider": "inola",
            "model": "decider-mini",
            "vision": False,
            "request": {"version": "1.3.0"},
        }
        with fixtures.repo({"INOLA_API_KEY": "test-inola-secret"}):
            with mock.patch("urllib.request.build_opener", return_value=_Opener()):
                result = adapters.call(model, case, timeout=30)

        self.assertEqual(seen["url"], inola.URL)
        self.assertEqual(seen["auth"], "Bearer test-inola-secret")
        self.assertEqual(seen["payload"]["model"], "decider-mini")
        self.assertEqual(seen["payload"]["version"], "1.3.0")
        self.assertIn("state", seen["payload"]["input"])
        self.assertIn(q["id"], seen["payload"]["input"]["questions"])
        self.assertEqual(result["source"], "native")
        self.assertEqual(result["resolved_model"], "decider-mini@1.3.0")
        self.assertEqual(result["provider_duration_ms"], 180)
        self.assertEqual(result["usage"]["input_tokens"], 123)
        self.assertEqual(result["usage"]["output_tokens"], 0)
        normalized = scoring.normalize_answers(result["response"], case, source=result["source"])
        self.assertEqual(normalized[q["id"]]["label"], opts[0])

    def test_missing_output_tokens_stay_null_and_the_model_is_checked_without_a_version(self):
        case = CASE
        q = case["questions"][0]
        body = {
            "model": "decider-mini",
            "output": {"answers": {q["id"]: {"type": "choice", "choice": "a", "probabilities": {"a": 1.0}}}},
            "usage": {"input_tokens": 10, "latency_ms": 20},
        }
        seen = {}

        class _Opener:
            def open(self, req, timeout):
                seen["payload"] = json.loads(req.data.decode())
                return _FakeHTTPResponse(body)

        model = {"id": "inola-decider-mini", "provider": "inola", "model": "decider-mini", "vision": False}
        with fixtures.repo({"INOLA_API_KEY": "test-inola-secret"}):
            with mock.patch("urllib.request.build_opener", return_value=_Opener()):
                result = adapters.call(model, case, timeout=30)
        self.assertNotIn("version", seen["payload"])
        self.assertIsNone(result["usage"]["output_tokens"])
        self.assertEqual(result["resolved_model"], "decider-mini")

    def test_a_different_model_fails_when_no_version_was_requested(self):
        case = CASE
        q = case["questions"][0]
        body = {
            "model": "other-model",
            "output": {"answers": {q["id"]: {"type": "choice", "choice": "a", "probabilities": {"a": 1.0}}}},
            "usage": {},
        }
        model = {"id": "inola-decider-mini", "provider": "inola", "model": "decider-mini", "vision": False}
        with fixtures.repo({"INOLA_API_KEY": "test-inola-secret"}):
            with mock.patch("urllib.request.build_opener", return_value=_FakeOpener(body)):
                with self.assertRaises(CallError) as caught:
                    adapters.call(model, case, timeout=30)
        self.assertEqual(caught.exception.status, "model_mismatch")

    def test_a_different_version_fails_only_when_one_was_requested(self):
        case = CASE
        q = case["questions"][0]
        body = {
            "model": "decider-mini",
            "version": "1.3.0",
            "output": {"answers": {q["id"]: {"type": "choice", "choice": "a", "probabilities": {"a": 1.0}}}},
            "usage": {"output_tokens": 0},
        }
        model = {
            "id": "inola-decider-mini-1.4.0",
            "provider": "inola",
            "model": "decider-mini",
            "vision": False,
            "request": {"version": "1.4.0"},
        }
        with fixtures.repo({"INOLA_API_KEY": "test-inola-secret"}):
            with mock.patch("urllib.request.build_opener", return_value=_FakeOpener(body)):
                with self.assertRaises(CallError) as caught:
                    adapters.call(model, case, timeout=30)
        self.assertEqual(caught.exception.status, "model_mismatch")


class _FakeOpener:
    def __init__(self, body):
        self.body = body

    def open(self, req, timeout):
        return _FakeHTTPResponse(self.body)


if __name__ == "__main__":
    unittest.main()
