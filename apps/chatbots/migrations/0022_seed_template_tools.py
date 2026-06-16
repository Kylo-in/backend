# Data migration — sets default_enabled_tools on the built-in templates.
#
# Templates are presets of capabilities (the "Skills" toggles). Each maps to a
# capability set; picking a template pre-enables those tools on the new bot.
# Idempotent: re-running just re-applies the mapping.

from django.db import migrations


# slug -> (enabled tool keys, default tool_config)
TEMPLATE_TOOLS = {
    "customer_support": (
        ["knowledge_search", "transfer_to_human"],
        {},
    ),
    "sales_assistant": (
        ["knowledge_search", "capture_lead", "transfer_to_human"],
        {},
    ),
    "hr_onboarding": (
        ["knowledge_search"],
        {},
    ),
    "lead_gen": (
        ["knowledge_search", "capture_lead"],
        {},
    ),
}


def seed(apps, schema_editor):
    ChatbotTemplate = apps.get_model("chatbots", "ChatbotTemplate")
    for slug, (tools, cfg) in TEMPLATE_TOOLS.items():
        ChatbotTemplate.objects.filter(slug=slug).update(
            default_enabled_tools=tools,
            default_tool_config=cfg,
        )


def unseed(apps, schema_editor):
    ChatbotTemplate = apps.get_model("chatbots", "ChatbotTemplate")
    ChatbotTemplate.objects.filter(slug__in=TEMPLATE_TOOLS.keys()).update(
        default_enabled_tools=[],
        default_tool_config={},
    )


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0021_conversation_handoff_at_conversation_handoff_reason_and_more"),
    ]

    operations = [
        migrations.RunPython(seed, reverse_code=unseed),
    ]
