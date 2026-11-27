import hashlib
import io
import zipfile

from app.api import downloads


def make_package(tmp_path):
    root = tmp_path / downloads.DEFAULT_PACKAGE_NAME
    (root / "bin").mkdir(parents=True)
    launcher = root / "bin" / "perf-viewer-import"
    launcher.write_text("#!/usr/bin/env bash\n")
    launcher.chmod(0o755)
    (root / "README.md").write_text("hi\n")
    return root


def test_client_package_metadata_and_download(client, tmp_path, monkeypatch):
    root = make_package(tmp_path)
    monkeypatch.setenv("PERF_VIEWER_CLIENT_PACKAGE_DIR", str(root))

    meta = client.get("/api/client-package").json()
    assert meta["name"] == downloads.DEFAULT_PACKAGE_NAME
    assert meta["file_count"] == 2
    assert meta["download"] == "/api/client-package/download"

    resp = client.get("/api/client-package/download")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    digest = hashlib.sha256(resp.content).hexdigest()
    assert resp.headers["x-checksum-sha256"] == digest == meta["sha256"]
    assert meta["download_filename"] in resp.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = set(zf.namelist())
        assert "perf-viewer-import-offline/bin/perf-viewer-import" in names
        assert "perf-viewer-import-offline/README.md" in names
        info = zf.getinfo("perf-viewer-import-offline/bin/perf-viewer-import")
        assert (info.external_attr >> 16) & 0o111


def test_client_package_missing_dir(client, tmp_path, monkeypatch):
    monkeypatch.setenv("PERF_VIEWER_CLIENT_PACKAGE_DIR", str(tmp_path / "nope"))
    assert client.get("/api/client-package").status_code == 503
    assert client.get("/api/client-package/download").status_code == 503