"""
Artifact versioning rules.

An artifact is a file attached to a catalog entity. Every upload of a file is
an immutable, numbered *version* with its own storage object; the artifact
document points at one of them (``active_version``) and mirrors that version's
file fields, so readers that predate versioning keep getting the active file.
Every change is appended to an event log.

This module holds the rules and the document shapes, and deliberately imports
nothing from the backends: ``backend.elastic`` opens a connection at import
time, and the migration script must be able to use the same rules without the
application. See ``docs/artifact-versioning.md`` for the design.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

VERSIONS_INDEX = "artifact_versions"
EVENTS_INDEX = "artifact_events"

# Version lifecycle. `pending` reserves a number before the object is written,
# so two concurrent uploads can never target the same key; `failed` keeps the
# number burned when the write did not happen.
VERSION_PENDING = "pending"
VERSION_AVAILABLE = "available"
VERSION_FAILED = "failed"
VERSION_DELETED = "deleted"
VERSION_PURGED = "purged"
VERSION_STATUSES = (
    VERSION_PENDING,
    VERSION_AVAILABLE,
    VERSION_FAILED,
    VERSION_DELETED,
    VERSION_PURGED,
)

# Where a version's bytes came from.
SOURCE_UPLOAD = "upload"
SOURCE_IMPORT = "import"
SOURCE_URL = "url"
SOURCE_MIGRATION = "migration"
VERSION_SOURCES = (SOURCE_UPLOAD, SOURCE_IMPORT, SOURCE_URL, SOURCE_MIGRATION)
# What a caller may claim when uploading a file. `url` is reserved for
# metadata-only artifacts (no file), `migration` for the backfill.
CALLER_SOURCES = (SOURCE_UPLOAD, SOURCE_IMPORT)

EVENT_CREATED = "created"
EVENT_VERSION_UPLOADED = "version_uploaded"
EVENT_VERSION_ACTIVATED = "version_activated"
EVENT_METADATA_UPDATED = "metadata_updated"
EVENT_VERSION_DELETED = "version_deleted"
EVENT_VERSION_PURGED = "version_purged"
EVENT_ARTIFACT_DELETED = "artifact_deleted"
EVENT_ARTIFACT_PURGED = "artifact_purged"
EVENT_MIGRATION = "migration"
EVENT_TYPES = (
    EVENT_CREATED,
    EVENT_VERSION_UPLOADED,
    EVENT_VERSION_ACTIVATED,
    EVENT_METADATA_UPDATED,
    EVENT_VERSION_DELETED,
    EVENT_VERSION_PURGED,
    EVENT_ARTIFACT_DELETED,
    EVENT_ARTIFACT_PURGED,
    EVENT_MIGRATION,
)

# Artifact document status. Absent means live: documents indexed before the
# field existed must stay visible, so every filter is an exclusion.
ARTIFACT_DELETED = "deleted"
EXCLUDE_DELETED_ARTIFACTS_FILTER = f"NOT status:{ARTIFACT_DELETED}"

# Artifact fields that follow the active version.
ACTIVE_MIRROR_FIELDS = (
    "file_s3_url",
    "file_type",
    "file_size",
    "sha256",
    "content_type",
    "original_filename",
)

# Artifact fields a metadata PATCH may change. None of them creates a version.
METADATA_FIELDS = ("title", "description", "language", "file_type")

PARENT_INDEX_BY_TYPE = {
    "guide": "guides",
    "textbook": "textbooks",
    "article": "articles",
    "fctable": "fctables",
    "rcollection": "rcollections",
    "organization": "organizations",
}

PARENT_DRAFT = "draft"
PARENT_LIVE = "live"
PARENT_PUBLISHED = "published"

ADMIN_ROLE = "admin"
CURATOR_ROLES = frozenset({"admin", "expert"})

# Activation policy labels recorded on events and returned to callers.
POLICY_AUTO = "auto_activated_draft_parent"
POLICY_STAGED_LIVE = "staged_live_parent"
POLICY_STAGED_PUBLISHED = "staged_published_parent"
POLICY_STAGED_REQUESTED = "staged_on_request"
POLICY_EXPLICIT = "activated_on_request"
POLICY_NEW_ARTIFACT = "first_version"

STALE_REASON_VERSION_CHANGED = "artifact_version_changed"

# A version still `pending` this long after its upload began belongs to an
# upload that died between writing the object and recording it; it may then be
# deleted or purged like a failed one.
PENDING_STALE_SECONDS = 30 * 60


def now_iso() -> str:
    """Timestamps follow the rest of the service: naive local ISO strings."""
    return datetime.now().isoformat()


# ---------------------------------------------------------------------------
# Identifiers and storage keys
# ---------------------------------------------------------------------------


def version_doc_id(artifact_id: str, version: int) -> str:
    """Deterministic, so creating it with op_type=create reserves the number."""
    return f"{artifact_id}:v{int(version)}"


def migration_event_id(artifact_id: str) -> str:
    """Deterministic, so a second migration run cannot write a second event."""
    return f"{artifact_id}:migration"


def parent_type_of(parent_urn: str | None) -> Optional[str]:
    if not parent_urn:
        return None
    parts = str(parent_urn).split(":")
    if len(parts) < 3 or parts[0] != "urn":
        return None
    return parts[1] or None


def object_prefix(parent_urn: str | None) -> str:
    """The folder the pre-versioning upload used: `{type}/{slug}` or `artifacts`."""
    parts = str(parent_urn or "").split(":")
    if len(parts) >= 3:
        return f"{parts[1]}/{parts[2]}"
    return "artifacts"


def file_extension(filename: str | None) -> str:
    if not filename:
        return ""
    return Path(filename).suffix.lower()


def version_object_name(
    parent_urn: str, artifact_id: str, version: int, filename: str | None
) -> str:
    """One object per version, never overwritten: the key carries the number."""
    return (
        f"{object_prefix(parent_urn)}/{artifact_id}/v{int(version)}"
        f"{file_extension(filename)}"
    )


def s3_url(bucket: str, object_name: str) -> str:
    return f"s3://{bucket}/{object_name}"


def parse_s3_url(value: str | None) -> Optional[Tuple[str, str]]:
    if not value or not str(value).startswith("s3://"):
        return None
    parts = str(value)[5:].split("/", 1)
    bucket = parts[0].strip()
    key = parts[1].strip() if len(parts) > 1 else ""
    if not bucket or not key:
        return None
    return bucket, key


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FileBody:
    """
    An uploaded file as the entities handle it: a readable stream positioned
    at its start, its size and its sha256, computed once while reading it in
    chunks. Uploads never sit in memory as one bytes object: the router hands
    over the temporary file the multipart parser already spooled to disk.
    """

    CHUNK = 1024 * 1024

    def __init__(self, stream, size: int, sha256: str):
        self.stream = stream
        self.size = int(size)
        self.sha256 = sha256

    @classmethod
    def from_bytes(cls, data: bytes) -> "FileBody":
        import io

        return cls(io.BytesIO(data), len(data), sha256_hex(data))

    @classmethod
    def from_file(cls, fileobj, *, max_size: Optional[int] = None) -> "FileBody":
        """Hash a seekable file in chunks, then rewind it for the upload."""
        fileobj.seek(0)
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = fileobj.read(cls.CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if max_size is not None and size > max_size:
                raise ValueError(f"File exceeds {max_size} bytes.")
            digest.update(chunk)
        fileobj.seek(0)
        return cls(fileobj, size, digest.hexdigest())

    @classmethod
    def of(cls, content) -> "FileBody":
        return content if isinstance(content, FileBody) else cls.from_bytes(content)

    def rewind(self) -> "FileBody":
        self.stream.seek(0)
        return self


def is_pending_stale(version_doc: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """A pending version whose upload began more than PENDING_STALE_SECONDS ago."""
    if version_doc.get("status") != VERSION_PENDING:
        return False
    started = version_doc.get("uploaded_at")
    if not started:
        return True
    try:
        began = datetime.fromisoformat(str(started))
    except ValueError:
        return True
    if now is None:
        now = datetime.now(began.tzinfo)
    return (now - began).total_seconds() > PENDING_STALE_SECONDS


def sha256_stream(chunks: Iterable[bytes]) -> Tuple[str, int]:
    """Hash a stream without holding it: returns (hex digest, byte count)."""
    digest = hashlib.sha256()
    size = 0
    for chunk in chunks:
        if not chunk:
            continue
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


# ---------------------------------------------------------------------------
# Actors and roles
# ---------------------------------------------------------------------------


def actor_fields(principal: Mapping[str, Any] | None) -> Dict[str, Optional[str]]:
    """Who did it, from the verified token: a readable name and the stable sub."""
    if not principal:
        return {"actor": None, "actor_sub": None}
    name = (
        principal.get("preferred_username")
        or principal.get("email")
        or principal.get("sub")
    )
    sub = principal.get("sub")
    return {
        "actor": str(name) if name else None,
        "actor_sub": str(sub) if sub else None,
    }


def roles_of(principal: Mapping[str, Any] | None) -> set[str]:
    """Realm and client roles, lower-cased (same rule as catalog_access)."""
    if not principal:
        return set()
    roles: set[str] = set()
    realm = principal.get("realm_access") or {}
    roles.update(str(role).strip().lower() for role in (realm.get("roles") or []))
    for client in (principal.get("resource_access") or {}).values():
        roles.update(str(role).strip().lower() for role in (client.get("roles") or []))
    return {role for role in roles if role}


def is_curator(principal: Mapping[str, Any] | None) -> bool:
    return bool(roles_of(principal) & CURATOR_ROLES)


def is_admin(principal: Mapping[str, Any] | None) -> bool:
    return ADMIN_ROLE in roles_of(principal)


# ---------------------------------------------------------------------------
# Parent state and the activation policy
# ---------------------------------------------------------------------------


# Parents whose file is checked by an editorial review. Other parents
# (articles, food composition tables, collections, organizations) have a
# `status` that defaults to "active" with no review behind it, so attaching and
# removing their files stays open to curators.
REVIEWED_PARENT_TYPES = frozenset({"guide", "textbook"})


def parent_state(parent_type: Optional[str], parent: Mapping[str, Any] | None) -> str:
    """
    How far a parent is through editorial review, which decides who may change
    the file it serves. Keyed on review state, never on `status` alone:
    `status: active` is a schema default that says nothing about review.

    - published: a verified guide that is active and public — the catalog's
      published guide, which refuses every modification ("unpublish first").
    - live: a verified guide or textbook. Review looked at its file; FoodChat,
      FoodScholar and readers rely on it.
    - draft: anything else, and every parent type without a review workflow.
    """
    if not parent or parent_type not in REVIEWED_PARENT_TYPES:
        return PARENT_DRAFT
    if parent.get("review_status") != "verified":
        return PARENT_DRAFT
    if (
        parent_type == "guide"
        and parent.get("status") == "active"
        and parent.get("visibility") == "public"
    ):
        return PARENT_PUBLISHED
    return PARENT_LIVE


class ActivationRefused(Exception):
    """A rule, not a fault: `kind` is "conflict" (409) or "forbidden" (403)."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


def check_activation_allowed(
    parent_type: Optional[str],
    state: str,
    roles: Iterable[str],
    *,
    action: str = "change the active file of",
    hint: str = "The version is stored; ask an admin to activate it.",
) -> None:
    """
    Raise ActivationRefused unless these roles may change the file a parent
    serves.

    Mirrors the guide rules: a published guide cannot be modified by anyone
    until it is unpublished, and only an admin may put unreviewed content into
    service (ADMIN_ACTIVATION_ROLES in entities/guides.py). A new file is
    unreviewed content. The same check guards every way of changing what a
    parent serves — activating a version, attaching a new artifact, deleting
    one — or an expert could replace a reviewed file in two calls.
    """
    roles = {str(role).lower() for role in roles}
    label = parent_type or "parent"
    if state == PARENT_PUBLISHED:
        raise ActivationRefused(
            "conflict",
            "Published guides cannot be modified. Unpublish the guide first.",
        )
    if state == PARENT_LIVE and ADMIN_ROLE not in roles:
        raise ActivationRefused(
            "forbidden",
            f"Only an admin may {action} a reviewed or active {label}. {hint}".strip(),
        )
    if not roles & CURATOR_ROLES:
        raise ActivationRefused(
            "forbidden", f"Only an admin or an expert may {action} a {label}."
        )


def resolve_upload_activation(
    requested: Optional[bool],
    parent_type: Optional[str],
    state: str,
    roles: Iterable[str],
) -> Tuple[bool, str]:
    """
    Whether an uploaded version becomes active, and why.

    `requested` is tri-state: None follows the parent state (draft activates,
    live and published stage), False always stages, True activates if the
    caller may and raises ActivationRefused otherwise — so nothing is stored
    when the caller asked for something they cannot have.
    """
    if requested is False:
        return False, POLICY_STAGED_REQUESTED
    if requested is True:
        check_activation_allowed(
            parent_type,
            state,
            roles,
            hint="Upload it without activate=true and ask an admin to activate it.",
        )
        return True, POLICY_EXPLICIT
    if state == PARENT_DRAFT:
        return True, POLICY_AUTO
    if state == PARENT_PUBLISHED:
        return False, POLICY_STAGED_PUBLISHED
    return False, POLICY_STAGED_LIVE


def parse_optional_bool(value: Any) -> Optional[bool]:
    """Form fields arrive as strings; empty means "not given"."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text == "":
        return None
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Expected a boolean, got {value!r}.")


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def active_mirror(version_doc: Mapping[str, Any]) -> Dict[str, Any]:
    """The artifact fields that follow its active version."""
    return {field: version_doc.get(field) for field in ACTIVE_MIRROR_FIELDS}


def metadata_changes(
    current: Mapping[str, Any], updates: Mapping[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(before, after) of the metadata fields this update really changes."""
    before: Dict[str, Any] = {}
    after: Dict[str, Any] = {}
    for field, value in updates.items():
        if field not in METADATA_FIELDS:
            continue
        if current.get(field) != value:
            before[field] = current.get(field)
            after[field] = value
    return before, after


def build_version_doc(
    *,
    artifact_id: str,
    parent_urn: str,
    version: int,
    status: str,
    file_s3_url: Optional[str],
    file_type: Optional[str],
    content_type: Optional[str],
    file_size: Optional[int],
    sha256: Optional[str],
    original_filename: Optional[str],
    source: str,
    actor: Mapping[str, Optional[str]],
    uploaded_at: Optional[str] = None,
    source_url: Optional[str] = None,
    change_note: Optional[str] = None,
    derived_from_version: Optional[int] = None,
    derived_from_source: Optional[str] = None,
    identical_to_version: Optional[int] = None,
) -> Dict[str, Any]:
    if status not in VERSION_STATUSES:
        raise ValueError(f"Unknown version status {status!r}")
    if source not in VERSION_SOURCES:
        raise ValueError(f"Unknown version source {source!r}")
    return {
        "id": version_doc_id(artifact_id, version),
        "artifact_id": str(artifact_id),
        "parent_urn": parent_urn,
        "version": int(version),
        "status": status,
        "file_s3_url": file_s3_url,
        "file_type": file_type,
        "content_type": content_type,
        "file_size": file_size,
        "sha256": sha256,
        "original_filename": original_filename,
        "source": source,
        "source_url": source_url,
        "change_note": change_note,
        "derived_from_version": derived_from_version,
        "derived_from_source": derived_from_source,
        "identical_to_version": identical_to_version,
        "uploaded_by": actor.get("actor"),
        "uploaded_by_sub": actor.get("actor_sub"),
        "uploaded_at": uploaded_at or now_iso(),
    }


def build_event(
    *,
    artifact_id: str,
    parent_urn: Optional[str],
    event: str,
    actor: Mapping[str, Optional[str]],
    event_id: str,
    version: Optional[int] = None,
    previous_version: Optional[int] = None,
    before: Optional[Mapping[str, Any]] = None,
    after: Optional[Mapping[str, Any]] = None,
    note: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
    at: Optional[str] = None,
) -> Dict[str, Any]:
    if event not in EVENT_TYPES:
        raise ValueError(f"Unknown artifact event {event!r}")
    return {
        "id": event_id,
        "artifact_id": str(artifact_id),
        "parent_urn": parent_urn,
        "event": event,
        "version": version,
        "previous_version": previous_version,
        "actor": actor.get("actor"),
        "actor_sub": actor.get("actor_sub"),
        "at": at or now_iso(),
        "before": dict(before) if before is not None else None,
        "after": dict(after) if after is not None else None,
        "note": note,
        "details": dict(details) if details is not None else None,
    }


def is_versioned(artifact: Mapping[str, Any]) -> bool:
    return artifact.get("active_version") is not None


def effective_active_version(artifact: Mapping[str, Any]) -> int:
    """A pre-versioning artifact's only file is its version 1."""
    value = artifact.get("active_version")
    return int(value) if value is not None else 1


def legacy_version_one(
    artifact: Mapping[str, Any],
    *,
    sha256: Optional[str] = None,
    file_size: Optional[int] = None,
    content_type: Optional[str] = None,
    actor: Optional[Mapping[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    """
    Version 1 of an artifact uploaded before versioning existed.

    It keeps the existing object key: nothing is copied or moved. The original
    uploader is the artifact's `creator`; the original time its `created_at`.
    An artifact without an S3 object (an external link) gets a version with no
    object, so it has an active version like everything else.
    """
    uploader = actor or {"actor": artifact.get("creator"), "actor_sub": None}
    has_object = parse_s3_url(artifact.get("file_s3_url")) is not None
    return build_version_doc(
        artifact_id=str(artifact["id"]),
        parent_urn=artifact.get("parent_urn"),
        version=1,
        status=VERSION_AVAILABLE,
        file_s3_url=artifact.get("file_s3_url") if has_object else None,
        file_type=artifact.get("file_type"),
        content_type=content_type or artifact.get("content_type"),
        file_size=file_size if file_size is not None else artifact.get("file_size"),
        sha256=sha256 or artifact.get("sha256"),
        original_filename=artifact.get("original_filename"),
        source=SOURCE_MIGRATION,
        source_url=None if has_object else artifact.get("file_url"),
        actor=uploader,
        uploaded_at=artifact.get("created_at"),
    )


# ---------------------------------------------------------------------------
# Migration planning
# ---------------------------------------------------------------------------


def plan_artifact_migration(
    artifact: Mapping[str, Any],
    *,
    existing_v1: Optional[Mapping[str, Any]],
    object_info: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """
    What the backfill must do for one artifact.

    `object_info` is None when the artifact has no S3 object, otherwise
    {"exists": bool, "size": int|None, "sha256": str|None,
    "content_type": str|None}. Returns {"action": "skip"} for an artifact that
    already has an active version, else {"action": "migrate", "version_doc",
    "artifact_update", "warnings"}; `version_doc` is None when a v1 already
    exists (a previous run stopped half-way) and is reused.
    """
    if is_versioned(artifact):
        return {"action": "skip", "reason": "already_versioned"}

    warnings: List[str] = []
    sha = size = ctype = None
    if object_info is not None:
        if object_info.get("exists"):
            sha = object_info.get("sha256")
            size = object_info.get("size")
            ctype = object_info.get("content_type")
            recorded = artifact.get("file_size")
            if recorded is not None and size is not None and int(recorded) != int(size):
                warnings.append(
                    f"size_mismatch: recorded {recorded}, stored object {size}"
                )
        else:
            warnings.append("object_missing")

    version_doc = None
    if existing_v1 is None:
        version_doc = legacy_version_one(
            artifact, sha256=sha, file_size=size, content_type=ctype
        )
        if "object_missing" in warnings:
            # Recorded on the version itself, not only in a run summary.
            version_doc["change_note"] = "Stored object was missing at migration."
        v1 = version_doc
    else:
        v1 = dict(existing_v1)
        if sha and not v1.get("sha256"):
            v1["sha256"] = sha
        if size is not None:
            v1["file_size"] = size
        if ctype and not v1.get("content_type"):
            v1["content_type"] = ctype

    artifact_update = {
        "active_version": 1,
        "latest_version": max(1, int(artifact.get("latest_version") or 0)),
        **active_mirror(v1),
    }
    # Fields the artifact already had keep their value when v1 knows nothing better.
    for field in ("file_type", "file_s3_url"):
        if artifact_update.get(field) is None and artifact.get(field) is not None:
            artifact_update[field] = artifact.get(field)
    return {
        "action": "migrate",
        "version_doc": version_doc,
        "existing_v1_patch": None
        if existing_v1 is None
        else {k: v1[k] for k in ("sha256", "file_size", "content_type")},
        "artifact_update": artifact_update,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Derived data
# ---------------------------------------------------------------------------


def effective_derived_version(value: Any) -> int:
    """Derived records written before versioning came from version 1."""
    return int(value) if value is not None else 1


def passage_is_stale(passage_version: Any, active_version: int) -> bool:
    return effective_derived_version(passage_version) != int(active_version)


def summarize_source_refs(
    guidelines: Iterable[Mapping[str, Any]], artifact_id: str, active_version: int
) -> Dict[str, Any]:
    """Guideline page refs into this artifact, grouped by the version they cite."""
    by_version: Dict[str, int] = {}
    stale_ids: List[str] = []
    total = 0
    for guideline in guidelines:
        cites_other = False
        for ref in guideline.get("source_refs") or []:
            if str(ref.get("artifact_id")) != str(artifact_id):
                continue
            total += 1
            version = effective_derived_version(ref.get("artifact_version"))
            by_version[str(version)] = by_version.get(str(version), 0) + 1
            if version != int(active_version):
                cites_other = True
        if cites_other and guideline.get("id") is not None:
            stale_ids.append(str(guideline["id"]))
    return {
        "refs": total,
        "refs_by_version": by_version,
        "guidelines_citing_other_versions": len(stale_ids),
        "guideline_ids": stale_ids[:200],
    }


def stamp_source_ref_versions(
    refs: List[Dict[str, Any]],
    *,
    active_versions: Mapping[str, Optional[int]],
    latest_versions: Mapping[str, Optional[int]],
    carried: Optional[Iterable[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Pin each guideline source ref to the artifact version its pages refer to.

    - An explicit `artifact_version` is kept (validated by the caller against
      `latest_versions`: it must be 1..latest).
    - A ref that matches one already stored on the guideline (same artifact and
      pages) keeps the stored version — clients that do not know the field
      (the console) must not silently re-pin old refs to a newer file.
    - Any other ref is new and cites the active version. Artifacts without an
      active version yet (pre-migration) leave it unset, which means version 1.
    """
    # Stored refs by (artifact, pages) -> their version, None included: a
    # stored ref without a version predates versioning (version 1) and must
    # stay that way, not be re-pinned to whatever is active now.
    previous: Dict[Tuple[str, Any, Any], Any] = {}
    for ref in carried or []:
        key = (str(ref.get("artifact_id")), ref.get("page_start"), ref.get("page_end"))
        previous[key] = ref.get("artifact_version")

    stamped: List[Dict[str, Any]] = []
    for ref in refs:
        ref = dict(ref)
        artifact_id = ref.get("artifact_id")
        if artifact_id is None:
            stamped.append(ref)
            continue
        artifact_id = str(artifact_id)
        version = ref.get("artifact_version")
        if version is not None:
            # An artifact without version bookkeeping yet has exactly one file.
            latest = latest_versions.get(artifact_id) or 1
            if int(version) < 1 or int(version) > int(latest):
                raise ValueError(
                    f"artifact_version {version} does not exist for artifact {artifact_id}."
                )
        else:
            key = (artifact_id, ref.get("page_start"), ref.get("page_end"))
            if key in previous:
                if previous[key] is not None:
                    ref["artifact_version"] = previous[key]
            elif active_versions.get(artifact_id) is not None:
                ref["artifact_version"] = int(active_versions[artifact_id])
        stamped.append(ref)
    return stamped
