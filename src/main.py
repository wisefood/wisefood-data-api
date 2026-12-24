import os
import threading
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from routers.generic import install_error_handler
import uvicorn
import logsys
import obs_context
import wf_telemetry
from workers.embedding_worker import EmbeddingWorker

from app_config import Config, docs_routes

# Configure application settings
config = Config()
config.setup()

# Configure logging
logsys.configure()
# Every log line carries the correlation id of the request that caused it.
obs_context.install_log_filter()
# Report catalog searches back to the gateway. No-op unless
# ANALYTICS_ENABLED and an ingest secret are both set.
wf_telemetry.TELEMETRY.start(app="catalog")


_worker_stop_event = threading.Event()
_embedding_worker = EmbeddingWorker()


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker_thread = threading.Thread(
        target=_embedding_worker.run_forever,
        kwargs={"sleep_when_idle": 1, "stop_event": _worker_stop_event},
        daemon=True,
        name="embedding-worker",
    )
    worker_thread.start()
    # Tells the artifact-versions migration that this code is serving.
    from deployment_marker import start_heartbeat
    from backend.elastic import ELASTIC_CLIENT

    start_heartbeat(lambda: ELASTIC_CLIENT.client, _worker_stop_event)
    try:
        yield
    finally:
        _worker_stop_event.set()


# create FastAPI app
api = FastAPI(
    title="WiseFood Data API",
    version="0.0.1",
    root_path=config.settings["CONTEXT_PATH"],
    servers=[{"url": config.settings["CONTEXT_PATH"]}],
    lifespan=lifespan,
    **docs_routes(config.settings),
)

# Cap request bodies before FastAPI reads them (see body_limit.py). Added
# before CORS, so CORS wraps it and a 413 still carries CORS headers.
from body_limit import BodySizeLimitMiddleware  # noqa: E402

api.add_middleware(BodySizeLimitMiddleware)

api.add_middleware(
    CORSMiddleware,
    # CORS_ORIGINS; the production UI is same-origin and needs none. A
    # developer origin (http://localhost:3000) is set by that developer's
    # environment, not shipped as a default.
    allow_origins=list(config.settings["CORS_ORIGINS"]),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    # The artifact download names the version it served and its checksum.
    expose_headers=[
        "Content-Length",
        "X-Request-Id",
        "Content-Disposition",
        "ETag",
        "X-Artifact-Version",
        "X-Artifact-Sha256",
    ],
)

# Adopt the caller's X-Request-Id (or mint one). Added last, so it sits
# outermost and the id exists before any other layer can log.
api.add_middleware(obs_context.RequestContextMiddleware)

# Initiliaze exception handlers
install_error_handler(api)

# import routers
from routers import (
    articles,
    artifacts,
    core,
    fctables,
    guides,
    guidelines,
    organizations,
    rcollections,
    textbook_passages,
    textbooks,
)


# api.include_router(recipes.router)
api.include_router(guides.router)
api.include_router(guidelines.router)
api.include_router(textbooks.router)
api.include_router(textbook_passages.router)
api.include_router(organizations.router)
api.include_router(articles.router)
api.include_router(fctables.router)
api.include_router(artifacts.router)
api.include_router(rcollections.router)
api.include_router(core.router)

if __name__ == "__main__":
    # Run Uvicorn programmatically using the configuration
    uvicorn.run(
        "main:api",
        host=config.settings["HOST"],
        port=config.settings["PORT"],
        reload=config.settings["DEBUG"],
        reload_dirs=["/app"]
    )
