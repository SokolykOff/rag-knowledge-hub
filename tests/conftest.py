import os

import pytest


@pytest.fixture
async def env():
    import httpx
    from sqlalchemy import text

    from app.config import Settings
    from app.main import create_app

    database_url = os.environ.get("TEST_DATABASE_URL") or os.environ["DATABASE_URL"]
    settings = Settings(
        database_url=database_url,
        event_bus="memory",
        cache_backend="memory",
        seed_demo=False,
        demo_mode=True,
        retry_base_delay=0.01,
        max_retries=2,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        c = app.state.c
        async with c.session_factory() as s, s.begin():
            await s.execute(
                text(
                    "TRUNCATE catalog_products, knowledge_sources, knowledge_bases, documents, document_blobs, chunks, rag_traces, integration_events, audit_logs CASCADE"
                )
            )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, c
