import io
import time

import pytest

from .test_db_api import DB, auth

pytestmark = pytest.mark.skipif(not DB, reason="PostgreSQL with pgvector required")
ADMIN = auth("acme", "admin")
EMPLOYEE = auth("acme", "employee")


async def setup_source(client):
    endpoint = "/api/v1/bases"
    result = await client.post(endpoint, json={"name": "Studio"}, headers=ADMIN)
    assert result.status_code == 201, result.text
    base = endpoint + "/" + result.json()["id"]
    result = await client.post(base + "/sources", json={"name": "Docs", "kind": "local"}, headers=ADMIN)
    assert result.status_code == 201
    return base, base + "/sources/" + result.json()["id"]


async def upload(client, source, generation, content, version="v1", key="k"):
    return await client.put(
        source + "/file",
        headers=ADMIN,
        files={"file": ("law.txt", content.encode())},
        data={"key": key, "generation": str(generation), "version": version, "path": "Кодекс.txt"},
    )


async def test_versioned_articles_rag_and_permissions(env):
    client, _ = env
    base, source = await setup_source(client)
    doc = "Статья 12. Порядок выдачи\nИменной жетон выдаёт диспетчер.\nСтатья 120. Премия\nПремия за стаж."
    assert (await upload(client, source, 0, doc)).json()["generation"] == 1
    assert (await upload(client, source, 1, doc)).json()["generation"] == 1
    assert (await upload(client, source, 0, doc)).status_code == 409
    for headers in [auth("globex", "admin"), auth("acme", "guest")]:
        assert (await client.get(source, headers=headers)).status_code == 404
        assert (await client.get(base + "/articles/12", headers=headers)).status_code == 404
        assert (
            await client.post(base + "/search", headers=headers, json={"question": "жетон"})
        ).status_code == 404
    assert (
        await client.post(source + "/prune", headers=EMPLOYEE, json={"generation": 1, "removed": ["k"]})
    ).status_code == 403
    hits = (await client.get(base + "/articles/12", headers=EMPLOYEE, params={"version": "v1"})).json()
    assert [r["section"] for r in hits] == ["Статья 12"]
    assert "Премия" not in hits[0]["content"]
    result = await client.post(
        base + "/search", headers=EMPLOYEE, json={"question": "Кто выдаёт именной жетон?"}
    )
    assert result.status_code == 200, result.text
    assert result.json()["documents"]["citations"][0]["filename"] == "Кодекс.txt"
    assert (await upload(client, source, 1, "Статья 15. Изменение\nЖетон отменён.", "v2")).status_code == 200
    assert (await client.get(base + "/articles/12", headers=EMPLOYEE)).json() == []
    assert (
        await client.post(source + "/prune", headers=ADMIN, json={"generation": 1, "removed": ["k"]})
    ).status_code == 409
    assert (
        await client.post(source + "/prune", headers=ADMIN, json={"generation": 2, "removed": ["k"]})
    ).json()["generation"] == 3
    assert (await client.get(base + "/articles/15", headers=EMPLOYEE)).json() == []
    assert (await client.get(source, headers=ADMIN)).json()["files"] == []


async def test_large_catalog_and_rollback(env):
    client, _ = env
    base, _ = await setup_source(client)
    target = base + "/catalog"
    stream = io.BytesIO(b"sku,name,price,stock\n")
    stream.seek(0, 2)
    for n in range(100_000):
        stream.write(f"SKU-{n},Widget {n},{n}.10,{n % 20}\n".encode())
    stream.seek(0)
    start = time.perf_counter()
    reply = await client.put(target, headers=ADMIN, files={"file": ("products.csv", stream)})
    elapsed = time.perf_counter() - start
    assert reply.status_code == 200, reply.text
    assert reply.json()["products"] == 100_000
    print(f"Imported 100000 rows through HTTP in {elapsed:.2f}s")

    async def search(**fields):
        return (
            await client.post(
                base + "/search", headers=EMPLOYEE, json={"mode": "catalog", "question": "Каталог", **fields}
            )
        ).json()

    products = (await search(sku="SKU-99999", min_stock=19))["products"]
    assert products == [{"sku": "SKU-99999", "name": "Widget 99999", "price": "99999.10", "stock": 19}]
    assert (await search(sku="SKU-99999", max_price=500))["products"] == []
    assert (await search(name="Widget 9876"))["products"][0]["sku"] == "SKU-9876"
    for bad in [b"x,y\n1,2", b"sku,name,price,stock\nA,x,-1,1", b"sku,name,price,stock\nA,x,1,1\nA,y,2,3"]:
        assert (await client.put(target, headers=ADMIN, files={"file": ("bad.csv", bad)})).status_code == 422
    assert (await search(sku="SKU-99999"))["products"] == products
    assert (
        await client.post(base + "/search", headers=auth("globex", "admin"), json={"question": "SKU-99999"})
    ).status_code == 404
    mixed = await search(mode="auto", question="Гарантия SKU-99999?")
    assert mixed["route"] == "both" and mixed["products"] == products and mixed["documents"]["refused"]
    await client.put(target, headers=ADMIN, files={"file": ("ok.csv", b"sku,name,price,stock\nA,X,3,1")})
    assert (await search(sku="SKU-99999"))["products"] == []


async def test_folder_binding_atomic_failure_and_disconnect(env):
    client, _ = env
    base, source = await setup_source(client)
    a = {"binding": "a" * 64}
    assert (await client.post(source + "/bind", headers=ADMIN, json=a)).status_code == 200
    assert (await client.post(source + "/bind", headers=ADMIN, json=a)).status_code == 200
    assert (await client.post(source + "/bind", headers=ADMIN, json={"binding": "b" * 64})).status_code == 409
    assert (
        await upload(client, source, 0, "Статья 5. Срок\nСрок рассмотрения — двое суток.")
    ).status_code == 200
    for path, data in [("invalid.pdf", b"broken"), ("invalid.docx", b"broken"), ("../secret.txt", b"text")]:
        reply = await client.put(
            source + "/file",
            headers=ADMIN,
            files={"file": ("broken", data)},
            data={"key": "k", "generation": "1", "version": "v2", "path": path},
        )
        assert reply.status_code == 422, reply.text
    assert (await client.get(source, headers=ADMIN)).json()["generation"] == 1
    assert len((await client.get(base + "/articles/5", headers=EMPLOYEE)).json()) == 1
    assert (await client.delete(source, headers=EMPLOYEE)).status_code == 403
    assert (await client.delete(source, headers=ADMIN)).status_code == 200
    assert (await client.get(base + "/articles/5", headers=EMPLOYEE)).json() == []
    assert (await client.delete(base, headers=auth("globex", "admin"))).status_code == 404
    assert (await client.delete(base, headers=ADMIN)).status_code == 200


async def test_concurrent_writes_and_base_isolation(env):
    import asyncio

    client, _ = env
    first, source = await setup_source(client)
    second, _ = await setup_source(client)
    writes = await asyncio.gather(
        *[upload(client, source, 0, "Статья 8. Регламент\nСрок три дня.", key=key) for key in ["one", "two"]]
    )
    assert sorted(r.status_code for r in writes) == [200, 409]
    assert (await client.get(second + "/articles/8", headers=ADMIN)).json() == []
    assert (await client.get(source.replace(first, second), headers=ADMIN)).status_code == 404


async def test_arbitrary_seller_sku_in_question_and_exact_price(env):
    client, _ = env
    base, _ = await setup_source(client)
    data = b"sku,name,price,stock\nRT-241,Reserve,99999999999999.99,8\nRT-24,Old,0.10,1"
    assert (
        await client.put(base + "/catalog", headers=ADMIN, files={"file": ("p.csv", data)})
    ).status_code == 200
    answer = (
        await client.post(base + "/search", headers=EMPLOYEE, json={"question": "Сколько стоит RT-241?"})
    ).json()
    assert [(p["sku"], p["price"]) for p in answer["products"]] == [("RT-241", "99999999999999.99")]


async def test_real_estate_and_developer_documents_return_expected_evidence(env):
    client, _ = env
    base, source = await setup_source(client)
    cases = [
        (
            "Объекты/Кедровый.md",
            "# ЖК Кедровый\nВысота потолков в ЖК Кедровый составляет 3,15 метра.",
            "Какая высота потолков в ЖК Кедровый?",
            "3,15",
        ),
        (
            "Инструкции/Очередь.md",
            "# Очередь задач\nПеременная QUEUE_PREFETCH задаёт число задач на воркер. Значение по умолчанию 16.",
            "Какое значение по умолчанию у QUEUE_PREFETCH?",
            "16",
        ),
    ]
    for gen, (path, body, _, _) in enumerate(cases):
        put = await client.put(
            source + "/file",
            headers=ADMIN,
            files={"file": ("input.md", body.encode())},
            data={"generation": str(gen), "key": path, "path": path, "version": "edition-1"},
        )
        assert put.status_code == 200
    for path, _, question, expected in cases:
        response = (await client.post(base + "/search", headers=EMPLOYEE, json={"question": question})).json()
        result = response["documents"]
        assert not result["refused"] and expected in result["answer"]
        evidence = result["citations"][0]
        assert evidence["filename"] == path and evidence["source_version"] == "edition-1"
        assert expected in evidence["text"]
