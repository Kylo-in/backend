# This migration was created with the wrong parent (0007) before the full
# chatbots migration history was known. It is intentionally left as a no-op
# and superseded by 0025_chatbot_avatar_preset.py, which depends on the real
# leaf migration (0024_message_role_agent).
#
# Do not delete the file from disk — Django records migration files by name,
# so removing it could confuse `migrate` if it was ever partially applied in
# any environment. A no-op migration that depends on the previous node keeps
# the graph linear and harmless.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("chatbots", "0007_chatbot_avatar"),
    ]

    operations = []
