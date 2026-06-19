# Expand Chatbot.model choices to the June 2026 OpenAI lineup (GPT-5 family,
# o4-mini, GPT-4o family). Legacy IDs retained as valid choices for older bots.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chatbots', '0030_alter_chatbot_model_default'),
    ]

    operations = [
        migrations.AlterField(
            model_name='chatbot',
            name='model',
            field=models.CharField(
                max_length=50,
                default='gpt-4o-mini',
                choices=[
                    ('gpt-5.5', 'GPT-5.5'),
                    ('gpt-5.4', 'GPT-5.4'),
                    ('gpt-5.4-mini', 'GPT-5.4 Mini'),
                    ('gpt-5.4-nano', 'GPT-5.4 Nano'),
                    ('gpt-5.2', 'GPT-5.2'),
                    ('gpt-5.1', 'GPT-5.1'),
                    ('gpt-5', 'GPT-5'),
                    ('gpt-5-mini', 'GPT-5 Mini'),
                    ('gpt-5-nano', 'GPT-5 Nano'),
                    ('o4-mini', 'o4 Mini'),
                    ('gpt-4o', 'GPT-4o'),
                    ('gpt-4o-mini', 'GPT-4o Mini'),
                    ('gpt-4-turbo-preview', 'GPT-4 Turbo'),
                    ('gpt-4', 'GPT-4'),
                    ('gpt-3.5-turbo', 'GPT-3.5 Turbo'),
                ],
            ),
        ),
    ]
