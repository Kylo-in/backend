# apps/chatbots/tools/__init__.py
"""
Tool registry. Maps stable tool keys (stored in Chatbot.enabled_tools) to
Tool classes, and builds runtime instances wired with per-bot tool_config.
"""
from __future__ import annotations

from typing import Any, Dict, List

from .base import Tool, ToolContext
from .builtin import (
    BookMeetingTool,
    CaptureLeadTool,
    KnowledgeSearchTool,
    SuggestFromCatalogTool,
)

# Order here is the order shown in the UI / sent to the model.
# NOTE: lookup_order, recommend_products, collect_feedback and transfer_to_human
# are intentionally NOT registered (removed from the product). Their Tool classes
# still live in builtin.py — re-add an entry here to bring a skill back.
_REGISTRY = {
    KnowledgeSearchTool.key: KnowledgeSearchTool,
    CaptureLeadTool.key: CaptureLeadTool,
    BookMeetingTool.key: BookMeetingTool,
    SuggestFromCatalogTool.key: SuggestFromCatalogTool,
}


def all_tool_keys() -> List[str]:
    return list(_REGISTRY.keys())


# Always-on baseline capability. Answering from the knowledge base is the one
# thing every bot does, so it is never an opt-in toggle — it is injected into
# every tool set and rendered as a locked card in the Skills UI.
BASELINE_TOOL_KEY = KnowledgeSearchTool.key


def catalog() -> List[Dict[str, Any]]:
    """Metadata for every available tool — used to render the Skills UI.

    `baseline=True` marks capabilities that are always on and cannot be toggled
    off (the UI renders these as locked). `optional=True` is its inverse.
    """
    out = []
    for key, cls in _REGISTRY.items():
        out.append(
            {
                "key": key,
                # Human-facing overrides (ui_name / ui_description) win over the
                # LLM-facing schema fields when a tool defines them.
                "name": getattr(cls, "ui_name", "") or cls.name,
                "description": getattr(cls, "ui_description", "") or cls.description,
                "requires_config": cls.requires_config,
                # ChannelConnection.platform this skill needs (e.g.
                # "google_calendar") — the UI shows a Connect hint. None = none.
                "requires_connection": getattr(cls, "requires_connection", None),
                "baseline": key == BASELINE_TOOL_KEY,
            }
        )
    return out


def get_tool_instances(
    enabled_tools: List[str],
    tool_config: Dict[str, Any] | None = None,
) -> Dict[str, Tool]:
    """
    Instantiate the enabled tools, each wired with its slice of tool_config.
    Unknown keys are skipped. Tools that require config but have none are
    skipped (so the model never sees a capability it can't actually use).

    The baseline knowledge-search tool is ALWAYS included regardless of
    `enabled_tools`, because answering from knowledge is the one capability
    every bot has. It is therefore never stored in `enabled_tools` either.
    """
    tool_config = tool_config or {}
    instances: Dict[str, Tool] = {}

    # Inject the baseline first so it always wins the function-name slot.
    baseline_cls = _REGISTRY[BASELINE_TOOL_KEY]
    baseline = baseline_cls(config=tool_config.get(BASELINE_TOOL_KEY, {}))
    instances[baseline.name] = baseline

    for key in enabled_tools or []:
        if key == BASELINE_TOOL_KEY:
            continue  # already injected
        cls = _REGISTRY.get(key)
        if not cls:
            continue
        inst = cls(config=tool_config.get(key, {}))
        if not inst.is_configured():
            continue
        instances[inst.name] = inst  # keyed by the LLM-facing function name
    return instances


def build_openai_tools(instances: Dict[str, Tool]) -> List[Dict[str, Any]]:
    return [t.openai_schema() for t in instances.values()]


__all__ = [
    "Tool",
    "ToolContext",
    "all_tool_keys",
    "catalog",
    "get_tool_instances",
    "build_openai_tools",
]
