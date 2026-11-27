"""客户端离线包下载：把 perf-viewer-import 最小离线包按固定 URL 提供。"""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Response

from .. import config

router = APIRouter(prefix="/api/client-package", tags=["client-package"])

DEFAULT_PACKAGE_NAME = "perf-viewer-import-offline"


def package_root() -> Path:
    """包目录：可用 PERF_VIEWER_CLIENT_PACKAGE_DIR 覆盖，默认 dist/perf-viewer-import-offline。"""
    value = os.environ.get("PERF_VIEWER_CLIENT_PACKAGE_DIR")
    if value:
        return Path(value).expanduser()
    return config.BASE_DIR / "dist" / DEFAULT_PACKAGE_NAME


def _files(root: Path) -> list[Path]:
    return sorted(
        path for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )


def _build(root: Path) -> tuple[bytes, list[dict]]:
    if not root.is_dir():
        raise HTTPException(503, f"客户端离线包目录不存在: {root}")
    files = _files(root)
    if not files:
        raise HTTPException(503, f"客户端离线包目录为空: {root}")
    buffer = io.BytesIO()
    entries: list[dict] = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            data = path.read_bytes()
            info = zipfile.ZipInfo(f"{root.name}/{path.relative_to(root).as_posix()}",
                                   date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (path.stat().st_mode & 0xFFFF) << 16
            zf.writestr(info, data)
            entries.append({
                "path": path.relative_to(root).as_posix(),
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    return buffer.getvalue(), entries


@router.get("")
def api_client_package():
    root = package_root()
    data, entries = _build(root)
    return {
        "name": root.name,
        "file_count": len(entries),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "files": entries,
        "download": "/api/client-package/download",
        "download_filename": f"{root.name}.zip",
    }


@router.get("/download")
def api_client_package_download():
    root = package_root()
    data, _ = _build(root)
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{root.name}.zip"',
            "X-Checksum-SHA256": hashlib.sha256(data).hexdigest(),
            "Cache-Control": "no-cache",
        },
    )