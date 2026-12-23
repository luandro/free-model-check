"""Offline installer and refresh-wrapper tests: temporary HOME, stubbed
systemctl/opencode/secret-tool, stub filter and probe."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(os.environ.get("TEST_REPO_ROOT") or Path(__file__).resolve().parents[1])

# Fake values: the tests assert that none of them reaches disk or output.
AA = "fake-aa-value-1111"
ROUTER = "fake-router-value-2222"
ZEN = "fake-zen-value-3333"

STUB_FILTER = '''#!/usr/bin/env python3
import json, os, sys, time
prefix = sys.argv[sys.argv.index("--output-prefix") + 1]
source = os.path.expanduser("~/next-catalogue.json")
if os.path.exists(source):
    data = json.load(open(source))
else:
    data = {"summary": {}, "models": []}
data["summary"]["generated_unix"] = int(time.time())
json.dump({"argv": sys.argv[1:], "unbilled": os.environ.get("FREE_MODELS_UNBILLED")},
          open(os.path.expanduser("~/filter-call.json"), "w"))
json.dump(data, open(prefix + ".json", "w"))
'''

STUB_PROBE = '''#!/usr/bin/env python3
import json, os, sys
names = sorted(n for n in os.environ if n.endswith("_API_KEY"))
json.dump({"argv": sys.argv[1:], "keys": names}, open(os.path.expanduser("~/probe-call.json"), "w"))
if os.path.exists(os.path.expanduser("~/offline")):
    sys.exit(5)
json.dump({"models": []}, open(sys.argv[sys.argv.index("--state") + 1], "w"))
'''

STUB_CHANGES = '''import json, os, sys
counts = [len(json.load(open(p))["models"]) for p in sys.argv[1:3]]
json.dump(counts, open(os.path.expanduser("~/changes-call.json"), "w"))
'''

STUB_ROSTER = '''import json, os, sys
json.dump(sys.argv[1:], open(os.path.expanduser("~/roster-call.json"), "w"))
sys.exit(2 if os.path.exists(os.path.expanduser("~/roster-fails")) else 0)
'''


def record(name, source, provider="p"):
    return {"model": {"name": name},
            "free_routes": [{"provider": provider, "route_model": name, "source": source}]}


def catalogue(models, **summary):
    return {"summary": summary, "models": models}


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "home"
        self.repo = root / "repo"
        self.bin = root / "bin"
        self.state = self.home / ".software-factory"
        self.units = self.home / ".config/systemd/user"
        for path in (self.home, self.repo / "scripts/skills/free-models-junior", self.bin):
            path.mkdir(parents=True)
        for name in ("install.sh", "scripts/free-models-lock.py", "scripts/free-models-refresh.sh",
                     "scripts/free-models-gate.py", "scripts/skills/free-models-junior/SKILL.md"):
            shutil.copy(REPO / name, self.repo / name)
        self.write(self.repo / "free_model_filter.py", STUB_FILTER)
        self.write(self.repo / "scripts/free-models-probe.py", STUB_PROBE)
        self.write(self.repo / "free_model_changes.py", STUB_CHANGES)
        self.write(self.repo / "scripts/free-models-pick.py", "")
        self.write(self.repo / "model_providers.json",
                   json.dumps({"providers": [{"id": "z", "env_any": ["ZEN_API_KEY"], "env_all": ["PATH"]}]}))
        self.write(self.repo / ".env", f'export ZEN_API_KEY="{ZEN}"\n')
        for name in ("systemctl", "systemd-analyze", "opencode"):
            self.write(self.bin / name, "#!/bin/sh\nexit 0\n")
        # "lookup service S username NAME": only OPENROUTER_API_KEY is stored.
        self.write(self.bin / "secret-tool",
                   f'#!/bin/sh\n[ "$5" = OPENROUTER_API_KEY ] && printf %s {ROUTER}\nexit 0\n')
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "AH_SECRET_TOOL": str(self.bin / "secret-tool"),
            "AA_API_KEY": AA,
            "FREE_MODELS_NET_WAIT": "0",
        }
        self.agents = self.home / "Dev/agent-harnesses/instructions/AGENTS.md"
        self.agents.parent.mkdir(parents=True)
        self.agents.write_text("# shared\n")

    def write(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run_script(self, script, *args, **env):
        result = subprocess.run(["bash", str(script), *args], env={**self.env, **env},
                                capture_output=True, text=True, timeout=120)
        result.output = result.stdout + result.stderr
        for value in (AA, ROUTER, ZEN):
            self.assertNotIn(value, result.output)
        return result

    def install(self, *args):
        result = self.run_script(self.repo / "install.sh", *args)
        self.assertEqual(result.returncode, 0, result.output)
        return result

    def refresh(self):
        return self.run_script(self.state / "free-models-refresh.sh",
                               FREE_MODELS_ENV_FILE=str(self.repo / ".env"))

    def next_catalogue(self, data):
        (self.home / "next-catalogue.json").write_text(json.dumps(data))

    def published(self):
        return [m["model"]["name"] for m in
                json.loads((self.state / "free_models.json").read_text())["models"]]

    def test_no_key_value_is_written_and_names_are_reported(self):
        result = self.install()
        for name in ("AA_API_KEY (environment)", "OPENROUTER_API_KEY (keyring)", "ZEN_API_KEY (.env)"):
            self.assertIn(name, result.output)
        for path in self.home.rglob("*"):
            if path.is_file():
                for value in (AA, ROUTER, ZEN):
                    self.assertNotIn(value.encode(), path.read_bytes(), path)
        self.assertFalse((self.state / "free-models.env").exists())
        call = json.loads((self.home / "probe-call.json").read_text())
        self.assertEqual(call["keys"], ["AA_API_KEY", "OPENROUTER_API_KEY", "ZEN_API_KEY"])
        self.assertIn("--previous-state", call["argv"])
        self.assertNotIn("--env-file", call["argv"])

    def test_works_without_a_dotenv_and_needs_aa_key(self):
        (self.repo / ".env").unlink()
        self.install()
        del self.env["AA_API_KEY"]
        result = self.run_script(self.repo / "install.sh", "--update")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("AA_API_KEY not found", result.output)

    def test_modules_and_units(self):
        self.install()
        for name in ("free_model_changes.py", "free-models-pick.py", "model_providers.json"):
            self.assertTrue((self.state / name).is_file(), name)
        refresh = (self.units / "free-models-refresh.service").read_text()
        self.assertIn("Restart=on-failure", refresh)
        self.assertIn("RestartSec=20min", refresh)
        for unit in self.units.iterdir():
            self.assertNotIn("network-online", unit.read_text())
        self.assertIn("*:0/30", (self.units / "free-models-probe.timer").read_text())
        self.install("--update")
        self.assertEqual(self.run_script(self.repo / "install.sh", "--uninstall").returncode, 0)
        self.assertFalse((self.state / "free-models-pick.py").exists())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_systemd_accepts_the_units(self):
        self.install()
        good = self.home / "good.service"
        good.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n")

        def verify(*units):
            return subprocess.run([shutil.which("systemd-analyze"), "--user", "verify", *map(str, units)],
                                  capture_output=True, text=True, timeout=60)

        if verify(good).returncode != 0:
            self.skipTest("systemd-analyze verify does not work here")
        result = verify(*self.units.iterdir())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inactive_timers_fail_the_install(self):
        self.write(self.bin / "systemctl", "#!/bin/sh\nexit 1\n")
        result = self.run_script(self.repo / "install.sh")
        self.assertEqual(result.returncode, 3, result.output)

    def test_failed_update_leaves_a_working_install(self):
        self.install()
        before = (self.state / "installed-manifest").read_text()
        self.agents.unlink()
        result = self.run_script(self.repo / "install.sh", "--update", "--harness-integration")
        self.assertNotEqual(result.returncode, 0)
        del self.env["AA_API_KEY"]
        self.assertNotEqual(self.run_script(self.repo / "install.sh", "--update").returncode, 0)
        self.assertEqual((self.state / "installed-manifest").read_text(), before)

    def test_attestation_from_dotenv_is_not_frozen_into_the_units(self):
        with open(self.repo / ".env", "a") as handle:
            handle.write("FREE_MODELS_UNBILLED=groq\n")
        self.install()
        self.assertNotIn("UNBILLED", (self.units / "free-models-probe.service").read_text())

    def test_update_does_not_publish_a_partial_catalogue(self):
        self.next_catalogue(catalogue([record("a", "kilo"), record("b", "openrouter")]))
        self.install()
        path = self.state / "free_models.json"
        # Make the owned catalogue unrecorded-as-fresh so --update rebuilds it.
        manifest = self.state / "installed-manifest"
        data = json.loads(path.read_text())
        data["summary"]["generated_unix"] = int(time.time()) + 600
        path.write_text(json.dumps(data))
        digest = subprocess.run(["sha256sum", str(path)], capture_output=True, text=True).stdout.split()[0]
        manifest.write_text("\n".join(
            f"{path} sha256:{digest}" if line.startswith(f"{path} sha256:") else line
            for line in manifest.read_text().splitlines()) + "\n")
        self.next_catalogue(catalogue([record("b", "openrouter")], source_errors=["kilo: down"]))
        result = self.install("--update")
        self.assertIn("failed sources: kilo", result.output)
        self.assertEqual(self.published(), ["a", "b"])

    def test_uninstall_keeps_user_backups(self):
        self.install()
        stage = self.state / "staging-bootstrap"
        stage.mkdir(exist_ok=True)
        kept = [self.state / "AGENTS.md.bak-20261207", self.state / "manifest.backup",
                stage / "free_models_backup.json"]
        for path in kept:
            path.write_text("mine")
        self.run_script(self.repo / "install.sh", "--uninstall")
        for path in kept:
            self.assertEqual(path.read_text(), "mine")

    def test_harness_integration_is_opt_in_and_snapshotted(self):
        self.install()
        self.assertEqual(self.agents.read_text(), "# shared\n")
        self.install("--update", "--harness-integration")
        self.assertIn("free-models-junior:begin", self.agents.read_text())
        backups = self.home / "Dev/agent-harnesses/backups"
        self.assertEqual([p.read_text() for p in backups.glob("*/AGENTS.md")], ["# shared\n"])
        self.install("--update", "--no-harness-integration")
        self.run_script(self.repo / "install.sh", "--uninstall")
        self.assertEqual(self.agents.read_text(), "# shared\n")

    def test_old_env_file_is_archived_on_update_and_uninstall(self):
        self.install()
        archive = self.home / ".local/state/free-model-check/archive"
        for count, action in enumerate(("--update", "--uninstall"), 1):
            old = self.state / "free-models.env"
            old.write_text("AA_API_KEY=legacy\n")
            digest = subprocess.run(["sha256sum", str(old)], capture_output=True, text=True).stdout.split()[0]
            manifest = self.state / "installed-manifest"
            manifest.write_text(manifest.read_text().replace(
                "[files]\n", f"[files]\n{old} sha256:{digest}\n"))
            result = self.run_script(self.repo / "install.sh", action)
            self.assertEqual(result.returncode, 0, result.output)
            self.assertIn("no longer written to disk", result.output)
            self.assertFalse(old.exists())
            moved = list(archive.iterdir())
            self.assertEqual(len(moved), count)
            self.assertEqual({p.stat().st_mode & 0o777 for p in moved}, {0o600})

    def test_refresh_keeps_previous_catalogue_on_empty_or_failed_drop(self):
        both = catalogue([record("a", "kilo"), record("b", "openrouter")])
        self.next_catalogue(both)
        self.install()
        self.assertEqual(self.published(), ["a", "b"])
        for bad in (
            catalogue([]),
            catalogue([record("b", "openrouter")], source_errors=["kilo: timeout"]),
            catalogue([record("b", "openrouter")], sources={"kilo": {"ok": False}}),
        ):
            self.next_catalogue(bad)
            result = self.refresh()
            self.assertEqual(result.returncode, 80, result.output)
            self.assertIn("keeping previous catalogue", result.output)
            self.assertEqual(self.published(), ["a", "b"])

    def test_refresh_accepts_real_drop_and_reports_changes(self):
        self.next_catalogue(catalogue([record("a", "kilo"), record("b", "openrouter")]))
        self.install()
        # f24 failed, but the lost model did not come from it.
        self.next_catalogue(catalogue([record("b", "openrouter")], source_errors=["f24: 500"]))
        result = self.refresh()
        self.assertEqual(result.returncode, 0, result.output)
        self.assertEqual(self.published(), ["b"])
        self.assertEqual(json.loads((self.home / "changes-call.json").read_text()), [2, 1])
        self.assertIn("ZEN_API_KEY (.env)", result.output)

    def test_refresh_passes_previous_and_unbilled_and_tolerates_offline(self):
        self.env["FREE_MODELS_UNBILLED"] = "groq, gemini"
        self.install()
        for unit in ("refresh", "probe"):
            text = (self.units / f"free-models-{unit}.service").read_text()
            self.assertIn('Environment="FREE_MODELS_UNBILLED=groq, gemini"', text)
        del self.env["FREE_MODELS_UNBILLED"]
        with open(self.repo / ".env", "a") as handle:
            handle.write("FREE_MODELS_UNBILLED=groq\n")
        state = (self.state / "free_models_junior.json").read_text()
        (self.home / "offline").touch()
        result = self.refresh()
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("keeping the previous state", result.output)
        self.assertEqual((self.state / "free_models_junior.json").read_text(), state)
        call = json.loads((self.home / "filter-call.json").read_text())
        self.assertEqual(call["argv"][call["argv"].index("--previous") + 1],
                         str(self.state / "free_models.json"))
        self.assertEqual(call["unbilled"], "groq")

    def test_refresh_updates_the_roster(self):
        self.write(self.repo / "scripts/free-models-roster.py", STUB_ROSTER)
        self.install()
        self.assertNotIn("roster", self.refresh().output)  # no roster on this machine
        self.assertFalse((self.home / "roster-call.json").exists())
        (self.state / "roster.json").write_text("{}")
        call = self.home / "roster-call.json"
        base = ["--apply", "--roster", str(self.state / "roster.json"),
                "--state", str(self.state / "free_models_junior.json")]
        dotenv = (self.repo / ".env").read_text()
        for value, expected in ((None, base), ("off", None), ("yes", None),
                                ("private", base), ("any", [*base, "--allow-training"])):
            with self.subTest(value):
                call.unlink(missing_ok=True)
                (self.repo / ".env").write_text(
                    dotenv + (f"FREE_MODELS_ROSTER={value}\n" if value else ""))
                result = self.refresh()
                self.assertEqual(result.returncode, 0, result.output)
                self.assertEqual(json.loads(call.read_text()) if call.exists() else None, expected)
                self.assertEqual("must be private, any or off" in result.output, value == "yes")
        # The environment wins over the .env, which still says "any".
        call.unlink()
        self.env["FREE_MODELS_ROSTER"] = "off"
        self.refresh()
        self.assertFalse(call.exists())
        del self.env["FREE_MODELS_ROSTER"]
        # By hand, without the .env: the setting is unknown, so the roster is left alone.
        self.run_script(self.state / "free-models-refresh.sh")
        self.assertFalse(call.exists())
        # A roster that cannot be updated is a warning, and tried again while offline.
        (self.home / "roster-fails").touch()
        result = self.refresh()
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("roster not updated", result.output)
        call.unlink()
        (self.home / "roster-fails").unlink()
        (self.home / "offline").touch()
        result = self.refresh()
        self.assertEqual(result.returncode, 0, result.output)
        self.assertTrue(call.exists())
        self.assertNotIn("roster not updated", result.output)
        # An unreadable .env hides the setting.
        call.unlink()
        (self.repo / ".env").chmod(0)
        self.assertIn("roster not updated", self.refresh().output)
        self.assertFalse(call.exists())

    def test_stale_previous_catalogue_does_not_block_forever(self):
        self.next_catalogue(catalogue([record("a", "kilo"), record("b", "openrouter")]))
        self.install()
        path = self.state / "free_models.json"
        data = json.loads(path.read_text())
        data["summary"]["generated_unix"] = int(time.time()) - 25 * 3600
        path.write_text(json.dumps(data))
        manifest = self.state / "installed-manifest"
        digest = subprocess.run(["sha256sum", str(path)], capture_output=True, text=True).stdout.split()[0]
        lines = [f"{path} sha256:{digest}" if line.startswith(f"{path} sha256:") else line
                 for line in manifest.read_text().splitlines()]
        manifest.write_text("\n".join(lines) + "\n")
        self.next_catalogue(catalogue([record("b", "openrouter")], source_errors=["kilo: dead"]))
        self.assertEqual(self.refresh().returncode, 0)
        self.assertEqual(self.published(), ["b"])


class SkillTest(unittest.TestCase):
    def test_frontmatter_refusal_and_pick(self):
        text = (REPO / "scripts/skills/free-models-junior/SKILL.md").read_text()
        front = text.split("---")[1]
        self.assertIn("disable-model-invocation: true", front)
        for needle in ("SF_ROLE", "free-models-pick.py", "--private", "trains_on_prompts"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
