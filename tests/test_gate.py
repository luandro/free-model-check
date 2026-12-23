import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "gate", Path(__file__).resolve().parents[1] / "scripts/free-models-gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

NOW = 1_800_000_000


def catalogue(*sources, errors=(), age=0):
    return {"summary": {"source_errors": list(errors), "generated_unix": NOW - age},
            "models": [{"free_routes": [{"provider": s, "route_model": f"{s}-{i}", "source": s}]}
                       for i, s in enumerate(sources)]}


class GateTest(unittest.TestCase):
    def reason(self, old, new, strict=False):
        return gate.rejection(old, new, NOW, strict)

    def test_partial_is_rejected_until_the_old_one_is_a_day_old(self):
        new = catalogue("kilo", errors=["openrouter: HTTP 429"])
        self.assertIn("openrouter", self.reason(catalogue("kilo", "openrouter"), new))
        self.assertIsNone(self.reason(catalogue("kilo", "openrouter", age=90_000), new))

    def test_local_hold_ends_before_the_catalogue_expires(self):
        old, new = catalogue("kilo", "f24", age=5 * 3600 + 60), catalogue("kilo", errors=["f24: x"])
        self.assertIsNone(gate.rejection(old, new, NOW, False, 5 * 3600))
        self.assertTrue(gate.rejection(old, new, NOW, False))

    def test_new_models_do_not_hide_a_lost_source(self):
        new = catalogue("kilo", "kilo", "kilo", errors=["openrouter: HTTP 503"])
        self.assertIn("openrouter", self.reason(catalogue("kilo", "openrouter"), new))

    def test_a_real_drop_is_accepted_and_empty_is_not(self):
        self.assertIsNone(self.reason(catalogue("kilo", "f24"), catalogue("kilo", errors=["aihubmix: x"])))
        self.assertIn("empty", self.reason(catalogue("kilo", age=90_000), catalogue()))

    def test_strict_needs_a_previous_or_a_clean_run(self):
        self.assertIsNone(self.reason(None, catalogue("kilo"), strict=True))
        self.assertTrue(self.reason(None, catalogue("kilo", errors=["openrouter: x"]), strict=True))
        self.assertIsNone(self.reason(None, catalogue("kilo", errors=["openrouter: x"])))


if __name__ == "__main__":
    unittest.main()
