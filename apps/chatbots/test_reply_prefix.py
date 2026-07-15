# apps/chatbots/test_reply_prefix.py
"""
Tests for the anti-speaker-label guard: bots whose custom instructions contain
scripted dialogue ("Support Assistant: Hi!…") make the model prefix replies
with its own name. Two layers were added:

  1. render_system_prompt() — always injects a "never prefix your name"
     directive into every bot's system prompt.
  2. _strip_self_prefix()   — server-side strip applied to every reply path
     (LLM-only, RAG non-stream, on_delta relay, SSE token stream).

No DB required — all tests run on fake chatbot objects.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.chatbots.services.chatbot_service import (
    ChatbotService,
    _resolve_bot_name,
    _strip_self_prefix,
    render_system_prompt,
)


class FakeBot:
    """Minimal duck-typed chatbot for the pure-function paths."""
    def __init__(self, bot_name="Support Assistant", system_prompt=None):
        self.widget_config = {"bot_name": bot_name}
        self.avatar_name = bot_name
        self.display_name = bot_name
        self.name = bot_name
        self.system_prompt = system_prompt
        self.business_context = "Kylo support"
        self.system_instructions = ""
        self.reply_length = "balanced"
        self.temperature = 0.7
        self.id = "test-bot"


class StripSelfPrefixTests(SimpleTestCase):
    def setUp(self):
        self.bot = FakeBot()

    def test_strips_exact_prefix(self):
        self.assertEqual(
            _strip_self_prefix("Support Assistant: You can get in touch by email.", self.bot),
            "You can get in touch by email.",
        )

    def test_case_insensitive(self):
        self.assertEqual(
            _strip_self_prefix("support assistant : hello", self.bot), "hello"
        )

    def test_strips_doubled_prefix(self):
        self.assertEqual(
            _strip_self_prefix("Support Assistant: Support Assistant: hi", self.bot), "hi"
        )

    def test_dash_separators(self):
        self.assertEqual(_strip_self_prefix("Support Assistant — hi", self.bot), "hi")
        self.assertEqual(_strip_self_prefix("Support Assistant - hi", self.bot), "hi")

    def test_untouched_without_prefix(self):
        msg = "Normal reply, no prefix. Support Assistant is here to help."
        self.assertEqual(_strip_self_prefix(msg, self.bot), msg)

    def test_name_mentioned_mid_sentence_kept(self):
        msg = "You can ask Support Assistant: anything, anytime."
        self.assertEqual(_strip_self_prefix(msg, self.bot), msg)

    def test_empty_and_none_safe(self):
        self.assertEqual(_strip_self_prefix("", self.bot), "")
        self.assertIsNone(_strip_self_prefix(None, self.bot))

    def test_prefix_only_returns_original(self):
        # A partial stream buffer may be JUST the label — never return "".
        self.assertEqual(
            _strip_self_prefix("Support Assistant:", self.bot), "Support Assistant:"
        )

    def test_regex_chars_in_name(self):
        bot = FakeBot(bot_name="Bot (v2.0)+")
        self.assertEqual(_strip_self_prefix("Bot (v2.0)+: hello", bot), "hello")

    def test_multiline_only_first_line_prefix(self):
        out = _strip_self_prefix("Support Assistant: line one\nline two", self.bot)
        self.assertEqual(out, "line one\nline two")


class SystemPromptGuardTests(SimpleTestCase):
    def test_no_label_directive_always_present(self):
        prompt = render_system_prompt(FakeBot())
        self.assertIn("NEVER prefix replies", prompt)
        self.assertIn('"Support Assistant:"', prompt)

    def test_directive_present_with_template_prompt(self):
        bot = FakeBot(system_prompt="You are {bot_name} for {business_context}.")
        prompt = render_system_prompt(bot)
        self.assertIn("You are Support Assistant for Kylo support.", prompt)
        self.assertIn("NEVER prefix replies", prompt)

    def test_reply_length_directive_still_appended(self):
        bot = FakeBot()
        bot.reply_length = "concise"
        prompt = render_system_prompt(bot)
        self.assertIn("NEVER prefix replies", prompt)
        self.assertIn("keep answers short", prompt)


def _fake_stream_events(pieces):
    """OpenAI streaming shaped events: event.choices[0].delta.content."""
    return [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=p))])
        for p in pieces
    ]


class StreamHeadStripTests(SimpleTestCase):
    """_stream_response must strip a leading label without corrupting the rest."""

    def _run_stream(self, pieces, bot):
        async def collect():
            with patch(
                "apps.chatbots.services.chatbot_service.openai.chat.completions.create",
                return_value=_fake_stream_events(pieces),
            ):
                return [
                    chunk
                    async for chunk in ChatbotService._stream_response(
                        bot, messages=[], chunks=[], model="gpt-4o-mini"
                    )
                ]
        return "".join(asyncio.run(collect()))

    def test_label_stripped_across_chunks(self):
        bot = FakeBot()
        out = self._run_stream(["Suppo", "rt Assistant: You", " can reach us."], bot)
        self.assertEqual(out, "You can reach us.")

    def test_no_label_stream_untouched(self):
        bot = FakeBot()
        out = self._run_stream(["Hello", " there,", " how can I help?"], bot)
        self.assertEqual(out, "Hello there, how can I help?")

    def test_short_reply_flushed_at_end(self):
        bot = FakeBot()
        self.assertEqual(self._run_stream(["Hi!"], bot), "Hi!")

    def test_resolve_bot_name_fallbacks(self):
        bot = FakeBot()
        bot.widget_config = {}
        self.assertEqual(_resolve_bot_name(bot), "Support Assistant")  # avatar_name
