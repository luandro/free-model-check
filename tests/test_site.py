"""Offline checks of the static site and the workflows."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Just enough DOM for app.js to run: one stub object per id.
HARNESS = r"""
const nodes = {};
const node = () => ({ hidden: false, textContent: '', innerHTML: '', value: '',
  addEventListener() {}, setAttribute() {}, getAttribute() { return 'light'; } });
global.document = {
  getElementById: id => nodes[id] || (nodes[id] = node()),
  querySelectorAll: () => [], addEventListener() {}, documentElement: node(), body: node()
};
global.window = {};
const data = JSON.parse(process.argv[2]);
global.fetch = url => Promise.resolve({ ok: true,
  json: () => Promise.resolve(url.endsWith('/free_models.json') ? data : { models: [] }) });
global.setTimeout = () => {};
require(process.argv[1]);
setImmediate(() => setImmediate(() => console.log(JSON.stringify(nodes))));
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class AppTest(unittest.TestCase):
    def render(self, routes, **summary):
        data = {"summary": summary, "models": [{"model": {"name": "m"}, "free_routes": routes}]}
        out = subprocess.run(
            ["node", "-e", HARNESS, str(ROOT / "site/app.js"), json.dumps(data)],
            capture_output=True, text=True, check=True, timeout=30,
        ).stdout
        return json.loads(out)

    def training(self, route):
        html = self.render([dict(route, route_model="r")])["rows-aa"]["innerHTML"]
        return html.split("trains on prompts: ")[1].split("<")[0].strip()

    def test_training_is_tri_state(self):
        self.assertEqual(self.training({"trains_on_prompts": True}), "yes")
        self.assertEqual(self.training({"trains_on_prompts": False, "trains_source": "https://x.test/t"}), "no")
        self.assertEqual(self.training({"trains_on_prompts": False}), "unknown")
        self.assertEqual(self.training({"trains_on_prompts": None}), "unknown")
        self.assertEqual(self.training({}), "unknown")

    def test_source_link_is_escaped_and_http_only(self):
        bad = {"route_model": "r", "trains_source": "javascript:alert(1)"}
        quoted = {"route_model": "r", "trains_source": 'https://x.test/"><img>'}
        html = self.render([bad, quoted])["rows-aa"]["innerHTML"]
        self.assertNotIn("javascript:", html)
        self.assertNotIn("<img>", html)

    def test_stale_and_warning_banners(self):
        old = self.render([], generated_unix=1, warnings=["count dropped"])
        self.assertFalse(old["banner-stale"]["hidden"])
        self.assertIn("count dropped", old["banner-warnings"]["textContent"])
        fresh = self.render([], generated_unix=4102444800)
        self.assertTrue(fresh["banner-stale"]["hidden"])
        self.assertTrue(fresh["banner-warnings"]["hidden"])


class WorkflowTest(unittest.TestCase):
    def test_committed_snapshot_is_never_deployed(self):
        text = (ROOT / ".github/workflows/update-free-models.yml").read_text()
        self.assertNotIn("cp site/data", text)
        self.assertIn("--self-test", text)


if __name__ == "__main__":
    unittest.main()
