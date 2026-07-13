# apps/catalog/eval_harness.py
#
# Conversation-level eval harness for catalog chatbots.
#
# The unit suites (test_suggest_tool, test_session_fixes) prove the TOOL is
# correct given hand-written args. The failures observed live sit one layer
# up: the model→args translation ("plots out of noida" arriving as a positive
# city=Noida, reset=true on "any others?", a pointless second call whose cards
# overwrite the first). This harness replays real visitor turns through the
# REAL production path (ChatbotService.generate_with_tools → live OpenAI
# model → real tool execution) and asserts on the SHAPE of the tool calls the
# model produced, read from the `tool_trace` in the response.
#
# Run it via:   ./kylovenv/bin/python manage.py catalog_eval --bot <id>
# Seed corpus:  apps/catalog/evals/cases.yaml  (one case per live bug)
#
# This file holds the pure, offline-testable pieces: arg flattening, value
# normalization and case evaluation. No OpenAI, no Django imports beyond the
# tool module's normalizers (kept identical to production matching on
# purpose — an eval must not disagree with the tool about what "Noida" is).

from __future__ import annotations

from typing import Any, Dict, List

from apps.chatbots.tools.builtin import _choice_wants

SUGGEST = "suggest_from_catalog"


# ── arg normalization ─────────────────────────────────────────────────────────

def flatten_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """One uniform arg shape regardless of which schema the model saw.

    The strict per-catalog schema emits flat named params (city=…,
    exclude_city=…); the legacy fallback emits filters={...} / exclude={...}
    dicts. Flatten the dicts into the strict shape so case expectations are
    written once. Null/empty values are dropped — with strict schemas every
    parameter is present and null means "not set".
    """
    out: Dict[str, Any] = {}
    for k, v in (args or {}).items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        if k == "filters" and isinstance(v, dict):
            for fk, fv in v.items():
                if fv not in (None, "", []):
                    out[str(fk)] = fv
        elif k == "exclude" and isinstance(v, dict):
            for fk, fv in v.items():
                if fv not in (None, "", []):
                    out[f"exclude_{fk}"] = fv
        else:
            out[k] = v
    return out


def value_tokens(v: Any) -> set:
    """A value as a set of normalized tokens, using the SAME parser the tool
    uses for choice constraints ('Noida or Gurgaon' → {'noida','gurgaon'},
    ['2 BHK','3 BHK'] → {'2bhk','3bhk'})."""
    vals = v if isinstance(v, list) else [v]
    return {t for x in vals for t in _choice_wants(str(x))}


def value_satisfies(actual: Any, expected: Any) -> bool:
    """Every expected token must be present in the actual value."""
    exp = value_tokens(expected)
    return bool(exp) and exp <= value_tokens(actual)


def value_hits(actual: Any, forbidden: Any) -> bool:
    """Any forbidden token present in the actual value."""
    return bool(value_tokens(forbidden) & value_tokens(actual))


# ── case evaluation ───────────────────────────────────────────────────────────

def evaluate_case(case: Dict[str, Any], result: Dict[str, Any]) -> List[str]:
    """Check one replayed turn against a case's expectations.

    Returns a list of human-readable failure strings (empty = pass).

    Supported keys under case["expect"]:
      tool_called: str            — must appear in the trace at least once
      tool_not_called: str        — must NOT appear in the trace
      max_calls: int              — total tool calls this turn
      max_suggest_calls: int      — suggest_from_catalog calls this turn
      last_args: {param: value}   — the LAST suggest call (the one whose cards
                                    the visitor sees) must carry these values
      last_args_forbid: {param: value} — the LAST suggest call must NOT carry
                                    these values on these params
      forbid_any: {param: value}  — NO suggest call may carry these values
                                    (catches a correct last call hiding a bad
                                    earlier one, and vice versa)
      require_flags: [param]      — truthy on the last suggest call (reset,
                                    show_more)
      forbid_flags: [param]       — falsy/absent on EVERY suggest call
      answer_regex: str           — final reply must match (case-insensitive)
      answer_forbid_regex: str    — final reply must not match
    """
    import re

    expect = case.get("expect") or {}
    failures: List[str] = []

    trace = result.get("tool_trace") or []
    calls = [(e.get("tool"), flatten_args(e.get("args") or {})) for e in trace]
    suggest_calls = [a for t, a in calls if t == SUGGEST]
    last = suggest_calls[-1] if suggest_calls else None

    tool_called = expect.get("tool_called")
    if tool_called and all(t != tool_called for t, _ in calls):
        failures.append(f"expected a {tool_called} call; trace={[t for t, _ in calls] or 'no tool calls'}")

    tool_not_called = expect.get("tool_not_called")
    if tool_not_called and any(t == tool_not_called for t, _ in calls):
        failures.append(f"{tool_not_called} must not be called this turn")

    if "max_calls" in expect and len(calls) > expect["max_calls"]:
        failures.append(f"{len(calls)} tool calls (max {expect['max_calls']}) — trace={[t for t, _ in calls]}")

    if "max_suggest_calls" in expect and len(suggest_calls) > expect["max_suggest_calls"]:
        failures.append(f"{len(suggest_calls)} suggest calls (max {expect['max_suggest_calls']})")

    for param, val in (expect.get("last_args") or {}).items():
        if last is None:
            failures.append(f"last_args.{param}: no suggest call at all")
        elif param not in last:
            failures.append(f"last_args.{param}: param not set (args={last})")
        elif not value_satisfies(last[param], val):
            failures.append(f"last_args.{param}: wanted {val!r}, got {last[param]!r}")

    for param, val in (expect.get("last_args_forbid") or {}).items():
        if last is not None and param in last and value_hits(last[param], val):
            failures.append(f"last_args_forbid.{param}: {val!r} present ({last[param]!r})")

    for param, val in (expect.get("forbid_any") or {}).items():
        for i, a in enumerate(suggest_calls):
            if param in a and value_hits(a[param], val):
                failures.append(f"forbid_any.{param}: {val!r} present in suggest call #{i + 1} ({a[param]!r})")

    for flag in expect.get("require_flags") or []:
        if last is None or not last.get(flag):
            failures.append(f"require_flags.{flag}: not truthy on last suggest call ({last})")

    for flag in expect.get("forbid_flags") or []:
        for i, a in enumerate(suggest_calls):
            if a.get(flag):
                failures.append(f"forbid_flags.{flag}: truthy in suggest call #{i + 1}")

    answer = result.get("answer") or ""
    if expect.get("answer_regex") and not re.search(expect["answer_regex"], answer, re.IGNORECASE):
        failures.append(f"answer_regex {expect['answer_regex']!r} not found in reply")
    if expect.get("answer_forbid_regex") and re.search(expect["answer_forbid_regex"], answer, re.IGNORECASE):
        failures.append(f"answer_forbid_regex {expect['answer_forbid_regex']!r} matched the reply")

    return failures
