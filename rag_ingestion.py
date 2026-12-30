"""Structure-preserving chunk preparation for extracted vessel documents.

PDF/OCR adapters should supply page-numbered text blocks. This module keeps headings,
warnings, prerequisites and procedure steps together and emits the metadata fields used
by ``documents``. It deliberately does not infer approval or equipment applicability.
"""

from __future__ import annotations

import re
from typing import Any


_HEADING = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\s+)?(?:[A-Z][A-Z0-9 /&()_.:-]{2,100}|[A-Z][\w/&()-]*(?:\s+[A-Z][\w/&()-]*){0,11})$"
)
_WARNING = re.compile(r"\b(warning|danger|caution|notice|hazard|before you begin|prerequisite)\b", re.I)


def structure_aware_chunks(
    pages: list[dict[str, Any]],
    *,
    max_chars: int = 2400,
) -> list[dict[str, Any]]:
    """Turn page text into chunks that retain nearby headings and safety context.

    Each input page is ``{"page_number": int, "text": str}``. A warning or
    prerequisite block stays attached to following procedure text until the next
    section heading. Long sections split only between paragraphs where possible.
    """
    chunks: list[dict[str, Any]] = []
    section = ""
    pending: list[str] = []
    pending_page: int | None = None

    def emit(text: str, page: int | None) -> None:
        clean = text.strip()
        if not clean:
            return
        chunks.append({
            "content": clean,
            "section_name": section or None,
            "page_number": page,
            "chunk_index": len(chunks),
            "structure_json": {
                "contains_warning": bool(_WARNING.search(clean)),
                "contains_procedure_steps": bool(re.search(r"(?m)^\s*(?:\d+[.)]|step\s+\d+)\s", clean, re.I)),
                "heading": section or None,
            },
        })

    for page in pages:
        page_number = page.get("page_number")
        for raw in str(page.get("text") or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            is_heading = bool(_HEADING.match(line)) and len(line.split()) <= 16
            if is_heading and pending:
                emit("\n".join(pending), pending_page)
                pending = []
            if is_heading:
                section = line
            if not pending:
                pending_page = page_number
            pending.append(line)
            if sum(len(item) + 1 for item in pending) >= max_chars:
                # Keep all current safety context in this chunk. Start the next chunk
                # with its section heading so isolated procedure steps remain traceable.
                emit("\n".join(pending), pending_page)
                pending = [section] if section else []
                pending_page = page_number
    if pending:
        emit("\n".join(pending), pending_page)
    return chunks
