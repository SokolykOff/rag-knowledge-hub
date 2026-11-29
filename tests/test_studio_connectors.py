import hashlib

import httpx
import pytest

from scripts.sync_source import (
    GoogleOAuth,
    Item,
    download,
    google_items,
    local_items,
    synchronize,
    yandex_items,
)


def mock(fn, headers=None, auth=None):
    return httpx.Client(
        base_url="https://hub.test", transport=httpx.MockTransport(fn), headers=headers, auth=auth
    )


def ok(data):
    return httpx.Response(200, json=data)


def test_local_paths_and_symlink(tmp_path):
    (tmp_path / "manual").mkdir()
    (tmp_path / "manual" / "guide.md").write_text("Guide")
    (tmp_path / "copy.md").symlink_to(tmp_path / "manual" / "guide.md")
    (tmp_path / "private.env").write_text("skip")
    items = list(local_items(tmp_path))
    assert [i.path for i in items] == ["manual/guide.md"]
    (tmp_path / "manual" / "guide.md").write_text("changed")
    with pytest.raises(ValueError, match="changed"):
        download("local", items[0], None, None)


def test_google_pages_exports_and_changed_revision():
    def handle(req):
        q = req.url.params
        if req.url.path.endswith("/export"):
            assert q["mimeType"] == "text/plain"
            return httpx.Response(200, content=b"hello")
        if req.url.path.endswith("/doc"):
            return ok({"version": "2"})
        if "'child'" in q["q"]:
            return ok(
                {
                    "files": [
                        {
                            "id": "doc",
                            "name": "Policy",
                            "mimeType": "application/vnd.google-apps.document",
                            "version": "2",
                        }
                    ]
                }
            )
        if "pageToken" in q:
            return ok({"files": []})
        return ok(
            {
                "files": [{"id": "child", "name": "Docs", "mimeType": "application/vnd.google-apps.folder"}],
                "nextPageToken": "2",
            }
        )

    with mock(handle) as http:
        items = list(google_items(http, "root"))
        assert [(i.key, i.path) for i in items] == [("doc", "Docs/Policy.txt")]
        assert download("google", items[0], http, None) == b"hello"
        with pytest.raises(ValueError, match="changed"):
            download("google", Item("doc", "Policy.txt", "1", "doc", "text/plain"), http, None)


def test_yandex_pages_and_separate_signed_download():
    data = b"product manual"

    def api(req):
        assert req.headers["authorization"] == "OAuth test"
        if req.url.path.endswith("/download"):
            return ok({"href": "https://download.test/signed"})
        if req.url.params["path"] == "disk:/Docs/Nested":
            entries = [
                {
                    "name": "Guide.pdf",
                    "path": "disk:/Docs/Nested/Guide.pdf",
                    "resource_id": "g",
                    "type": "file",
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            ]
            return ok({"_embedded": {"total": 1, "items": entries}})
        offset = req.url.params["offset"]
        item = (
            {"type": "dir", "name": "Nested", "path": "disk:/Docs/Nested"}
            if offset == "0"
            else {"type": "file", "name": "skip.jpg", "path": "disk:/Docs/skip.jpg"}
        )
        return ok({"_embedded": {"total": 2, "items": [item]}})

    def signed(req):
        assert "authorization" not in req.headers
        return httpx.Response(200, content=data)

    with mock(api, {"Authorization": "OAuth test"}) as http, mock(signed) as public:
        items = list(yandex_items(http, "disk:/Docs"))
        assert [i.path for i in items] == ["Nested/Guide.pdf"]
        assert download("yandex", items[0], http, public) == data


@pytest.mark.parametrize("fail", ["permission", "listing", "download"])
def test_incomplete_cloud_sync_never_prunes(fail):
    writes = []

    def hub(req):
        writes.append(req.url.path)
        if req.url.path.endswith("/bind"):
            return ok({"bound": True})
        return ok(
            {"generation": 8, "kind": "google", "files": [{"key": "old", "path": "old.md", "version": "1"}]}
        )

    def drive(req):
        if req.url.path.endswith("/root"):
            if fail == "permission":
                return httpx.Response(403)
            return ok({"id": "folder-1", "mimeType": "application/vnd.google-apps.folder", "trashed": False})
        if req.url.path.endswith("/a"):
            return httpx.Response(503)
        return ok(
            {
                "incompleteSearch": fail == "listing",
                "files": [{"id": "a", "name": "new.md", "version": "9", "mimeType": "text/plain"}],
            }
        )

    with mock(hub) as api, mock(drive) as http, pytest.raises((ValueError, httpx.HTTPError)):
        synchronize(api, "/src", "root", "google", http, None)
    assert writes == (["/src"] if fail == "permission" else ["/src", "/src/bind"])


def test_google_authorized_user_refresh_is_scoped_to_oauth_host():
    hosts = []

    def respond(req):
        hosts.append(req.url.host)
        if req.url.host == "oauth2.googleapis.com":
            assert b"refresh_token=refresh" in req.content
            return ok({"access_token": "access", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer access" and b"refresh" not in req.content
        return ok({"files": []})

    creds = dict(client_id="id", client_secret="secret", refresh_token="refresh")
    with mock(respond, auth=GoogleOAuth(creds)) as http:
        assert list(google_items(http, "root")) == list(google_items(http, "root")) == []
    assert hosts == ["oauth2.googleapis.com", "www.googleapis.com", "www.googleapis.com"]


def test_yandex_sync_writes_changed_and_prunes_only_missing():
    requests = []

    def hub(req):
        requests.append((req.method, req.url.path))
        if req.method == "GET":
            return ok(
                {
                    "kind": "yandex",
                    "generation": 12,
                    "files": [
                        {"key": "obsolete", "path": "x.txt", "version": "1"},
                        {"key": "keep", "path": "keep.md", "version": "2"},
                    ],
                }
            )
        if req.url.path.endswith("/file"):
            assert b"new manual" in req.content
            return ok({"generation": 13})
        if req.url.path.endswith("/prune"):
            import json

            assert json.loads(req.content) == {"generation": 13, "removed": ["obsolete"]}
            return ok({"generation": 14})
        return ok({"bound": True})

    def cloud(req):
        if "fields" in req.url.params:
            return ok({"type": "dir", "resource_id": "account:folder-id"})
        if req.url.path.endswith("/download"):
            return ok({"href": "https://signed.test/data"})
        return ok(
            {
                "_embedded": {
                    "total": 2,
                    "items": [
                        {
                            "type": "file",
                            "path": "/a",
                            "name": "new.md",
                            "resource_id": "new",
                            "modified": "1",
                        },
                        {
                            "type": "file",
                            "path": "/b",
                            "name": "keep.md",
                            "resource_id": "keep",
                            "modified": "2",
                        },
                    ],
                }
            }
        )

    with (
        mock(hub) as api,
        mock(cloud) as http,
        mock(lambda r: httpx.Response(200, content=b"new manual")) as public,
    ):
        assert synchronize(api, "/src", "disk:/root", "yandex", http, public) == {
            "updated": 1,
            "removed": 1,
            "files": 2,
        }
    assert requests == [("GET", "/src"), ("POST", "/src/bind"), ("PUT", "/src/file"), ("POST", "/src/prune")]
