from django.db import migrations


def create_postgres_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    schema_editor.execute(
        """
        CREATE INDEX IF NOT EXISTS ai_chunk_emb_hnsw_idx
        ON ai_chat_article_chunk
        USING hnsw (embedding vector_cosine_ops);
        """
    )
    schema_editor.execute(
        """
        CREATE INDEX IF NOT EXISTS ai_chunk_fts_gin_idx
        ON ai_chat_article_chunk
        USING gin (to_tsvector('simple', COALESCE(title, '') || ' ' || chunk_text));
        """
    )


def drop_postgres_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    schema_editor.execute("DROP INDEX IF EXISTS ai_chunk_fts_gin_idx;")
    schema_editor.execute("DROP INDEX IF EXISTS ai_chunk_emb_hnsw_idx;")


class Migration(migrations.Migration):

    dependencies = [
        ("ai_chat", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(create_postgres_indexes, reverse_code=drop_postgres_indexes),
    ]
