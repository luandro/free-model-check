import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import free_model_filter as f  # noqa: E402


def row(slug, name, score=None, creator="Acme"):
    return {
        "id": slug,
        "slug": slug,
        "name": name,
        "model_creator": {"name": creator},
        "evaluations": {"artificial_analysis_intelligence_index": score},
    }


def route(model_id, name=""):
    return f.FreeRoute("opencode", model_id, name or model_id, None,
                       f.alias_variants(model_id, name), 0, source="opencode")


def matched(route_id, route_name, *rows):
    result = f.match_item(f.alias_variants(route_id, route_name), list(rows), f.aa_aliases, 0.82)
    return result.item["id"] if result.item else None


class VersionGuard(unittest.TestCase):
    def test_other_versions_are_rejected(self):
        cases = [
            ("subq-savant-1.4-free", "SubQ Savant 1.4 Free", "subq-savant-1-5", "SubQ Savant 1.5"),
            ("kimi-k4", "Kimi K4", "kimi-k3", "Kimi K3"),
            ("minimax-m4-free", "MiniMax M4", "minimax-m3", "MiniMax M3"),
            ("deepseek-v5-flash", "DeepSeek V5 Flash", "deepseek-v4-flash", "DeepSeek V4 Flash"),
            ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash", "deepseek-v4-flash", "DeepSeek V4 Flash"),
            ("intellect-4", "INTELLECT 4", "intellect-3", "INTELLECT-3"),
        ]
        for route_id, route_name, slug, name in cases:
            with self.subTest(route_id):
                self.assertIsNone(matched(route_id, route_name, row(slug, name)))

    def test_tier_word_swaps_are_rejected(self):
        self.assertIsNone(matched("qwen3-coder-flash", "Qwen3 Coder Flash",
                                  row("qwen3-coder-plus", "Qwen3 Coder Plus")))
        self.assertIsNone(matched("acme-giant-5-pro", "Acme Giant 5 Pro",
                                  row("acme-giant-5-max", "Acme Giant 5 Max")))

    def test_size_and_vision_siblings_are_rejected(self):
        for route_id, slug, name in (
            ("laguna-xs-2.1", "laguna-s-2-1", "Laguna S 2.1"),
            ("glm-4.6v", "glm-4-6", "GLM-4.6"),
            ("glm-5v-turbo", "glm-5-turbo", "GLM-5 Turbo"),
            ("example-long-model-4.6-v-instruct", "example-long-model-4-6-instruct", "Example Long Model 4.6 Instruct"),
            ("qwen3.8-vl-27b", "qwen3-8-27b", "Qwen3.8 27B"),
        ):
            with self.subTest(route_id):
                self.assertIsNone(matched(route_id, "", row(slug, name)))
        self.assertEqual(matched("glm-4.6v", "", row("glm-4-6v", "GLM-4.6V")), "glm-4-6v")

    def test_legitimate_matches_survive(self):
        cases = [
            ("kimi-k3:free", "Kimi K3", "kimi-k3", "Kimi K3"),
            ("deepseek-v4.1-flash", "", "deepseek-v4-1-flash-1017", "DeepSeek V4.1 Flash 1017"),
            ("flint-v1.1-free", "Flint 1.1 Free", "flint-v1-1", "Flint 1.1"),
            ("nemotron-3.5-bolt-free", "Nemotron 3.5 Bolt", "nvidia-nemotron-3-5-bolt", "Nemotron 3.5 Bolt"),
            ("qwen3-32b", "", "qwen3-32b-30b-a3b", "Qwen3 32B"),
            ("north-mini-code", "", "north-mini-code-1-0", "North Mini Code 1.0"),
        ]
        for route_id, route_name, slug, name in cases:
            with self.subTest(route_id):
                self.assertEqual(matched(route_id, route_name, row(slug, name)), slug)

    def test_sizes_and_dates_are_not_versions(self):
        self.assertEqual(f.version_numbers("nemotron-3-super-120b-a12b"), (3,))
        self.assertEqual(f.version_numbers("mixtral-8x7b-instruct"), ())
        self.assertEqual(f.version_numbers("gemini-2.5-flash-preview-09-2025"), (2, 5))
        self.assertEqual(f.version_numbers("claude-sonnet-4-5-20250929"), (4, 5))
        self.assertEqual(f.version_numbers("DeepSeek R1 0528 (May '25)"), (1,))


class EffortVariants(unittest.TestCase):
    def score(self, route_id, *rows):
        groups, _ = f.group_routes_by_aa([route(route_id)], list(rows), 0.82)
        resolved = f.resolve_group_scores(groups, f.build_variant_score_index(list(rows)))
        return [(r["intelligence"], r["score_source"]) for r in resolved]

    def test_non_reasoning_route_does_not_inherit_a_reasoning_score(self):
        got = self.score(
            "acme-9-non-reasoning",
            row("acme-9", "Acme 9 (Max)", 44),
            row("acme-9-non-reasoning", "Acme 9 (Non-reasoning)"),
        )
        self.assertEqual(got, [(None, "missing")])

    def test_plain_route_does_not_take_a_non_reasoning_score(self):
        got = self.score(
            "acme-9",
            row("acme-9", "Acme 9"),
            row("acme-9-non-reasoning", "Acme 9 (Non-reasoning)", 20),
        )
        self.assertEqual(got, [(None, "missing")])

    def test_low_effort_row_is_not_the_default(self):
        got = self.score(
            "acme-9",
            row("acme-9-low", "Acme 9 (Low)", 27),
            row("acme-9-high", "Acme 9 (High)", 44),
        )
        self.assertEqual(got, [(44.0, "own")])


if __name__ == "__main__":
    unittest.main()
