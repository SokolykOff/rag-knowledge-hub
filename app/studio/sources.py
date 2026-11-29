"""Optimistic, per-source synchronization. Each published document is an atomic revision."""

import uuid
from pathlib import PurePosixPath
from zipfile import BadZipFile

from docx.opc.exceptions import PackageNotFoundError
from lxml.etree import XMLSyntaxError
from openpyxl.utils.exceptions import InvalidFileException
from pypdf.errors import PyPdfError

from fastapi import HTTPException
from sqlalchemy import select, text

from app.db.models import Document
from app.ingest.parsers import SUPPORTED
from app.ingest.pipeline import build_chunks, sha256_hex
from app.ingest.service import replace_chunks


async def source_row(session, base, source, *, lock=False):
    sql = "SELECT * FROM knowledge_sources WHERE base_id=:b AND id=:s" + (" FOR UPDATE" if lock else "")
    row = (await session.execute(text(sql), {"b": base, "s": source})).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Unknown source")
    return row


def check_generation(row, generation):
    if row["generation"] != generation:
        raise HTTPException(409, "Source was modified. Read inventory and retry.")


async def advance(session, source):
    return (
        await session.execute(
            text("""UPDATE knowledge_sources SET generation=generation+1,
        updated_at=now() WHERE id=:s RETURNING generation"""),
            {"s": source},
        )
    ).scalar_one()


async def publish(c, base, source, generation, key, path, version, data, role):
    if (
        not path
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
        or PurePosixPath(path).suffix.lower() not in SUPPORTED
        or "\\" in path
        or any("\x00" in field for field in (key, path, version))
    ):
        raise HTTPException(422, "Invalid relative document path or format")
    async with c.session_factory() as s:
        check_generation(await source_row(s, base, source), generation)
    try:
        chunks = await build_chunks(path, data, c.embedder, legal_sections=True)
    except (
        ValueError,
        KeyError,
        OSError,
        BadZipFile,
        PackageNotFoundError,
        XMLSyntaxError,
        InvalidFileException,
        PyPdfError,
    ) as exc:
        raise HTTPException(422, "Cannot extract document text") from exc
    digest = sha256_hex(data)
    async with c.session_factory() as s, s.begin():
        check_generation(await source_row(s, base, source, lock=True), generation)
        doc = (
            await s.scalars(
                select(Document).where(Document.source_id == source, Document.external_key == key)
            )
        ).one_or_none()
        if doc is None:
            doc_id = uuid.uuid4()
            doc = Document(
                id=doc_id,
                filename=str(doc_id),
                tenant_id=f":kb:{base}",
                access_level=0,
                external_key=key,
                source_id=source,
                uploaded_by_role=role,
            )
            s.add(doc)
        elif (doc.sha256, doc.source_path, doc.source_version) == (digest, path, version):
            return generation
        doc.source_path, doc.source_version, doc.sha256 = path, version, digest
        doc.size_bytes, doc.chunk_count, doc.status = len(data), len(chunks), "indexed"
        await s.flush()
        await replace_chunks(s, doc, chunks, c.embedder.name)
        return await advance(s, source)
