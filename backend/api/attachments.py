"""Attachment transport only: no investigation creation, analysis or model calls."""
from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from backend.api.investigation import _raise_public_error
from backend.api.investigation_creation import _raise_public_error as _raise_creation_error
from backend.investigation_creation.errors import InvestigationCreationError
from backend.investigation_creation.principal import Principal
from backend.reporting.media import snapshot_media_response
from backend.uploaded_media import UploadedMediaError
from backend.uploaded_media.validation import VIDEO_MAX_BYTES


class _UploadRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def limited(request: Request):
            if request.method != "POST":
                return await handler(request)
            maximum = VIDEO_MAX_BYTES + 64 * 1024
            content_length = request.headers.get("content-length", "")
            if content_length.isdecimal() and int(content_length) > maximum:
                raise HTTPException(413, "文件超过上传大小限制。")
            received = 0
            exceeded = False
            parsing = True

            async def receive():
                nonlocal received, exceeded
                message = await request.receive()
                if message["type"] == "http.disconnect" and parsing:
                    # MultiPartException makes Starlette close already spooled files.
                    raise MultiPartException("上传已中断。")
                received += len(message.get("body", b""))
                if received > maximum:
                    exceeded = True
                    raise MultiPartException("文件超过上传大小限制。")
                return message

            bounded = Request(request.scope, receive)
            try:
                async with bounded.form(max_files=1, max_fields=0):
                    parsing = False
                    return await handler(bounded)
            except StarletteHTTPException:
                if exceeded:
                    raise HTTPException(413, "文件超过上传大小限制。") from None
                raise

        return limited


def create_attachment_router(service, principal_provider) -> APIRouter:
    router = APIRouter(tags=["investigation-attachments"], route_class=_UploadRoute)

    def store_for(session_id: str, principal: Principal):
        try:
            session = service.get_session(session_id, principal=principal)
            if session.status != "active":
                raise HTTPException(409, "会话已关闭。")
            return service.tool_service.application_service.attachments
        except InvestigationCreationError as exc:
            _raise_creation_error(exc)
        except Exception as exc:
            _raise_public_error(exc)

    def fail(exc: UploadedMediaError):
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from exc

    @router.post("/api/investigation-workspaces/{session_id}/attachments")
    async def upload(session_id: str, request: Request, file: UploadFile = File(...),
                     idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=200),
                     principal: Principal = Depends(principal_provider)):
        store = store_for(session_id, principal)
        receiving = None
        try:
            receiving = asyncio.create_task(store.receive(file, principal=principal.id, session_id=session_id,
                idempotency_key=idempotency_key, before_publish=lambda: store_for(session_id, principal)))
            while not receiving.done():
                await asyncio.wait({receiving}, timeout=0.1)
                if not receiving.done() and await request.is_disconnected():
                    raise HTTPException(400, "上传已中断。")
            record = receiving.result()
            return {"attachment": store.public(record)}
        except UploadedMediaError as exc:
            fail(exc)
        finally:
            if receiving is not None and not receiving.done():
                receiving.cancel()
                with suppress(asyncio.CancelledError):
                    await receiving
            await file.close()

    @router.get("/api/investigation-workspaces/{session_id}/attachments")
    def listing(session_id: str, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                principal: Principal = Depends(principal_provider)):
        return store_for(session_id, principal).list(principal=principal.id, session_id=session_id, limit=limit, offset=offset)

    @router.get("/api/investigation-workspaces/{session_id}/attachments/{attachment_id}")
    def preview(session_id: str, attachment_id: str, request: Request,
                principal: Principal = Depends(principal_provider)):
        store = store_for(session_id, principal)
        try:
            record = store.resolve([attachment_id], principal=principal.id, session_id=session_id)[0]
            response = snapshot_media_response(store.get_path(attachment_id, principal=principal.id, session_id=session_id),
                                               request.headers.get("range"))
            response.headers["content-type"] = record["content_type"]
            response.headers["x-content-type-options"] = "nosniff"
            response.headers["cache-control"] = "private, no-store"
            return response
        except UploadedMediaError as exc:
            fail(exc)

    return router
