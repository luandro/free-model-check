import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import free_model_changes as changes  # noqa: E402


def record(name, *routes, intelligence=40.0):
    return {
        "model": {"aa_slug": name, "name": name},
        "quality": {"intelligence": intelligence, "coding": None, "agentic": None},
        "free_routes": [
            {"provider": source, "route_model": f"{name}-free", "source": source} for source in routes
        ],
    }


def catalogue(*models, version=5.0, unproven=(), **summary):
    return {
        "summary": {"artificial_analysis_index_version": version, **summary},
        "models": list(models),
        "unproven": list(unproven),
    }


def types(report):
    return [event["type"] for event in report["events"]]


class CompareTest(unittest.TestCase):
    def test_appeared_vanished_score_and_index(self):
        old = catalogue(record("a", "kilo"), record("b", "kilo"))
        new = catalogue(record("a", "kilo", intelligence=30.0), record("c", "kilo"), version=6.0)
        report = changes.compare(old, new)
        self.assertEqual(types(report), ["index-version-changed", "vanished", "appeared", "score-changed"])
        self.assertIn("intelligence 40.0 to 30.0", changes.format_text(report))

    def test_failed_source_is_not_vanished(self):
        old = catalogue(record("a", "kilo"), record("b", "opencode"))
        for summary in (
            {"sources": {"kilo": {"ok": False, "error": "HTTP 500"}}},
            {"source_errors": ["kilo: HTTP 500"]},
        ):
            report = changes.compare(old, catalogue(record("b", "opencode"), **summary))
            self.assertEqual(report["events"], [])
            self.assertEqual(
                report["source_failed"], [{"source": "kilo", "error": "HTTP 500", "routes_unchecked": 1}]
            )

    def test_return_after_failure_is_flagged(self):
        old = catalogue(source_errors=["kilo: down"])
        report = changes.compare(old, catalogue(record("a", "kilo")))
        self.assertTrue(report["events"][0]["after_source_failure"])

    def test_price_gained_needs_positive_evidence(self):
        old = catalogue(record("a", "kilo"))
        new = catalogue()
        self.assertEqual(types(changes.compare(old, new)), ["vanished"])
        new["priced_routes"] = [{"provider": "kilo", "route_model": "a-free"}]
        self.assertEqual(types(changes.compare(old, new)), ["price-gained"])

    def test_move_to_unproven_is_a_score_change_only(self):
        old = catalogue(record("a", "kilo"))
        new = catalogue(unproven=[record("a", "kilo", intelligence=None)])
        self.assertEqual(types(changes.compare(old, new)), ["score-changed"])


class CliTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.old, self.new = self.dir / "old.json", self.dir / "new.json"
        self.history = self.dir / "state" / "history.jsonl"
        self.old.write_text(json.dumps(catalogue(record("a", "kilo"))))
        self.new.write_text(json.dumps(catalogue()))

    def run_main(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = changes.main([str(self.old), str(self.new), "--history", str(self.history), *extra])
        return code, out.getvalue()

    def test_json_and_history(self):
        code, out = self.run_main("--json")
        self.assertEqual((code, json.loads(out)["events"][0]["type"]), (0, "vanished"))
        self.run_main()
        self.assertEqual(len(self.history.read_text().splitlines()), 2)

    def test_history_is_capped(self):
        report = changes.compare(catalogue(record("a", "kilo")), catalogue())
        for _ in range(50):
            changes.append_history(self.history, report, max_bytes=1000)
        self.assertLessEqual(self.history.stat().st_size, 1000)
        changes.append_history(self.history, report, max_bytes=100)
        self.assertEqual(json.loads(self.history.read_text())["counts"], {"vanished": 1})

    def test_missing_and_invalid_input(self):
        self.old.unlink()
        self.assertEqual(self.run_main()[0], 0)
        self.old.write_text("{")
        self.assertEqual(self.run_main()[0], 1)
        self.assertFalse(self.history.exists())

    def test_notify(self):
        with mock.patch.object(changes.shutil, "which", return_value="/bin/notify-send"), \
                mock.patch.object(changes.subprocess, "run") as run:
            self.run_main("--notify")
        self.assertEqual(run.call_args[0][0][:3], ["/bin/notify-send", "--", "free-model-check"])
        with mock.patch.object(changes.shutil, "which", return_value=None), \
                mock.patch.object(changes.subprocess, "run") as run:
            self.run_main("--notify")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
