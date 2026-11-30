"""Synchronize one explicitly selected folder into a knowledge source."""

import argparse
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlsplit

import httpx

FORMATS = {".pdf", ".xlsx", ".xlsm", ".csv", ".docx", ".md", ".markdown", ".txt"}
MAX_BYTES = 25 * 1024**2
DRIVE = "https://www.googleapis.com/drive/v3/files"
DISK = "https://cloud-api.yandex.net/v1/disk/resources"
EXPORTS = {
    "application/vnd.google-apps.document": (".txt", "text/plain"),
    "application/vnd.google-apps.spreadsheet": (
        ".xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
}


@dataclass(frozen=True)
class Item:
    key: str
    path: str
    version: str
    locator: str
    export: str = ""


def supported(path):
    return PurePosixPath(path).suffix.lower() in FORMATS


def local_data(path):
    with open(path, "rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"Document exceeds 25 MiB: {path}")
    return data


def fail_walk(error):
    raise error


def local_items(folder):
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select a directory")
    for parent, dirs, files in os.walk(root, onerror=fail_walk):
        dirs[:] = sorted(d for d in dirs if not Path(parent, d).is_symlink())
        for name in sorted(files):
            file = Path(parent, name)
            if not supported(name) or file.is_symlink() or not file.is_file():
                continue
            path = file.relative_to(root).as_posix()
            yield Item(path, path, hashlib.sha256(local_data(file)).hexdigest(), str(file))


def google_items(http, folder):
    pending, seen = [(folder, "")], set()
    while pending:
        parent, prefix = pending.pop()
        if parent in seen:
            raise ValueError("Repeated Drive folder")
        seen.add(parent)
        token = None
        while True:
            escaped = parent.replace("\\", "\\\\").replace("'", "\\'")
            params = {
                "q": f"'{escaped}' in parents and trashed = false",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "fields": "incompleteSearch,nextPageToken,files(id,name,mimeType,version,modifiedTime)",
            }
            if token:
                params["pageToken"] = token
            data = http.get(DRIVE, params=params).raise_for_status().json()
            if data.get("incompleteSearch"):
                raise ValueError("Drive returned an incomplete listing")
            for file in data["files"]:
                path = prefix + file["name"]
                mime, key = file["mimeType"], file["id"]
                if mime == "application/vnd.google-apps.folder":
                    pending.append((key, path + "/"))
                    continue
                ext, export = EXPORTS.get(mime, ("", ""))
                if supported(path + ext):
                    yield Item(key, path + ext, str(file.get("version") or file["modifiedTime"]), key, export)
            token = data.get("nextPageToken")
            if not token:
                break


def yandex_items(http, folder):
    pending = [(folder, "")]
    while pending:
        parent, prefix = pending.pop()
        offset = 0
        while True:
            reply = http.get(DISK, params={"path": parent, "limit": 100, "offset": offset, "sort": "name"})
            listing = reply.raise_for_status().json()["_embedded"]
            items = listing["items"]
            for f in items:
                path = prefix + f["name"]
                if f["type"] == "dir":
                    pending.append((f["path"], path + "/"))
                elif supported(path):
                    yield Item(
                        f.get("resource_id") or f["path"], path, f.get("sha256") or f["modified"], f["path"]
                    )
            offset += len(items)
            if offset >= listing["total"]:
                break
            if not items:
                raise ValueError("Incomplete Yandex Disk listing")


def bounded_get(http, url, params=None):
    with http.stream("GET", url, params=params, follow_redirects=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes(65536):
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError("Cloud document exceeds 25 MiB")
        return bytes(data)


class GoogleOAuth(httpx.Auth):
    """Refresh a user's Drive access token locally with an authorized-user credentials file."""

    requires_response_body = True

    def __init__(self, credentials):
        self.credentials = {key: credentials[key] for key in ("client_id", "client_secret", "refresh_token")}
        self.token = None
        self.expires = 0.0

    def auth_flow(self, request):
        if self.token is None or time.monotonic() >= self.expires:
            form = {**self.credentials, "grant_type": "refresh_token"}
            reply = yield httpx.Request("POST", "https://oauth2.googleapis.com/token", data=form)
            data = reply.raise_for_status().json()
            self.token = data["access_token"]
            self.expires = time.monotonic() + max(0, int(data.get("expires_in", 3600)) - 60)
        request.headers["Authorization"] = "Bearer " + self.token
        yield request


def download(kind, item, http, public):
    if kind == "local":
        data = local_data(item.locator)
        if hashlib.sha256(data).hexdigest() != item.version:
            raise ValueError("Local document changed during synchronization")
        return data
    if kind == "google":
        url = DRIVE + "/" + quote(item.key, safe="")
        if item.export:
            data = bounded_get(http, url + "/export", {"mimeType": item.export})
        else:
            data = bounded_get(http, url, {"alt": "media", "supportsAllDrives": "true"})
        meta = (
            http.get(url, params={"fields": "version,modifiedTime", "supportsAllDrives": "true"})
            .raise_for_status()
            .json()
        )
        if str(meta.get("version") or meta["modifiedTime"]) != item.version:
            raise ValueError("Drive document changed during synchronization")
        return data
    result = http.get(DISK + "/download", params={"path": item.locator}).raise_for_status().json()
    href = result["href"]
    if urlsplit(href).scheme != "https":
        raise ValueError("Expected an HTTPS download URL")
    data = bounded_get(public, href)  # signed download URL, no OAuth header
    if len(item.version) == 64 and hashlib.sha256(data).hexdigest() != item.version.lower():
        raise ValueError("Yandex document changed during synchronization")
    return data


def synchronize(api, source_url, folder, kind, http, public):
    inv = api.get(source_url).raise_for_status().json()
    if inv["kind"] != kind:
        raise ValueError("Source type mismatch")
    if kind == "local":
        root = Path(folder).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Select a directory")
        identity = str(root)
    elif kind == "google":
        root = (
            http.get(
                DRIVE + "/" + quote(folder, safe=""),
                params={
                    "fields": "id,mimeType,trashed,capabilities(canListChildren)",
                    "supportsAllDrives": "true",
                },
            )
            .raise_for_status()
            .json()
        )
        if (
            root["mimeType"] != "application/vnd.google-apps.folder"
            or root["trashed"]
            or not root.get("capabilities", {}).get("canListChildren", True)
        ):
            raise ValueError("Selected Drive folder unavailable")
        identity = folder = root["id"]
    else:
        root = http.get(DISK, params={"path": folder, "fields": "type,resource_id"}).raise_for_status().json()
        if root["type"] != "dir" or not root.get("resource_id"):
            raise ValueError("Selected Disk folder has no stable identity")
        identity = root["resource_id"]
    binding = hashlib.sha256((kind + ":" + identity).encode()).hexdigest()
    api.post(source_url + "/bind", json={"binding": binding}).raise_for_status()
    listing = {
        "local": lambda: local_items(folder),
        "google": lambda: google_items(http, folder),
        "yandex": lambda: yandex_items(http, folder),
    }[kind]
    before = {row["key"]: row for row in inv["files"]}
    generation = inv["generation"]
    seen = set()
    changed = 0
    for item in listing():
        if item.key in seen:
            raise ValueError("Duplicate source identity")
        seen.add(item.key)
        row = before.get(item.key)
        if row and (item.path, item.version) == (row["path"], row["version"]):
            continue
        data = download(kind, item, http, public)
        reply = api.put(
            source_url + "/file",
            data={"generation": generation, "key": item.key, "path": item.path, "version": item.version},
            files={"file": ("document", data)},
        )
        generation = reply.raise_for_status().json()["generation"]
        changed += 1
    removed = sorted(before.keys() - seen)
    for i in range(0, len(removed), 5000):
        reply = api.post(
            source_url + "/prune", json={"generation": generation, "removed": removed[i : i + 5000]}
        )
        generation = reply.raise_for_status().json()["generation"]
    return {"updated": changed, "removed": len(removed), "files": len(seen)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=("local", "google", "yandex"))
    p.add_argument("folder", help="Local path, Drive folder ID, or Yandex Disk folder path")
    p.add_argument("--base", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--watch", type=int, default=0, help="Repeat every N seconds")
    a = p.parse_args()
    token = os.environ["RAG_TOKEN"]
    if a.watch < 0:
        p.error("--watch must be nonnegative")
    header, auth = {}, None
    if a.kind == "google" and os.environ.get("GOOGLE_AUTHORIZED_USER_FILE"):
        auth = GoogleOAuth(
            json.loads(Path(os.environ["GOOGLE_AUTHORIZED_USER_FILE"]).read_text(encoding="utf-8"))
        )
    elif a.kind == "google":
        header = {"Authorization": "Bearer " + os.environ["GOOGLE_ACCESS_TOKEN"]}
    if a.kind == "yandex":
        header = {"Authorization": "OAuth " + os.environ["YANDEX_DISK_TOKEN"]}
    with (
        httpx.Client(base_url=a.api, headers={"Authorization": "Bearer " + token}, timeout=180) as api,
        httpx.Client(headers=header, auth=auth, timeout=60) as http,
        httpx.Client(timeout=60) as public,
    ):
        while True:
            try:
                print(
                    synchronize(
                        api, f"/api/v1/bases/{a.base}/sources/{a.source}", a.folder, a.kind, http, public
                    ),
                    flush=True,
                )
            except (httpx.HTTPError, ValueError, OSError, KeyError) as exc:
                status = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                )
                print(
                    f"Synchronization interrupted ({status}). Check access, source and file limits.",
                    flush=True,
                )
                if not a.watch:
                    raise SystemExit(1) from None
            if not a.watch:
                return
            time.sleep(a.watch)


if __name__ == "__main__":
    main()
