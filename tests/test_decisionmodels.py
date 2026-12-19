"""Offline unit tests for the Decision Models provider adapter and image-rate pricing."""
import copy
import json
import unittest
from unittest.mock import patch

from decision_bench import adapters, config, decisionmodels, openai_compat, runner
from decision_bench.corpus import JUDGMENT_POLICY, public_input
from decision_bench.errors import CallError
import fixtures


def _mock_response(transport, reply, *, status=200, headers=None):
    resp = transport.return_value.open.return_value.__enter__.return_value
    resp.read.return_value = json.dumps(reply).encode()
    resp.status = status
    resp.headers = headers or {}
    return resp


class DecisionModelsAdapter(unittest.TestCase):
    def model(self, **overrides):
        base = {
            "id": "fake-reax-1.5",
            "label": "REAX 1.5",
            "vendor": "Decision Models",
            "provider": "decisionmodels",
            "model": "reax-1.5",
            "vision": True,
            "request": {"region": "eu"},
            "pricing": {
                "input_per_mtok": 0.041,
                "image_input_per_mtok": 0.285,
                "output_per_mtok": 0.0,
                "source_url": "https://decisionmodels.io/pricing",
                "as_of": "2026-12-19",
            },
        }
        base.update(overrides)
        return base

    def test_endpoint_defaults_and_validates_override(self):
        with fixtures.repo({"DECISIONMODELS_API_KEY": fixtures.FAKE_KEY}):
            self.assertEqual(decisionmodels.endpoint(), "https://api.decisionmodels.io/v1/systemone")
            self.assertEqual(runner.endpoint_url(self.model()), decisionmodels.endpoint())
            runner.preflight(self.model())
        with fixtures.repo():
            with self.assertRaises(CallError) as cm:
                runner.preflight(self.model())
            self.assertEqual(cm.exception.status, "auth_missing")
        for ok in ("https://dm.example.com", "https://dm.example.com/v1/",
                   "http://localhost:18443/v1", "http://127.0.0.1:18443/v1", "http://[::1]:18443"):
            with self.subTest(ok=ok), fixtures.repo({"DECISIONMODELS_BASE_URL": ok,
                                                     "DECISIONMODELS_API_KEY": fixtures.FAKE_KEY}):
                self.assertTrue(decisionmodels.endpoint().endswith("/v1/systemone"))
        for bad in ("http://remote.example.com/v1", "https://user:pass@dm.example.com/v1",
                    "https://dm.example.com/v1?k=v", "https://dm.example.com/v1#frag",
                    "https://dm.example.com/other", "https://dm.example.com:bad/v1"):
            with self.subTest(bad=bad), fixtures.repo({"DECISIONMODELS_BASE_URL": bad}):
                with self.assertRaises(CallError) as cm:
                    decisionmodels.endpoint()
                self.assertEqual(cm.exception.status, "config_invalid")

    def test_loopback_allows_omitting_api_key_for_local_relay(self):
        with fixtures.repo({"DECISIONMODELS_BASE_URL": "http://127.0.0.1:18443/v1"}):
            runner.preflight(self.model())
            self.assertIsNone(decisionmodels.api_key())

    def test_text_row_calls_systemone_with_region_and_records_latency(self):
        model = self.model()
        case = fixtures.ROWS[0]
        before = copy.deepcopy((model, case))
        reply = {"model": "reax-1.5", "answers": {}, "usage": {"input_tokens": 420, "output_tokens": 0}}
        with fixtures.repo({"DECISIONMODELS_API_KEY": fixtures.FAKE_KEY}), \
                patch.object(decisionmodels.urllib.request, "build_opener") as transport:
            _mock_response(transport, reply, headers={"S1-Latency-Ms": "81.5", "S1-Model": "reax-1.5"})
            actual = adapters.call(model, case, 30)
        request = transport.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.decisionmodels.io/v1/systemone")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {fixtures.FAKE_KEY}")
        self.assertEqual(request.get_header("S1-region"), "eu")
        payload = json.loads(request.data)
        public = public_input(case)
        self.assertEqual(payload["model"], "reax-1.5")
        self.assertEqual(payload["state"], public["state"])
        self.assertNotIn("images", payload)
        q = payload["questions"]["decision"]
        self.assertEqual(q["instructions"], JUDGMENT_POLICY + public["questions"][0]["instructions"])
        self.assertEqual(q["criteria"], public["questions"][0]["options"])
        self.assertNotIn("gold", q)
        self.assertEqual(actual["provider_duration_ms"], 81.5)
        self.assertEqual(actual["resolved_model"], "reax-1.5")
        self.assertEqual(actual["images_sent"], 0)
        self.assertEqual((model, case), before)

    def test_image_row_calls_multimodal_and_omits_image_bytes_from_stored_payload(self):
        model = self.model()
        case = fixtures.ROWS[0]
        reply = {"model": "reax-1.5", "answers": {}, "usage": {"input_tokens": 600, "output_tokens": 0}}
        with fixtures.repo({"DECISIONMODELS_BASE_URL": "http://127.0.0.1:18443/v1"}), \
                patch.object(decisionmodels, "image_assets", return_value=[("image/png", b"\x89PNGdata")]), \
                patch.object(decisionmodels.urllib.request, "build_opener") as transport:
            _mock_response(transport, reply, headers={"S1-Latency-Ms": "120.0"})
            actual = adapters.call(model, case, 30)
        request = transport.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:18443/v1/multimodal")
        self.assertIsNone(request.get_header("Authorization"))
        sent = json.loads(request.data)
        self.assertEqual(len(sent["images"]), 1)
        self.assertTrue(sent["images"][0].startswith("data:image/png;base64,"))
        self.assertEqual(actual["images_sent"], 1)
        self.assertIn("base64 omitted", actual["payload"]["images"][0])
        self.assertNotIn("iVBOR", json.dumps(actual["payload"]))

    def test_rejects_multiple_images_model_override_and_fallback(self):
        case = fixtures.ROWS[0]
        with fixtures.repo({"DECISIONMODELS_API_KEY": fixtures.FAKE_KEY}):
            with self.assertRaises(CallError) as cm:
                adapters.call(self.model(), case, 10, "other-model")
            self.assertEqual(cm.exception.status, "config_invalid")

            with patch.object(decisionmodels, "image_assets",
                              return_value=[("image/png", b"a"), ("image/png", b"b")]):
                with self.assertRaises(CallError) as cm2:
                    adapters.call(self.model(), case, 10)
                self.assertEqual(cm2.exception.status, "config_invalid")

            for reply, hdrs in [
                ({"model": "other", "fallback_from": "reax-1.5", "answers": {}}, {}),
                ({"model": "other", "answers": {}}, {"S1-Fallback-From": "reax-1.5"}),
            ]:
                with patch.object(decisionmodels.urllib.request, "build_opener") as transport:
                    _mock_response(transport, reply, headers=hdrs)
                    with self.assertRaises(CallError) as cm3:
                        adapters.call(self.model(), case, 10)
                    self.assertEqual(cm3.exception.status, "model_fallback")
                    self.assertFalse(cm3.exception.retryable)

    def test_credentials_are_redacted_and_stripped_from_cli_env(self):
        key = fixtures.FAKE_KEY
        base = "https://dm.example.com/v1"
        with fixtures.repo({"DECISIONMODELS_API_KEY": key, "DECISIONMODELS_BASE_URL": base}):
            self.assertEqual(openai_compat.redact({"echo": f"{key} {base}"}),
                             {"echo": "[REDACTED] [ENDPOINT]"})
        self.assertIn("DECISIONMODELS_API_KEY", adapters.HARNESS_SECRETS)
        self.assertIn("DECISIONMODELS_BASE_URL", adapters.HARNESS_SECRETS)

    def test_image_input_pricing_uses_image_rate_only_for_image_rows(self):
        model = self.model()
        config._check_model(model)
        usage = {"input_tokens": 1_000_000, "output_tokens": 0}
        text_target = {"usage": usage, "cost_usd": None, "images_sent": 0}
        img_target = {"usage": usage, "cost_usd": None, "images_sent": 1}
        runner.add_estimated_cost(text_target, model)
        runner.add_estimated_cost(img_target, model)
        self.assertAlmostEqual(text_target["cost_usd"], 0.041)
        self.assertAlmostEqual(img_target["cost_usd"], 0.285)
        self.assertEqual(img_target["cost_basis"], "price_table_estimate")

        # Existing models without image_input_per_mtok stay unchanged for both text and image rows
        legacy_pricing = {"input_per_mtok": 0.06, "output_per_mtok": 0.0, "source_url": "https://example.com"}
        self.assertAlmostEqual(config.estimate_cost(legacy_pricing, usage), 0.06)
        self.assertAlmostEqual(config.estimate_cost(legacy_pricing, usage, has_images=True), 0.06)


if __name__ == "__main__":
    unittest.main()
