"""One deterministic routing graph. Document generation never supplies inventory facts."""

import re
from decimal import Decimal
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import Field
from sqlalchemy import select

from app.db.models import CatalogProduct

from app.api.schemas import StrictModel
from app.security.auth import Principal
from app.studio.catalog import search_catalog


class Search(StrictModel):
    question: str = Field(min_length=1, max_length=2000)
    mode: Literal["auto", "documents", "catalog", "both"] = "auto"
    sku: str | None = Field(None, min_length=1, max_length=128)
    name: str | None = Field(None, min_length=1, max_length=1000)
    max_price: Decimal | None = Field(None, ge=0, max_digits=16, decimal_places=2)
    min_stock: int | None = Field(None, ge=0, le=2147483647)
    limit: int = Field(5, ge=1, le=50)


class State(TypedDict, total=False):
    query: Search
    route: str
    documents: dict
    products: list


async def classify(state, config):
    q = state["query"]
    if not q.sku and q.mode != "documents":
        # Recognize arbitrary seller SKUs only after an exact match in this base.
        tokens = re.findall(r"[\w]+(?:[./-][\w]+)*", q.question)
        candidates = {t for t in tokens if any(c.isdigit() for c in t)}
        if candidates:
            ctx = config["configurable"]
            async with ctx["container"].session_factory() as session:
                found = (
                    await session.scalars(
                        select(CatalogProduct.sku)
                        .where(CatalogProduct.base_id == ctx["base_id"], CatalogProduct.sku.in_(candidates))
                        .limit(2)
                    )
                ).all()
            if len(found) == 1:
                q = q.model_copy(update={"sku": found[0]})
            elif not found:
                # An unknown explicit SKU should still return an empty catalog result.
                match = re.search(r"\bSKU-[\w.-]+", q.question, re.I)
                if match:
                    q = q.model_copy(update={"sku": match.group().rstrip(".")})
    route = q.mode
    if route == "auto":
        route = (
            "both" if any(v is not None for v in (q.sku, q.name, q.max_price, q.min_stock)) else "documents"
        )
    if route in {"catalog", "both"} and all(v is None for v in (q.sku, q.name, q.max_price, q.min_stock)):
        q = q.model_copy(update={"name": q.question})
    return {"query": q, "route": route}


def build_graph():
    async def documents(state, config):
        ctx = config["configurable"]
        result = await ctx["container"].rag.answer(
            Principal(f":kb:{ctx['base_id']}", ctx["role"]),
            state["query"].question,
            top_k=min(10, state["query"].limit),
            use_cache=False,
            request_id=ctx["request_id"],
        )
        return {"documents": result}

    async def catalog(state, config):
        ctx = config["configurable"]
        async with ctx["container"].session_factory() as session:
            products = await search_catalog(session, ctx["base_id"], state["query"])
        return {"products": products}

    graph = StateGraph(State)
    graph.add_node("route_query", classify)
    graph.add_node("read_documents", documents)
    graph.add_node("read_catalog", catalog)
    graph.add_edge(START, "route_query")
    graph.add_conditional_edges(
        "route_query",
        lambda s: s["route"],
        {"both": "read_documents", "documents": "read_documents", "catalog": "read_catalog"},
    )
    graph.add_conditional_edges(
        "read_documents", lambda s: s["route"], {"both": "read_catalog", "documents": END}
    )
    graph.add_edge("read_catalog", END)
    return graph.compile()


search_graph = build_graph()
