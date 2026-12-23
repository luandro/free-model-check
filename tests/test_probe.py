import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from test_pick import load

roster = load("free-models-roster")
spec = importlib.util.spec_from_file_location(
    "free_models_probe", Path(__file__).resolve().parent.parent / "scripts" / "free-models-probe.py"
)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def body(message=None, finish="stop", **extra):
    choice = {"message": message or {}, "finish_reason": finish}
    return json.dumps({"choices": [choice], **extra}).encode()


# What the software factory reads from the state file (see "The software factory" in the README).
FACTORY_SAMPLE = Path(__file__).resolve().parent / "fixtures" / "factory_source_v2.json"
FACTORY_TOP = {"schema_version": int, "generated_unix": int, "catalogue_generated_unix": int, "models": list}
FACTORY_MODEL = {"lane": str, "rank": (int, type(None)), "intelligence": (int, float, type(None)),
                 "coding": (int, float, type(None)), "agentic": (int, float, type(None)),
                 "agent_ready": bool, "specialized_source": (str, type(None)), "routes": list}
FACTORY_ROUTE = {"provider": str, "route_model": str, "state": str, "last_probed": (str, type(None)),
                 "last_ok": (str, type(None)), "verification": (str, type(None))}

TOOL_CALL = {"content": None, "tool_calls": [
    {"function": {"name": "get_weather", "arguments": '{"city": "Rio Branco"}'}}]}


def state_of(raw):
    return probe.classify_chat_body(raw, 200, 1)["state"]


def route(provider="kilo", model="m:free", **extra):
    return {"provider": provider, "route_model": model, "verification": "zero-priced", **extra}


def record(name, intelligence, coding=None, routes=(), ready=True):
    return {
        "model": {"name": name},
        "quality": {"intelligence": intelligence, "coding": coding, "agentic": None,
                    "score_source": "own", "score_inherited_from": None},
        "agent_readiness": {"status": ready},
        "free_routes": list(routes),
    }


class ClassifyTest(unittest.TestCase):
    def test_tool_call_is_the_proof_of_life(self):
        self.assertEqual(state_of(body(TOOL_CALL)), "ok")
        self.assertEqual(state_of(body({"content": None}, "length")), "transient")
        self.assertEqual(state_of(body({"content": "It is sunny"})), "unsupported")

    def test_errors_inside_a_200_body(self):
        self.assertEqual(state_of(b'{"error": {"code": 429, "message": "slow down"}}'), "quota")
        self.assertEqual(state_of(b'{"error": {"code": 502, "message": "bad gateway"}}'), "transient")
        self.assertEqual(state_of(body({"content": "x"}, error={"code": "502"})), "transient")
        choice_error = {"choices": [{"message": {"content": "x"}, "error": {"code": 502}}]}
        self.assertEqual(state_of(json.dumps(choice_error).encode()), "transient")

    def test_http_statuses(self):
        for status, state in {404: "gone", 410: "gone", 401: "auth", 403: "auth",
                              429: "quota", 502: "transient", 400: "unsupported"}.items():
            self.assertEqual(probe.classify_http_error(status, 1)["state"], state, status)

    def test_retry_headers(self):
        now = 1_800_000_000.0
        self.assertEqual(probe.retry_after_unix({"Retry-After": "120"}, now), now + 120)
        self.assertEqual(probe.retry_after_unix({"X-RateLimit-Reset": str(int((now + 60) * 1000))}, now), now + 60)
        self.assertIsNone(probe.retry_after_unix({}, now))

    def test_cli_quota_after_a_banner(self):
        result = probe.classify_cli(1, "", "> build - muse\n\nError: Free usage limit reached\n")
        self.assertEqual(result["state"], "quota")
        self.assertIn("usage limit", result["error"])

    def test_cli_dns_error_is_transient(self):
        result = probe.classify_cli(1, "", "Error: getaddrinfo ENOTFOUND opencode.ai")
        self.assertEqual((result["state"], result["network"]), ("transient", "error"))

    def test_cli_answer_must_be_exactly_ok(self):
        self.assertEqual(probe.classify_cli(0, "OK.\n", "> build - m")["state"], "ok")
        self.assertEqual(probe.classify_cli(0, "I looked at the token budget", "")["state"], "transient")

    def test_cli_missing_third_party_provider_is_not_gone(self):
        self.assertEqual(probe.classify_cli(1, "", "ProviderModelNotFoundError")["state"], "gone")
        self.assertEqual(
            probe.classify_cli(1, "", "ProviderModelNotFoundError", own_provider=False)["state"],
            "unsupported")


class PlanTest(unittest.TestCase):
    PROVIDERS = {"groq": {"id": "groq", "base_url": "https://api.groq.com/openai/v1",
                          "env_any": ["GROQ_API_KEY"]}}

    def plan(self, **extra):
        fields = {"api_base": "https://api.groq.com/openai/v1", "env_key": "GROQ_API_KEY", **extra}
        return probe.plan_probe(route("groq", "m", **fields), {"GROQ_API_KEY": "k", "AA_API_KEY": "a"},
                                5, self.PROVIDERS)

    def test_key_goes_to_the_listed_host_only(self):
        request, immediate = self.plan()
        self.assertIsNone(immediate)
        self.assertEqual(request["url"], "https://api.groq.com/openai/v1/chat/completions")
        for extra in ({"api_base": "https://evil.example/v1"},
                      {"api_base": "http://api.groq.com/openai/v1"},
                      {"env_key": "AA_API_KEY"}):
            request, immediate = self.plan(**extra)
            self.assertIsNone(request, extra)
            self.assertEqual(immediate["state"], "unsupported")

    def test_missing_provider_list_refuses(self):
        request, _ = probe.plan_probe(route("groq", "m"), {}, 5, {})
        self.assertIsNone(request)

    def test_opencode_only_client_uses_the_cli(self):
        request, _ = probe.plan_probe(route("x", "m", client="opencode"),
                                      {"OPENCODE_BIN": "/bin/opencode"}, 5, {})
        self.assertEqual(request["mode"], "cli")


class SweepTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.state = self.dir / "state.json"
        self.generated = int(time.time())
        self.calls = []
        self.result = probe.probe_result("ok", 200, latency_ms=5)

    callable_ids = {"kilo/m:free"}

    def fake_probe(self, request, deadline, timeout):
        self.calls.append(request)
        return dict(self.result)

    def run_sweep(self, models, unproven=(), extra=()):
        catalogue = self.dir / "free_models.json"
        catalogue.write_text(json.dumps({
            "summary": {"generated_unix": self.generated},
            "models": models, "unproven": list(unproven)}))
        with mock.patch.object(probe, "probe_in_child", self.fake_probe), \
                mock.patch.object(probe, "opencode_models", return_value=self.callable_ids), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            return probe.run_sweep(["--catalogue", str(catalogue), "--state", str(self.state),
                                    "--env-file", str(self.dir / "none.env"), *extra])

    def models(self):
        return json.loads(self.state.read_text())["models"]

    def one_route(self):
        return self.models()[0]["routes"][0]

    def rewrite_route(self, index=0, **changes):
        data = json.loads(self.state.read_text())
        data["models"][index]["routes"][0].update(changes)
        self.state.write_text(json.dumps(data))

    def test_rank_by_intelligence_and_separate_unproven_lane(self):
        self.run_sweep(
            [record("coder", 28, 60), record("smart", 40), record("weak", 10, 90),
             record("unready", 50, ready=False)],
            [record("new", None)])
        self.assertEqual([(m["model"], m["rank"], m["lane"]) for m in self.models()],
                         [("smart", 1, "ranked"), ("coder", 2, "ranked"), ("new", None, "unproven")])

    def test_contract_fields_and_invocations(self):
        self.run_sweep([record("a", 30, routes=[route(
            trains_on_prompts=True, context=1000, variant="max", match_method="exact")])])
        entry = self.one_route()
        self.assertEqual(entry["invocations"], {"opencode": "kilo/m:free#max"})
        self.assertEqual((entry["trains_on_prompts"], entry["context"], entry["match_method"]),
                         (True, 1000, "exact"))
        self.assertEqual((entry["state"], entry["available"]), ("ok", True))

    def assert_factory_reads(self, data):
        def check(item, fields):
            for name, kind in fields.items():
                self.assertIn(name, item)
                self.assertIsInstance(item[name], kind, name)
                if kind is not bool:  # Python counts True as an int; the factory does not
                    self.assertNotIsInstance(item[name], bool, name)

        check(data, FACTORY_TOP)
        self.assertEqual(data["schema_version"], 2)
        for model in data["models"]:
            check(model, FACTORY_MODEL)
            self.assertIn(model["lane"], ("ranked", "unproven"))
            self.assertEqual(model["rank"] is None, model["lane"] == "unproven")
            for entry in model["routes"]:
                check(entry, FACTORY_ROUTE)
                self.assertIs(entry.get("attested", False), False)  # only written to refuse a route

    def test_factory_contract(self):
        sample = json.loads(FACTORY_SAMPLE.read_text())
        self.assert_factory_reads(sample)
        self.assertEqual({m["lane"] for m in sample["models"]}, {"ranked", "unproven"})
        self.assertEqual({m["specialized_source"] for m in sample["models"]}, {"llm-stats", None})
        unattested = route("groq", "m", verification="quota-free", env_key="GROQ_API_KEY",
                           api_base="https://api.groq.com/openai/v1")
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "k", "FREE_MODELS_UNBILLED": ""}):
            self.run_sweep([record("a", 30, 20, routes=[route(), unattested])],
                           [record("new", None, routes=[route(model="new:free")])])
        state = json.loads(self.state.read_text())
        self.assert_factory_reads(state)
        ranked, unproven = state["models"]
        self.assertEqual((ranked["lane"], ranked["rank"], ranked["intelligence"], ranked["coding"]),
                         ("ranked", 1, 30, 20))
        self.assertEqual((unproven["lane"], unproven["rank"]), ("unproven", None))
        probed, refused = ranked["routes"]
        self.assertEqual((probed["state"], probed["verification"]), ("ok", "zero-priced"))
        self.assertTrue(probed["last_probed"] and probed["last_ok"])
        self.assertIs(refused["attested"], False)

    def test_coding_scores_do_not_order_the_unproven_lane(self):
        scored = record("zed", None, 90, routes=[route(model="z:free")])
        scored["quality"]["specialized_source"] = "llm-stats"
        self.run_sweep([], [scored, record("abc", None, routes=[route(model="a:free")])])
        self.assertEqual([(m["model"], m["coding"], m["specialized_source"], m["rank"]) for m in self.models()],
                         [("abc", None, None, None), ("zed", 90, "llm-stats", None)])
        for purpose in ("coding", "general"):
            ordered = sorted(self.models()[::-1], key=lambda m: roster.pick.sort_key(m, purpose))
            self.assertEqual([m["model"] for m in ordered], ["abc", "zed"])

    def test_other_verifications_are_never_probed(self):
        self.run_sweep([record("a", 30, routes=[route(verification="free-tier")])])
        self.assertEqual(self.calls, [])

    def test_interval_is_respected_and_backoff_grows(self):
        models = [record("a", 30, routes=[route()])]
        self.run_sweep(models)
        self.run_sweep(models)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.one_route()["state"], "ok")
        last_ok = self.one_route()["last_ok"]
        self.result = probe.probe_result("quota", 429)
        for expected in (1800, 3600, 7200, 14400, 14400):
            self.rewrite_route(next_probe_after=0)
            self.run_sweep(models)
            entry = self.one_route()
            self.assertAlmostEqual(entry["next_probe_after"] - time.time(), expected, delta=5)
            self.assertEqual(entry["last_ok"], last_ok)

    def test_daily_cap_honours_declared_rpd(self):
        models = [record("a", 30, routes=[route(limits={"rpd": 8})])]
        for _ in range(4):
            self.run_sweep(models)
            self.rewrite_route(next_probe_after=0)
        self.assertEqual(len(self.calls), 2)

    def test_registry_limit_applies_when_the_route_has_none(self):
        models = [record(str(i), 40 - i, routes=[route("openrouter", f"m{i}:free")]) for i in range(14)]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}):
            self.run_sweep(models)
        self.assertEqual(len(self.calls), 12)  # a quarter of 50 a day, shared by all models
        # The allowance stays used after its routes leave the catalogue.
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}):
            self.run_sweep([record("k", 30, routes=[route()])])
            self.run_sweep(models)
        self.assertEqual(len(self.calls), 13)

    def test_quota_free_needs_attestation_at_probe_time(self):
        groq = route("groq", "m", verification="quota-free", env_key="GROQ_API_KEY",
                     api_base="https://api.groq.com/openai/v1")
        models = [record("a", 30, routes=[groq])]
        env = {"GROQ_API_KEY": "k", "FREE_MODELS_UNBILLED": "gemini"}
        with mock.patch.dict(os.environ, env):
            self.run_sweep(models)
        self.assertEqual(self.calls, [])
        self.assertIn("FREE_MODELS_UNBILLED", self.one_route()["error"])
        with mock.patch.dict(os.environ, {**env, "FREE_MODELS_UNBILLED": "gemini, groq"}):
            self.run_sweep(models)
        self.assertEqual(len(self.calls), 1)
        with mock.patch.dict(os.environ, env):
            self.run_sweep(models)
        entry = self.one_route()
        self.assertEqual((entry["attested"], entry["last_ok"], entry["available"]), (False, None, None))

    def test_managed_state_is_never_written_directly(self):
        self.state = self.dir / "free_models_junior.json"
        (self.dir / "installed-manifest").touch()
        models = [record("a", 30, routes=[route()])]
        with mock.patch.dict(os.environ, {"_FREE_MODELS_LOCKED": "1"}):
            self.assertEqual(self.run_sweep(models), 2)
        self.assertFalse(self.state.exists())

    def test_auth_waits_for_a_credential_change(self):
        models = [record("a", 30, routes=[route()])]
        self.result = probe.probe_result("auth", 401)
        self.run_sweep(models)
        self.run_sweep(models)
        self.assertEqual(len(self.calls), 1)
        env = self.dir / "none.env"
        env.write_text("")
        os.utime(env, (time.time() + 10, time.time() + 10))
        self.run_sweep(models)
        self.assertEqual(len(self.calls), 2)

    def test_previous_state_can_differ_from_output_without_env_file(self):
        models = [record("a", 30, routes=[route()])]
        self.run_sweep(models)
        old, self.state = self.state, self.dir / "tmp.json"
        self.run_sweep(models, extra=["--previous-state", str(old)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.one_route()["state"], "ok")

    def test_opencode_provider_id_is_used(self):
        entry = probe.route_entry(route("gemini", "g"), {"google/g"}, "google")
        self.assertEqual(entry["invocations"], {"opencode": "google/g"})

    def test_offline_sweep_keeps_previous_state(self):
        models = [record("a", 30, routes=[route()])]
        self.run_sweep(models)
        self.rewrite_route(next_probe_after=0)
        before = self.state.read_bytes()
        self.result = probe.probe_result("transient", error="dns error", network="error")
        self.assertEqual(self.run_sweep(models), 5)
        self.assertEqual(self.state.read_bytes(), before)

    def test_offline_sweep_still_applies_a_withdrawn_attestation(self):
        groq = route("groq", "m", verification="quota-free", env_key="GROQ_API_KEY",
                     api_base="https://api.groq.com/openai/v1")
        models = [record("a", 40, routes=[route()]), record("b", 30, routes=[groq])]
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "k", "FREE_MODELS_UNBILLED": "groq"}):
            self.run_sweep(models)
        self.rewrite_route(next_probe_after=0)
        self.assertIsNotNone(self.models()[1]["best_available_route"])
        self.result = probe.probe_result("transient", error="dns error", network="error")
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "k", "FREE_MODELS_UNBILLED": ""}):
            self.assertEqual(self.run_sweep(models), 0)
            kept, revoked = self.models()
            self.assertEqual(kept["routes"][0]["state"], "ok")
            entry = revoked["routes"][0]
            self.assertEqual((entry["attested"], entry["available"], entry["last_ok"]), (False, None, None))
            self.assertIsNone(revoked["best_available_route"])
            self.assertEqual(self.run_sweep(models), 5)  # nothing new to withdraw

    def test_offline_sweep_drops_routes_that_left_the_catalogue(self):
        # A route that got a price, or whose provider lost its attestation.
        models = [record("a", 40, routes=[route(), route("openrouter", "m:free")]),
                  record("b", 30, routes=[route(model="b:free")])]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}):
            self.run_sweep(models)
        self.rewrite_route(next_probe_after=0)
        self.result = probe.probe_result("transient", error="dns error", network="error")
        left = [record("a", 40, routes=[route()])]
        self.assertEqual(self.run_sweep(left), 0)
        self.assertEqual([[r["provider"] for r in m["routes"]] for m in self.models()], [["kilo"]])
        self.assertEqual(self.one_route()["state"], "ok")
        self.assertEqual(self.run_sweep(left), 5)

    def test_offline_sweep_reaches_the_roster(self):
        # Between two sweeps one route gets a price and another starts to train on prompts.
        routes = [route("kilo", name, trains_on_prompts=False) for name in ("m:free", "paid:free", "trains:free")]
        models = [record(str(i), 40 - i, routes=[r]) for i, r in enumerate(routes)]
        path = self.dir / "roster.json"
        path.write_text(json.dumps({"roles": {"junior": {"chain_free": []}}}))

        def update():
            with mock.patch("sys.stderr", new_callable=io.StringIO):
                self.assertEqual(roster.main(["--roster", str(path), "--state", str(self.state), "--apply"]), 0)
            return [e["route"] for e in json.loads(path.read_text())["roles"]["junior"]["chain_free"]]

        with mock.patch.object(self, "callable_ids", {"kilo/m:free", "kilo/paid:free", "kilo/trains:free"}):
            self.run_sweep(models)
            self.assertEqual(update(), ["kilo/m:free", "kilo/paid:free", "kilo/trains:free"])
            for i in range(3):
                self.rewrite_route(i, next_probe_after=0)
            before = self.models()[0]["routes"][0]
            routes[2]["trains_on_prompts"] = True
            self.generated += 1
            self.result = probe.probe_result("transient", error="dns error", network="error")
            self.assertEqual(self.run_sweep([models[0], models[2]]), 0)
            self.assertEqual(self.models()[0]["routes"][0], before)
            self.assertEqual(update(), ["kilo/m:free"])

    def test_spend_is_read_from_a_state_without_the_counter(self):
        models = [record(str(i), 40 - i, routes=[route("openrouter", f"m{i}:free")]) for i in range(14)]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}):
            self.run_sweep(models)
            data = json.loads(self.state.read_text())
            del data["probe_spend"]
            self.state.write_text(json.dumps(data))
            self.run_sweep(models)
        self.assertEqual(len(self.calls), 12)


class HttpProbeTest(unittest.TestCase):
    def test_dns_failure_is_a_network_error(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError("Temporary failure in name resolution")
        with mock.patch.object(probe.urllib.request, "build_opener", return_value=opener):
            result = probe.run_http_probe(probe.http_request("https://x.invalid", "m", 1, None), 1)
        self.assertEqual((result["state"], result["network"]), ("transient", "error"))


if __name__ == "__main__":
    unittest.main()
