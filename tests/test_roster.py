import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from test_pick import load, model, route, write_state

roster = load("free-models-roster")

HAND = """{
  "version": 1,
  "roles": {
    "senior": {"pairing": ["sol", "carbon"]},
    "junior": {
      "chain_free": [
        {"id": "owner", "cli": "opencode", "model": "kilo/hand:free#max", "tier": "free",
         "status": "unavailable 2026-01-01", "note": "Owner pick \u2014 keep"}
      ],
      "chain_fallback": [],
      "dead": ["x/dead (paid credits)"]
    }
  }
}
"""


def today(days=0):
    return (date.today() - timedelta(days=days)).isoformat()


class RosterTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = temp.name
        self.path = Path(self.dir) / "roster.json"
        self.path.write_text(HAND, encoding="utf-8")
        os.chmod(self.path, 0o640)

    def run_roster(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = roster.main(["--roster", str(self.path), "--state",
                                str(Path(self.dir) / "free_models_junior.json"), *args])
        return code, out.getvalue(), err.getvalue()

    def chain(self):
        return json.loads(self.path.read_text())["roles"]["junior"]["chain_free"]

    def managed(self):
        return [e for e in self.chain() if e.get("managed_by")]

    def state(self, *routes, **changes):
        write_state(self.dir, [model(f"m{i}", 50 - i, [r]) for i, r in enumerate(routes)],
                    **changes)

    def edit_managed(self, **changes):
        data = json.loads(self.path.read_text())
        data["roles"]["junior"]["chain_free"][-1].update(changes)
        self.path.write_text(json.dumps(data, indent=2))

    def test_dry_run_then_apply(self):
        self.state(route("x/new#max"), route("kilo/hand:free"), route("x/dead"),
                   route("x/unknown", trains_on_prompts=None))
        code, diff, err = self.run_roster()
        self.assertEqual(code, 0)
        self.assertIn('+          "id": "fm-x-new"', diff)
        self.assertIn("skipped 1 route(s)", err)
        self.assertEqual(self.path.read_text(), HAND)

        self.assertEqual(self.run_roster("--apply")[0], 0)
        text = self.path.read_text()
        # Everything outside the appended entry keeps its bytes.
        head, tail = HAND.split('keep"}')
        self.assertTrue(text.startswith(head + 'keep"}'))
        self.assertTrue(text.endswith(tail))
        self.assertEqual([e["id"] for e in self.chain()], ["owner", "fm-x-new"])
        entry = self.chain()[1]
        self.assertEqual((entry["model"], entry["cli"], entry["tier"]),
                         ("x/new#max", "opencode", "free"))
        self.assertIn(today(), entry["status"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        backups = list(Path(self.dir).glob("roster.json.bak-*"))
        self.assertEqual([b.read_text() for b in backups], [HAND])

        self.assertIn("no changes", self.run_roster("--apply")[2])
        self.assertEqual(len(list(Path(self.dir).glob("roster.json.bak-*"))), 1)

    def test_training_route_is_removed_even_when_held(self):
        for trains in (True, None):
            with self.subTest(trains=trains):
                self.path.write_text(HAND, encoding="utf-8")
                self.state(route("x/new"))
                self.run_roster("--apply")
                self.edit_managed(status=f"rate limited {today()}")
                self.state(route("x/new", trains_on_prompts=trains))
                self.assertIn("may train on prompts", self.run_roster("--apply")[2])
                self.assertEqual(self.managed(), [])

    def test_allow_training(self):
        self.state(route("x/unknown", trains_on_prompts=None))
        self.run_roster("--apply", "--allow-training")
        self.assertEqual([e["model"] for e in self.managed()], ["x/unknown"])

    def test_stale_state_changes_nothing(self):
        self.state(route("x/new"))
        self.run_roster("--apply")
        before = self.path.read_text()
        self.state(catalogue_generated_unix=int(time.time()) - 7 * 3600)
        self.assertEqual(self.run_roster("--apply")[0], 2)
        self.assertEqual(self.path.read_text(), before)

    def test_removal_only_when_gone_or_not_ok_for_48h(self):
        self.state(route("x/new"))
        self.run_roster("--apply")
        quota = {"available": None, "state": "quota"}
        self.state(route("x/new", last_ok=int(time.time()) - 47 * 3600, **quota))
        self.run_roster("--apply")
        self.assertEqual(len(self.managed()), 1)
        self.state(route("x/new", last_ok=int(time.time()) - 49 * 3600, **quota))
        self.run_roster("--apply")
        self.assertEqual(self.managed(), [])

        self.state(route("x/new"))
        self.run_roster("--apply")
        self.state(route("x/new", available=False, state="gone"))
        self.run_roster("--apply")
        self.assertEqual(self.managed(), [])
        self.assertEqual([e["id"] for e in self.chain()], ["owner"])

    def test_route_that_left_the_free_catalogue_is_removed_at_once(self):
        # This is how a route that became paid looks: it is simply absent.
        for remaining in ([route("x/other", invocations={})], []):
            for status in (None, f"rate limited {today()}"):
                with self.subTest(remaining=len(remaining), status=status):
                    self.path.write_text(HAND, encoding="utf-8")
                    self.state(route("x/new"))
                    self.run_roster("--apply")
                    if status:
                        self.edit_managed(status=status)
                    self.state(*remaining)
                    self.assertIn("no longer listed as free", self.run_roster("--apply")[2])
                    self.assertEqual([e["id"] for e in self.chain()], ["owner"])

    def test_withdrawn_attestation_removes_the_entry_even_when_held(self):
        self.state(route("x/new"))
        self.run_roster("--apply")
        self.edit_managed(status=f"rate limited {today()}")
        self.state(route("x/new", available=None, state="unprobed", attested=False))
        self.assertIn("could be billed", self.run_roster("--apply")[2])
        self.assertEqual(self.managed(), [])

    def test_entry_survives_when_opencode_cannot_name_its_route(self):
        self.state(route("google/x", provider="gemini", route_model="x"))
        self.run_roster("--apply")
        self.state(route("google/x", provider="gemini", route_model="x", invocations={}))
        self.run_roster("--apply")
        self.assertEqual([e["model"] for e in self.managed()], ["google/x"])

    def test_agent_edited_status_is_held(self):
        self.state(route("x/new"))
        self.run_roster("--apply")
        self.state(route("x/new", available=False, state="gone"))
        for status in (f"Free usage limit reached {today(6)}", "broken, no date"):
            with self.subTest(status):
                self.edit_managed(status=status)
                self.run_roster("--apply")
                self.assertEqual(self.managed()[0]["status"], status)
        self.edit_managed(status=f"Free usage limit reached {today(8)}")
        self.state(route("x/new"))
        self.run_roster("--apply")
        self.assertEqual(self.managed()[0]["status"], f"ok {today()} (free-model-check)")

    def test_concurrent_edit_is_not_overwritten(self):
        self.state(route("x/new"))
        real = roster.splice

        def edit_meanwhile(text, data, chain):
            updated = real(text, data, chain)
            self.path.write_text(HAND + "\n")
            return updated

        with mock.patch.object(roster, "splice", edit_meanwhile):
            code, _out, err = self.run_roster("--apply")
        self.assertEqual(code, 2)
        self.assertIn("changed while", err)
        self.assertEqual(self.path.read_text(), HAND + "\n")
        self.assertEqual(list(Path(self.dir).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
