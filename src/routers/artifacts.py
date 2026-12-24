from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Request, Depends, UploadFile, Form, File, Query, Body
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from routers.generic import render
from schemas import (
    ArtifactActivationSchema,
    ArtifactCreationSchema,
    ArtifactUpdateSchema,
)
from exceptions import DataError
from entities.artifacts import ARTIFACT
from artifact_versioning import SOURCE_UPLOAD, FileBody, parse_optional_bool
from auth import auth
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/artifacts", tags=["Artifact Management Operations"])

MAX_FILE_SIZE = 1_073_741_824
CURATORS = ("admin", "expert")
# Writes are checked with Keycloak as well as locally (as the other routers'
# writes are, through kutils.current_user), so a revoked session cannot upload,
# activate or purge until its token expires.
CURATOR_WRITE = auth(CURATORS, mode="both")
CURATOR_READ = auth(CURATORS)
# History pages through ES from+size, which stops at the index's result window.
MAX_HISTORY_WINDOW = 10_000
DOWNLOAD_CHUNK = 64 * 1024


def _content_disposition(filename: str) -> str:
    """
    attachment header that survives any file name.

    Starlette encodes headers as Latin-1, so a Greek title used to fail the
    whole download with a 500. RFC 6266: an ASCII fallback plus the exact name
    percent-encoded in `filename*`.
    """
    fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in filename
    ).strip() or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def _optional_bool(value: Optional[str], name: str) -> Optional[bool]:
    try:
        return parse_optional_bool(value)
    except ValueError:
        raise DataError(f"{name} must be true or false.")


async def _read_upload(file: UploadFile) -> FileBody:
    """
    The upload as a stream, never as one bytes object: the multipart parser
    has already spooled the part to a temporary file, which is hashed in 1 MiB
    chunks (off the event loop), rewound, and handed to MinIO as is.
    """
    try:
        body = await run_in_threadpool(FileBody.from_file, file.file, max_size=MAX_FILE_SIZE)
    except ValueError:
        raise DataError("File size exceeds maximum allowed size of 1GB")
    if body.size == 0:
        raise DataError("File is empty")
    return body


def _stream_and_release(response):
    """Stream a MinIO object and give its connection back to the pool."""
    try:
        if hasattr(response, "stream"):
            yield from response.stream(DOWNLOAD_CHUNK)
        else:  # pragma: no cover - minio responses always stream()
            while True:
                chunk = response.read(DOWNLOAD_CHUNK)
                if not chunk:
                    break
                yield chunk
    finally:
        for closer in ("close", "release_conn"):
            try:
                getattr(response, closer)()
            except Exception:
                pass


@router.get(
    "/{id}",
    summary="Get artifact details",
    description="Retrieve details of a specific artifact by its ID.",
)
@render()
def api_get_artifact(request: Request, id: str, viewer: dict = Depends(auth())):
    return ARTIFACT.get(id, viewer=viewer)


@router.get(
    "/{id}/download",
    summary="Download artifact",
    description=(
        "Download the file of an artifact: its active version, or `version=n`. "
        "Non-active versions are served to admins and experts only. The response "
        "names the version served in `X-Artifact-Version` and its checksum in "
        "`X-Artifact-Sha256` / `ETag`."
    ),
)
def api_download_artifact(
    request: Request,
    id: str,
    version: Optional[int] = Query(None, ge=1, description="Version to download (default: active)"),
    viewer: dict = Depends(auth()),
):
    response_obj, filename, content_type, meta = ARTIFACT.download_with_meta(
        id, viewer=viewer, version=version
    )

    headers = {"Content-Disposition": _content_disposition(filename)}
    if meta.get("version") is not None:
        headers["X-Artifact-Version"] = str(meta["version"])
    if meta.get("sha256"):
        headers["X-Artifact-Sha256"] = meta["sha256"]
        headers["ETag"] = f'"{meta["sha256"]}"'
    return StreamingResponse(
        _stream_and_release(response_obj), media_type=content_type, headers=headers
    )


@router.post(
    "",
    summary="Create a new artifact",
    description="Create a new artifact in the system using the provided data.",
)
@render()
def api_create_artifact(
    request: Request,
    a: ArtifactCreationSchema,
    principal: dict = Depends(CURATOR_WRITE),
):
    return ARTIFACT.create_entity(a.model_dump(mode="json"), principal)


@router.get(
    "/{id}/presign",
    summary="Get presigned artifact URL",
    description=(
        "Generate a temporary presigned download URL for the artifact's active "
        "version, or `version=n` (admins and experts only for non-active versions)."
    ),
)
@render()
def api_presign_artifact(
    request: Request,
    id: str,
    version: Optional[int] = Query(None, ge=1, description="Version to presign (default: active)"),
    viewer: dict = Depends(auth()),
):
    return ARTIFACT.presign(id, viewer=viewer, version=version)


@router.post(
    "/upload",
    summary="Upload a file and create an artifact",
    description=(
        "Upload a file and create an artifact whose version 1 is that file. "
        "With `artifact_id`, upload a new version of that artifact instead "
        "(it becomes active automatically on draft parents; on reviewed or "
        "active parents it is staged for an admin to activate — pass "
        "`activate=true|false` to choose). Maximum file size is 1GB."
    ),
)
@render()
async def api_upload_artifact(
    request: Request,
    file: UploadFile = File(...),
    parent_urn: str = Form(...),
    title: str = Form(None),
    description: str = Form(None),
    language: str = Form(None),
    artifact_id: str = Form(None),
    change_note: str = Form(None),
    activate: str = Form(None),
    principal: dict = Depends(CURATOR_WRITE),
):
    """
    Upload a file and create an artifact (or a new version of one).

    Max file size: 1GB
    """
    file_content = await _read_upload(file)

    if artifact_id:
        result = await run_in_threadpool(
            ARTIFACT.upload_version,
            artifact_id,
            filename=file.filename,
            content_type=file.content_type,
            file_content=file_content,
            principal=principal,
            change_note=change_note,
            activate=_optional_bool(activate, "activate"),
            expected_parent_urn=parent_urn,
        )
        # Same shape as a fresh upload: the artifact.
        return result["artifact"]

    return await run_in_threadpool(
        ARTIFACT.upload,
        file=file,
        file_content=file_content,
        parent_urn=parent_urn,
        title=title,
        description=description,
        language=language,
        creator=principal,
        change_note=change_note,
    )


@router.patch(
    "/{id}",
    summary="Update artifact details",
    description=(
        "Update an artifact's title, description or language. Never creates a "
        "file version (upload one for that); the change is recorded in history."
    ),
)
@render()
def api_patch_artifact(
    request: Request,
    id: str,
    a: ArtifactUpdateSchema,
    principal: dict = Depends(CURATOR_WRITE),
):
    return ARTIFACT.update_metadata(
        id, a.model_dump(mode="json", exclude_unset=True), principal
    )


@router.delete(
    "/{id}",
    summary="Delete an artifact",
    description=(
        "Soft-delete an artifact: it disappears from its parent, its files and "
        "history are kept. `purge=true` (admin) also removes every stored file."
    ),
)
@render()
def api_delete_artifact(
    request: Request,
    id: str,
    purge: bool = Query(False, description="Also remove every stored file (admin only)"),
    principal: dict = Depends(CURATOR_WRITE),
):
    return ARTIFACT.delete_entity(id, actor=principal, purge=purge)


# --------------------------------------------------------------------------- #
# Versions and history
# --------------------------------------------------------------------------- #


@router.post(
    "/{id}/versions",
    summary="Upload a new version of an artifact",
    description=(
        "Store a new immutable version of the artifact's file with its provenance. "
        "It becomes active automatically when the parent is a draft; on reviewed or "
        "active parents it is staged (an admin activates it), and on a published "
        "guide it is staged until the guide is unpublished. `activate=true|false` "
        "overrides within what the caller may do."
    ),
)
@render()
async def api_upload_artifact_version(
    request: Request,
    id: str,
    file: UploadFile = File(...),
    change_note: str = Form(None),
    source: str = Form(SOURCE_UPLOAD),
    source_url: str = Form(None),
    derived_from_version: Optional[int] = Form(None, ge=1),
    derived_from_source: str = Form(None),
    activate: str = Form(None),
    principal: dict = Depends(CURATOR_WRITE),
):
    file_content = await _read_upload(file)
    return await run_in_threadpool(
        ARTIFACT.upload_version,
        id,
        filename=file.filename,
        content_type=file.content_type,
        file_content=file_content,
        principal=principal,
        change_note=change_note,
        source=source or SOURCE_UPLOAD,
        source_url=source_url,
        derived_from_version=derived_from_version,
        derived_from_source=derived_from_source,
        activate=_optional_bool(activate, "activate"),
    )


@router.get(
    "/{id}/versions",
    summary="List an artifact's versions",
    description="Every version with its provenance, oldest first, including deleted and purged ones.",
)
@render()
def api_list_artifact_versions(
    request: Request, id: str, principal: dict = Depends(CURATOR_READ)
):
    return ARTIFACT.list_versions(id, viewer=principal)


@router.get(
    "/{id}/versions/{version}",
    summary="Get one version of an artifact",
)
@render()
def api_get_artifact_version(
    request: Request, id: str, version: int, principal: dict = Depends(CURATOR_READ)
):
    return ARTIFACT.get_version(id, version, viewer=principal)


@router.post(
    "/{id}/versions/{version}/activate",
    summary="Make a version the active one",
    description=(
        "Promote or roll back. Admin or expert on draft parents; admin only on "
        "reviewed or active parents; refused on a published guide (unpublish it "
        "first). Returns what the change means for derived data (passages, "
        "guideline page refs)."
    ),
)
@render()
def api_activate_artifact_version(
    request: Request,
    id: str,
    version: int,
    body: Optional[ArtifactActivationSchema] = Body(None),
    principal: dict = Depends(CURATOR_WRITE),
):
    return ARTIFACT.activate_version(
        id, version, principal, note=body.note if body else None
    )


@router.delete(
    "/{id}/versions/{version}",
    summary="Delete a version",
    description=(
        "Soft-delete a version that is not active (its file is kept). "
        "`purge=true` (admin) also removes the file."
    ),
)
@render()
def api_delete_artifact_version(
    request: Request,
    id: str,
    version: int,
    purge: bool = Query(False, description="Also remove the stored file (admin only)"),
    principal: dict = Depends(CURATOR_WRITE),
):
    return ARTIFACT.delete_version(id, version, principal, purge=purge)


@router.get(
    "/{id}/history",
    summary="An artifact's history",
    description="Every change to the artifact, newest first; readable after deletion.",
)
@render()
def api_artifact_history(
    request: Request,
    id: str,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0, le=MAX_HISTORY_WINDOW),
    principal: dict = Depends(CURATOR_READ),
):
    if offset + limit > MAX_HISTORY_WINDOW:
        raise DataError(
            f"offset + limit must not exceed {MAX_HISTORY_WINDOW}; got {offset + limit}."
        )
    return ARTIFACT.history(id, viewer=principal, limit=limit, offset=offset)


@router.get(
    "/{id}/derived",
    summary="Derived data against the active version",
    description=(
        "Textbook passages and guideline page references of this artifact, and "
        "how many were cut from a version other than the active one."
    ),
)
@render()
def api_artifact_derived(
    request: Request, id: str, principal: dict = Depends(CURATOR_READ)
):
    return ARTIFACT.derived_status(id, viewer=principal)
