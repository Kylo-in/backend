# apps/blog/storages.py
from django.core.files.storage import storages


def public_media_storage():
    """Storage for PUBLIC blog assets — cover images, OG images, author avatars.

    Resolved at runtime from the "public_media" entry in settings.STORAGES, so
    switching these from the local filesystem to the public S3 bucket
    (kylo-public-assets) is an env/settings change only — no code or data-model
    change. Passed as a callable to ImageField(storage=...), which keeps it out
    of migrations.
    """
    return storages["public_media"]
