from django.core.management.base import BaseCommand

from ai_chat.ingestion.indexer import index_news_batches, purge_unpublished_chunks


class Command(BaseCommand):
    help = "Incrementally index published RTI Express clippings into pgvector for the RAG chatbot."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=50, help="Number of articles per DB batch.")
        parser.add_argument("--limit", type=int, default=None, help="Maximum published articles to scan.")
        parser.add_argument("--force", action="store_true", help="Re-embed even if content_hash is unchanged.")
        parser.add_argument("--article-id", action="append", dest="article_ids", help="Specific clipping UUID(s) to sync.")
        parser.add_argument(
            "--purge-stale",
            action="store_true",
            help="Also delete indexed chunks whose clippings were unpublished or rejected.",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        limit = options["limit"]
        force = options["force"]
        article_ids = options.get("article_ids")
        purge_stale = options["purge_stale"]

        def _on_progress(stats, _article):
            if stats["total_scanned"] % 25 == 0:
                self.stdout.write(
                    f"Scanned={stats['total_scanned']} indexed={stats['indexed']} "
                    f"skipped={stats['skipped']} failed={stats['failed']}"
                )

        stats = index_news_batches(
            batch_size=batch_size,
            limit=limit,
            force=force,
            article_ids=article_ids,
            progress_callback=_on_progress,
        )

        if purge_stale and not article_ids:
            stats["removed"] += purge_unpublished_chunks()

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: scanned={stats['total_scanned']}, indexed={stats['indexed']}, "
                f"skipped={stats['skipped']}, failed={stats['failed']}, removed={stats['removed']}"
            )
        )
