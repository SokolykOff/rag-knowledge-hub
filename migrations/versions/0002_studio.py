"""Isolated knowledge bases, source manifests and transactional product catalogs."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE knowledge_bases (
        id uuid PRIMARY KEY, tenant text NOT NULL, name text NOT NULL,
        min_rank smallint NOT NULL CHECK (min_rank BETWEEN 0 AND 3))""")
    op.execute("CREATE INDEX ix_bases_tenant ON knowledge_bases (tenant)")
    op.execute("""CREATE TABLE knowledge_sources (
        id uuid PRIMARY KEY, base_id uuid NOT NULL REFERENCES knowledge_bases(id),
        kind text NOT NULL, name text NOT NULL, generation bigint NOT NULL DEFAULT 0,
        binding text, updated_at timestamptz)""")
    op.execute("CREATE INDEX ix_sources_base ON knowledge_sources (base_id)")
    op.execute("""ALTER TABLE documents ADD COLUMN source_id uuid REFERENCES knowledge_sources(id),
        ADD COLUMN external_key text, ADD COLUMN source_path text, ADD COLUMN source_version text,
        ADD CONSTRAINT uq_source_item UNIQUE (source_id, external_key)""")
    op.execute("""CREATE TABLE catalog_products (
        base_id uuid NOT NULL REFERENCES knowledge_bases(id), sku text NOT NULL,
        name text NOT NULL, price numeric(16,2) NOT NULL CHECK (price >= 0),
        stock integer NOT NULL CHECK (stock >= 0), PRIMARY KEY (base_id, sku))""")
    op.execute("""CREATE INDEX ix_catalog_name ON catalog_products USING gin
        (to_tsvector('simple',name))""")
    op.execute("CREATE INDEX ix_catalog_price ON catalog_products (base_id,price,sku)")


def downgrade():
    # Remove only the documents owned by this extension. The original API uses other tenants.
    op.execute("DELETE FROM rag_traces WHERE tenant_id IN (SELECT ':kb:' || id::text FROM knowledge_bases)")
    op.execute("DELETE FROM documents WHERE source_id IS NOT NULL")
    op.execute("DROP TABLE catalog_products")
    op.execute("""ALTER TABLE documents DROP COLUMN source_id, DROP COLUMN external_key,
        DROP COLUMN source_path, DROP COLUMN source_version""")
    op.execute("DROP TABLE knowledge_sources")
    op.execute("DROP TABLE knowledge_bases")
