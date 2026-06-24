# apps/billing/services/pdf_storage.py
#
# Storage abstraction for invoice PDFs. The Invoice model holds a URL string,
# not the bytes themselves — this module decides whether that URL points at a
# local MEDIA_ROOT path or a presigned S3-compatible object. Switch backends
# at runtime via the `INVOICE_STORAGE` setting; no code changes downstream.
#
# Why two backends:
#   - Local dev: skip the S3 setup overhead. PDFs land under MEDIA_ROOT and
#     are served by Django's staticfiles handler at MEDIA_URL.
#   - Prod (E2E EOS / S3 / Cloudflare R2): durability + presigned URLs so the
#     PDF link in a support email keeps working without auth.

from __future__ import annotations

import logging
import os
from typing import Tuple

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def save_invoice_pdf(invoice_number: str, pdf_bytes: bytes) -> Tuple[str, str]:
    """
    Persist a freshly rendered PDF for `invoice_number` and return:
        (storage_path, public_url)

    `storage_path` is the backend-specific identifier (filesystem path or S3
    key) — useful for re-fetching or deleting later. `public_url` is what we
    store on `Invoice.pdf_url` for the user to click.

    File naming: the invoice number contains slashes (e.g. KYL/2026-27/000123)
    so we substitute "/" → "_" for the filename and put everything in a flat
    `invoices/` directory. Keeping it flat means a `aws s3 sync` backup is
    one command.
    """
    backend = getattr(settings, "INVOICE_STORAGE", "local")
    safe_name = invoice_number.replace("/", "_") + ".pdf"
    object_key = f"invoices/{safe_name}"

    if backend == "s3":
        return _save_s3(object_key, pdf_bytes)
    return _save_local(object_key, pdf_bytes)


def read_pdf_bytes(invoice_number: str) -> bytes | None:
    """
    Read a stored invoice PDF's bytes from the active backend (S3 or local).

    Used by the download view to STREAM the PDF through the authenticated,
    same-origin endpoint. A redirect to a private-bucket presigned URL fails
    CORS in the browser (Origin: null), so we serve the bytes ourselves. Returns
    None if the object isn't there yet.
    """
    safe_name = invoice_number.replace("/", "_") + ".pdf"
    object_key = f"invoices/{safe_name}"
    backend = getattr(settings, "INVOICE_STORAGE", "local")
    if backend == "s3":
        try:
            obj = _s3_client().get_object(
                Bucket=settings.INVOICE_S3_BUCKET, Key=object_key
            )
            return obj["Body"].read()
        except Exception as exc:
            logger.warning("Could not read invoice %s from S3: %s", invoice_number, exc)
            return None
    if default_storage.exists(object_key):
        with default_storage.open(object_key, "rb") as fh:
            return fh.read()
    return None


def presigned_url(invoice_number: str, expires: int = 3600) -> str:
    """
    Mint a FRESH presigned GET URL for an already-stored invoice PDF on S3.

    The URL saved on Invoice.pdf_url at render time expires after 7 days, so the
    download view calls this on every request to hand out a fresh, short-lived
    link instead of redirecting to a stale one. Raises if S3 isn't configured.
    """
    safe_name = invoice_number.replace("/", "_") + ".pdf"
    object_key = f"invoices/{safe_name}"
    client = _s3_client()
    return client.generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.INVOICE_S3_BUCKET, "Key": object_key},
        ExpiresIn=expires,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Local filesystem backend (dev)
# ─────────────────────────────────────────────────────────────────────────────

def _save_local(object_key: str, pdf_bytes: bytes) -> Tuple[str, str]:
    """
    Write under MEDIA_ROOT and return a relative MEDIA_URL link. Suitable
    for `runserver` and any reverse proxy serving /media/.
    """
    from django.core.files.base import ContentFile

    # Overwrite if exists — re-rendering an invoice (e.g. template fix) should
    # replace the file in place, not pile up `_1.pdf`, `_2.pdf` copies.
    if default_storage.exists(object_key):
        default_storage.delete(object_key)
    saved_path = default_storage.save(object_key, ContentFile(pdf_bytes))
    public_url = default_storage.url(saved_path)
    logger.info("Saved invoice PDF locally: %s", saved_path)
    return saved_path, public_url


# ─────────────────────────────────────────────────────────────────────────────
# S3-compatible backend (prod)
# ─────────────────────────────────────────────────────────────────────────────

def _s3_client():
    """
    Lazy boto3 client construction so dev installs that don't have S3 creds
    set can still import this module without erroring at startup.
    """
    import boto3

    kwargs = {"region_name": settings.INVOICE_S3_REGION}
    # Use dedicated invoice-S3 credentials if provided; otherwise leave them out
    # so boto3 falls back to its default chain — which picks up AWS_ACCESS_KEY_ID
    # / AWS_SECRET_ACCESS_KEY from the env. That means a single AWS user used for
    # both SES and S3 only needs its key set ONCE (no duplicate INVOICE_S3_* vars).
    if settings.INVOICE_S3_ACCESS_KEY and settings.INVOICE_S3_SECRET_KEY:
        kwargs["aws_access_key_id"] = settings.INVOICE_S3_ACCESS_KEY
        kwargs["aws_secret_access_key"] = settings.INVOICE_S3_SECRET_KEY
    # `endpoint_url` points boto3 at E2E EOS / R2 / MinIO instead of real AWS.
    if settings.INVOICE_S3_ENDPOINT:
        kwargs["endpoint_url"] = settings.INVOICE_S3_ENDPOINT
    return boto3.client("s3", **kwargs)


def _save_s3(object_key: str, pdf_bytes: bytes) -> Tuple[str, str]:
    bucket = settings.INVOICE_S3_BUCKET
    if not bucket:
        raise RuntimeError(
            "INVOICE_STORAGE='s3' but INVOICE_S3_BUCKET is empty. "
            "Configure storage settings or set INVOICE_STORAGE=local for dev."
        )

    client = _s3_client()
    client.put_object(
        Bucket=bucket,
        Key=object_key,
        Body=pdf_bytes,
        ContentType="application/pdf",
        # Hard cache — invoices are immutable once issued.
        CacheControl="public, max-age=31536000, immutable",
    )

    # Store a SHORT, stable object URL (not a presigned one) as Invoice.pdf_url.
    # A presigned URL is 600+ chars and overflows the 200-char URLField; it also
    # expires. The bucket is private, so this plain URL isn't directly usable —
    # it's just a marker ("rendered, on S3"). The download view mints a FRESH
    # presigned URL from the invoice number on every request (see presigned_url).
    endpoint = settings.INVOICE_S3_ENDPOINT
    if endpoint:
        object_url = f"{endpoint.rstrip('/')}/{bucket}/{object_key}"
    else:
        object_url = f"https://{bucket}.s3.{settings.INVOICE_S3_REGION}.amazonaws.com/{object_key}"
    logger.info("Uploaded invoice PDF to S3: s3://%s/%s", bucket, object_key)
    return object_key, object_url
