import contextlib
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pick = load("free-models-pick")


def iso(unix):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(unix))


def route(model_id, **changes):
    provider, name = model_id.split("#")[0].split("/", 1)
    entry = {"provider": provider, "route_model": name, "available": True, "state": "ok",
             "trains_on_prompts": False, "context": 131072, "last_probed": iso(time.time()),
             "last_ok": int(time.time()), "latency_ms": 100,
             "invocations": {"opencode": model_id}}
    entry.update(changes)
    return entry


def model(name, intelligence, routes, **changes):
    entry = {"model": name, "intelligence": intelligence, "coding": None, "agentic": None,
             "agent_ready": True, "lane": "ranked", "rank": 1, "routes": routes}
    entry.update(changes)
    return entry


def write_state(directory, models, /, catalogue=None, **changes):
    raw = json.dumps(catalogue or {"summary": {}}).encode()
    (Path(directory) / "free_models.json").write_bytes(raw)
    state = {"schema_version": 2, "catalogue_generated_unix": int(time.time()),
             "catalogue_generation_id": "sha256:" + hashlib.sha256(raw).hexdigest(),
             "models": models}
    state.update(changes)
    path = Path(directory) / "free_models_junior.json"
    path.write_text(json.dumps(state))
    return path


class PickTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name

    def run_pick(self, *args, path=None):
        out, err = io.StringIO(), io.StringIO()
        state = str(path or Path(self.dir) / "free_models_junior.json")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pick.main(["--state", state, *args])
        return code, out.getvalue().split(), err.getvalue()

    def test_order_general_and_coding(self):
        write_state(self.dir, [
            model("smart", 50, [route("opencode/smart")]),
            model("coder", 30, [route("kilo/coder")], coding=60),
            model("agent", 40, [route("kilo/agent")], agentic=90),
        ])
        self.assertEqual(self.run_pick("--list")[1],
                         ["opencode/smart", "kilo/agent", "kilo/coder"])
        self.assertEqual(self.run_pick("--for", "coding", "--list")[1],
                         ["kilo/coder", "kilo/agent", "opencode/smart"])
        self.assertEqual(self.run_pick()[:2], (0, ["opencode/smart"]))

    def test_private_refuses_unknown_and_true(self):
        write_state(self.dir, [
            model("a", 50, [route("x/a", trains_on_prompts=None)]),
            model("b", 40, [route("x/b", trains_on_prompts=True)]),
            model("c", 30, [route("x/c")]),
        ])
        self.assertEqual(self.run_pick("--private", "--list")[1], ["x/c"])

    def test_filters(self):
        write_state(self.dir, [
            model("a", 50, [route("x/a#max", context=1000)]),
            model("b", 45, [route("x/b", last_probed=iso(time.time() - 3 * 3600))]),
            model("c", 40, [route("x/c", invocations={})]),
            model("d", 35, [route("x/d", available=None, state="quota")]),
            model("e", 30, [route("x/e")]),
            model("u", None, [route("x/u", context=None)], lane="unproven", rank=None),
        ])
        self.assertEqual(self.run_pick("--list")[1], ["x/a#max", "x/e"])
        self.assertEqual(self.run_pick("--list", "--include-unproven")[1],
                         ["x/a#max", "x/e", "x/u"])
        self.assertEqual(self.run_pick("--exclude", "x/a")[1], ["x/e"])
        self.assertEqual(self.run_pick("--min-context", "2000", "--include-unproven", "--list")[1],
                         ["x/e"])
        code, out, err = self.run_pick("--harness", "codex")
        self.assertEqual((code, out), (1, []))
        self.assertIn("no codex invocation", err)

    def test_json(self):
        write_state(self.dir, [model("a", 50, [route("x/a")])])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = pick.main(["--state", str(Path(self.dir) / "free_models_junior.json"), "--json"])
        self.assertEqual((code, json.loads(out.getvalue())["id"]), (0, "x/a"))

    def test_unusable_state(self):
        models = [model("a", 50, [route("x/a")])]
        cases = [
            ({"schema_version": 1}, "schema_version 1"),
            ({"catalogue_generated_unix": int(time.time()) - 7 * 3600}, "older than 6 hours"),
            ({"catalogue_generated_unix": None}, "missing"),
            ({"catalogue_generation_id": "sha256:00"}, "does not match"),
            ({"models": [{"routes": None}]}, "malformed"),
        ]
        for changes, message in cases:
            with self.subTest(message):
                write_state(self.dir, models, **changes)
                code, out, err = self.run_pick()
                self.assertEqual((code, out), (2, []))
                self.assertIn(message, err)
        write_state(self.dir, models, catalogue={"summary": {"offline": True}})
        self.assertEqual(self.run_pick()[0], 2)
        self.assertEqual(self.run_pick(path=Path(self.dir) / "absent.json")[0], 2)
        bad = Path(self.dir) / "bad.json"
        bad.write_text("{")
        self.assertEqual(self.run_pick(path=bad)[0], 2)


if __name__ == "__main__":
    unittest.main()
