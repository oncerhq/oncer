"""A deliberately plain "legacy CRM": a login, a form, a search page and a JSON API.

It has no idempotency support and accepts duplicates, like the systems Oncer is for.
Faults (see faults.py) make saves slow, lost or failed after they were committed.
"""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from apps.demo_crm.faults import Faults, FaultState
from apps.demo_crm.storage import Storage

SESSION_COOKIE = "session"
# A "dropped" response: the server holds the request until the client gives up.
HOLD_SECONDS = 3600.0
_TEMPLATES = Jinja2Templates(directory=Path(__file__).with_name("templates"))


@dataclass(frozen=True)
class Settings:
    """Where the CRM keeps its data, its one demo login, and its starting faults."""

    db_path: Path
    username: str = "demo"
    password: str = "demo"
    faults: Faults = field(default_factory=Faults)

    @classmethod
    def from_env(cls) -> "Settings":
        """Read DEMO_CRM_DB, DEMO_CRM_USER, DEMO_CRM_PASSWORD and DEMO_CRM_FAULTS."""
        return cls(
            db_path=Path(os.environ.get("DEMO_CRM_DB", "demo_crm.db")),
            username=os.environ.get("DEMO_CRM_USER", "demo"),
            password=os.environ.get("DEMO_CRM_PASSWORD", "demo"),
            faults=Faults.from_text(os.environ.get("DEMO_CRM_FAULTS", "")),
        )


class OpportunityIn(BaseModel):
    """A new opportunity, as the form or the API sends it."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    email: str
    phone: str = ""
    notes: str = ""

    @field_validator("email")
    @classmethod
    def _looks_like_email(cls, email: str) -> str:
        if "@" not in email:
            raise ValueError("not an email address")
        return email


class OpportunityOut(BaseModel):
    """An opportunity as the API returns it."""

    id: int
    name: str
    email: str


class DuplicateError(Exception):
    """An opportunity with this email exists and duplicates are being refused."""


class ErrorAfterCommit(Exception):
    """The save went through, but the CRM answers with an error anyway."""


def create_app(settings: Settings) -> FastAPI:
    """Build the demo CRM."""
    storage = Storage(settings.db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        storage.close()

    app = FastAPI(title="Demo CRM", lifespan=lifespan)
    faults = FaultState(settings.faults)
    sessions: set[str] = set()

    def logged_in(request: Request) -> bool:
        return request.cookies.get(SESSION_COOKIE) in sessions

    def to_login(request: Request) -> RedirectResponse:
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    def faults_for_save(request: Request) -> Faults:
        live = faults.take_for_save()
        return _with_query_overrides(live, request)

    async def save(opportunity: OpportunityIn, active: Faults) -> int:
        if active.reject_duplicates and storage.email_taken(opportunity.email):
            raise DuplicateError
        if active.drop_before_save:
            await asyncio.sleep(HOLD_SECONDS)
        saved_id = storage.create(
            opportunity.name, opportunity.email, opportunity.phone, opportunity.notes
        )
        if active.drop_response:
            await asyncio.sleep(HOLD_SECONDS)
        if active.slow_save:
            await asyncio.sleep(active.slow_save)
        if active.error_after_commit:
            raise ErrorAfterCommit
        return saved_id

    def visible_delay(request: Request) -> float:
        return _with_query_overrides(faults.current(), request).visibility_delay

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request, next: str = "/opportunities") -> Response:
        return _TEMPLATES.TemplateResponse(request, "login.html", {"next": next})

    @app.post("/login", response_class=HTMLResponse)
    async def login(
        request: Request,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        next: Annotated[str, Form()] = "/opportunities",
    ) -> Response:
        if (username, password) != (settings.username, settings.password):
            return _TEMPLATES.TemplateResponse(
                request,
                "login.html",
                {"next": next, "error": "Wrong user or password."},
                status_code=401,
            )
        token = secrets.token_urlsafe(16)
        sessions.add(token)
        # Only local paths, so the login form can't redirect anywhere else.
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(SESSION_COOKIE, token, httponly=True)
        return response

    @app.get("/opportunities/new", response_class=HTMLResponse)
    async def new_form(request: Request) -> Response:
        if not logged_in(request):
            return to_login(request)
        return _TEMPLATES.TemplateResponse(
            request, "new.html", {"query": request.url.query}
        )

    @app.post("/opportunities/new", response_class=HTMLResponse)
    async def submit_form(
        request: Request,
        name: Annotated[str, Form()] = "",
        email: Annotated[str, Form()] = "",
        phone: Annotated[str, Form()] = "",
        notes: Annotated[str, Form()] = "",
    ) -> Response:
        if not logged_in(request):
            return to_login(request)
        page = {"query": request.url.query}
        try:
            opportunity = OpportunityIn(
                name=name, email=email, phone=phone, notes=notes
            )
        except ValidationError:
            return _TEMPLATES.TemplateResponse(
                request,
                "new.html",
                {**page, "error": "Enter a name and a valid email."},
                status_code=422,
            )
        try:
            saved_id = await save(opportunity, faults_for_save(request))
        except DuplicateError:
            return _TEMPLATES.TemplateResponse(
                request,
                "new.html",
                {**page, "error": "An opportunity with this email already exists."},
                status_code=409,
            )
        except ErrorAfterCommit:
            return HTMLResponse("Internal error", status_code=500)
        return _TEMPLATES.TemplateResponse(
            request, "new.html", {**page, "saved_id": saved_id}
        )

    @app.get("/opportunities", response_class=HTMLResponse)
    async def search_page(request: Request, email: str = "") -> Response:
        if not logged_in(request):
            return to_login(request)
        results = storage.search(email, visible_delay(request)) if email else []
        return _TEMPLATES.TemplateResponse(
            request, "search.html", {"email": email, "results": results}
        )

    @app.post("/api/opportunities", status_code=201)
    async def api_create(
        request: Request, opportunity: OpportunityIn
    ) -> OpportunityOut:
        try:
            saved_id = await save(opportunity, faults_for_save(request))
        except DuplicateError:
            raise HTTPException(409, "an opportunity with this email exists") from None
        except ErrorAfterCommit:
            raise HTTPException(500, "internal error") from None
        return OpportunityOut(
            id=saved_id, name=opportunity.name, email=opportunity.email
        )

    @app.get("/api/opportunities")
    async def api_search(
        request: Request, email: Annotated[str, Query(min_length=1)]
    ) -> list[OpportunityOut]:
        return [
            OpportunityOut(id=found.id, name=found.name, email=found.email)
            for found in storage.search(email, visible_delay(request))
        ]

    @app.post("/_admin/reset")
    async def reset() -> JSONResponse:
        storage.reset()
        faults.set(Faults())
        return JSONResponse({"reset": True})

    @app.get("/_admin/faults")
    async def get_faults() -> Faults:
        return faults.current()

    @app.post("/_admin/faults")
    async def set_faults(new: Faults) -> Faults:
        faults.set(new)
        return new

    return app


def _with_query_overrides(faults: Faults, request: Request) -> Faults:
    """`faults`, with any fault named in the request's query string replacing it."""
    from_query = Faults.parse(request.query_params.multi_items())
    overrides = {
        name: getattr(from_query, name) for name in from_query.model_fields_set
    }
    return faults.model_copy(update=overrides)
