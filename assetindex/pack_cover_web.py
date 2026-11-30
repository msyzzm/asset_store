"""Routes for covers of archive packs that came with none (see assetindex/pack_covers.py):
list them, then send a picture for one as the raw body of a PUT."""

import sqlite3
from collections.abc import Callable

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from assetindex import pack_covers
from assetindex.config import Settings
from assetindex.db import connect
from assetindex.upload_web import mover_busy

MAX_LIMIT = 500


def add_pack_cover_routes(app: FastAPI, settings: Settings, get_conn: Callable, page_request: Callable) -> None:
    def root_or_422(root: str) -> str:
        root = root or next(iter(settings.roots), "")
        if root not in settings.roots:
            raise HTTPException(422, "没有这个根目录")
        return root

    @app.get("/api/agent/uncovered")
    def api_uncovered(
        root: str = Query("", max_length=100),
        engine: str = Query("", max_length=20),  # "daz", "unity", "unreal": only that engine's packs
        limit: int = Query(100, ge=1, le=MAX_LIMIT),
        offset: int = Query(0, ge=0),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        """Archive packs with no cover: no picture beside them and none inside."""
        root = root_or_422(root)
        found = pack_covers.uncovered(conn, root, engine)
        return {"total": len(found), "root": root, "packs": found[offset:offset + limit]}

    @app.put("/api/packs/cover", dependencies=[Depends(page_request)])
    async def api_cover(
        request: Request,
        path: str = Query(..., min_length=1, max_length=4000),  # the archive's path under the root
        root: str = Query("", max_length=100),
    ) -> dict:
        """Save the body (a JPEG, PNG or WebP picture) beside the archive as its cover."""
        root = root_or_422(root)
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > pack_covers.MAX_COVER_BYTES:
                raise HTTPException(413, f"图片太大：最多 {pack_covers.MAX_COVER_BYTES >> 20} MB")
        if mover_busy(settings.data_dir):
            raise HTTPException(409, "整理正在移动文件：等它结束再放封面")
        conn = await run_in_threadpool(connect, settings.db_path, False)
        try:
            cover = await run_in_threadpool(
                pack_covers.save_cover, conn, root, settings.roots[root], path, bytes(data))
        except LookupError as err:
            raise HTTPException(404, str(err)) from None
        except ValueError as err:
            raise HTTPException(422, str(err)) from None
        except pack_covers.Refused as err:
            raise HTTPException(409, str(err)) from None
        finally:
            conn.close()
        return {"root": root, "path": path, "cover": cover}

    @app.put("/api/packs/product-id", dependencies=[Depends(page_request)])
    def api_product_id(
        path: str = Query(..., min_length=1, max_length=4000),  # the pack's path under the root
        product_id: str = Query(..., min_length=1, max_length=40),  # RH24032201, RT58588, IM00019009-01, DAZ_3D_84628
        root: str = Query("", max_length=100),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        """Note a pack's product id, so the pack is found by it (a pack renamed before ids were kept)."""
        root = root_or_422(root)
        try:
            stored = pack_covers.set_product_id(conn, root, path, product_id)
        except LookupError as err:
            raise HTTPException(404, str(err)) from None
        except ValueError as err:
            raise HTTPException(422, str(err)) from None
        return {"root": root, "path": path, "product_id": stored}

    @app.delete("/api/packs/cover", dependencies=[Depends(page_request)])
    def api_take_back(
        path: str = Query(..., min_length=1, max_length=4000),  # the archive's path under the root
        root: str = Query("", max_length=100),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        """Move the picture of the archive's own name beside it into _待删除 (a wrong cover sent)."""
        root = root_or_422(root)
        if mover_busy(settings.data_dir):
            raise HTTPException(409, "整理正在移动文件：等它结束再撤封面")
        try:
            moved = pack_covers.take_back(conn, root, settings.roots[root], path)
        except LookupError as err:
            raise HTTPException(404, str(err)) from None
        except pack_covers.Refused as err:
            raise HTTPException(409, str(err)) from None
        return {"root": root, "path": path, "moved_to": moved}
