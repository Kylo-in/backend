# apps/catalog/test_eval_harness.py
#
# Offline tests for the eval harness's assertion engine (eval_harness.py).
# These never touch OpenAI — they feed hand-written tool traces through
# evaluate_case and check the verdicts, so the harness itself is trusted
# before anyone spends tokens on `manage.py catalog_eval`.

from django.test import SimpleTestCase

from apps.catalog.eval_harness import (
    evaluate_case,
    flatten_args,
    value_satisfies,
)


def trace(*calls):
    """[(tool, args), ...] → the tool_trace shape the service emits."""
    return {
        "tool_trace": [
            {"type": "tool_call", "iteration": i, "tool": t, "args": a}
            for i, (t, a) in enumerate(calls)
        ],
        "answer": "",
    }


class FlattenArgsTests(SimpleTestCase):
    def test_strict_shape_passes_through(self):
        self.assertEqual(
            flatten_args({"city": "Noida", "exclude_bhk": "3 BHK",
                          "reset": None, "item": ""}),
            {"city": "Noida", "exclude_bhk": "3 BHK"},
        )

    def test_legacy_dicts_flatten(self):
        self.assertEqual(
            flatten_args({"filters": {"city": "Noida", "bhk": ""},
                          "exclude": {"city": "Gurgaon"}, "reset": True}),
            {"city": "Noida", "exclude_city": "Gurgaon", "reset": True},
        )


class ValueMatchTests(SimpleTestCase):
    def test_normalized_and_or_lists(self):
        self.assertTrue(value_satisfies("3bhk", "3 BHK"))
        self.assertTrue(value_satisfies("2 BHK or 3 BHK", ["2 BHK", "3 BHK"]))
        self.assertTrue(value_satisfies(["2 BHK", "3 BHK"], "3 BHK"))
        self.assertFalse(value_satisfies("2 BHK", ["2 BHK", "3 BHK"]))


class EvaluateCaseTests(SimpleTestCase):
    def test_correct_negation_turn_passes(self):
        case = {"expect": {
            "tool_called": "suggest_from_catalog",
            "max_suggest_calls": 1,
            "last_args": {"exclude_city": "Noida", "property_type": "Plot"},
            "forbid_any": {"city": "Noida"},
        }}
        result = trace(("suggest_from_catalog",
                        {"property_type": "Plot", "exclude_city": "Noida"}))
        self.assertEqual(evaluate_case(case, result), [])

    def test_the_live_bug_fails_on_three_counts(self):
        # The real 2026-07-12 trace: correct 1st call, then a 2nd call whose
        # reset+city=Noida produced the wrong cards.
        case = {"expect": {
            "max_suggest_calls": 1,
            "forbid_any": {"city": "Noida"},
            "forbid_flags": ["reset"],
        }}
        result = trace(
            ("suggest_from_catalog", {"exclude": {"city": "Noida"}}),
            ("suggest_from_catalog", {"reset": True,
                                      "filters": {"city": "Noida"}}),
        )
        failures = evaluate_case(case, result)
        self.assertEqual(len(failures), 3)
        self.assertTrue(any("max" in f or "2 suggest" in f for f in failures))
        self.assertTrue(any("forbid_any.city" in f for f in failures))
        self.assertTrue(any("forbid_flags.reset" in f for f in failures))

    def test_last_args_checks_the_call_that_drives_cards(self):
        case = {"expect": {"last_args": {"city": "Gurgaon"}}}
        # 1st call right, LAST call wrong → must fail (last-call-wins cards).
        result = trace(
            ("suggest_from_catalog", {"filters": {"city": "Gurgaon"}}),
            ("suggest_from_catalog", {"filters": {"city": "Noida"}}),
        )
        self.assertEqual(len(evaluate_case(case, result)), 1)

    def test_missing_tool_and_flag_requirements(self):
        case = {"expect": {
            "tool_called": "suggest_from_catalog",
            "require_flags": ["reset"],
        }}
        self.assertEqual(len(evaluate_case(case, trace())), 2)

    def test_tool_not_called_and_max_suggest_zero(self):
        case = {"expect": {"tool_not_called": "capture_lead",
                           "max_suggest_calls": 0}}
        ok = trace(("search_knowledge_base", {"query": "hours"}))
        self.assertEqual(evaluate_case(case, ok), [])
        bad = trace(("capture_lead", {}), ("suggest_from_catalog", {}))
        self.assertEqual(len(evaluate_case(case, bad)), 2)

    def test_answer_regexes(self):
        case = {"expect": {"answer_forbid_regex": r"₹\s*[0-9]"}}
        good = {**trace(("suggest_from_catalog", {})),
                "answer": "Prices are available on request."}
        bad = {**trace(("suggest_from_catalog", {})),
               "answer": "It costs ₹ 4500000."}
        self.assertEqual(evaluate_case(case, good), [])
        self.assertEqual(len(evaluate_case(case, bad)), 1)
