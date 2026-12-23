import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import free_model_filter as f  # noqa: E402


def zen(model_id, name, context=200000, effort=None):
    return {
        "id": model_id,
        "name": name,
        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
        "limit": {"context": context},
        "capabilities": {"tools": {"supported": True}, "reasoning": {"supported": True, "effort": effort}},
        "modalities": {"input": ["text"], "output": ["text"]},
    }


def aa(slug, name, score):
    return {"id": slug, "slug": slug, "name": name, "model_creator": {"name": "Acme"},
            "evaluations": {"artificial_analysis_intelligence_index": score}}


ZEN = [
    zen("flint-v1.1-free", "Flint 1.1 Free", effort=["low", "max"]),
    zen("mystery-free", "Mystery Free"),
    zen("tiny-free", "Tiny Free", context=32000),
]
AA_ROWS = [aa("flint-v1-1", "Flint 1.1", 40), aa("tiny", "Tiny", 40)]
MODELS_DEV = {"acme/tiny": {"id": "acme/tiny", "name": "Tiny", "tool_call": True, "limit": {"context": 1000000}}}


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = str(Path(tmp.name) / "free_models")

    def run_main(self, models_dev=MODELS_DEV, version=4.0, rows=AA_ROWS):
        def fake_json(url, *args, **kwargs):
            if url.startswith(f.DEFAULT_AA_URL):
                return {"data": rows, "intelligence_index_version": version}
            if url == f.DEFAULT_MODELS_DEV_URL:
                if models_dev is None:
                    raise RuntimeError("models.dev down")
                return models_dev
            if url == f.DEFAULT_OPENCODE_URL:
                return {"data": ZEN}
            raise RuntimeError("feed down")

        argv = ["f", "--aa-api-key", "test", "--require-agent-ready", "--skip-stealthmark",
                "--skip-llmstats", "--output-prefix", self.prefix, "--cache-dir", self.prefix + "-cache"]
        # An empty environment: a real provider key here would mean a real request.
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(f, "http_get_json", fake_json), \
                mock.patch.object(f, "http_get_bytes", side_effect=RuntimeError("feed down")), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(f.main(), 0)
        return json.loads(Path(self.prefix + ".json").read_text())

    def test_models_dev_outage_falls_back_to_feed_metadata(self):
        out = self.run_main(models_dev=None)
        self.assertEqual([m["model"]["aa_slug"] for m in out["models"]], ["flint-v1-1"])

    def test_route_fields_and_context_gate(self):
        out = self.run_main()
        # models.dev says 1M for Tiny, but the route only serves 32k.
        self.assertEqual([m["model"]["aa_slug"] for m in out["models"]], ["flint-v1-1"])
        route = out["models"][0]["free_routes"][0]
        self.assertIs(route["trains_on_prompts"], True)
        self.assertEqual(route["trains_source"], "https://opencode.ai/docs/zen/")
        self.assertEqual(route["client"], "opencode")
        self.assertEqual(route["context"], 200000)
        self.assertEqual(route["variant"], "max")
        self.assertIsNone(route["env_key"])
        self.assertIsNone(route["limits"])
        self.assertEqual(out["models"][0]["quality"]["aa_index_version"], 4.0)
        self.assertIn(",true,", Path(self.prefix + ".csv").read_text())

    def test_unproven_and_source_status(self):
        out = self.run_main()
        self.assertEqual([m["model"]["name"] for m in out["unproven"]], ["Mystery Free"])
        record = out["unproven"][0]
        self.assertIsNone(record["quality"]["intelligence"])
        self.assertIsNone(record["free_routes"][0]["trains_on_prompts"])
        sources = out["summary"]["sources"]
        self.assertTrue(sources["opencode"]["ok"])
        self.assertIsInstance(sources["opencode"]["validated_unix"], int)
        self.assertFalse(sources["kilo"]["ok"])
        self.assertIn("feed down", sources["kilo"]["error"])
        self.assertIsNone(sources["kilo"]["fetched_unix"])

    def test_warns_on_index_change_and_halved_selection(self):
        warnings = self.run_main()["summary"]["warnings"]
        self.assertTrue(warnings)  # every route feed is down here
        self.assertEqual([w for w in warnings if not w.startswith("source unavailable: ")], [])
        warnings = self.run_main(version=5.0, rows=[aa("other", "Other", 40)])["summary"]["warnings"]
        warnings = [w for w in warnings if not w.startswith("source unavailable: ")]
        self.assertEqual(len(warnings), 2, warnings)


class TriState(unittest.TestCase):
    def test_kilo_without_the_flag_is_unknown(self):
        entry = {"id": "acme/x:free", "isFree": True, "pricing": {"prompt": "0", "completion": "0"},
                 "architecture": {"output_modalities": ["text"]}}
        with mock.patch.object(f, "http_get_json", return_value={"data": [entry]}):
            self.assertIsNone(f.fetch_kilo_routes("u")[0].trains_on_prompts)


if __name__ == "__main__":
    unittest.main()
