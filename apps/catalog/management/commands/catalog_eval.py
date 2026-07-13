# apps/catalog/management/commands/catalog_eval.py
#
# Replay real visitor turns against the LIVE model and assert on the tool-call
# shapes — the model→args translation layer the unit suites can't reach.
#
#   ./kylovenv/bin/python manage.py catalog_eval --bot <chatbot_id>
#   ./kylovenv/bin/python manage.py catalog_eval --bot <id> --runs 3
#   ./kylovenv/bin/python manage.py catalog_eval --bot <id> --model gpt-4o
#   ./kylovenv/bin/python manage.py catalog_eval --bot <id> --only out_of_noida
#
# NOTE: this spends real OpenAI tokens (one turn per case per run) and is
# nondeterministic at temperature > 0 — that's the point: --runs N reports a
# pass RATE per case, which is the honest metric for prompt/model changes.
# It is deliberately NOT part of `manage.py test`. Use --model to A/B a model
# upgrade on the exact same corpus before paying for it in production.
#
# Cases live in apps/catalog/evals/cases.yaml — one case per live bug, so the
# corpus is the session bug ledger made executable. Add a case with every new
# transcript that goes wrong; it's a permanent lock once it passes.

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml
from asgiref.sync import async_to_sync
from django.core.management.base import BaseCommand, CommandError

from apps.catalog.eval_harness import evaluate_case
from apps.chatbots.models import Chatbot, Conversation
from apps.chatbots.services.chatbot_service import ChatbotService

DEFAULT_CASES = Path(__file__).resolve().parents[2] / "evals" / "cases.yaml"


class Command(BaseCommand):
    help = "Replay eval cases through the live model; assert on tool-call shapes."

    def add_arguments(self, parser):
        parser.add_argument("--bot", required=True, help="Chatbot id to run against")
        parser.add_argument("--cases", default=str(DEFAULT_CASES),
                            help=f"YAML case file (default: {DEFAULT_CASES})")
        parser.add_argument("--runs", type=int, default=1,
                            help="Runs per case; >1 reports a pass rate (default 1)")
        parser.add_argument("--model", default=None,
                            help="Override the bot's model for this run (A/B)")
        parser.add_argument("--only", default=None,
                            help="Comma-separated case names to run")
        parser.add_argument("--json", dest="json_out", default=None,
                            help="Also dump full results to this JSON file")

    def handle(self, *args, **opts):
        bot = Chatbot.objects.filter(id=opts["bot"]).first()
        if bot is None:
            raise CommandError(f"chatbot {opts['bot']} not found")
        if "suggest_from_catalog" not in (bot.enabled_tools or []):
            raise CommandError("bot has no suggest_from_catalog skill enabled")

        cases_path = Path(opts["cases"])
        if not cases_path.exists():
            raise CommandError(f"case file not found: {cases_path}")
        cases = yaml.safe_load(cases_path.read_text()) or []
        if opts["only"]:
            wanted = {n.strip() for n in opts["only"].split(",")}
            cases = [c for c in cases if c.get("name") in wanted]
        if not cases:
            raise CommandError("no cases to run")

        if opts["model"]:
            forced = opts["model"]

            async def _forced_model(_bot):   # bypass the billing gate for evals
                return forced

            ChatbotService._safe_model = staticmethod(_forced_model)
            self.stdout.write(self.style.WARNING(f"model override: {forced}"))

        runs = max(1, opts["runs"])
        results, conversations = [], []
        try:
            for case in cases:
                name = case.get("name", "?")
                passes = 0
                case_runs = []
                for r in range(runs):
                    outcome = self._run_case(bot, case, conversations)
                    case_runs.append(outcome)
                    ok = not outcome["failures"]
                    passes += ok
                    mark = self.style.SUCCESS("PASS") if ok else self.style.ERROR("FAIL")
                    self.stdout.write(f"{mark}  {name}" + (f"  [run {r + 1}/{runs}]" if runs > 1 else ""))
                    for f in outcome["failures"]:
                        self.stdout.write(f"        ✗ {f}")
                results.append({"name": name, "passes": passes, "runs": runs,
                                "details": case_runs})
        finally:
            # Eval turns must leave no trace in the operator's data.
            for conv in conversations:
                try:
                    conv.delete()
                except Exception:
                    pass

        self.stdout.write("")
        total = sum(r["runs"] for r in results)
        good = sum(r["passes"] for r in results)
        for r in results:
            rate = f"{r['passes']}/{r['runs']}"
            style = self.style.SUCCESS if r["passes"] == r["runs"] else self.style.ERROR
            self.stdout.write(style(f"  {rate:>6}  {r['name']}"))
        self.stdout.write(self.style.NOTICE(f"\n{good}/{total} runs passed"))

        if opts["json_out"]:
            Path(opts["json_out"]).write_text(json.dumps(results, indent=2, default=str))
            self.stdout.write(f"full results → {opts['json_out']}")

        if good < total:
            sys.exit(1)

    # ── one replayed turn ────────────────────────────────────────────────────

    def _run_case(self, bot, case, conversations):
        """Fresh conversation, optional remembered-filter seed and chat
        history, one real generate_with_tools turn, evaluated."""
        conv = Conversation.objects.create(chatbot=bot)
        conversations.append(conv)

        # Seed conversation memory (what earlier turns would have remembered)
        # without paying for the earlier turns.
        setup = case.get("setup_filters")
        setup_excl = case.get("setup_excludes")
        if setup or setup_excl:
            meta = dict(conv.visitor_metadata or {})
            if setup:
                meta["catalog_filters"] = dict(setup)
            if setup_excl:
                meta["catalog_excludes"] = dict(setup_excl)
            conv.visitor_metadata = meta
            conv.save(update_fields=["visitor_metadata"])

        history = [
            {"role": m["role"], "content": m["content"]}
            for m in (case.get("history") or [])
        ]

        try:
            result = async_to_sync(ChatbotService.generate_with_tools)(
                bot, case["message"], history, conversation=conv,
            )
        except Exception as e:
            return {"failures": [f"turn crashed: {e}"], "trace": [], "answer": ""}

        return {
            "failures": evaluate_case(case, result),
            "trace": result.get("tool_trace") or [],
            "answer": (result.get("answer") or "")[:400],
        }
