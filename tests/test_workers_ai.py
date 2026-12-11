import json
import unittest
from unittest.mock import patch

from decision_bench import adapters, corpus
from decision_bench.errors import CallError

CASE = {"id": "row", "state": {"ticket": "Checkout fails"}, "questions": [{
    "id": "team", "type": "choice", "instructions": "Which team?", "options": {"billing": "Payments", "technical": "Errors"},
    "option_order": ["billing", "technical"], "gold": "technical", "rationale": "NOT_MODEL_INPUT"}]}
MODEL = {"provider": "workers-ai", "model": "@cf/cloudflare/clef-2", "vision": True}
RESULT = {"model": "clef-2", "answers": {"team": {"type": "choice", "choice": "technical",
                                                  "probabilities": {"billing": 0.02, "technical": 0.98}}},
          "usage": {"input_tokens": 141, "output_tokens": 0}}


class Response:
    status = 200

    def __init__(self, body):
        self.body = body

    def read(self):
        return json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WorkersAI(unittest.TestCase):
    def call(self, env, body):
        sent = []

        class Opener:
            def open(self, request, timeout):
                sent.append(request)
                return Response(body)

        with patch.object(adapters, "env_value", side_effect=env.get), \
                patch.object(adapters.urllib.request, "build_opener", return_value=Opener()):
            return adapters.call(MODEL, CASE, 5), sent

    def test_posts_system_one_body_to_account_model_path_and_reads_result_envelope(self):
        env = {"CLOUDFLARE_ACCOUNT_ID": "abc123", "CLOUDFLARE_API_TOKEN": "test-token"}
        result, sent = self.call(env, {"result": RESULT, "success": True, "errors": [], "messages": []})
        request = sent[0]
        self.assertEqual(request.full_url, "https://api.cloudflare.com/client/v4/accounts/abc123/ai/run/@cf/cloudflare/clef-2")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "clef-2")
        self.assertEqual(body["questions"]["team"]["instructions"], corpus.JUDGMENT_POLICY + "Which team?")
        self.assertNotIn("NOT_MODEL_INPUT", request.data.decode())
        self.assertEqual(result["response"], RESULT)
        self.assertEqual(result["resolved_model"], "clef-2")
        self.assertEqual(result["usage"]["input_tokens"], 141)
        self.assertNotIn("abc123", result["output_text"] + json.dumps(result["payload"]))

    def test_account_id_cannot_change_the_url_path(self):
        for account in ("", "abc/../x", "abc?x=1"):
            with self.subTest(account=account), self.assertRaises(CallError) as cm:
                self.call({"CLOUDFLARE_ACCOUNT_ID": account, "CLOUDFLARE_API_TOKEN": "t"}, {})
            self.assertIn(cm.exception.status, ("config_missing", "config_invalid"))

    def test_missing_result_is_a_transport_error_not_an_empty_answer(self):
        env = {"CLOUDFLARE_ACCOUNT_ID": "abc123", "CLOUDFLARE_API_TOKEN": "t"}
        with self.assertRaises(CallError) as cm:
            self.call(env, {"success": False, "errors": [{"code": 5006, "message": "bad input"}]})
        self.assertEqual(cm.exception.status, "invalid_transport_output")


if __name__ == "__main__":
    unittest.main()
