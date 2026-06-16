# apps/knowledgebase/management/commands/create_hnsw_index.py
"""
Create the HNSW vector index on `embeddings.embedding_vector`.

Background: the index DDL used to live inside migration
`knowledgebase/0002_initial.py`, but its CREATE INDEX is known to crash
Postgres backends on some kernels when run inside the migration framework
(empty-table + pgvector + low maintenance_work_mem). The migration was
therefore changed to `SeparateDatabaseAndState` so it updates Django's
state without executing any DDL. Production databases already had the
index from earlier deploys; new deploys must run this command once
after `migrate`.

Usage:
    ./manage.py create_hnsw_index               # idempotent, safe to re-run
    ./manage.py create_hnsw_index --drop        # drop and rebuild
"""

from django.core.management.base import BaseCommand
from django.db import connection


INDEX_NAME = "embeddings_vector_idx"
INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS embeddings_vector_idx "
    "ON embeddings "
    "USING hnsw (embedding_vector vector_cosine_ops) "
    "WITH (m = 16, ef_construction = 200)"
)


class Command(BaseCommand):
    help = "Create the HNSW pgvector index on embeddings.embedding_vector."

    def add_arguments(self, parser):
        parser.add_argument(
            "--drop",
            action="store_true",
            help="Drop the index first, then recreate it.",
        )

    def handle(self, *args, **options):
        with connection.cursor() as cur:
            # Bump maintenance_work_mem for this session — the default 64MB is
            # not enough on large tables and can crash the backend.
            cur.execute("SET maintenance_work_mem = '256MB'")

            if options["drop"]:
                self.stdout.write(f"Dropping index {INDEX_NAME}…")
                cur.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")

            self.stdout.write(f"Creating index {INDEX_NAME} (this may take a while)…")
            cur.execute(INDEX_SQL)

        self.stdout.write(self.style.SUCCESS(f"✓ Index {INDEX_NAME} is in place."))
