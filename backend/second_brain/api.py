from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Literal

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .metrics import search_event
from .service import Service
from .settings import Settings
from .store import connection, get_state, now, put_state


class ImportRequest(BaseModel):
    source: Literal[
        "all",
        "codex",
        "claude",
        "kimi",
        "opencode",
        "cursor",
        "obsidian",
        "inbox",
        "github",
        "gitlab",
        "gmail",
        "yandex_mail",
        "calendar",
    ] = "all"


class ConnectionRequest(BaseModel):
    login: str
    password: SecretStr


class ExportRequest(BaseModel):
    push: bool = False


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project: str = Field(min_length=1, max_length=200)


class RecordScopeRequest(ProjectRequest):
    expected_revision: str = Field(default="", pattern=r"^([a-f0-9]{64})?$")


class SummaryRequest(RecordScopeRequest):
    mode: Literal["quotes", "local"] = "quotes"


class AnswerRequest(ProjectRequest):
    question: str = Field(min_length=1, max_length=500)
    mode: Literal["quotes", "local"] = "quotes"


def create_app(settings=None, service=None, scheduling=True):
    from .generation import PROVIDER_TITLES, Provider

    settings = settings or Settings.load()
    service = service or Service(settings)
    provider = Provider.model_validate(settings.generation)
    status_read = None

    @asynccontextmanager
    async def lifespan(app):
        if scheduling:
            threading.Thread(target=service.scheduler, daemon=True).start()
        yield
        service.stop.set()

    app = FastAPI(title="Second Brain", version="0.4.3", lifespan=lifespan)
    app.state.service = service
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse({"detail": "Проверьте параметры запроса"}, status_code=422)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if request.headers.get("x-second-brain") != "local" or (
                origin
                and origin
                not in (
                    "http://127.0.0.1:8765",
                    "http://localhost:8765",
                    "http://127.0.0.1:5173",
                    "http://localhost:5173",
                    str(request.base_url).rstrip("/"),
                )
            ):
                return JSONResponse({"detail": "Запрос разрешён только из локального приложения"}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RuntimeError)
    async def storage_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.get("/api/storage")
    def storage_status():
        settings.check_storage()
        return settings.storage_status()

    async def read_status():
        nonlocal status_read
        try:
            return await run_in_threadpool(service.status)
        finally:
            status_read = None

    @app.get("/api/status")
    async def status():
        nonlocal status_read
        if status_read is None:
            status_read = asyncio.create_task(read_status())
        return {
            **await asyncio.shield(status_read),
            "generation_provider": {
                "name": PROVIDER_TITLES[provider.kind],
                "external": provider.external,
                "enabled": provider.kind != "none" and (not provider.external or bool(provider.share_sources)),
            },
        }

    @app.get("/api/sources")
    def sources():
        from .sources import source_status

        return {"sources": source_status(settings)}

    @app.get("/api/backups")
    def backups():
        from .backups import backup_status

        return backup_status(settings)

    @app.put("/api/connections/{source}")
    def connect_mail(source: Literal["gmail", "yandex_mail", "calendar"], body: ConnectionRequest):
        from .credentials import save_mail_connection

        try:
            save_mail_connection(settings, source, body.login.strip(), body.password.get_secret_value())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        with connection(settings) as conn:
            previous = get_state(conn, "source:" + source, {})
            put_state(
                conn,
                "source:" + source,
                {"status": "ready", "at": now(), "last_success": previous.get("last_success")},
            )
        return {"saved": True, "queued": service.submit("import", source=source)}

    @app.get("/api/records")
    def records(limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0), source: str = ""):
        with connection(settings) as conn:
            where, params = (" WHERE source=?", [source]) if source else ("", [])
            rows = conn.execute(
                "SELECT r.*,COALESCE(m.kind,'conversation') AS kind FROM records r LEFT JOIN record_metadata m ON m.record_id=r.id"
                + where
                + " ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            count = conn.execute("SELECT count(*) FROM records" + where, params).fetchone()[0]
        return {"records": [dict(r) for r in rows], "total": count}

    @app.get("/api/records/{rid}")
    def record(
        rid: str, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200), revision: str = ""
    ):
        with connection(settings) as conn:
            row = conn.execute(
                "SELECT r.*,COALESCE(m.kind,'conversation') AS kind FROM records r LEFT JOIN record_metadata m ON m.record_id=r.id WHERE r.id=?",
                (rid,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Запись не найдена")
            if revision:
                if not re.fullmatch(r"[a-f0-9]{64}", revision):
                    raise HTTPException(422, "Неверная ревизия")
                path = settings.data_dir / "archive" / row["source"] / row["id"] / (revision + ".json")
                if not path.is_file():
                    raise HTTPException(404, "Версия источника не найдена")
                original = json.loads(path.read_text())
                messages = [
                    {**m, "record_id": rid, "position": i}
                    for i, m in enumerate(original["messages"])
                    if offset <= i < offset + limit
                ]
                end = offset + len(messages)
                return {
                    **dict(row),
                    "title": original["title"],
                    "project": original.get("project", ""),
                    "revision": revision,
                    "message_count": len(original["messages"]),
                    "historical": revision != row["revision"],
                    "messages": messages,
                    "next_offset": end if end < len(original["messages"]) else None,
                }
            messages = conn.execute(
                "SELECT * FROM messages WHERE record_id=? AND position>=? ORDER BY position LIMIT ?",
                (rid, offset, limit),
            ).fetchall()
        end = offset + len(messages)
        return {
            **dict(row),
            "messages": [dict(m) for m in messages],
            "next_offset": end if end < row["message_count"] else None,
        }

    @app.get("/api/graph")
    def graph(
        limit: int = Query(3000, ge=1, le=10000),
        offset: int = Query(0, ge=0),
        project: str = Query("", max_length=200),
        source: str = Query("", max_length=40),
        q: str = Query("", max_length=200),
        similarity: bool = False,
        min_similarity: float = Query(0.85, ge=0.6, le=1),
        record_id: str = Query("", pattern=r"^([a-f0-9]{24})?$"),
    ):
        from .graph import explore

        return explore(
            settings, service.search, limit, offset, project, source, q, similarity, min_similarity, record_id
        )

    @app.get("/api/graph/preview")
    def graph_preview():
        from .graph import explore

        return explore(settings, service.search, preview=True)

    from .answers import LocalGenerator, answer, summarize

    generator = LocalGenerator(provider=provider)
    extractor = LocalGenerator(cards=True, provider=provider)

    @app.post("/api/records/{record_id}/knowledge")
    def suggest_knowledge(record_id: str, body: RecordScopeRequest):
        if not re.fullmatch(r"[a-f0-9]{24}", record_id):
            raise HTTPException(422, "Неверный идентификатор записи")
        return service.semantic_candidates(extractor, record_id, body.project, body.expected_revision)

    @app.post("/api/answers")
    def memory_answer(body: AnswerRequest):
        return answer(settings, service.search, generator, body.question, body.project, body.mode)

    @app.post("/api/records/{record_id}/summary")
    def record_summary(record_id: str, body: SummaryRequest):
        if not re.fullmatch(r"[a-f0-9]{24}", record_id):
            raise HTTPException(422, "Неверный идентификатор записи")
        result = summarize(settings, generator, record_id, body.project, body.mode, body.expected_revision)
        if result is None:
            raise HTTPException(404, "Запись не найдена в выбранном проекте")
        return result

    @app.get("/api/search")
    def search(
        q: str = Query(min_length=1, max_length=500),
        source: str = "",
        project: str = "",
        mode: Literal["hybrid", "lexical"] = "hybrid",
        rerank: bool = False,
    ):
        start = perf_counter()
        result = None
        try:
            result = service.search.search(q, source, project, mode, rerank=rerank)
            return result
        finally:
            count = len((result or {}).get("results", []))
            search_event(
                settings,
                "api-search",
                mode,
                start,
                found=(result or {}).get("found_records", count),
                shown=count,
                success=result is not None,
            )

    def submit(kind, **args):
        settings.check_storage()
        if not service.submit(kind, **args):
            raise HTTPException(409, "Другая задача уже выполняется")
        return {"accepted": True, "kind": kind}

    @app.post("/api/imports", status_code=202)
    def start_import(body: ImportRequest):
        return submit("import", source=body.source)

    @app.post("/api/index", status_code=202)
    def start_index():
        return submit("index")

    @app.post("/api/exports", status_code=202)
    def start_export(body: ExportRequest):
        return submit("export", push=body.push)

    @app.post("/api/backups", status_code=202)
    def create_backup():
        return submit("backup")

    @app.post("/api/uploads", status_code=201)
    async def upload(file: UploadFile = File()):
        extension = Path(file.filename or "").suffix.lower()
        if extension not in (".json", ".zip"):
            raise HTTPException(415, "Поддерживаются JSON и ZIP экспорта чатов")
        settings.check_storage()
        root = settings.data_dir / "inbox"
        root.mkdir(parents=True, exist_ok=True)
        dest = root / (uuid.uuid4().hex + extension)
        temporary = dest.with_suffix(".upload")
        size = 0
        try:
            with temporary.open("wb") as out:
                while block := await file.read(1024 * 1024):
                    size += len(block)
                    if size > 50 * 1024 * 1024:
                        raise HTTPException(413, "Файл больше 50 МиБ")
                    out.write(block)
            temporary.replace(dest)
        finally:
            temporary.unlink(missing_ok=True)
        return {"stored": True, "bytes": size}

    from .workspace_api import register

    register(app, service)

    static = Path(__file__).resolve().parents[2] / "web/dist"
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="web")
    return app
