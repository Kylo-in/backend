# Generated for C1: enforce Plan.model_tier — make the cheapest model the
# default so new bots are always runnable on the entry ("mini") tier.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chatbots', '0029_conversation_human_active'),
    ]

    operations = [
        migrations.AlterField(
            model_name='chatbot',
            name='model',
            field=models.CharField(
                max_length=50,
                default='gpt-4o-mini',
                choices=[
                    ('gpt-4o-mini', 'GPT-4o Mini'),
                    ('gpt-4o', 'GPT-4o'),
                    ('gpt-4-turbo-preview', 'GPT-4 Turbo'),
                    ('gpt-4', 'GPT-4'),
                    ('gpt-3.5-turbo', 'GPT-3.5 Turbo'),
                ],
            ),
        ),
    ]
