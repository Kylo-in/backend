# ==========================================================
# File: apps/knowledgebase/services/document_processor_service.py
# ==========================================================
import os
import hashlib
import logging
from typing import Dict, Optional
from PyPDF2 import PdfReader
from docx import Document as DocxDocument
from django.db import transaction
from apps.knowledgebase.models import Document, KnowledgeSource
from apps.core.models import Job

logger = logging.getLogger(__name__)


class DocumentProcessorService:
    """
    Robust document processing service.
    Extracts clean text from PDFs, DOCX, and TXT files,
    updates database models, and triggers downstream embedding jobs.
    """

    SUPPORTED_TYPES = ["pdf", "docx", "txt"]

    # -----------------------------------------------------
    # High-level entry point
    # -----------------------------------------------------
    @classmethod
    def process_document(cls, document: Document, job: Optional[Job] = None) -> bool:
        """
        Process a Document model instance:
        1. Detect file type
        2. Extract text + stats
        3. Update Document + KnowledgeSource status
        4. Mark job progress or failure
        """
        file_path = document.file.path
        file_type = document.file_type.lower()

        if file_type not in cls.SUPPORTED_TYPES:
            error = f"Unsupported file type: {file_type}"
            logger.error(error)
            if job:
                job.mark_failed(error)
            return False

        # Calculate hash for deduplication
        document.file_hash = cls._compute_file_hash(file_path)
        logger.info(f"Processing document: {document.file_name} [{file_type}]")

        extract_fn = getattr(cls, f"_extract_text_from_{file_type}")
        result = extract_fn(file_path)

        # Update DB atomically
        try:
            with transaction.atomic():
                document.extracted_text = result.get("extracted_text", "")
                document.word_count = result.get("word_count", 0)
                document.page_count = result.get("page_count", 0)
                document.is_embedded = False
                document.processed_at = timezone.now()
                document.save(
                    update_fields=[
                        "extracted_text",
                        "word_count",
                        "page_count",
                        "is_embedded",
                        "processed_at",
                        "file_hash",
                    ]
                )

                # Update knowledge source
                if document.knowledge_source:
                    document.knowledge_source.is_processing = False
                    document.knowledge_source.is_indexed = False
                    document.knowledge_source.save(update_fields=["is_processing", "is_indexed"])

            if result.get("success"):
                if job:
                    job.update_progress(1, 1, "Document processed successfully")
                    job.mark_completed()
                logger.info(f"Document processed successfully: {document.file_name}")
                return True
            else:
                raise Exception(result.get("error", "Unknown error"))

        except Exception as e:
            logger.exception(f"Error updating document record: {e}")
            if job:
                job.mark_failed(str(e))
            return False

    # -----------------------------------------------------
    # PDF Extraction
    # -----------------------------------------------------
    @staticmethod
    def _extract_text_from_pdf(file_path: str) -> Dict:
        try:
            reader = PdfReader(file_path)
            text_parts = []
            for i, page in enumerate(reader.pages, start=1):
                try:
                    text = page.extract_text()
                    if text:
                        text_parts.append(text)
                except Exception as e:
                    logger.warning(f"Failed to extract page {i}: {e}")
                    continue

            extracted_text = "\n\n".join(t.strip() for t in text_parts if t.strip())
            word_count = len(extracted_text.split())
            return {
                "extracted_text": extracted_text,
                "page_count": len(reader.pages),
                "word_count": word_count,
                "success": True,
            }

        except Exception as e:
            logger.error(f"Error extracting PDF text: {e}")
            return {
                "extracted_text": "",
                "page_count": 0,
                "word_count": 0,
                "success": False,
                "error": str(e),
            }

    # -----------------------------------------------------
    # DOCX Extraction
    # -----------------------------------------------------
    @staticmethod
    def _extract_text_from_docx(file_path: str) -> Dict:
        try:
            doc = DocxDocument(file_path)
            text_parts = []

            # Extract paragraphs
            for para in doc.paragraphs:
                if para.text.strip():
                    text_parts.append(para.text.strip())

            # Extract table text
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(cell.text.strip() for cell in row.cells)
                    if row_text.strip():
                        text_parts.append(row_text)

            extracted_text = "\n\n".join(text_parts)
            word_count = len(extracted_text.split())
            return {
                "extracted_text": extracted_text,
                "page_count": 0,
                "word_count": word_count,
                "success": True,
            }

        except Exception as e:
            logger.error(f"Error extracting DOCX text: {e}")
            return {
                "extracted_text": "",
                "page_count": 0,
                "word_count": 0,
                "success": False,
                "error": str(e),
            }

    # -----------------------------------------------------
    # TXT Extraction
    # -----------------------------------------------------
    @staticmethod
    def _extract_text_from_txt(file_path: str) -> Dict:
        try:
            encodings = ["utf-8", "latin-1"]
            for enc in encodings:
                try:
                    with open(file_path, "r", encoding=enc) as f:
                        text = f.read()
                        break
                except UnicodeDecodeError:
                    continue

            extracted_text = "\n".join(line.strip() for line in text.splitlines() if line.strip())
            word_count = len(extracted_text.split())
            return {
                "extracted_text": extracted_text,
                "page_count": 0,
                "word_count": word_count,
                "success": True,
            }

        except Exception as e:
            logger.error(f"Error extracting TXT text: {e}")
            return {
                "extracted_text": "",
                "page_count": 0,
                "word_count": 0,
                "success": False,
                "error": str(e),
            }

    # -----------------------------------------------------
    # Helper: Compute file hash
    # -----------------------------------------------------
    @staticmethod
    def _compute_file_hash(file_path: str) -> str:
        """Compute SHA256 hash of the file for deduplication."""
        hash_func = hashlib.sha256()
        try:
            with open(file_path, "rb") as f:
                for chunk in iter(lambda: f.read(4096), b""):
                    hash_func.update(chunk)
            return hash_func.hexdigest()
        except Exception as e:
            logger.warning(f"Failed to compute hash for {file_path}: {e}")
            return ""

