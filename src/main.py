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

origins = [
    "https://wisefood.gr",
    "http://localhost:3000",
    "https://dev.wisefood.gr"
]

# Configuration context
class Config:
    def __init__(self):
        self.settings = {}

    def setup(self):
        # Read environment variables and store them in the settings dictionary
        self.settings["HOST"] = os.getenv("HOST", "127.0.0.1")
        self.settings["PORT"] = int(os.getenv("PORT", 8000))
        self.settings["DEBUG"] = os.getenv("DEBUG", "true").lower() == "true"
        self.settings["CONTEXT_PATH"] = os.getenv("CONTEXT_PATH", "")
        self.settings["APP_EXT_DOMAIN"] = os.getenv("APP_EXT_DOMAIN", "http://wisefood.gr")
        self.settings["ELASTIC_HOST"] = os.getenv(
            "ELASTIC_HOST", "http://elasticsearch:9200"
        )
        self.settings["ES_DIM"] = int(os.getenv("ES_DIM", 384))
        self.settings["EMBEDDING_MODEL"] = os.getenv(
            "EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"
        )
        self.settings["MINIO_ENDPOINT"] = os.getenv(
            "MINIO_ENDPOINT", "http://minio:9000"
        )
        self.settings["MINIO_ROOT"] = os.getenv("MINIO_ROOT", "root")
        self.settings["MINIO_ROOT_PASSWORD"] = os.getenv(
            "MINIO_ROOT_PASSWORD", "minioadmin"
        )
        self.settings["MINIO_EXT_URL_CONSOLE"] = os.getenv(
            "MINIO_EXT_URL_CONSOLE", "https://s3.wisefood.gr/console"
        )
        self.settings["MINIO_EXT_URL_API"] = os.getenv(
            "MINIO_EXT_URL_API", "https://s3.wisefood.gr"
        )
        self.settings["MINIO_BUCKET"] = os.getenv("MINIO_BUCKET", "catalog")
        self.settings["MINIO_PRESIGNED_URL_EXPIRY_SECONDS"] = int(
            os.getenv("MINIO_PRESIGNED_URL_EXPIRY_SECONDS", 3600)
        )
        self.settings["KEYCLOAK_URL"] = os.getenv(
            "KEYCLOAK_URL", "http://keycloak:8080"
        )
        self.settings["KEYCLOAK_EXT_URL"] = os.getenv(
            "KEYCLOAK_EXT_URL", "https://auth.wisefood.gr"
        )
        self.settings["KEYCLOAK_ISSUER_URL"] = os.getenv(
            "KEYCLOAK_ISSUER_URL", "https://auth.wisefood.gr/realms/master"
        )
        self.settings["KEYCLOAK_REALM"] = os.getenv("KEYCLOAK_REALM", "master")
        self.settings["KEYCLOAK_CLIENT_ID"] = os.getenv(
            "KEYCLOAK_CLIENT_ID", "wisefood-api"
        )
        self.settings["KEYCLOAK_CLIENT_SECRET"] = os.getenv(
            "KEYCLOAK_CLIENT_SECRET", "secret"
        )
        # Platform services that may log in through POST /system/mtm. Each one
        # must still prove its own client secret to Keycloak first.
        self.settings["MTM_TRUSTED_CLIENTS"] = [
            client.strip()
            for client in os.getenv(
                "MTM_TRUSTED_CLIENTS", "foodchat,foodscholar,recipewrangler,wisefood-api"
            ).split(",")
            if client.strip()
        ]
        self.settings["CACHE_ENABLED"] = (
            os.getenv("CACHE_ENABLED", "false").lower() == "true"
        )
        self.settings["REDIS_HOST"] = os.getenv("REDIS_HOST", "redis")
        self.settings["REDIS_PORT"] = int(os.getenv("REDIS_PORT", 6379))
        # Allow separating cache vs queue keyspaces if desired
        self.settings["REDIS_DB"] = int(os.getenv("REDIS_DB", 1))
        self.settings["REDIS_QUEUE_DB"] = int(os.getenv("REDIS_QUEUE_DB", 2))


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
)

# Cap request bodies before FastAPI reads them (see body_limit.py). Added
# before CORS, so CORS wraps it and a 413 still carries CORS headers.
from body_limit import BodySizeLimitMiddleware  # noqa: E402

api.add_middleware(BodySizeLimitMiddleware)

api.add_middleware(
    CORSMiddleware,
    allow_origins=origins,            # list of allowed origins (or ["*"] for any origin)
    allow_credentials=True,           # set True if you send cookies / Authorization headers
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],              # or list specific headers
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
