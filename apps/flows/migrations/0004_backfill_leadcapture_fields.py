# apps/flows/migrations/0004_backfill_leadcapture_fields.py
#
# Backfill the denormalized LeadCapture columns (name/email/phone/company/source)
# for rows captured before they existed. Reads each lead's raw `data` bag and its
# conversation.source. Idempotent and safe to re-run.

from django.db import migrations

# Channel values we keep verbatim; anything else (dashboard test chats, unknown)
# collapses to "other". Leads with no conversation default to the widget.
_KNOWN_SOURCES = {"widget", "messenger", "instagram", "api"}


def _txt(val, limit):
    if val is None:
        return ""
    return str(val)[:limit]


def forwards(apps, schema_editor):
    LeadCapture = apps.get_model("flows", "LeadCapture")

    batch = []
    qs = LeadCapture.objects.select_related("conversation").iterator()
    for lead in qs:
        data = lead.data if isinstance(lead.data, dict) else {}

        lead.name = _txt(data.get("name"), 200)
        lead.email = _txt(data.get("email") or data.get("user_email"), 320)
        lead.phone = _txt(
            data.get("phone") or data.get("user_phone_number") or data.get("phone_number"),
            40,
        )
        lead.company = _txt(data.get("company"), 200)

        conv_source = getattr(lead.conversation, "source", None) if lead.conversation_id else None
        if conv_source in _KNOWN_SOURCES:
            lead.source = conv_source
        elif conv_source:
            lead.source = "other"
        else:
            lead.source = "widget"

        batch.append(lead)
        if len(batch) >= 500:
            LeadCapture.objects.bulk_update(batch, ["name", "email", "phone", "company", "source"])
            batch = []

    if batch:
        LeadCapture.objects.bulk_update(batch, ["name", "email", "phone", "company", "source"])


def backwards(apps, schema_editor):
    # Nothing to undo — the columns themselves are dropped when 0003 is reversed.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("flows", "0003_leadcapture_company_leadcapture_email_and_more"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
