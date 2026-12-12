"""Workspace API; the service remains the only writer."""

from time import perf_counter
from typing import Annotated, Literal

from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import workspace as ws
from .metrics import search_event


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Extract(Input):
    limit: int = Field(default=8, ge=1, le=100)


class MemorySearch(Input):
    project: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=500)
    mode: Literal["hybrid", "lexical"] = "hybrid"
    limit: int = Field(default=10, ge=1, le=30)
    exclude_ids: list[Annotated[str, Field(pattern=r"^[a-f0-9]{24}$")]] = Field(
        default_factory=list, max_length=200
    )


class Card(Input):
    record_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    position: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=4000)
    kind: Literal["decision", "hypothesis", "preference", "status", "task", "note"]


class Review(Input):
    expected_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    status: Literal["candidate", "confirmed", "rejected", "open", "done", "cancelled"]
    note: str = Field(default="", max_length=2000)


class Relation(Input):
    source_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    target_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    kind: Literal["supports", "supersedes", "resolves", "arose_from"]
    source_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    target_version: str = Field(pattern=r"^[a-f0-9]{64}$")


class Alias(Input):
    project_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    alias: str = Field(min_length=1, max_length=200)
    merge_existing: bool = False


def register(app, service):
    settings = service.settings

    @app.exception_handler(ws.WorkspaceError)
    async def workspace_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    def mutate(action, *args, **kwargs):
        try:
            with service.writing():
                return action(settings, *args, **kwargs)
        except RuntimeError as exc:
            if "выполняется" in str(exc) or "занят" in str(exc) or "изменяет память" in str(exc):
                raise HTTPException(409, "Память занята. Повторите после текущей операции") from None
            raise

    @app.get("/api/workspace/progress")
    def progress():
        return ws.progress(settings)

    @app.get("/api/workspace")
    def cards(
        project: str = "",
        kind: str = "",
        status: str = "",
        q: str = Query("", max_length=500),
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0),
        include_stale: bool = False,
    ):
        return ws.list_cards(settings, project, kind, status, q, limit, offset, include_stale)

    @app.get("/api/workspace/context")
    def context(
        project: str = Query(min_length=1, max_length=200),
        max_chars: int = Query(12000, ge=1000, le=50000),
        include_candidates: bool = False,
    ):
        return ws.context(settings, project, max_chars, include_candidates)

    @app.get("/api/workspace/week")
    def week(project: str = "", start: str | None = None):
        return ws.week(settings, project, start)

    @app.get("/api/workspace/projects")
    def projects():
        return ws.projects(settings)

    @app.post("/api/workspace/search-memory")
    def search_memory(body: MemorySearch):
        if not body.project.strip() or not body.question.strip():
            raise HTTPException(422, "Проверьте проект и поисковый запрос")
        start = perf_counter()
        result = None
        try:
            result = ws.memory_search(settings, service.search, **body.model_dump())
            return result
        finally:
            search_event(
                settings,
                "api-memory",
                body.mode,
                start,
                success=result is not None,
                found=(result or {}).get("found", 0),
                shown=len((result or {}).get("results", [])),
            )

    @app.get("/api/workspace/cards/{card_id}")
    def card(card_id: str):
        return ws.get_card(settings, card_id)

    @app.post("/api/workspace/extract", status_code=202)
    def extract(body: Extract):
        settings.check_storage()
        if not service.submit("knowledge", limit=body.limit):
            raise HTTPException(409, "Другая задача уже выполняется")
        return {"accepted": True, "kind": "knowledge"}

    @app.post("/api/workspace/cards")
    def create(body: Card):
        return mutate(ws.create_card, **body.model_dump())

    @app.post("/api/workspace/cards/{card_id}/review")
    def review(card_id: str, body: Review):
        return mutate(ws.review, card_id, **body.model_dump())

    @app.post("/api/workspace/relations")
    def relation(body: Relation):
        return mutate(ws.relate, **body.model_dump())

    @app.post("/api/workspace/projects/aliases")
    def alias(body: Alias):
        return mutate(ws.add_alias, body.project_id, body.alias, body.merge_existing)
