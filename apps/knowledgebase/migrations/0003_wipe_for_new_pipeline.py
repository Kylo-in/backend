# Wipe old crawl/embedding/job data so the rebuilt pipeline starts clean.
# Schema stays — only rows are truncated.
from django.db import migrations


def wipe_data(apps, schema_editor):
    Embedding = apps.get_model("knowledgebase", "Embedding")
    CrawledPage = apps.get_model("knowledgebase", "CrawledPage")
    WebsiteCrawl = apps.get_model("knowledgebase", "WebsiteCrawl")
    KnowledgeSource = apps.get_model("knowledgebase", "KnowledgeSource")
    Job = apps.get_model("core", "Job")

    # Order matters: children before parents.
    Embedding.objects.all().delete()
    CrawledPage.objects.all().delete()
    WebsiteCrawl.objects.all().delete()
    Job.objects.all().delete()
    # Knowledge sources are referenced from chatbots; clearing them
    # leaves chatbots without a source, which the new flow re-creates
    # on the next discover.
    KnowledgeSource.objects.all().delete()


def noop(apps, schema_editor):
    # No reverse — wipe is one-way.
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("knowledgebase", "0002_initial"),
        ("core", "0003_initial"),
    ]

    operations = [
        migrations.RunPython(wipe_data, noop),
    ]
