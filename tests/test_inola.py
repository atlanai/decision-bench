import io
import json
import unittest
from unittest import mock

from decision_bench import adapters, inola, scoring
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
        normalized = scoring.normalize_answers(result["response"], case, source=result["source"])
        self.assertEqual(normalized[q["id"]]["label"], opts[0])


if __name__ == "__main__":
    unittest.main()
