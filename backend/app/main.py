import logging
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.agent.gemini_client import (
    GeminiNotConfiguredError,
    GeminiServiceError,
    GeminiTimeoutError,
    analyze_task,
)
from app.api.chess import router as chess_router
from app.api.events import get_default_event_bus, router as events_router
from app.api.extension import router as extension_router
from app.api.tasks import default_task_manager, router as tasks_router
from app.config import Settings, get_settings
from app.db import DatabaseManager, TaskRepository
from app.schemas.common import (
    EchoRequest,
    EchoResponse,
    HealthResponse,
    TaskAnalysisRequest,
    TaskAnalysisResponse,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        db = DatabaseManager(
            settings.database_url,
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
        )
        default_task_manager.attach_event_bus(get_default_event_bus())
        if db.is_configured:
            try:
                await db.start()
                if db.session_factory is not None:
                    repo = TaskRepository(db.session_factory)
                    recovery = await repo.recover_on_startup()
                    app.state.db = db
                    app.state.task_repo = repo
                    default_task_manager.attach_repository(repo)
                    loaded = await default_task_manager.load_persisted_tasks()
                    logger.info("Startup recovery complete: %s (loaded_tasks=%d)", recovery, loaded)
            except Exception as exc:
                logger.warning("Database initialization skipped/failed: %s", exc)
        yield
        if db.is_configured:
            await db.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="Local backend for DEEPDIVE AI browser agent.",
        lifespan=_lifespan,
    )

    # Explicit CORS allowlist (never "*" in production or for local agents)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": "validation_error",
                "detail": "Request payload failed schema validation.",
                "fields": [
                    {"loc": list(err.get("loc", [])), "msg": err.get("msg", "")}
                    for err in exc.errors()
                ],
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": "internal_server_error",
                "detail": "An unexpected error occurred on the server.",
            },
        )

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    async def health(cfg: Settings = Depends(get_settings)) -> HealthResponse:
        provider_key = (cfg.llm_provider or "gemini").strip().lower()
        if provider_key == "groq":
            active_provider = "Groq"
            active_model = cfg.groq_model
            provider_configured = cfg.groq_configured
        elif provider_key == "gemini":
            active_provider = "Gemini"
            active_model = cfg.gemini_model
            provider_configured = cfg.gemini_configured
        else:
            active_provider = provider_key or "Unknown"
            active_model = ""
            provider_configured = False
        return HealthResponse(
            service=cfg.app_name,
            version=cfg.app_version,
            llm_provider=provider_key,
            active_provider=active_provider,
            active_model=active_model,
            provider_configured=provider_configured,
            gemini_configured=cfg.gemini_configured,
            gemini_model=cfg.gemini_model,
            groq_configured=cfg.groq_configured,
            groq_model=cfg.groq_model,
        )

    @app.post("/api/echo", response_model=EchoResponse, tags=["system"])
    async def echo(payload: EchoRequest) -> EchoResponse:
        cleaned = payload.message.strip()
        if not cleaned:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Message must contain non-whitespace characters.",
            )
        return EchoResponse(received=cleaned, length=len(cleaned))

    @app.post("/api/ai/analyze", response_model=TaskAnalysisResponse, tags=["ai"])
    async def ai_analyze(
        payload: TaskAnalysisRequest,
        cfg: Settings = Depends(get_settings),
    ) -> TaskAnalysisResponse:
        try:
            return await analyze_task(payload.objective.strip(), cfg)
        except GeminiNotConfiguredError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
        except GeminiTimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=str(exc),
            ) from exc
        except GeminiServiceError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

    app.include_router(tasks_router)
    app.include_router(extension_router)
    app.include_router(chess_router)
    app.include_router(events_router)

    return app


app = create_app()
