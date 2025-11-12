# ==========================================================
# File: apps/knowledgebase/tasks.py (FULLY FIXED VERSION)
# ==========================================================
from celery import shared_task
from django.db import transaction
from django.utils import timezone
from apps.core.models import Job
from apps.knowledgebase.models import (
    KnowledgeSource, WebsiteCrawl, CrawledPage, Document, Embedding
)
from apps.knowledgebase.services.crawler_service import CrawlerService
from apps.knowledgebase.services.document_processor_service import DocumentProcessorService
from apps.knowledgebase.services.embedding_service import EmbeddingService
from asgiref.sync import sync_to_async
import asyncio
import logging

logger = logging.getLogger(__name__)


# ----------------------------------------------------------
# Helper: Safe Failure Handling
# ----------------------------------------------------------
def handle_job_failure(job_id: str, error: Exception):
    """Mark job and knowledge source as failed consistently."""
    try:
        job = Job.objects.get(id=job_id)
        job.mark_failed(str(error))

        if job.knowledge_source:
            ks = job.knowledge_source
            ks.is_processing = False
            ks.error_message = str(error)
            ks.save(update_fields=["is_processing", "error_message"])
    except Exception as e:
        logger.error(f"Critical error in job failure handler: {e}")


# ----------------------------------------------------------
# 1️⃣ Website Crawl Job (FIXED - NO AUTO-EMBEDDING)
# ----------------------------------------------------------
@shared_task(bind=True)
def process_crawl_job(self, job_id: str):
    """Process website crawling job asynchronously with proper async handling."""
    
    # Run the async logic in a new event loop
    asyncio.run(_process_crawl_job_async(job_id))


async def _process_crawl_job_async(job_id: str):
    """Async implementation of crawl job processing."""
    try:
        # Fetch all needed objects with sync_to_async
        @sync_to_async
        def get_job_data():
            job = Job.objects.select_related(
                'knowledge_source',
                'knowledge_source__website_crawl'
            ).get(id=job_id)
            return {
                'job': job,
                'knowledge_source': job.knowledge_source,
                'crawl': job.knowledge_source.website_crawl,
                'job_id': str(job.id),
                'base_url': job.knowledge_source.website_crawl.base_url,
                'max_pages': job.knowledge_source.website_crawl.max_pages
            }
        
        data = await get_job_data()
        job = data['job']
        knowledge_source = data['knowledge_source']
        crawl = data['crawl']

        logger.info(f"[CrawlJob:{data['job_id']}] Starting crawl for {data['base_url']}")

        # Update crawl status - all in one transaction
        @sync_to_async
        def update_crawl_start():
            with transaction.atomic():
                # WebsiteCrawl uses knowledge_source_id as the foreign key
                crawl_obj = WebsiteCrawl.objects.select_for_update().get(knowledge_source_id=knowledge_source.id)
                crawl_obj.status = WebsiteCrawl.STATUS_IN_PROGRESS
                crawl_obj.started_at = timezone.now()
                crawl_obj.save(update_fields=["status", "started_at"])

                ks_obj = KnowledgeSource.objects.select_for_update().get(id=knowledge_source.id)
                ks_obj.is_processing = True
                ks_obj.save(update_fields=["is_processing"])
        
        await update_crawl_start()

        # Initialize crawler with the objects
        crawler = CrawlerService(job, crawl)
        pages_crawled = 0
        pages_failed = 0

        # Process each page from the crawl stream
        async for page_data in crawler.crawl_stream():
            if page_data.get("status") == "failed":
                pages_failed += 1
                logger.warning(f"[CrawlJob:{data['job_id']}] Failed to crawl: {page_data.get('url')}")
                continue

            # Save crawled page to database
            @sync_to_async
            def save_page():
                """Save or update a crawled page with normalized URL to prevent duplicates."""
                normalized_url = crawler.normalize_url(page_data["url"])
                
                CrawledPage.objects.update_or_create(
                    crawl=crawl,
                    url=normalized_url,
                    defaults={
                        "title": page_data.get("title", "")[:500],
                        "content_text": "",  # No content here
                        "content_html": "",
                        "word_count": 0,
                        "depth": page_data.get("depth", 0),
                        "status_code": 200,
                        "status": CrawledPage.STATUS_SUCCESS,
                        "is_embedded": False,
                    },
                )
            
            await save_page()
            pages_crawled += 1

            # Update progress every page (but batch DB writes)
            if pages_crawled % 5 == 0 or pages_crawled == 1:  # Update UI every 5 pages
                @sync_to_async
                def update_progress():
                    job_obj = Job.objects.get(id=job.id)
                    job_obj.update_progress(
                        current=pages_crawled,
                        total=data['max_pages'],
                        message=f"Crawled {pages_crawled}/{data['max_pages']} pages"
                    )
                
                await update_progress()

            # Update crawl stats every 10 pages to reduce DB load
            if pages_crawled % 10 == 0:
                @sync_to_async
                def update_crawl_stats():
                    crawl_obj = WebsiteCrawl.objects.get(knowledge_source_id=knowledge_source.id)
                    crawl_obj.pages_crawled = pages_crawled
                    crawl_obj.pages_failed = pages_failed
                    crawl_obj.pages_found = pages_crawled + pages_failed
                    crawl_obj.current_url = page_data.get("url", "")[:500]
                    crawl_obj.save(update_fields=[
                        "pages_crawled", "pages_failed", "pages_found", "current_url"
                    ])
                
                await update_crawl_stats()

        # Mark crawl as completed
        @sync_to_async
        def complete_crawl():
            with transaction.atomic():
                crawl_obj = WebsiteCrawl.objects.get(knowledge_source_id=knowledge_source.id)
                crawl_obj.status = WebsiteCrawl.STATUS_COMPLETED
                crawl_obj.completed_at = timezone.now()
                crawl_obj.pages_crawled = pages_crawled
                crawl_obj.pages_failed = pages_failed
                crawl_obj.pages_found = pages_crawled + pages_failed
                crawl_obj.save(update_fields=[
                    "status", "completed_at", "pages_crawled", "pages_failed", "pages_found"
                ])

                ks_obj = KnowledgeSource.objects.get(id=knowledge_source.id)
                ks_obj.is_processing = False
                ks_obj.save(update_fields=["is_processing"])

                job_obj = Job.objects.get(id=job.id)
                job_obj.mark_completed()
                logger.info(
                    f"[CrawlJob:{job_id}] Completed — "
                    f"{pages_crawled} pages crawled, {pages_failed} failed"
                )
        
        await complete_crawl()
        
        # ✅ NO AUTO-TRIGGER - User must click "Train Model" to generate embeddings
        logger.info(f"✅ Crawl completed. User must click 'Train Model' to generate embeddings.")

    except Exception as e:
        logger.error(f"[CrawlJob:{job_id}] Error: {e}", exc_info=True)
        await sync_to_async(handle_job_failure)(job_id, e)


# ----------------------------------------------------------
# 2️⃣ Document Processing Job (FIXED - NO AUTO-EMBEDDING)
# ----------------------------------------------------------
@shared_task(bind=True)
def process_document_job(self, job_id: str):
    """Extract text from uploaded documents."""
    try:
        job = Job.objects.select_related(
            'knowledge_source',
            'knowledge_source__document'
        ).get(id=job_id)
        knowledge_source = job.knowledge_source
        document = knowledge_source.document

        logger.info(f"[DocJob:{job.id}] Processing document {document.file_name}")

        # Mark source as processing
        with transaction.atomic():
            knowledge_source.is_processing = True
            knowledge_source.save(update_fields=["is_processing"])

        job.update_progress(0, 100, "Starting document processing...")

        # Select processor service
        file_path = document.file.path
        processor = DocumentProcessorService

        if document.file_type == Document.FILE_TYPE_PDF:
            result = processor.extract_text_from_pdf(file_path)
        elif document.file_type == Document.FILE_TYPE_DOCX:
            result = processor.extract_text_from_docx(file_path)
        elif document.file_type == Document.FILE_TYPE_TXT:
            result = processor.extract_text_from_txt(file_path)
        else:
            raise ValueError(f"Unsupported file type: {document.file_type}")

        if not result["success"]:
            raise Exception(result.get("error", "Unknown extraction error"))

        # Update document content
        with transaction.atomic():
            doc = Document.objects.select_for_update().get(id=document.id)
            doc.extracted_text = result["extracted_text"]
            doc.word_count = result["word_count"]
            doc.page_count = result.get("page_count", 0)
            doc.processed_at = timezone.now()
            doc.save(update_fields=["extracted_text", "word_count", "page_count", "processed_at"])

        job.update_progress(100, 100, "Document text extraction complete")

        with transaction.atomic():
            ks = KnowledgeSource.objects.get(id=knowledge_source.id)
            ks.is_processing = False
            ks.save(update_fields=["is_processing"])
            
            job_obj = Job.objects.get(id=job.id)
            job_obj.mark_completed()
            logger.info(f"[DocJob:{job.id}] Completed successfully")

        # ✅ NO AUTO-TRIGGER - User must click "Train Model" to generate embeddings
        logger.info(f"✅ Document processed. User must click 'Train Model' to generate embeddings.")

    except Exception as e:
        logger.error(f"[DocJob:{job_id}] Error: {e}", exc_info=True)
        handle_job_failure(job_id, e)


# ----------------------------------------------------------
# 3️⃣ Embedding Generation Job (USER-TRIGGERED ONLY)
# ----------------------------------------------------------
@shared_task(bind=True)
def process_embedding_job(self, job_id: str):
    """Generate embeddings for website or document sources safely and efficiently."""
    
    # Run the async logic in a new event loop
    asyncio.run(_process_embedding_job_async(job_id))


async def _process_embedding_job_async(job_id: str):
    """Async implementation of embedding job processing."""
    try:
        # Fetch all needed data upfront
        @sync_to_async
        def get_job_data():
            job = Job.objects.select_related('knowledge_source').get(id=job_id)
            return {
                'job': job,
                'job_id': str(job.id),
                'knowledge_source': job.knowledge_source,
                'ks_id': job.knowledge_source.id,
                'source_type': job.knowledge_source.source_type,
                'title': job.knowledge_source.title
            }
        
        data = await get_job_data()
        job = data['job']
        knowledge_source = data['knowledge_source']

        logger.info(f"[EmbedJob:{data['job_id']}] Generating embeddings for {data['title']}")

        # Mark knowledge source as processing
        @sync_to_async
        def mark_processing():
            ks = KnowledgeSource.objects.get(id=data['ks_id'])
            ks.is_processing = True
            ks.save(update_fields=["is_processing"])
        
        await mark_processing()

        @sync_to_async
        def update_progress(current, total, message):
            job_obj = Job.objects.get(id=data['job_id'])
            job_obj.update_progress(current, total, message)
        
        await update_progress(0, 100, "Preparing content for embedding...")

        contents_to_embed = []

        # Prepare content from website pages
        if data['source_type'] == KnowledgeSource.SOURCE_TYPE_WEBSITE:
            @sync_to_async
            def get_pages():
                ks = KnowledgeSource.objects.prefetch_related('website_crawl__pages').get(id=data['ks_id'])
                return list(ks.website_crawl.pages.filter(
                    status=CrawledPage.STATUS_SUCCESS, is_embedded=False
                ).values('id', 'url', 'title', 'content_text'))
            
            pages = await get_pages()
            
            for page in pages:
                chunks = EmbeddingService.chunk_text(page['content_text'])
                for i, chunk in enumerate(chunks):
                    contents_to_embed.append({
                        "content": chunk,
                        "chunk_index": i,
                        "page_id": page['id'],
                        "metadata": {
                            "url": page['url'],
                            "title": page['title'],
                            "type": "website"
                        }
                    })

        # Prepare content from documents
        elif data['source_type'] == KnowledgeSource.SOURCE_TYPE_DOCUMENT:
            @sync_to_async
            def get_document():
                ks = KnowledgeSource.objects.select_related('document').get(id=data['ks_id'])
                doc = ks.document
                return {
                    'id': doc.id,
                    'file_name': doc.file_name,
                    'extracted_text': doc.extracted_text
                }
            
            doc_data = await get_document()
            
            if doc_data['extracted_text']:
                chunks = EmbeddingService.chunk_text(doc_data['extracted_text'])
                for i, chunk in enumerate(chunks):
                    contents_to_embed.append({
                        "content": chunk,
                        "chunk_index": i,
                        "document_id": doc_data['id'],
                        "metadata": {
                            "filename": doc_data['file_name'],
                            "type": "document"
                        }
                    })

        # Validate content
        if not contents_to_embed:
            raise ValueError("No content found for embedding generation")

        total_chunks = len(contents_to_embed)
        logger.info(f"[EmbedJob:{data['job_id']}] Generating {total_chunks} embeddings...")

        # Generate embeddings
        texts = [item["content"] for item in contents_to_embed]
        embeddings = await EmbeddingService.generate_embeddings_batch(texts)

        embedding_objects = []
        updates_since_last_progress = 0

        for i, (item, embedding) in enumerate(zip(contents_to_embed, embeddings)):
            if not embedding:
                continue

            embedding_objects.append(
                Embedding(
                    knowledge_source_id=data['ks_id'],
                    page_id=item.get("page_id"),
                    document_id=item.get("document_id"),
                    content=item["content"],
                    chunk_index=item["chunk_index"],
                    embedding_vector=embedding,
                    metadata=item["metadata"]
                )
            )

            updates_since_last_progress += 1
            # Update progress every 10 embeddings to reduce DB I/O
            if updates_since_last_progress >= 10 or i == total_chunks - 1:
                await update_progress(i + 1, total_chunks, f"Generated {i+1}/{total_chunks} embeddings")
                updates_since_last_progress = 0

        # Bulk create embeddings
        @sync_to_async
        def bulk_create_embeddings():
            Embedding.objects.bulk_create(embedding_objects, batch_size=200)
        
        await bulk_create_embeddings()

        # Finalize
        @sync_to_async
        def finalize():
            with transaction.atomic():
                ks = KnowledgeSource.objects.select_related('website_crawl', 'document').get(id=data['ks_id'])
                
                if ks.source_type == KnowledgeSource.SOURCE_TYPE_WEBSITE:
                    ks.website_crawl.pages.update(is_embedded=True)
                elif ks.source_type == KnowledgeSource.SOURCE_TYPE_DOCUMENT:
                    doc = ks.document
                    doc.is_embedded = True
                    doc.save(update_fields=["is_embedded"])

                ks.is_indexed = True
                ks.is_processing = False
                ks.save(update_fields=["is_indexed", "is_processing"])

                job_obj = Job.objects.get(id=data['job_id'])
                job_obj.mark_completed()
                logger.info(f"[EmbedJob:{data['job_id']}] Completed successfully — {total_chunks} chunks embedded")
        
        await finalize()

    except Exception as e:
        logger.error(f"[EmbedJob:{job_id}] Error: {e}", exc_info=True)
        await sync_to_async(handle_job_failure)(job_id, e)