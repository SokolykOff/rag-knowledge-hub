"""Knowledge-base API. Authorization is derived from the authenticated principal."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import Field
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_container, get_principal, rate_limit, require_role
from app.api.schemas import StrictModel
from app.db.models import Chunk, Document
from app.security.auth import RANK, Principal
from app.studio.catalog import InvalidCatalog, replace_catalog
from app.studio.graph import Search, search_graph
from app.studio.sources import advance, check_generation, publish, source_row

router = APIRouter(prefix="/api/v1/bases", tags=["Knowledge bases"])
manager = require_role("manager")


class NewBase(StrictModel):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    access: Literal["guest", "employee", "manager", "admin"] = "employee"


class NewSource(StrictModel):
    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    kind: Literal["local", "google", "yandex"]


class Prune(StrictModel):
    generation: int = Field(ge=0)
    removed: list[str] = Field(max_length=5000)


async def allowed(base_id: uuid.UUID, p: Principal = Depends(get_principal), c=Depends(get_container)):
    async with c.session_factory() as s:
        allowed_id = await s.scalar(
            text("""SELECT id FROM knowledge_bases WHERE id=:b
            AND tenant=:tenant AND min_rank<=:rank"""),
            {"b": base_id, "tenant": p.tenant_id, "rank": p.rank},
        )
    if allowed_id is None:
        raise HTTPException(404, "Unknown knowledge base")
    return allowed_id


@router.post("", status_code=201)
async def new_base(body: NewBase, p=Depends(manager), c=Depends(get_container)):
    if RANK[body.access] > p.rank:
        raise HTTPException(403, "Access level exceeds your role")
    key = uuid.uuid4()
    async with c.session_factory() as s, s.begin():
        await s.execute(
            text("INSERT INTO knowledge_bases VALUES (:id,:tenant,:name,:rank)"),
            {"id": key, "tenant": p.tenant_id, "name": body.name.strip(), "rank": RANK[body.access]},
        )
    return {"id": key}


@router.get("")
async def bases(p=Depends(get_principal), c=Depends(get_container)):
    async with c.session_factory() as s:
        return (
            (
                await s.execute(
                    text("""SELECT id,name,min_rank FROM knowledge_bases
            WHERE tenant=:t AND min_rank<=:r ORDER BY name,id"""),
                    {"t": p.tenant_id, "r": p.rank},
                )
            )
            .mappings()
            .all()
        )


@router.post("/{base_id}/sources", status_code=201, dependencies=[Depends(manager)])
async def create_source(body: NewSource, base=Depends(allowed), c=Depends(get_container)):
    key = uuid.uuid4()
    async with c.session_factory() as s, s.begin():
        await s.execute(
            text("INSERT INTO knowledge_sources(id,base_id,kind,name) VALUES (:id,:b,:k,:n)"),
            {"id": key, "b": base, "k": body.kind, "n": body.name.strip()},
        )
    return {"id": key, "generation": 0}


@router.get("/{base_id}/sources")
async def sources(base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s:
        return (
            (
                await s.execute(
                    text("""SELECT id,name,kind,generation,updated_at FROM knowledge_sources
            WHERE base_id=:b ORDER BY name,id"""),
                    {"b": base},
                )
            )
            .mappings()
            .all()
        )


@router.get("/{base_id}/sources/{source_id}")
async def inventory(source_id: uuid.UUID, base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s, s.begin():
        row = await source_row(s, base, source_id, lock=True)
        items = (
            (
                await s.execute(
                    select(
                        Document.external_key.label("key"),
                        Document.source_path.label("path"),
                        Document.source_version.label("version"),
                    )
                    .where(Document.source_id == source_id)
                    .order_by(Document.external_key)
                )
            )
            .mappings()
            .all()
        )
        return {"generation": row["generation"], "kind": row["kind"], "files": items}


class Binding(StrictModel):
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/{base_id}/sources/{source_id}/bind", dependencies=[Depends(manager)])
async def bind(source_id: uuid.UUID, body: Binding, base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s, s.begin():
        row = await source_row(s, base, source_id, lock=True)
        if row["binding"] and row["binding"] != body.binding:
            raise HTTPException(409, "This source already belongs to another folder")
        await s.execute(
            text("UPDATE knowledge_sources SET binding=:v WHERE id=:s"), {"v": body.binding, "s": source_id}
        )
    return {"bound": True}


@router.put("/{base_id}/sources/{source_id}/file")
async def put_file(
    source_id: uuid.UUID,
    file: UploadFile,
    generation: int = Form(ge=0),
    key: str = Form(min_length=1, max_length=1500),
    path: str = Form(min_length=1, max_length=1500),
    version: str = Form(min_length=1, max_length=160),
    p=Depends(manager),
    base=Depends(allowed),
    c=Depends(get_container),
):
    limit = c.settings.max_upload_mb * 1024**2
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, "Document exceeds upload limit")
    revision = await publish(c, base, source_id, generation, key, path, version, data, p.role)
    return {"generation": revision}


@router.post("/{base_id}/sources/{source_id}/prune", dependencies=[Depends(manager)])
async def prune(source_id: uuid.UUID, body: Prune, base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s, s.begin():
        check_generation(await source_row(s, base, source_id, lock=True), body.generation)
        result = await s.execute(
            delete(Document).where(Document.source_id == source_id, Document.external_key.in_(body.removed))
        )
        return {"generation": await advance(s, source_id) if result.rowcount else body.generation}


@router.put("/{base_id}/catalog", dependencies=[Depends(manager)])
async def import_products(file: UploadFile = File(), base=Depends(allowed), c=Depends(get_container)):
    if file.size is None or file.size > 256 * 1024**2:
        raise HTTPException(413, "Catalog exceeds 256 MiB")
    try:
        async with c.session_factory() as s, s.begin():
            count = await replace_catalog(s, base, file.file)
    except InvalidCatalog as exc:
        raise HTTPException(422, str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(422, "Duplicate SKU or invalid product. Previous catalog retained.") from exc
    return {"products": count}


@router.post("/{base_id}/search")
async def search(
    body: Search, request: Request, base=Depends(allowed), p=Depends(rate_limit), c=Depends(get_container)
):
    state = await search_graph.ainvoke(
        {"query": body},
        {
            "configurable": {
                "container": c,
                "base_id": base,
                "role": p.role,
                "request_id": request.state.request_id,
            }
        },
    )
    return {k: state[k] for k in ("route", "documents", "products") if k in state}


@router.get("/{base_id}/articles/{number}")
async def article(
    number: str,
    source_id: uuid.UUID | None = None,
    path: str | None = None,
    version: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    base=Depends(allowed),
    c=Depends(get_container),
):
    import re

    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", number) or len(number) > 48:
        raise HTTPException(422, "Invalid article number")
    stmt = (
        select(
            Document.id.label("document_id"),
            Document.source_id,
            Document.source_path.label("path"),
            Document.source_version.label("version"),
            Chunk.page,
            Chunk.section,
            Chunk.chunk_index,
            Chunk.content,
        )
        .join(Chunk, Chunk.document_id == Document.id)
        .where(Document.tenant_id == f":kb:{base}", Chunk.section == f"Статья {number}")
    )
    for column, value in (
        (Document.source_id, source_id),
        (Document.source_path, path),
        (Document.source_version, version),
    ):
        if value is not None:
            stmt = stmt.where(column == value)
    async with c.session_factory() as s:
        return (
            (await s.execute(stmt.order_by(Document.id, Chunk.chunk_index).offset(offset).limit(limit)))
            .mappings()
            .all()
        )


@router.delete("/{base_id}/sources/{source_id}", dependencies=[Depends(manager)])
async def disconnect(source_id: uuid.UUID, base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s, s.begin():
        await source_row(s, base, source_id, lock=True)
        await s.execute(delete(Document).where(Document.source_id == source_id))
        await s.execute(text("DELETE FROM knowledge_sources WHERE id=:id"), {"id": source_id})
    return {"disconnected": True}


@router.delete("/{base_id}", dependencies=[Depends(require_role("admin"))])
async def delete_base(base=Depends(allowed), c=Depends(get_container)):
    async with c.session_factory() as s, s.begin():
        await s.execute(text("SELECT id FROM knowledge_bases WHERE id=:id FOR UPDATE"), {"id": base})
        await s.execute(
            text("SELECT id FROM knowledge_sources WHERE base_id=:id ORDER BY id FOR UPDATE"), {"id": base}
        )
        for table in ("documents", "rag_traces"):
            await s.execute(text(f"DELETE FROM {table} WHERE tenant_id=:tenant"), {"tenant": f":kb:{base}"})
        await s.execute(text("DELETE FROM catalog_products WHERE base_id=:id"), {"id": base})
        await s.execute(text("DELETE FROM knowledge_sources WHERE base_id=:id"), {"id": base})
        await s.execute(text("DELETE FROM knowledge_bases WHERE id=:id"), {"id": base})
    return {"deleted": True}
