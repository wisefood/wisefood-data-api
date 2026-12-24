from typing import Any, Dict, Optional

from fastapi import APIRouter, Request, Depends
from routers.generic import render
from auth import auth, optional_auth, has_any_role
from schemas import LoginSchema, MTMSchema
import kutils
from exceptions import AuthorizationError, NotFoundError
from backend.minio import MINIO

router = APIRouter(prefix="/api/v1/system", tags=["System Operations"])

# Headers the ingress controller sets on every request it forwards (and that
# overwrite whatever a client sends). A request carrying one came through the
# public ingress; platform services call http://data-catalog:8000 directly
# and send none of them.
FORWARDED_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-host",
    "x-original-forwarded-for",
    "forwarded",
)


def came_through_ingress(request: Request) -> bool:
    return any(request.headers.get(name) for name in FORWARDED_HEADERS)


def _require_internal(request: Request, route: str) -> None:
    if came_through_ingress(request):
        raise AuthorizationError(
            detail=(
                f"{route} is only available inside the cluster "
                "(http://data-catalog:8000)."
            )
        )


@router.get("/ping")
@render()
def ping(request: Request):
    return "pong"


@router.get("/info")
@render()
def info(request: Request):
    from main import config

    info = {
        "service": "WiseFood Data Catalog API",
        "version": "0.0.1",
        "keycloak": config.settings["KEYCLOAK_EXT_URL"],
    }
    # The object-store console address is no longer advertised: it is an
    # admin console. /docs is listed only where it is served.
    if config.settings.get("API_DOCS_ENABLED"):
        info["docs"] = "/docs"
    return info


def public_health(report: Dict[str, Any]) -> Dict[str, Any]:
    """
    What anyone may know: whether each part is up. Nothing else.

    The full report names every bucket, the object-store endpoint, the search
    cluster's name and shard counts, worker internals and raw error strings
    (internal host names and ports) — a map of the back end for whoever asks.
    """
    return {
        "healthy": bool(report.get("healthy")),
        "elasticsearch": {
            "reachable": bool((report.get("elasticsearch") or {}).get("reachable"))
        },
        "redis": {"reachable": bool((report.get("redis") or {}).get("reachable"))},
        "embedding_worker": {
            "alive": bool((report.get("embedding_worker") or {}).get("alive"))
        },
        "storage": {"healthy": bool((report.get("storage") or {}).get("healthy"))},
    }


@router.get(
    "/health",
    summary="Backing-service health",
    description=(
        "Reachability of Elasticsearch, Redis and MinIO. Unlike /ping, this "
        "actually touches each dependency.\n\n"
        "Anyone gets up/down per part. An admin token gets the full report "
        "(cluster state, worker internals, storage details)."
    ),
)
@render()
def health(
    request: Request,
    viewer: Optional[Dict[str, Any]] = Depends(optional_auth()),
):
    report = _health_report()
    if has_any_role(viewer, ("admin",)):
        return report
    return public_health(report)


def _health_report() -> Dict[str, Any]:
    from datetime import datetime

    from backend.elastic import ELASTIC_CLIENT
    from backend.embedding_queue import EMBEDDING_QUEUE
    from workers.embedding_worker import WORKER_STATUS

    elasticsearch = ELASTIC_CLIENT.cluster_state()
    queue_depth = EMBEDDING_QUEUE.depth()

    try:
        storage = MINIO.health_check()
    except Exception as exc:
        storage = {"healthy": False, "error": str(exc)}

    # A dead worker daemon looks exactly like an idle one from the outside —
    # and a dead one leaves every embedding job "queued" forever. The worker
    # stamps each poll; a stale stamp (or none) means it is not consuming.
    last_poll = WORKER_STATUS.get("last_poll_at")
    worker_alive = False
    if last_poll:
        try:
            age = (datetime.now() - datetime.fromisoformat(last_poll)).total_seconds()
            worker_alive = age < 60
        except (TypeError, ValueError):
            worker_alive = False

    return {
        "elasticsearch": elasticsearch,
        # depth() returns None when Redis is unreachable, which is not the same
        # as an empty queue and must not be reported as healthy.
        "redis": {"reachable": queue_depth is not None},
        "embedding_worker": {
            "alive": worker_alive,
            "queue_depth": queue_depth,
            **WORKER_STATUS,
        },
        "storage": storage,
        "healthy": bool(
            elasticsearch.get("reachable")
            and queue_depth is not None
            and storage.get("healthy")
            and worker_alive
        ),
    }


@router.get(
    "/indices",
    dependencies=[Depends(auth(("admin",)))],
    summary="Elasticsearch index state",
    description=(
        "Per-index document counts, size, result window, and any mapping fields "
        "the code defines that the live index is missing. Admin only."
    ),
)
@render()
def index_state(request: Request):
    from backend.elastic import ELASTIC_CLIENT

    indices = ELASTIC_CLIENT.index_state()
    return {
        "cluster": ELASTIC_CLIENT.cluster_state(),
        "indices": indices,
        "drifted": [
            entry["index"] for entry in indices if entry.get("missing_fields")
        ],
    }


@router.get(
    "/embeddings",
    dependencies=[Depends(auth(("admin",)))],
    summary="Embedding coverage and queue state",
    description=(
        "How many documents per index carry a semantic vector, plus the depth of "
        "the embedding job queue.\n\n"
        "`missing` is documents that were never embedded. `stale` is documents "
        "embedded from text that has since been edited — they still count "
        "toward `embedded` and `coverage`, but their vector describes the "
        "previous wording, so `current` (embedded minus stale) is the figure "
        "that says whether semantic retrieval can be trusted. A backfill "
        "processes both. `stale` absent means the measurement could not run, "
        "which is not the same as zero.\n\n"
        "Admin only."
    ),
)
@render()
def embedding_state(request: Request):
    from backend.elastic import ELASTIC_CLIENT
    from backend.embedding_queue import EMBEDDING_QUEUE

    return {
        "queue": {
            "key": EMBEDDING_QUEUE.queue_key,
            "pending": EMBEDDING_QUEUE.depth(),
        },
        "indices": ELASTIC_CLIENT.embedding_state(),
    }


@router.post("/login")
@render()
def login(request: Request, creds: LoginSchema):
    from main import config

    if config.settings.get("LOGIN_INTERNAL_ONLY"):
        _require_internal(request, "Password login")
    return kutils.get_token(username=creds.username, password=creds.password)


@router.post(
    "/mtm",
    summary="Machine-to-machine login (platform services, in-cluster only)",
    description=(
        "A trusted platform service proves its own Keycloak client secret and "
        "gets back a token for its own client. Refused when the request came "
        "through the public ingress (MTM_INTERNAL_ONLY) and absent when "
        "MTM_ENABLED is false."
    ),
)
@render()
def mtm_login(request: Request, creds: MTMSchema):
    from main import config

    if not config.settings.get("MTM_ENABLED", True):
        raise NotFoundError(detail="Not Found")
    if config.settings.get("MTM_INTERNAL_ONLY", True):
        _require_internal(request, "Machine login")
    return kutils.get_client_token(
        client_id=creds.client_id, client_secret=creds.client_secret
    )