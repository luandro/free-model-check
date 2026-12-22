import contextlib
import io
import json
import sys
import unittest
import urllib.error
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import free_model_providers as fmp  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIELDS = {
    "provider", "route_model", "model_name", "api_base", "aliases", "verification",
    "trains_on_prompts", "trains_source", "context", "tool_call", "client", "env_key", "limits",
}
SECRET = "sk-test-not-a-real-key"
ENTRIES = {e["id"]: e for e in fmp.load_providers()}
# Not queried in the shipped registry; still the simplest bearer-key entry to test with.
ZAI = {key: value for key, value in ENTRIES["zai"].items() if key != "not_queried"}


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"), parse_float=Decimal)


def getter(doc, calls=None):
    def get(url, headers=None):
        if calls is not None:
            calls.append((url, headers))
        return doc

    return get


def ids(routes):
    return sorted(r["route_model"] for r in routes)


class PublicLists(unittest.TestCase):
    def test_aihubmix_keeps_only_active_zero_priced_text_chat(self):
        calls = []
        routes = fmp.fetch_provider(
            ENTRIES["aihubmix"], {"AIHUBMIX_API_KEY": SECRET},
            getter(fixture("aihubmix_models.json"), calls),
        )
        self.assertEqual(ids(routes), ["coding-glm-5.3-free", "coding-minimax-m3-free", "intellect-4-free"])
        self.assertEqual(calls[0][1], {})  # public list: the key is not sent
        for route in routes:
            self.assertEqual(set(route), FIELDS)
            self.assertEqual(route["verification"], "zero-priced")
            self.assertEqual(route["env_key"], "AIHUBMIX_API_KEY")
            self.assertIsNone(route["trains_on_prompts"])
        by_id = {r["route_model"]: r for r in routes}
        self.assertEqual(by_id["coding-minimax-m3-free"]["limits"], {"rpm": 5, "rpd": 500, "tpd": 1000000, "scope": "model"})

    def test_zero_token_price_with_a_fee_elsewhere_is_rejected(self):
        row = {
            "model_id": "x-free", "types": "llm", "input_modalities": "text", "output_modalities": "text",
            "pricing": {"input": 0, "output": 0},
            "pricing_lines": [{"cost_usd": Decimal("1e-999")}],
        }
        self.assertEqual(fmp.fetch_provider(ENTRIES["aihubmix"], {}, getter({"data": [row]})), [])

    def test_zenmux(self):
        routes = fmp.fetch_provider(ENTRIES["zenmux"], {}, getter(fixture("zenmux_models.json")))
        self.assertEqual(
            ids(routes), ["meta/muse-ember-1.1", "sapiens-ai/agnes-2.5-flash", "z-ai/glm-4.6v-flash-free"]
        )
        self.assertEqual(routes[0]["env_key"], "ZENMUX_API_KEY")

    def test_zenmux_one_paid_tier_or_missing_completion_price_is_not_free(self):
        def row(pricings):
            return {"id": "a/b", "input_modalities": ["text"], "output_modalities": ["text"], "pricings": pricings}

        zero, paid = {"value": 0}, {"value": Decimal("0.1")}
        for pricings in (
            {"prompt": [zero], "completion": [zero, paid]},
            {"prompt": [zero]},
            {"prompt": [zero], "completion": [{}]},
            {"prompt": [zero], "completion": [zero], "web_search": [paid]},
        ):
            self.assertEqual(fmp.fetch_provider(ENTRIES["zenmux"], {}, getter({"data": [row(pricings)]})), [])


class KeyedLists(unittest.TestCase):
    GEMINI = {"models": [
        {"name": "models/gemini-3.8-flash", "inputTokenLimit": 1000, "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-4-carbon", "supportedGenerationMethods": ["generateContent"]},
    ]}

    def test_quota_free_needs_attestation_not_just_a_key(self):
        for name, env in (("gemini", "GEMINI_API_KEY"), ("groq", "GROQ_API_KEY")):
            calls = []
            self.assertEqual(fmp.fetch_provider(ENTRIES[name], {env: SECRET}, getter({}, calls)), [])
            self.assertEqual(calls, [])

    def test_gemini_attested_lists_documented_models_only(self):
        calls = []
        env = {"GEMINI_API_KEY": SECRET, "FREE_MODELS_UNBILLED": "groq, gemini"}
        routes = fmp.fetch_provider(ENTRIES["gemini"], env, getter(self.GEMINI, calls))
        self.assertEqual(ids(routes), ["gemini-3.8-flash"])
        self.assertEqual(routes[0]["verification"], "quota-free")
        self.assertEqual(routes[0]["context"], 1000)
        # Probes POST {api_base}/chat/completions, which only the compat path serves.
        self.assertEqual(routes[0]["api_base"], "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertIs(routes[0]["trains_on_prompts"], True)
        self.assertEqual(calls[0][1], {"x-goog-api-key": SECRET})
        self.assertNotIn(SECRET, calls[0][0])

    def test_no_key_means_no_request(self):
        calls = []
        self.assertEqual(fmp.fetch_provider(ZAI, {}, getter({}, calls)), [])
        self.assertEqual(calls, [])

    def test_zai_is_not_queried_as_shipped(self):
        calls = []
        self.assertEqual(fmp.fetch_provider(ENTRIES["zai"], {"ZAI_API_KEY": SECRET}, getter({}, calls)), [])
        self.assertEqual(calls, [])

    def test_zai_and_groq(self):
        doc = {"data": [{"id": "glm-4.7-flash"}, {"id": "glm-5.4"}]}
        routes = fmp.fetch_provider(ZAI, {"ZAI_API_KEY": SECRET}, getter(doc))
        self.assertEqual(ids(routes), ["glm-4.7-flash"])
        self.assertEqual(routes[0]["verification"], "zero-priced")
        doc = {"data": [{"id": "openai/gpt-oss-20b"}, {"id": "openai/gpt-oss-120b", "active": False}]}
        env = {"GROQ_API_KEY": SECRET, "FREE_MODELS_UNBILLED": "groq"}
        routes = fmp.fetch_provider(ENTRIES["groq"], env, getter(doc))
        self.assertEqual(ids(routes), ["openai/gpt-oss-20b"])
        self.assertEqual(routes[0]["limits"]["tpm"], 8000)

    def test_error_redacts_the_key(self):
        def boom(url, headers=None):
            raise ValueError(f"rejected {headers['Authorization']}")

        with self.assertRaises(RuntimeError) as caught:
            fmp.fetch_provider(ZAI, {"ZAI_API_KEY": SECRET}, boom)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_key_never_leaves_the_provider_host(self):
        entry = dict(ZAI, list_url="https://example.invalid/models")
        calls = []
        with self.assertRaises(RuntimeError):
            fmp.fetch_provider(entry, {"ZAI_API_KEY": SECRET}, getter({}, calls))
        self.assertEqual(calls, [])

    def test_cross_host_redirect_is_refused(self):
        req = fmp.urllib.request.Request("https://api.z.ai/x", headers={"Authorization": "Bearer k"})
        handler = fmp._SameHostRedirects()
        for target in ("https://example.invalid/x", "http://api.z.ai/x"):
            with self.assertRaises(urllib.error.HTTPError):
                handler.redirect_request(req, None, 302, "Found", {}, target)
        self.assertIsNotNone(handler.redirect_request(req, None, 302, "Found", {}, "https://api.z.ai/y"))


class Registry(unittest.TestCase):
    def test_entries_are_complete(self):
        for entry in ENTRIES.values():
            self.assertTrue(entry["env_any"] or entry["env_all"], entry["id"])
            self.assertIn(entry["overage"], ("hard-stop", "bills", "unknown"))
            if not entry.get("not_queried"):
                self.assertIn(entry["adapter"], fmp.ADAPTERS)
                self.assertTrue(entry["list_url"].startswith("https://"))

    def test_detect_reports_names_only(self):
        env = {
            "GEMINI_API_KEY": SECRET, "MISTRAL_API_KEY": SECRET, "ZENMUX_API_KEY": SECRET,
            "CLOUDFLARE_API_TOKEN": SECRET, "WHO_API_KEY": SECRET, "AA_API_KEY": SECRET, "EMPTY_API_KEY": "",
        }
        found = {f["env_key"]: f["status"] for f in fmp.detect(env)}
        self.assertEqual(found, {
            "GEMINI_API_KEY": "needs-attestation", "MISTRAL_API_KEY": "not-queried",
            "ZENMUX_API_KEY": "queried", "CLOUDFLARE_API_TOKEN": "incomplete", "WHO_API_KEY": "unrecognised",
        })
        out = io.StringIO()
        with mock.patch.dict(fmp.os.environ, env, clear=True), contextlib.redirect_stdout(out):
            self.assertEqual(fmp.main(["detect"]), 0)
        self.assertNotIn(SECRET, out.getvalue())


if __name__ == "__main__":
    unittest.main()
