import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import free_model_filter as f  # noqa: E402
import free_model_providers as fmp  # noqa: E402

_spec = importlib.util.spec_from_file_location("fm_probe", ROOT / "scripts" / "free-models-probe.py")
probe = importlib.util.module_from_spec(_spec)
sys.modules["fm_probe"] = probe
_spec.loader.exec_module(probe)

FAKE_KEY = "fake-key-value-1234567890"


def zen(model_id, price=0):
    return {
        "id": model_id,
        "name": model_id,
        "cost": {"text": {"input": {"price": price}, "output": {"price": 0}}},
        "limit": {"context": 200000},
        "capabilities": {"tools": {"supported": True}},
    }


AA = {
    "data": [
        {"id": s, "slug": s, "name": n, "evaluations": {"artificial_analysis_intelligence_index": 40}}
        for s, n in (("flint-v1-1", "Flint 1.1"), ("wren-7", "Wren 7"))
    ],
    "intelligence_index_version": 4.0,
}
ZENMUX = {"data": [{
    "id": "acme/wren-7", "display_name": "Acme: Wren 7", "input_modalities": ["text"],
    "output_modalities": ["text"], "context_length": 200000,
    "pricings": {"prompt": [{"value": 0}], "completion": [{"value": 0}]},
}]}
MODELS_DEV = {"acme/wren-7": {"id": "acme/wren-7", "name": "Wren 7", "tool_call": True, "limit": {"context": 200000}}}


class Response(io.BytesIO):
    status = 200
    headers: dict = {}


class Web:
    """Stands in for every request that goes through the filter."""

    def __init__(self):
        self.bodies = {
            f.DEFAULT_AA_URL: AA,
            f.DEFAULT_OPENCODE_URL: {"data": [zen("flint-v1.1-free")]},
            f.DEFAULT_MODELS_DEV_URL: MODELS_DEV,
            "https://zenmux.ai/api/v1/models": ZENMUX,
        }
        self.calls = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        body = next((v for k, v in self.bodies.items() if url.split("?")[0] == k), None)
        if body is None:
            raise urllib.error.HTTPError(url, 503, "down", {}, io.BytesIO(b"down"))
        return Response(body if isinstance(body, bytes) else json.dumps(body).encode())


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.web = Web()
        for patcher in (
            mock.patch.object(f, "_open", self.web),
            # An empty environment: a real provider key here would mean a real request.
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("time.sleep"),
            mock.patch.object(f.free_model_cache, "RETRY_DELAY", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *extra, key=True, stealthmark=False, llmstats=False):
        argv = ["f", "--require-agent-ready", *([] if stealthmark else ["--skip-stealthmark"]), *([] if llmstats else ["--skip-llmstats"]),
                "--output-prefix", str(self.tmp / "free_models"), "--cache-dir", str(self.tmp / "cache")]
        argv += ["--aa-api-key", FAKE_KEY] if key else []
        out = io.StringIO()
        with mock.patch.object(sys, "argv", [*argv, *extra]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(f.main(), 0)
        self.output = out.getvalue()
        return json.loads((self.tmp / "free_models.json").read_text())

    def routes(self, catalogue):
        records = catalogue["models"] + catalogue["unproven"]
        return {(r["provider"], r["route_model"]): r for m in records for r in m["free_routes"]}

    def expire_cache(self):
        for path in (self.tmp / "cache" / "http").glob("*.json"):
            meta = json.loads(path.read_text())
            meta["validated_unix"] -= 30 * 3600
            path.write_text(json.dumps(meta))

    def test_all_queries_public_providers_and_reports_every_source(self):
        out = self.run_main()
        route = self.routes(out)[("zenmux", "acme/wren-7")]
        # ZenMux says nothing about tools: readiness came from models.dev.
        self.assertEqual(route["verification"], "zero-priced")
        sources = out["summary"]["sources"]
        for name in ("opencode", "zenmux", "aihubmix", "artificialanalysis", "models.dev"):
            self.assertEqual(set(sources[name]), {"ok", "error", "fetched_unix", "validated_unix", "stale"}, name)
        self.assertNotIn("zai", sources)
        self.assertNotIn("gemini", sources)
        self.assertFalse(sources["aihubmix"]["ok"])
        self.assertIsInstance(out["summary"]["prices_validated_unix"], int)
        self.assertIs(out["summary"]["offline"], False)
        self.assertEqual(out["summary"]["provider_keys"], [])

    def test_only_a_score_that_was_used_keeps_a_model_out_of_unproven(self):
        # Atlas 9 has an AA entry without a score, so its StealthMark match is never applied.
        self.web.bodies[f.DEFAULT_AA_URL] = {**AA, "data": [
            *AA["data"], {"id": "atlas-9", "slug": "atlas-9", "name": "Atlas 9", "evaluations": {}}]}
        self.web.bodies[f.DEFAULT_OPENCODE_URL] = {"data": [
            zen(m) for m in ("flint-v1.1-free", "atlas-9-free", "ember-2-free", "comet-3-free")]}
        self.web.bodies["https://zenmux.ai/api/v1/models"] = {"data": [
            *ZENMUX["data"], {**ZENMUX["data"][0], "id": "acme/atlas-9", "display_name": "Acme: Atlas 9"}]}
        stealth = [
            {"id": name, "name": name, "general": general, "visual": None, "overall": general}
            for name, general in (("Flint 1.1", 10.0), ("Atlas 9", 10.0), ("Ember 2", 10.0), ("Comet 3", 60.0))
        ]
        self.web.bodies[f.DEFAULT_MODELS_DEV_URL] = {
            **MODELS_DEV, "acme/atlas-9": {**MODELS_DEV["acme/wren-7"], "id": "acme/atlas-9", "name": "Atlas 9"}}
        with mock.patch.object(f, "fetch_stealthmark", return_value=(stealth, None)):
            out = self.run_main(stealthmark=True)
        promoted = json.loads((self.tmp / "free_models_stealthmark.json").read_text())["models"]

        def ids(records):
            return [sorted(r["route_model"] for r in m["free_routes"]) for m in records]

        self.assertEqual(ids(out["unproven"]), [["acme/atlas-9", "atlas-9-free"]])
        self.assertEqual(sorted(ids(out["models"])), [["acme/wren-7"], ["flint-v1.1-free"]])
        self.assertEqual(ids(promoted), [["comet-3-free"]])

    def test_unproven_models_show_llmstats_coding_without_being_ranked(self):
        self.web.bodies[f.DEFAULT_OPENCODE_URL] = {"data": [
            zen(m) for m in ("flint-v1.1-free", "atlas-9-free", "ember-2-free")]}
        rows = [{"model_id": "atlas-9", "name": "Atlas 9", "index_general": 60.0,
                 "index_code": 41.0, "index_agents": 33.0}]
        with mock.patch.object(f, "fetch_llmstats", return_value=(rows, None)):
            out = self.run_main(llmstats=True)
        quality = {m["free_routes"][0]["route_model"]: m["quality"] for m in out["unproven"]}
        self.assertEqual(sorted(quality), ["atlas-9-free", "ember-2-free"])

        def shown(name):
            return [quality[name][k] for k in ("intelligence", "coding", "agentic", "specialized_source")]

        self.assertEqual(shown("atlas-9-free"), [None, 41.0, 33.0, "llm-stats"])
        self.assertEqual(shown("ember-2-free"), [None, None, None, None])

    def assert_unproven_coding(self, rows, coding, route="wisp-v1.1-free"):
        self.web.bodies[f.DEFAULT_OPENCODE_URL] = {"data": [zen(route)]}
        for order in (rows, rows[::-1]):
            with mock.patch.object(f, "fetch_llmstats", return_value=(order, None)):
                quality = self.run_main(llmstats=True)["unproven"][0]["quality"]
            self.assertEqual(quality["coding"], coding)

    def test_a_bracketed_variant_row_does_not_count_for_an_unproven_model(self):
        plain = {"model_id": "wisp-1.1", "name": "Wisp 1.1", "index_general": 40.0, "index_code": 18.0}
        variant = {"model_id": "wisp-v1.1-thinking", "name": "Wisp v1.1 (Thinking)", "index_general": 60.0,
                   "index_code": 12.0}
        self.assert_unproven_coding([plain, variant], 18.0)
        self.assert_unproven_coding([variant], None)

    def test_an_llmstats_row_without_an_overall_index_counts_for_an_unproven_model(self):
        self.assert_unproven_coding([
            {"model_id": "wisp-v1.1", "name": "Wisp v1.1", "index_general": None, "index_code": 18.0},
            {"model_id": "wisp-1.1", "name": "Wisp 1.1", "index_general": 60.0, "index_code": 27.5},
        ], 18.0)

    def test_v1_1_and_1_1_are_the_same_version(self):
        self.assert_unproven_coding(
            [{"model_id": "kite-1.1", "name": "Kite 1.1", "index_code": 27.52}], 27.52, "kite-v1.1-free")

    def test_a_different_model_never_gives_an_unproven_model_its_score(self):
        for route, rows in (
            ("gemini-3.5-flash-exp-free", (("gemini-3.5-flash-cyber", 25.36), ("gemini-3.5-flash", 24.62))),
            ("phi-4-preview-free", (("hy4-preview", 32.07), ("phi-4", 3.18))),
            ("nemotron-3-nano-omni-30b-a3b-reasoning-free", (("nemotron-3-nano-30b-a3b", 12.0),)),
            ("ministral-3-free", (("ministral-14b", 11.09, "Ministral 3 (14B Reasoning 2512)"),)),
            ("command-r-free", (("command-r-plus", 20.0, "Command R+"),)),
            ("wisp-1.1-free", (("wisp-11", 30.0),)),
            ("ministral-8b-free", (("ministral-8b-latest", 8.97),)),
        ):
            with self.subTest(route):
                self.assert_unproven_coding(
                    [{"model_id": i, "name": (name or [i])[0], "index_general": 30.0, "index_code": c}
                     for i, c, *name in rows],
                    None, route)

    def test_a_providers_base_model_alias_is_not_one_of_the_routes_names(self):
        route = f.FreeRoute(
            provider="aihubmix", route_model="qwen3.6-plus-preview-free", model_name="Qwen3.6 Plus Preview",
            api_base=None, aliases=["qwen3.6-plus-preview", "qwen3.6-plus"], raw_index=0, source="aihubmix")
        self.assertEqual(f.matching_llmstats(route, [{"model_id": "qwen3.6-plus", "index_code": 24.22}]), [])

    def test_a_different_snapshot_date_in_a_name_is_another_model(self):
        route = f.FreeRoute(
            provider="opencode", route_model="ember-4-flash-free", model_name="Ember 4 Flash 1214 Free",
            api_base=None, aliases=[], raw_index=0, source="opencode")
        for name, count in (("Ember 4 Flash 1017", 0), ("Ember 4 Flash", 0), ("Ember 4 Flash 1214", 1)):
            rows = [{"model_id": "ember-4-flash", "name": name, "index_code": 29.0}]
            self.assertEqual(len(f.matching_llmstats(route, rows)), count, name)
        route.model_name = "Ember 4 Flash 2026-12-14"
        rows = [{"model_id": "ember-4-flash", "name": "Ember 4 Flash 2026-10-17", "index_code": 29.0}]
        self.assertEqual(f.matching_llmstats(route, rows), [])

    def test_coding_is_part_of_the_name_except_on_aihubmix(self):
        rows = [{"model_id": "glm-5.3", "name": "GLM-5.3", "index_code": 33.8}]
        for provider, count in (("aihubmix", 1), ("zenmux", 0)):
            route = f.FreeRoute(
                provider=provider, route_model="coding-glm-5.3-free", model_name="Coding GLM 5.3",
                api_base=None, aliases=[], raw_index=0, source=provider)
            self.assertEqual(len(f.matching_llmstats(route, rows)), count, provider)

    def test_an_unproven_models_routes_share_the_lowest_score(self):
        keys = [("kilo", "a"), ("opencode", "a-free"), ("zenmux", "unmatched")]
        tied = {keys[0]: [{"coding": 30.0, "agentic": 9.0}], keys[1]: [{"coding": 20.0, "agentic": 12.0}]}
        lowest = {"coding": 20.0, "agentic": 9.0, "specialized_source": "llm-stats"}
        # A route without a row of its own leaves the whole record unmeasured.
        for chosen, quality in ((keys[:2], lowest), (keys[1::-1], lowest), (keys, {}), (keys[::-1], {})):
            record = {"quality": {}, "free_routes": [{"provider": p, "route_model": m} for p, m in chosen]}
            self.assertEqual(f.fill_unproven_specialized([record], tied), bool(quality))
            self.assertEqual(record["quality"], quality)

    def test_quota_free_needs_attestation_and_key_names_only(self):
        os.environ.update(GROQ_API_KEY=FAKE_KEY, GEMINI_API_KEY=FAKE_KEY, MYSTERY_API_KEY=FAKE_KEY,
                          FREE_MODELS_UNBILLED="groq")
        model = next(m for m in fmp.load_providers() if m["id"] == "groq")["models"][0]
        with mock.patch.object(fmp, "http_get_json", return_value={"data": [{"id": model["id"]}]}) as get:
            out = self.run_main("--min-intelligence", "0", "--include-unscored")
        self.assertEqual(get.call_count, 1)  # gemini is not attested
        self.assertIn("groq", out["summary"]["routes_by_source"])
        self.assertEqual(out["summary"]["routes_by_verification"]["quota-free"], 1)
        keys = {k["id"]: k for k in out["summary"]["provider_keys"]}
        self.assertEqual(set(keys), {"groq", "gemini"})
        self.assertEqual(keys["gemini"]["status"], "needs-attestation")
        self.assertNotIn(FAKE_KEY, (self.tmp / "free_models.json").read_text())
        stored = b"".join(p.read_bytes() for p in (self.tmp / "cache").rglob("*") if p.is_file())
        self.assertNotIn(FAKE_KEY.encode(), stored)
        self.assertNotIn(model["id"].encode(), stored)  # keyed lists are not cached

    def test_quota_free_marker(self):
        self.assertEqual(f._provider_labels([{"provider": "groq", "verification": "quota-free"}]), ["groq‡"])
        self.assertEqual(f._fit_labels(["abcdefgh‡"], 5), "abcd‡")

    def test_aa_outage_serves_stale_but_prices_are_never_reused(self):
        self.run_main()
        self.expire_cache()
        del self.web.bodies[f.DEFAULT_AA_URL]
        del self.web.bodies["https://zenmux.ai/api/v1/models"]
        out = self.run_main()
        aa = out["summary"]["sources"]["artificialanalysis"]
        self.assertTrue(aa["ok"] and aa["stale"])
        self.assertIn("HTTP 503", aa["error"])
        self.assertTrue(any("artificialanalysis served from a cached copy" in w for w in out["summary"]["warnings"]))
        self.assertFalse(out["summary"]["sources"]["zenmux"]["ok"])
        self.assertNotIn(("zenmux", "acme/wren-7"), self.routes(out))

    def test_fresh_scores_are_not_refetched(self):
        self.run_main()
        self.web.calls.clear()
        self.run_main()
        self.assertFalse([u for u in self.web.calls if "artificialanalysis" in u or "models.dev" in u])
        self.assertIn(f.DEFAULT_OPENCODE_URL, self.web.calls)

    def test_offline_needs_no_key_and_is_refused_by_the_probe(self):
        self.run_main()
        self.web.calls.clear()
        out = self.run_main("--offline", key=False)
        self.assertEqual(self.web.calls, [])
        self.assertIs(out["summary"]["offline"], True)
        self.assertIn("OFFLINE", self.output)
        with self.assertRaisesRegex(probe.CatalogueError, "offline"):
            probe.load_catalogue(self.tmp / "free_models.json")

    def test_price_gained(self):
        self.run_main()
        self.web.bodies[f.DEFAULT_OPENCODE_URL] = {"data": [zen("flint-v1.1-free", price=2), zen("never-free", price=1)]}
        out = self.run_main()
        self.assertEqual(out["priced_routes"], [{"provider": "opencode", "route_model": "flint-v1.1-free"}])

    def test_tiny_price_does_not_underflow(self):
        body = json.dumps({"data": [zen("flint-v1.1-free", price="PRICE")]}).replace('"PRICE"', "1e-999")
        self.web.bodies[f.DEFAULT_OPENCODE_URL] = body.encode()
        out = self.run_main("--min-intelligence", "0")
        self.assertNotIn(("opencode", "flint-v1.1-free"), self.routes(out))

    def test_no_cache_stores_nothing(self):
        self.run_main("--no-cache")
        self.assertFalse((self.tmp / "cache").exists())

    def test_llmstats_is_read_once_when_cached(self):
        html = b"x"
        rows = [{"model_id": "a", "index_general": 1}]
        self.web.bodies[f.DEFAULT_LLMSTATS_URL] = html
        with mock.patch.object(f, "parse_llmstats_models", return_value=rows), \
                mock.patch.object(f, "CACHE", f.free_model_cache.Cache(self.tmp / "cache")):
            self.addCleanup(f.FETCHED.clear)
            f.fetch_llmstats(f.DEFAULT_LLMSTATS_URL)
            self.assertEqual(len(self.web.calls), 3)
            self.web.calls.clear()
            f.fetch_llmstats(f.DEFAULT_LLMSTATS_URL)
            self.assertLessEqual(len(self.web.calls), 1)


class Redirects(unittest.TestCase):
    def test_a_keyed_request_does_not_follow_to_another_host(self):
        request = urllib.request.Request("https://artificialanalysis.ai/a", headers={"x-api-key": FAKE_KEY})
        handler = f._SameHostRedirects()
        with self.assertRaises(urllib.error.HTTPError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://elsewhere.example/a")
        with mock.patch("urllib.request.build_opener") as opener, mock.patch("urllib.request.urlopen") as plain:
            f._open(request)
        opener.assert_called_once_with(f._SameHostRedirects)
        plain.assert_not_called()


class Alone(unittest.TestCase):
    def test_a_lone_copy_keeps_the_original_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(ROOT / "free_model_filter.py", tmp)
            code = "import free_model_filter as f; print(*f.SOURCE_CHOICES); print(f.free_model_cache)"
            done = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp, env={}, capture_output=True, text=True)
        self.assertEqual(done.stdout, "all f24 openrouter opencode kilo blockrun\nNone\n", done.stderr)


if __name__ == "__main__":
    unittest.main()
