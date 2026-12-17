from django.core.management.base import BaseCommand

from ai_chat.ingestion.indexer import index_news_batches, purge_unpublished_chunks


class Command(BaseCommand):
    help = "Rebuild the pgvector news index for all published clippings and remove stale records."

    def add_arguments(self, parser):
        parser.add_argument("--batch-size", type=int, default=50, help="Number of articles per DB batch.")
        parser.add_argument("--limit", type=int, default=None, help="Maximum published articles to reindex.")
        parser.add_argument(
            "--skip-purge",
            action="store_true",
            help="Skip removing chunks for unpublished or deleted clippings.",
        )

    def handle(self, *args, **options):
        removed = 0
        if not options["skip_purge"]:
            removed = purge_unpublished_chunks()

        def _on_progress(stats, _article):
            if stats["total_scanned"] % 25 == 0:
                self.stdout.write(
                    f"Reindexing: scanned={stats['total_scanned']} indexed={stats['indexed']} "
                    f"failed={stats['failed']}"
                )

        stats = index_news_batches(
            batch_size=options["batch_size"],
            limit=options["limit"],
            force=True,
            progress_callback=_on_progress,
        )
        stats["removed"] += removed

        self.stdout.write(
            self.style.SUCCESS(
                f"Reindex complete: scanned={stats['total_scanned']}, indexed={stats['indexed']}, "
                f"skipped={stats['skipped']}, failed={stats['failed']}, removed={stats['removed']}"
            )
        )
