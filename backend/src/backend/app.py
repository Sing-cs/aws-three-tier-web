"""FastAPI application factory, routes, middleware, and exception handlers."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .db import build_engine
from .models import Todo
from .schemas import HealthOut, LivenessOut, TodoCreate, TodoOut, TodoUpdate
from .secrets import CredentialError, SecretsManagerCredentialProvider

logger = logging.getLogger("backend.app")


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("botocore").setLevel(logging.WARNING)
    logging.getLogger("boto3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


_configure_logging()


def _resolve_request_id(value: str | None) -> str:
    if value and len(value) <= 64 and all(0x20 <= ord(ch) <= 0x7E for ch in value):
        return value
    return uuid4().hex


@asynccontextmanager
async def lifespan(app: FastAPI):
    database_url = getattr(app.state, "database_url", None)
    provider = getattr(app.state, "credential_provider", None)
    settings = getattr(app.state, "settings", None)

    if database_url is not None:
        engine = build_engine(database_url=database_url)
    elif provider is not None:
        engine = build_engine(credential_provider=provider)
    else:
        if settings is None:
            settings = Settings.from_env()
        if settings.db_secret_arn:
            provider = SecretsManagerCredentialProvider(settings=settings)
            engine = build_engine(credential_provider=provider)
            try:
                provider.get_credentials()
            except CredentialError as exc:
                logger.warning("credential pre-warm failed: %s", exc)
        elif settings.database_url:
            engine = build_engine(database_url=settings.database_url)
        else:
            raise RuntimeError("Neither DB_SECRET_ARN nor DATABASE_URL is configured")

    app.state.engine = engine
    app.state.session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    try:
        yield
    finally:
        engine.dispose()


def create_app(
    database_url: str | None = None,
    credential_provider: object | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    app = FastAPI(title="Todos API", lifespan=lifespan)
    app.state.database_url = database_url
    app.state.credential_provider = credential_provider
    app.state.settings = settings

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request.state.request_id = _resolve_request_id(
            request.headers.get("X-Request-ID")
        )
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers={"X-Request-ID": getattr(request.state, "request_id", uuid4().hex)},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(exc.errors())},
            headers={"X-Request-ID": getattr(request.state, "request_id", uuid4().hex)},
        )

    @app.exception_handler(OperationalError)
    async def operational_error_handler(request: Request, exc: OperationalError):
        rid = getattr(request.state, "request_id", None)
        logger.error("OperationalError (request_id=%s): %s", rid, exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "Service unavailable"},
            headers={"X-Request-ID": rid or uuid4().hex},
        )

    @app.exception_handler(CredentialError)
    async def credential_error_handler(request: Request, exc: CredentialError):
        rid = getattr(request.state, "request_id", None)
        logger.error("CredentialError (request_id=%s): %s", rid, exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "Service unavailable"},
            headers={"X-Request-ID": rid or uuid4().hex},
        )

    @app.get("/healthz", response_model=LivenessOut)
    def healthz() -> LivenessOut:
        return LivenessOut(status="ok")

    @app.get("/health", response_model=LivenessOut)
    def health() -> LivenessOut:
        return LivenessOut(status="ok")

    @app.get("/api/health", response_model=HealthOut)
    def api_health(request: Request):
        try:
            with request.app.state.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            logger.exception(
                "health check failed (request_id=%s)",
                getattr(request.state, "request_id", None),
            )
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return HealthOut(status="ok", db="connected")

    @app.get("/api/todos", response_model=list[TodoOut])
    def list_todos(request: Request):
        factory = request.app.state.session_factory
        with factory() as session:
            todos = session.scalars(
                select(Todo).order_by(Todo.created_at.desc(), Todo.id.desc())
            ).all()
            return [TodoOut.model_validate(todo) for todo in todos]

    @app.post("/api/todos", response_model=TodoOut, status_code=201)
    def create_todo(payload: TodoCreate, request: Request):
        factory = request.app.state.session_factory
        with factory() as session:
            todo = Todo(title=payload.title)
            session.add(todo)
            session.commit()
            session.refresh(todo)
            return TodoOut.model_validate(todo)

    @app.patch("/api/todos/{todo_id}", response_model=TodoOut)
    def update_todo(todo_id: int, payload: TodoUpdate, request: Request):
        factory = request.app.state.session_factory
        with factory() as session:
            todo = session.get(Todo, todo_id)
            if todo is None:
                raise HTTPException(status_code=404, detail="Todo not found")
            todo.completed = payload.completed
            session.commit()
            session.refresh(todo)
            return TodoOut.model_validate(todo)

    @app.delete("/api/todos/{todo_id}", status_code=204)
    def delete_todo(todo_id: int, request: Request) -> Response:
        factory = request.app.state.session_factory
        with factory() as session:
            todo = session.get(Todo, todo_id)
            if todo is None:
                raise HTTPException(status_code=404, detail="Todo not found")
            session.delete(todo)
            session.commit()
        return Response(status_code=204)

    return app


app = create_app()
