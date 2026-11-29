"""Exact catalog data, imported and replaced in one database transaction."""

import csv
import io
from decimal import Decimal

from sqlalchemy import text


class InvalidCatalog(ValueError):
    pass


def product_batches(file, base_id, size=1000):
    wrapper = io.TextIOWrapper(file, encoding="utf-8-sig", newline="")
    try:
        rows = csv.DictReader(wrapper, strict=True)
        if rows.fieldnames != ["sku", "name", "price", "stock"]:
            raise InvalidCatalog("Expected CSV header: sku,name,price,stock")
        batch = []
        for row in rows:
            try:
                if None in row or any(v is None for v in row.values()):
                    raise ValueError
                sku, name, raw_price, raw_stock = (row[k].strip() for k in rows.fieldnames)
                price, stock = Decimal(raw_price), int(raw_stock)
                if not (
                    sku
                    and len(sku) <= 128
                    and name
                    and len(name) <= 1000
                    and price.is_finite()
                    and 0 <= price < 10**14
                    and price == price.quantize(Decimal(".01"))
                    and 0 <= stock < 2**31
                    and "\x00" not in sku + name
                ):
                    raise ValueError
            except (ArithmeticError, ValueError) as exc:
                raise InvalidCatalog(f"Invalid product at line {rows.line_num}") from exc
            batch.append(dict(base=base_id, sku=sku, name=name, price=price, stock=stock))
            if len(batch) == size:
                yield batch
                batch = []
        if batch:
            yield batch
    except (UnicodeError, csv.Error) as exc:
        raise InvalidCatalog("Invalid UTF-8 CSV") from exc
    finally:
        wrapper.detach()


async def replace_catalog(session, base_id, file):
    await session.execute(text("SELECT id FROM knowledge_bases WHERE id=:base FOR UPDATE"), {"base": base_id})
    await session.execute(text("DELETE FROM catalog_products WHERE base_id=:base"), {"base": base_id})
    count = 0
    for batch in product_batches(file, base_id):
        await session.execute(
            text("""INSERT INTO catalog_products (base_id,sku,name,price,stock)
            VALUES (:base,:sku,:name,:price,:stock)"""),
            batch,
        )
        count += len(batch)
    if not count:
        raise InvalidCatalog("Empty catalog. The previous catalog was retained.")
    return count


async def search_catalog(session, base_id, query):
    conditions = ["base_id=:base"]
    params = {"base": base_id, "limit": query.limit}
    filters = {
        "sku": "sku=:sku",
        "name": "to_tsvector('simple',name) @@ plainto_tsquery('simple',:name)",
        "max_price": "price<=:max_price",
        "min_stock": "stock>=:min_stock",
    }
    for key, condition in filters.items():
        value = getattr(query, key)
        if value is not None:
            conditions.append(condition)
            params[key] = value
    sql = (
        "SELECT sku,name,price::text AS price,stock FROM catalog_products WHERE "
        + " AND ".join(conditions)
        + " ORDER BY catalog_products.price,sku LIMIT :limit"
    )
    return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]
