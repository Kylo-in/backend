# Convert Chatbot.model from a hardcoded-choices CharField into a ForeignKey
# into the AIModel catalogue (single source of truth).
#
# to_field="api_id" keeps the stored value the provider model id, so the data
# carries over 1:1 and chatbot.model_id stays the api_id string (no join on the
# hot path). Any bot whose stored id is missing from the catalogue is mapped to
# the cheapest model so the FK constraint never fails.
#
# Steps: add nullable FK → backfill from the old string → drop the old column →
# rename into place → finalise as non-null with the default.
from django.db import migrations, models
import django.db.models.deletion

DEFAULT_MODEL_API_ID = "gpt-5-nano"


def forwards(apps, schema_editor):
    Chatbot = apps.get_model("chatbots", "Chatbot")
    AIModel = apps.get_model("chatbots", "AIModel")

    known = set(AIModel.objects.values_list("api_id", flat=True))
    if not known:
        # Registry empty (shouldn't happen — 0033 seeds it before this runs).
        # Nothing safe to point at; leave rows null and let the non-null
        # finalisation surface the problem loudly rather than guess.
        return
    fallback = DEFAULT_MODEL_API_ID if DEFAULT_MODEL_API_ID in known else next(iter(known))

    for bot in Chatbot.objects.all().iterator():
        # bot.model here is still the old CharField string value.
        api_id = bot.model if bot.model in known else fallback
        bot.model_fk_id = api_id  # to_field column stores the api_id directly
        bot.save(update_fields=["model_fk"])


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0035_retier_models_and_trial_plan"),
    ]

    operations = [
        migrations.AddField(
            model_name="chatbot",
            name="model_fk",
            field=models.ForeignKey(
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="chatbots",
                to="chatbots.aimodel",
                to_field="api_id",
            ),
        ),
        migrations.RunPython(forwards, migrations.RunPython.noop),
        migrations.RemoveField(model_name="chatbot", name="model"),
        migrations.RenameField(model_name="chatbot", old_name="model_fk", new_name="model"),
        migrations.AlterField(
            model_name="chatbot",
            name="model",
            field=models.ForeignKey(
                default=DEFAULT_MODEL_API_ID,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="chatbots",
                to="chatbots.aimodel",
                to_field="api_id",
                help_text="The AI model this bot runs on. Catalogue lives in the AIModel table.",
            ),
        ),
    ]
