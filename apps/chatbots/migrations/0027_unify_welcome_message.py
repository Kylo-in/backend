from django.db import migrations


def _strip_welcome(wc):
    """Return widget_config with welcome_message removed (non-destructive copy)."""
    if not isinstance(wc, dict):
        return wc or {}
    return {k: v for k, v in wc.items() if k != "welcome_message"}


def copy_welcome_to_initial_greeting(apps, schema_editor):
    """
    Unify the visitor-facing welcome message onto Chatbot.initial_greeting.

    Until now, the widget read its first bubble from `widget_config.welcome_message`
    while RAG (and the bot's own first message in a conversation) read from
    `Chatbot.initial_greeting`. Two storage locations meant the two could drift,
    and they often did. Going forward `initial_greeting` is the single source
    of truth; this migration backfills it from whatever value `widget_config`
    happened to have and drops the JSON key.

    Decision: if widget_config.welcome_message is set and non-empty, it wins
    over initial_greeting — that's what the widget was actually showing
    visitors, so it's the field they were customising in practice.
    """
    Chatbot = apps.get_model("chatbots", "Chatbot")

    for chatbot in Chatbot.objects.all().iterator():
        wc = chatbot.widget_config or {}
        wm = wc.get("welcome_message")
        # No JSON value to copy → still clean up the key if it's sitting there
        # as an empty string / null.
        if "welcome_message" in wc:
            chatbot.widget_config = _strip_welcome(wc)
            if wm and isinstance(wm, str) and wm.strip():
                chatbot.initial_greeting = wm.strip()[:300]
                chatbot.save(update_fields=["initial_greeting", "widget_config", "updated_at"])
            else:
                chatbot.save(update_fields=["widget_config", "updated_at"])


def restore_welcome_message(apps, schema_editor):
    """
    Reverse op — write `initial_greeting` back into widget_config.welcome_message.
    Lossy (the previous value is gone if the user edited it after migrate forward)
    but lets `python manage.py migrate chatbots 0026` succeed for development.
    """
    Chatbot = apps.get_model("chatbots", "Chatbot")
    for chatbot in Chatbot.objects.all().iterator():
        wc = chatbot.widget_config or {}
        if chatbot.initial_greeting and not wc.get("welcome_message"):
            wc["welcome_message"] = chatbot.initial_greeting
            chatbot.widget_config = wc
            chatbot.save(update_fields=["widget_config", "updated_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0026_neutral_system_prompt"),
    ]

    operations = [
        migrations.RunPython(copy_welcome_to_initial_greeting, restore_welcome_message),
    ]
