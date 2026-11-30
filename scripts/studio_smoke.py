"""Exercise the public Studio API and local sync client against a running demo stack."""

import argparse
import os
import tempfile
from pathlib import Path

import httpx

from sync_source import synchronize


def smoke(api):
    base = (
        "/api/v1/bases/"
        + api.post("/api/v1/bases", json={"name": "Studio smoke"}).raise_for_status().json()["id"]
    )
    try:
        sid = (
            api.post(base + "/sources", json={"name": "Manuals", "kind": "local"})
            .raise_for_status()
            .json()["id"]
        )
        source = f"{base}/sources/{sid}"
        with tempfile.TemporaryDirectory() as folder:
            manual = Path(folder) / "manual.txt"
            manual.write_text("Статья 14. Инвентаризация\nСиний жетон выдаёт диспетчер.", encoding="utf-8")
            assert synchronize(api, source, folder, "local", None, None)["updated"] == 1
            assert synchronize(api, source, folder, "local", None, None)["updated"] == 0
            hits = api.get(base + "/articles/14").raise_for_status().json()
            assert len(hits) == 1 and hits[0]["path"] == "manual.txt"
            reply = (
                api.post(base + "/search", json={"question": "Кто выдаёт синий жетон?"})
                .raise_for_status()
                .json()
            )
            assert reply["documents"]["citations"][0]["filename"] == "manual.txt"
            manual.unlink()
            assert synchronize(api, source, folder, "local", None, None)["removed"] == 1
            assert api.get(base + "/articles/14").raise_for_status().json() == []
        csv = b"sku,name,price,stock\nSKU-42,Quartz,19.95,7\n"
        api.put(base + "/catalog", files={"file": ("stock.csv", csv)}).raise_for_status()
        result = api.post(base + "/search", json={"question": "Есть ли SKU-42?"}).raise_for_status().json()
        assert result["products"] == [{"sku": "SKU-42", "name": "Quartz", "price": "19.95", "stock": 7}]
        assert result["route"] == "both" and result["documents"]["refused"]
        print("Studio smoke passed: folder sync, citation, deletion, catalog and mixed query")
    finally:
        api.delete(base).raise_for_status()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()
    token = os.environ.get("RAG_TOKEN", "demo-acme-admin")
    with httpx.Client(
        base_url=args.base_url, headers={"Authorization": "Bearer " + token}, timeout=60
    ) as client:
        smoke(client)
