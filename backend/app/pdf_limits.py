"""Shared private PDF ingestion resource limit."""

import os


def pdf_max_bytes() -> int:
    """Read the same bounded byte limit in the transport and parser worker."""
    try:
        value = int(os.environ.get("SCHEDULE_PDF_MAX_BYTES", str(150 * 1024 * 1024)))
    except ValueError:
        raise ValueError("Invalid PDF size limit configuration") from None
    if not 1024 * 1024 <= value <= 512 * 1024 * 1024:
        raise ValueError("Invalid PDF size limit configuration")
    return value
