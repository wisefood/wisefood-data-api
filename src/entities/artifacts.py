
from datetime import timedelta
import mimetypes
from pydantic import BaseModel
from typing import Optional, List, Dict, Any, Tuple
from backend.redis import REDIS
from backend.elastic import ELASTIC_CLIENT
from catalog_access import (
    can_view_unapproved_catalog,
    is_approved_or_active,
    is_publicly_visible,
)
from backend.minio import MINIO_CLIENT, MINIO_PUBLIC_CLIENT
from pathlib import Path
from minio.error import S3Error
from main import config
import uuid
from exceptions import (
    AuthorizationError,
    ConflictError,
    NotAllowedError,
    DataError,
    InternalError,
    NotFoundError,
)
import logging
from schemas import (
    ArtifactCreationSchema,
    ArtifactSchema,
    ArtifactUpdateSchema,
    ArtifactVersionSchema,
    ArtifactEventSchema,
    SearchSchema,
)
from entity import Entity
from artifact_versioning import (
    ACTIVE_MIRROR_FIELDS,
    ARTIFACT_DELETED,
    CALLER_SOURCES,
    EVENT_ARTIFACT_DELETED,
    EVENT_ARTIFACT_PURGED,
    EVENT_CREATED,
    EVENT_METADATA_UPDATED,
    EVENT_MIGRATION,
    EVENT_VERSION_ACTIVATED,
    EVENT_VERSION_DELETED,
    EVENT_VERSION_PURGED,
    EVENT_VERSION_UPLOADED,
    EXCLUDE_DELETED_ARTIFACTS_FILTER,
    PARENT_DRAFT,
    PARENT_INDEX_BY_TYPE,
    PARENT_PUBLISHED,
    POLICY_NEW_ARTIFACT,
    SOURCE_UPLOAD,
    SOURCE_URL,
    VERSION_AVAILABLE,
    VERSION_DELETED,
    VERSION_FAILED,
    VERSION_PENDING,
    VERSION_PURGED,
    ActivationRefused,
    FileBody,
    active_mirror,
    actor_fields,
    build_event,
    build_version_doc,
    check_activation_allowed,
    effective_active_version,
    is_admin,
    is_pending_stale,
    is_versioned,
    legacy_version_one,
    metadata_changes,
    migration_event_id,
    now_iso,
    parent_state,
    parent_type_of,
    parse_s3_url,
    resolve_upload_activation,
    roles_of,
    s3_url,
    version_object_name,
)
from entities.artifact_versions import ARTIFACT_VERSIONS, StaleWrite

logger = logging.getLogger(__name__)

# How many times a write that only lost a race (not a rule) is retried.
_WRITE_RETRIES = 5
# How many version numbers an upload tries before giving up on allocation.
_ALLOCATION_ATTEMPTS = 20
# Artifact fields shown before/after an activation.
_SNAPSHOT_FIELDS = (*ACTIVE_MIRROR_FIELDS, "file_url")
# Shown when an expert tries to attach a new file to a reviewed parent.
_ADD_HINT = (
    "Ask an admin, or upload it as a new version of the existing artifact "
    "for an admin to activate."
)
# Bounds on caller-supplied provenance text.
_MAX_TEXT = 2000
_MAX_FILENAME = 512


# -----------------------------------
#
#  *** Artifact Entity ***
#
#  The artifact entity currently
#  hosts all features related to
#  linking resources under a catalog
#  entity. It is not considered
#  a standalone entity and its
#  existence is tied to the
#  existence of the parent entity.
#
#  Files are versioned: every upload
#  is an immutable, numbered version
#  with its own storage object, and
#  the artifact document points at
#  (and mirrors) the active one. See
#  docs/artifact-versioning.md.
#
# -----------------------------------
class Artifact(Entity):


    def __init__(self):
        super().__init__(
            "artifact",
            "artifacts",
            ArtifactSchema,
            ArtifactCreationSchema,
            ArtifactUpdateSchema,
        )
        self.BUCKET_NAME = config.settings.get("MINIO_BUCKET")
        self.MAX_FILE_SIZE = 1_073_741_824
        self.PRESIGNED_URL_EXPIRY_SECONDS = config.settings.get(
            "MINIO_PRESIGNED_URL_EXPIRY_SECONDS", 3600
        )
        self.versions = ARTIFACT_VERSIONS

    def list(
        self, limit: Optional[int] = None, offset: Optional[int] = None
    ) -> List[str]:
        raise NotImplementedError("The Artifact entity does not support listing.")

    @staticmethod
    def _viewer_can_access_all(
        viewer: Dict[str, Any] | None, *, include_unapproved: bool = False
    ) -> bool:
        """Allow unrestricted artifact reads only for privileged viewers or explicit bypasses."""
        return include_unapproved or can_view_unapproved_catalog(viewer)

    def _ensure_parent_visible(
        self,
        parent_urn: str,
        viewer: Dict[str, Any] | None,
        *,
        include_unapproved: bool = False,
    ) -> None:
        """Hide guide artifacts from non-privileged viewers when the parent guide is hidden."""
        if self._viewer_can_access_all(
            viewer, include_unapproved=include_unapproved
        ):
            return
        if not parent_urn.startswith("urn:guide:"):
            if not parent_urn.startswith("urn:textbook:"):
                return

        if parent_urn.startswith("urn:guide:"):
            guide = ELASTIC_CLIENT.get_entity(index_name="guides", urn=parent_urn)
            if guide is None or not is_approved_or_active(guide):
                raise NotFoundError("Artifact not found.")
            return

        textbook = ELASTIC_CLIENT.get_entity(index_name="textbooks", urn=parent_urn)
        if textbook is None or not is_publicly_visible(textbook):
            raise NotFoundError("Artifact not found.")

    def fetch(
        self,
        parent_urn: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch artifacts for a parent entity after enforcing parent-based visibility."""
        try:
            Entity.validate_existence(parent_urn)
        except NotFoundError:
            raise NotFoundError(f"Parent entity {parent_urn} not found.")

        self._ensure_parent_visible(
            parent_urn, viewer, include_unapproved=include_unapproved
        )

        query = {
            "limit": 1000,
            # Soft-deleted artifacts keep their files and history but are gone
            # from their parent. Phrased as an exclusion: artifacts indexed
            # before `status` existed have none and must stay visible.
            "fq": [f'parent_urn:"{parent_urn}"', EXCLUDE_DELETED_ARTIFACTS_FILTER],
        }

        try:
            qspec = SearchSchema.model_validate(query)
        except Exception as e:
            raise DataError(f"Invalid search query: {e}")


        response = ELASTIC_CLIENT.search_entities(
            index_name=self.collection_name, qspec=qspec
        )

        return [
            self._normalize_artifact_document(
                self.dump_schema.model_validate(
                    self._strip_search_metadata(obj)
                ).model_dump(mode="json")
            )
            for obj in response["results"]
        ]

    def search(self, query: Dict[str, Any]):
        """
        Searching artifacts is not supported as they are dependent on parent entities.
        Use fetch() with a parent_urn instead.
        """
        raise NotAllowedError(
            "The Artifact entity does not support searching. "
            "Use fetch(parent_urn) to retrieve artifacts for a specific parent."
        )


    def get(
        self,
        urn: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
        include_deleted: bool = False,
    ) -> Dict[str, Any]:
        """Fetch a single artifact and ensure its parent is visible to the caller."""
        entity = ELASTIC_CLIENT.get_entity(index_name=self.collection_name, urn=urn)
        if entity is None:
            raise NotFoundError(f"Artifact with ID {urn} not found.")
        if entity.get("status") == ARTIFACT_DELETED and not include_deleted:
            raise NotFoundError(f"Artifact with ID {urn} not found.")
        self._ensure_parent_visible(
            entity.get("parent_urn", ""),
            viewer,
            include_unapproved=include_unapproved,
        )
        return self._normalize_artifact_document(entity)

    @staticmethod
    def _parse_s3_url(s3_url: str | None, artifact_id: str) -> tuple[str, str]:
        if not s3_url or not s3_url.startswith("s3://"):
            raise DataError(
                f"Artifact {artifact_id} does not reference an S3 object."
            )

        parts = s3_url[5:].split("/", 1)
        bucket_name = parts[0].strip()
        object_name = parts[1].strip() if len(parts) > 1 else ""

        if not bucket_name or not object_name:
            raise DataError(f"Invalid S3 URL for artifact {artifact_id}.")

        return bucket_name, object_name

    @staticmethod
    def _extension_from_name(name: str | None) -> str | None:
        if not name:
            return None
        suffix = Path(name).suffix.lower().strip()
        if not suffix:
            return None
        return suffix.lstrip(".")

    def _normalize_file_type(
        self,
        file_type: str | None,
        *,
        filename: str | None = None,
        strict: bool = False,
    ) -> str | None:
        extension = self._extension_from_name(filename)
        if extension:
            return extension

        if file_type is None:
            if strict:
                raise DataError("Artifact file_type is required.")
            return None

        value = file_type.strip().lower()
        if not value:
            if strict:
                raise DataError("Artifact file_type cannot be empty.")
            return None

        if "/" in value:
            guessed = mimetypes.guess_extension(value, strict=False)
            if guessed:
                return guessed.lstrip(".").lower()
            if strict:
                raise DataError(
                    f"Artifact file_type '{file_type}' could not be normalized to a file extension."
                )
            return value

        return value.lstrip(".")

    def _normalize_artifact_document(self, artifact: Dict[str, Any]) -> Dict[str, Any]:
        normalized = dict(artifact)
        object_name = None
        try:
            _, object_name = self._parse_s3_url(
                normalized.get("file_s3_url"), str(normalized.get("id", "artifact"))
            )
        except DataError:
            object_name = None

        normalized_file_type = self._normalize_file_type(
            normalized.get("file_type"),
            filename=object_name,
        )
        if normalized_file_type:
            normalized["file_type"] = normalized_file_type

        return normalized

    @staticmethod
    def _artifact_download_name(
        artifact: Dict[str, Any],
        object_name: str,
    ) -> str:
        """
        The title when it reads like a file name, with the extension of the
        file actually served: after a .docx version replaces a .pdf, a title
        "guide.pdf" downloads as "guide.docx".
        """
        served_ext = Path(
            artifact.get("original_filename") or object_name.split("/")[-1]
        ).suffix
        title = artifact.get("title")
        if title and Path(title).suffix:
            if served_ext and Path(title).suffix.lower() != served_ext.lower():
                return f"{Path(title).stem}{served_ext}"
            return title
        return artifact.get("original_filename") or object_name.split("/")[-1]

    @staticmethod
    def _guess_download_content_type(
        filename: str,
        file_type: str | None,
    ) -> str:
        raw_type = (file_type or "").strip().lower()
        if "/" in raw_type:
            return raw_type

        guessed_from_name, _ = mimetypes.guess_type(filename, strict=False)
        if guessed_from_name:
            return guessed_from_name

        if raw_type:
            guessed_from_extension, _ = mimetypes.guess_type(
                f"file.{raw_type}", strict=False
            )
            if guessed_from_extension:
                return guessed_from_extension

        return "application/octet-stream"

    def _get_storage_client(self):
        try:
            return MINIO_CLIENT()
        except Exception as e:
            logger.error(f"Failed to get MinIO client: {e}")
            raise InternalError(f"Failed to initialize storage client: {e}")

    def _get_public_storage_client(self):
        try:
            return MINIO_PUBLIC_CLIENT()
        except Exception as e:
            logger.error(f"Failed to get public MinIO client: {e}")
            raise InternalError(f"Failed to initialize public storage client: {e}")

    def _get_presign_expiry_seconds(self) -> int:
        expires_in = int(self.PRESIGNED_URL_EXPIRY_SECONDS)
        if expires_in <= 0 or expires_in > 604800:
            raise InternalError(
                "MINIO_PRESIGNED_URL_EXPIRY_SECONDS must be between 1 and 604800."
            )
        return expires_in

    def _ensure_parent_allows_new_artifact(self, parent_urn: str) -> None:
        if not parent_urn.startswith("urn:textbook:"):
            return

        try:
            qspec = SearchSchema.model_validate(
                {
                    "limit": 1,
                    "offset": 0,
                    "fq": [
                        f'parent_urn:"{parent_urn}"',
                        EXCLUDE_DELETED_ARTIFACTS_FILTER,
                    ],
                }
            )
        except Exception as e:
            raise DataError(f"Invalid search query while validating textbook artifacts: {e}")

        response = ELASTIC_CLIENT.search_entities(
            index_name=self.collection_name, qspec=qspec
        )
        if response.get("results"):
            existing = response["results"][0].get("id")
            raise DataError(
                f"Textbook {parent_urn} already has an artifact attached. "
                "Textbooks support only one artifact; upload a new version of "
                f"artifact {existing} instead (POST /api/v1/artifacts/{existing}/versions, "
                "or /api/v1/artifacts/upload with artifact_id)."
            )

    def _validate_file_size(self, file_size: int) -> None:
        if file_size == 0:
            raise DataError("Cannot upload empty file")
        if file_size > self.MAX_FILE_SIZE:
            raise DataError(
                f"File size ({file_size:,} bytes) exceeds maximum allowed "
                f"size of {self.MAX_FILE_SIZE:,} bytes (1GB)"
            )

    def _file_url(self, artifact_id: str) -> str:
        return (
            config.settings.get("APP_EXT_DOMAIN")
            + config.settings.get("CONTEXT_PATH")
            + f"/api/v1/artifacts/{artifact_id}/download"
        )

    # ------------------------------------------------------------------ #
    # Parent state and history helpers
    # ------------------------------------------------------------------ #

    def _parent_state(self, artifact: Dict[str, Any]) -> Tuple[Optional[str], str]:
        return self._parent_state_of(artifact.get("parent_urn"))

    def _parent_state_of(self, parent_urn: Optional[str]) -> Tuple[Optional[str], str]:
        ptype = parent_type_of(parent_urn)
        index = PARENT_INDEX_BY_TYPE.get(ptype or "")
        parent = None
        if index:
            parent = ELASTIC_CLIENT.get_entity(index_name=index, urn=parent_urn)
        return ptype, parent_state(ptype, parent)

    @staticmethod
    def _refusal(refused: ActivationRefused):
        if refused.kind == "conflict":
            return ConflictError(refused.message)
        return AuthorizationError(refused.message)

    def _enforce_served_file_rules(
        self,
        parent_urn: Optional[str],
        principal: Dict[str, Any] | None,
        *,
        action: str,
        hint: str,
    ) -> None:
        """
        The activation rule, applied to the other ways of changing what a
        parent serves: attaching a new artifact and deleting one. Without it an
        expert could replace a reviewed or published file by uploading a new
        artifact and deleting the old one (on a textbook: delete, then upload).
        Draft parents keep today's behaviour.
        """
        if principal is None:
            return
        ptype, state = self._parent_state_of(parent_urn)
        if state == PARENT_DRAFT:
            return
        try:
            check_activation_allowed(
                ptype, state, roles_of(principal), action=action, hint=hint
            )
        except ActivationRefused as refused:
            raise self._refusal(refused)

    def _serving_fields(self, artifact_id: str, version_doc: Dict[str, Any]) -> Dict[str, Any]:
        """
        The artifact fields that follow the active version: the mirrored file
        fields, and `file_url` — the download route for a stored file, or the
        external link of a version without one.
        """
        fields = active_mirror(version_doc)
        if parse_s3_url(version_doc.get("file_s3_url")):
            fields["file_url"] = self._file_url(artifact_id)
        elif version_doc.get("source_url"):
            fields["file_url"] = version_doc["source_url"]
        return fields

    def _record(
        self,
        artifact: Dict[str, Any],
        event: str,
        actor: Dict[str, Optional[str]],
        **fields: Any,
    ) -> None:
        """Append to history. A failed append is logged, never raised: the
        change it describes has already happened."""
        try:
            self.versions.append_event(
                build_event(
                    artifact_id=str(artifact["id"]),
                    parent_urn=artifact.get("parent_urn"),
                    event=event,
                    actor=actor,
                    event_id=self.versions.new_event_id(),
                    **fields,
                )
            )
        except Exception:
            logger.exception(
                "artifact.history_append_failed artifact=%s event=%s",
                artifact.get("id"),
                event,
            )

    def _invalidate_parent(self, artifact: Dict[str, Any]) -> None:
        parent_urn = artifact.get("parent_urn")
        if parent_urn:
            self.invalidate_cache(parent_urn)

    def _read_live(self, artifact_id: str) -> Tuple[Dict[str, Any], int, int]:
        read = self.versions.read_artifact(artifact_id)
        if read is None or read[0].get("status") == ARTIFACT_DELETED:
            raise NotFoundError(f"Artifact with ID {artifact_id} not found.")
        return read

    def _ensure_versioned(
        self, artifact_id: str, actor: Dict[str, Optional[str]] | None = None
    ) -> Tuple[Dict[str, Any], int, int]:
        """
        Adopt a pre-versioning artifact as version 1 before its first new
        version. The legacy object stays where it is; the checksum is left for
        the migration to fill, so a request never streams a large file.
        """
        for _ in range(_WRITE_RETRIES):
            doc, seq_no, primary_term = self._read_live(artifact_id)
            if is_versioned(doc):
                return doc, seq_no, primary_term

            version_one = legacy_version_one(doc)
            self.versions.reserve_version(version_one)  # False = already there
            stored = self.versions.get_version(artifact_id, 1) or version_one
            updated = {
                **doc,
                "active_version": 1,
                "latest_version": max(1, int(doc.get("latest_version") or 0)),
            }
            for field in ("sha256", "content_type", "original_filename"):
                if stored.get(field) is not None:
                    updated[field] = stored[field]
            try:
                self.versions.write_artifact(updated, seq_no, primary_term)
            except StaleWrite:
                continue
            try:
                self.versions.append_event(
                    build_event(
                        artifact_id=artifact_id,
                        parent_urn=doc.get("parent_urn"),
                        event=EVENT_MIGRATION,
                        actor=actor or {"actor": None, "actor_sub": None},
                        event_id=migration_event_id(artifact_id),
                        version=1,
                        note="Adopted as version 1 before its first new version.",
                        details={"adopted_by": "service", "checksum": "pending"},
                    ),
                    create_only=True,
                )
            except Exception:
                logger.exception("artifact.adoption_event_failed artifact=%s", artifact_id)
            return self._read_live(artifact_id)
        raise ConflictError(
            f"Artifact {artifact_id} kept changing while it was being versioned; retry."
        )

    # ------------------------------------------------------------------ #
    # Creation
    # ------------------------------------------------------------------ #

    def create_entity(self, spec, creator) -> Dict[str, Any]:
        """
        Create a new entity bundler method.

        :param spec: The data for the new entity.
        :param creator: The dict of the creator user fetched from header.
        :param override: If True, skip validation (used for uploads).
        :return: The created entity.
        """
        id = self.create(spec, creator)
        return self.get(id, viewer=creator, include_unapproved=True)

    def create(self, spec: BaseModel, creator: dict, override: bool = False) -> str:
        """
        Create an artifact that points at an external `file_url` (no stored
        file). It still gets a version 1 (source `url`), so every artifact has
        an active version and a history.
        """
        # Validate input data
        if not override:
            try:
                artifact_data = self.creation_schema.model_validate(spec)
            except Exception as e:
                raise DataError(f"Invalid data for creating artifact: {e}")
        else:
            artifact_data = spec
        parent_urn = artifact_data.parent_urn if not override else spec["parent_urn"]
        # Check if the parent entity exists, this will throw NotFoundError if not
        Entity.validate_existence(parent_urn)
        self._enforce_served_file_rules(
            parent_urn, creator, action="attach a new file to", hint=_ADD_HINT
        )
        self._ensure_parent_allows_new_artifact(parent_urn)
        # Invalidate parent cache since a new artifact is being added
        self.invalidate_cache(parent_urn)

        actor = actor_fields(creator)
        artifact_data = artifact_data.model_dump(mode="json") if not override else dict(artifact_data)
        artifact_data["file_type"] = self._normalize_file_type(
            artifact_data.get("file_type"),
            strict=True,
        )
        artifact_data["creator"] = actor["actor"]
        artifact_data = self.upsert_system_fields(artifact_data, update=False)
        artifact_data.setdefault("active_version", 1)
        artifact_data.setdefault("latest_version", 1)

        version_one = build_version_doc(
            artifact_id=artifact_data["id"],
            parent_urn=parent_urn,
            version=1,
            status=VERSION_AVAILABLE,
            file_s3_url=artifact_data.get("file_s3_url"),
            file_type=artifact_data.get("file_type"),
            content_type=artifact_data.get("content_type"),
            file_size=artifact_data.get("file_size"),
            sha256=artifact_data.get("sha256"),
            original_filename=artifact_data.get("original_filename"),
            source=SOURCE_URL if not artifact_data.get("file_s3_url") else SOURCE_UPLOAD,
            source_url=None if artifact_data.get("file_s3_url") else artifact_data.get("file_url"),
            actor=actor,
            uploaded_at=artifact_data["created_at"],
        )
        try:
            self.versions.reserve_version(version_one)
            ELASTIC_CLIENT.index_entity(
                index_name=self.collection_name, document=artifact_data
            )
        except Exception as e:
            try:
                self.versions.delete_version_doc(artifact_data["id"], 1)
            except Exception:
                logger.warning("Could not remove version 1 of failed artifact %s", artifact_data["id"])
            raise InternalError(f"Failed to create artifact: {e}")

        self._record(
            artifact_data,
            EVENT_CREATED,
            actor,
            version=1,
            after={field: artifact_data.get(field) for field in ("title", "description", "language", "file_url", *ACTIVE_MIRROR_FIELDS)},
            details={"policy": POLICY_NEW_ARTIFACT, "source": version_one["source"]},
        )
        return artifact_data["id"]

    def upload(
        self,
        file,  # UploadFile from FastAPI
        file_content,
        parent_urn: str,
        title: Optional[str],
        description: Optional[str],
        language: Optional[str],
        creator: dict,
        token: str | None = None,
        *,
        change_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Upload a file to MinIO and create an artifact entry whose version 1 is
        that file (active: there is nothing else to serve).

        :param file: UploadFile from FastAPI
        :param file_content: The file: bytes, or a FileBody (stream, size,
            sha256) so large uploads are never held in memory
        :param parent_urn: URN of the parent entity
        :param title: Optional title (defaults to filename)
        :param description: Optional description
        :param language: Optional language code
        :param creator: The verified principal of the caller
        :param token: unused, kept for compatibility
        :return: Created artifact document
        :raises DataError: If file validation fails
        :raises NotFoundError: If parent entity doesn't exist
        :raises InternalError: If upload or creation fails
        """
        body = FileBody.of(file_content)
        file_size = body.size
        self._validate_file_size(file_size)

        # Validate parent exists
        Entity.validate_existence(parent_urn)
        self._enforce_served_file_rules(
            parent_urn, creator, action="attach a new file to", hint=_ADD_HINT
        )
        self._ensure_parent_allows_new_artifact(parent_urn)

        if change_note is not None and len(change_note) > _MAX_TEXT:
            raise DataError(f"change_note must be at most {_MAX_TEXT} characters.")

        id = str(uuid.uuid4())
        filename = file.filename
        if filename and len(filename) > _MAX_FILENAME:
            filename = filename[-_MAX_FILENAME:]
        content_type = file.content_type or "application/octet-stream"
        file_type = self._normalize_file_type(
            content_type,
            filename=filename,
        ) or "bin"
        actor = actor_fields(creator)
        sha256 = body.sha256

        # Use ROOT client for uploads (has write permissions)
        minio_client = self._get_storage_client()
        # One object per version, never overwritten:
        # {parent_type}/{parent_id}/{artifact_id}/v1{ext}
        object_name = version_object_name(parent_urn, id, 1, filename)

        try:
            minio_client.put_object(
                bucket_name=self.BUCKET_NAME,
                object_name=object_name,
                data=body.rewind().stream,
                length=file_size,
                content_type=content_type,
            )
        except S3Error as e:
            logger.error(f"Failed to upload file to MinIO: {e}")
            raise InternalError(f"Failed to upload file to storage: {e}")

        file_s3_url = s3_url(self.BUCKET_NAME, object_name)
        version_one = build_version_doc(
            artifact_id=id,
            parent_urn=parent_urn,
            version=1,
            status=VERSION_AVAILABLE,
            file_s3_url=file_s3_url,
            file_type=file_type,
            content_type=content_type,
            file_size=file_size,
            sha256=sha256,
            original_filename=filename,
            source=SOURCE_UPLOAD,
            change_note=change_note,
            actor=actor,
        )
        artifact_doc = {
            "id": id,
            "parent_urn": parent_urn,
            "title": title or filename,
            "description": description,
            "language": language,
            "file_url": self._file_url(id),
            "creator": actor["actor"],
            "active_version": 1,
            "latest_version": 1,
            **active_mirror(version_one),
        }
        artifact_doc = self.upsert_system_fields(artifact_doc, update=False)

        try:
            self.versions.reserve_version(version_one)
            ELASTIC_CLIENT.index_entity(
                index_name=self.collection_name, document=artifact_doc
            )
        except Exception as e:
            # Cleanup orphaned file and version
            try:
                minio_client.remove_object(self.BUCKET_NAME, object_name)
                logger.warning(f"Cleaned up orphaned file {object_name} after failed artifact creation")
            except Exception as cleanup_error:
                logger.error(f"Failed to clean up file after error: {cleanup_error}")
            try:
                self.versions.delete_version_doc(id, 1)
            except Exception:
                logger.warning("Could not remove version 1 of failed artifact %s", id)
            raise InternalError(f"Failed to create artifact: {e}")

        self.invalidate_cache(parent_urn)
        self._record(
            artifact_doc,
            EVENT_CREATED,
            actor,
            version=1,
            note=change_note,
            after={field: artifact_doc.get(field) for field in ("title", "description", "language", *ACTIVE_MIRROR_FIELDS)},
            details={"policy": POLICY_NEW_ARTIFACT, "source": SOURCE_UPLOAD},
        )
        return self.get(id, viewer=creator, include_unapproved=True)

    # ------------------------------------------------------------------ #
    # Versions
    # ------------------------------------------------------------------ #

    def upload_version(
        self,
        artifact_id: str,
        *,
        filename: Optional[str],
        content_type: Optional[str],
        file_content,
        principal: Dict[str, Any],
        change_note: Optional[str] = None,
        source: str = SOURCE_UPLOAD,
        source_url: Optional[str] = None,
        derived_from_version: Optional[int] = None,
        derived_from_source: Optional[str] = None,
        activate: Optional[bool] = None,
        expected_parent_urn: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Store a new immutable version of an artifact's file.

        Whether it becomes active follows the parent's state (see
        artifact_versioning.resolve_upload_activation); `activate` overrides
        it within what the caller may do. The number is reserved before the
        object is written, so concurrent uploads never share a key.
        `file_content` is bytes or a FileBody (never held in memory whole).
        """
        body = FileBody.of(file_content)
        file_size = body.size
        self._validate_file_size(file_size)
        if source not in CALLER_SOURCES:
            raise DataError(
                f"source must be one of {', '.join(CALLER_SOURCES)}; got {source!r}."
            )
        # Free text lands in keyword fields, which refuse terms over 32 KB.
        for name, value in (
            ("change_note", change_note),
            ("source_url", source_url),
            ("derived_from_source", derived_from_source),
        ):
            if value is not None and len(value) > _MAX_TEXT:
                raise DataError(f"{name} must be at most {_MAX_TEXT} characters.")
        if filename and len(filename) > _MAX_FILENAME:
            filename = filename[-_MAX_FILENAME:]

        current = self.get(artifact_id, viewer=principal, include_unapproved=True)
        parent_urn = current.get("parent_urn")
        if expected_parent_urn and expected_parent_urn != parent_urn:
            raise DataError(
                f"Artifact {artifact_id} belongs to {parent_urn}, not {expected_parent_urn}."
            )

        ptype, state = self._parent_state(current)
        try:
            do_activate, policy = resolve_upload_activation(
                activate, ptype, state, roles_of(principal)
            )
        except ActivationRefused as refused:
            raise self._refusal(refused)

        actor = actor_fields(principal)
        doc, _, _ = self._ensure_versioned(artifact_id, actor)
        existing = self.versions.list_versions(artifact_id)
        numbers = [int(v.get("version") or 0) for v in existing]

        if derived_from_version is not None and not any(
            int(v.get("version") or 0) == int(derived_from_version)
            and v.get("status") not in (VERSION_PENDING, VERSION_FAILED)
            for v in existing
        ):
            raise DataError(
                f"derived_from_version {derived_from_version} is not a version of artifact {artifact_id}."
            )

        filename = filename or current.get("original_filename")
        content_type = content_type or "application/octet-stream"
        file_type = self._normalize_file_type(content_type, filename=filename) or "bin"
        sha256 = body.sha256
        identical_to = next(
            (
                int(v["version"])
                for v in existing
                if v.get("sha256") == sha256 and v.get("status") == VERSION_AVAILABLE
            ),
            None,
        )

        number = max([int(doc.get("latest_version") or 0), *numbers, 0]) + 1
        version_doc = None
        for _ in range(_ALLOCATION_ATTEMPTS):
            object_name = version_object_name(parent_urn, artifact_id, number, filename)
            candidate = build_version_doc(
                artifact_id=artifact_id,
                parent_urn=parent_urn,
                version=number,
                status=VERSION_PENDING,
                file_s3_url=s3_url(self.BUCKET_NAME, object_name),
                file_type=file_type,
                content_type=content_type,
                file_size=file_size,
                sha256=sha256,
                original_filename=filename,
                source=source,
                source_url=source_url,
                change_note=change_note,
                derived_from_version=derived_from_version,
                derived_from_source=derived_from_source,
                identical_to_version=identical_to,
                actor=actor,
            )
            if self.versions.reserve_version(candidate):
                version_doc = candidate
                break
            number += 1
        if version_doc is None:
            raise ConflictError(
                f"Could not allocate a version number for artifact {artifact_id}; retry."
            )

        minio_client = self._get_storage_client()
        try:
            minio_client.put_object(
                bucket_name=self.BUCKET_NAME,
                object_name=object_name,
                data=body.rewind().stream,
                length=file_size,
                content_type=content_type,
            )
        except Exception as e:
            logger.error("Failed to store version %s of %s: %s", number, artifact_id, e)
            self._transition_pending(artifact_id, number, VERSION_FAILED)
            raise InternalError(f"Failed to upload file to storage: {e}")

        # pending -> available only if nothing touched the version meanwhile.
        # A purge that ran while the object was being written has marked it
        # purged and must win: the object just written is removed again. A
        # soft delete (of a version that looked stuck) keeps files, so the
        # object stays with the deleted version.
        moved, current_status = self._transition_pending(artifact_id, number, VERSION_AVAILABLE)
        if not moved:
            if current_status == VERSION_PURGED or current_status is None:
                self._remove_objects([version_doc["file_s3_url"]])
                raise NotFoundError(
                    f"Artifact {artifact_id} was deleted while version {number} was being uploaded."
                )
            raise ConflictError(
                f"Version {number} was {current_status} while it was being uploaded; "
                "its file is kept with it."
            )
        version_doc["status"] = VERSION_AVAILABLE

        previous_active = None
        before_mirror: Dict[str, Any] = {}
        updated = None
        for _ in range(_WRITE_RETRIES):
            try:
                doc, seq_no, primary_term = self._read_live(artifact_id)
            except NotFoundError:
                self._abandon_upload_of_deleted_artifact(artifact_id, number)
                raise
            previous_active = doc.get("active_version")
            before_mirror = {field: doc.get(field) for field in _SNAPSHOT_FIELDS}
            updated = {
                **doc,
                "latest_version": max(int(doc.get("latest_version") or 0), number),
                "updated_at": now_iso(),
            }
            if do_activate:
                updated.update(self._serving_fields(artifact_id, version_doc))
                updated["active_version"] = number
            try:
                self.versions.write_artifact(updated, seq_no, primary_term)
                break
            except StaleWrite:
                updated = None
                continue
        if updated is None:
            raise ConflictError(
                f"Version {number} of artifact {artifact_id} is stored, but the artifact "
                "kept changing while it was being recorded; reload and activate it if needed."
            )

        self._record(
            updated,
            EVENT_VERSION_UPLOADED,
            actor,
            version=number,
            note=change_note,
            after={
                key: version_doc.get(key)
                for key in (
                    "sha256", "file_size", "content_type", "file_type",
                    "original_filename", "source", "source_url",
                    "derived_from_version", "derived_from_source",
                    "identical_to_version",
                )
            },
            details={"policy": policy, "activated": do_activate, "parent_state": state},
        )
        derived = None
        if do_activate:
            self._record(
                updated,
                EVENT_VERSION_ACTIVATED,
                actor,
                version=number,
                previous_version=previous_active,
                before=before_mirror,
                after={f: updated.get(f) for f in _SNAPSHOT_FIELDS},
                details={"policy": policy, "parent_state": state},
            )
            derived = self._refresh_derived(updated)
        self._invalidate_parent(updated)

        return {
            "artifact": self._normalize_artifact_document(updated),
            "version": self._present_version(version_doc, updated),
            "activated": do_activate,
            "policy": policy,
            "parent_state": state,
            "derived": derived,
        }

    def _transition_pending(
        self, artifact_id: str, number: int, status: str
    ) -> Tuple[bool, Optional[str]]:
        """
        Move a version out of `pending` with a conditional write. Returns
        (moved, current status): not moved when it is no longer pending (a
        concurrent purge or delete got there first), with what it is now.
        """
        current: Optional[str] = None
        for _ in range(_WRITE_RETRIES):
            read = self.versions.read_version(artifact_id, number)
            if read is None:
                return False, None
            doc, seq_no, primary_term = read
            current = doc.get("status")
            if current != VERSION_PENDING:
                return False, current
            try:
                self.versions.write_version({**doc, "status": status}, seq_no, primary_term)
                return True, status
            except StaleWrite:
                continue
        return False, current

    def _abandon_upload_of_deleted_artifact(self, artifact_id: str, number: int) -> None:
        """
        The artifact was deleted while a version was being uploaded. A soft
        delete keeps files, so the version stays; a purge removes everything,
        including this late arrival.
        """
        read = self.versions.read_artifact(artifact_id)
        if read is None or not read[0].get("purged_at"):
            return
        self._purge_version(artifact_id, number, {"actor": None, "actor_sub": None})

    def _present_version(
        self, version_doc: Dict[str, Any], artifact: Dict[str, Any], *, stored: bool = True
    ) -> Dict[str, Any]:
        presented = dict(version_doc)
        presented["is_active"] = int(version_doc.get("version") or 0) == effective_active_version(artifact)
        presented["stored"] = stored
        return ArtifactVersionSchema.model_validate(presented).model_dump(mode="json")

    def list_versions(
        self, artifact_id: str, viewer: Dict[str, Any] | None = None
    ) -> List[Dict[str, Any]]:
        """Every version, tombstones included, oldest first."""
        artifact = self.get(artifact_id, viewer=viewer, include_deleted=True)
        stored = self.versions.list_versions(artifact_id)
        if not stored and not is_versioned(artifact):
            # Not migrated yet: show the one file it has as version 1, without
            # writing anything on a read.
            return [self._present_version(self._synthesized_v1(artifact), artifact, stored=False)]
        return [self._present_version(v, artifact) for v in stored]

    @staticmethod
    def _synthesized_v1(artifact: Dict[str, Any]) -> Dict[str, Any]:
        """Version 1 of an unmigrated artifact, as its own state implies."""
        version_one = legacy_version_one(artifact)
        if artifact.get("purged_at"):
            version_one["status"] = VERSION_PURGED
            version_one["purged_at"] = artifact.get("purged_at")
        return version_one

    def get_version(
        self, artifact_id: str, version: int, viewer: Dict[str, Any] | None = None
    ) -> Dict[str, Any]:
        artifact = self.get(artifact_id, viewer=viewer, include_deleted=True)
        stored = self.versions.get_version(artifact_id, version)
        if stored is None:
            if not is_versioned(artifact) and int(version) == 1:
                return self._present_version(self._synthesized_v1(artifact), artifact, stored=False)
            raise NotFoundError(f"Version {version} of artifact {artifact_id} not found.")
        return self._present_version(stored, artifact)

    def activate_version(
        self,
        artifact_id: str,
        version: int,
        principal: Dict[str, Any],
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Point the artifact at another of its versions (promote or roll back)."""
        current = self.get(artifact_id, viewer=principal, include_unapproved=True)
        ptype, state = self._parent_state(current)
        try:
            check_activation_allowed(ptype, state, roles_of(principal))
        except ActivationRefused as refused:
            raise self._refusal(refused)

        actor = actor_fields(principal)
        doc, seq_no, primary_term = self._read_live(artifact_id)
        if effective_active_version(doc) == int(version):
            if not is_versioned(doc) or self.versions.get_version(artifact_id, version):
                return {
                    "artifact": self._normalize_artifact_document(doc),
                    "changed": False,
                    "version": int(version),
                    "previous_version": doc.get("active_version"),
                    "derived": None,
                }

        version_doc = self.versions.get_version(artifact_id, version)
        if version_doc is None:
            raise NotFoundError(f"Version {version} of artifact {artifact_id} not found.")
        if version_doc.get("status") != VERSION_AVAILABLE:
            raise ConflictError(
                f"Version {version} is {version_doc.get('status')} and cannot be activated."
            )

        previous = doc.get("active_version")
        before = {field: doc.get(field) for field in _SNAPSHOT_FIELDS}
        updated = {
            **doc,
            **self._serving_fields(artifact_id, version_doc),
            "active_version": int(version),
            "latest_version": max(int(doc.get("latest_version") or 0), int(version)),
            "updated_at": now_iso(),
        }
        after = {field: updated.get(field) for field in _SNAPSHOT_FIELDS}
        try:
            self.versions.write_artifact(updated, seq_no, primary_term)
        except StaleWrite:
            raise ConflictError(
                f"Artifact {artifact_id} changed while activating version {version}; reload and retry."
            )

        self._record(
            updated,
            EVENT_VERSION_ACTIVATED,
            actor,
            version=int(version),
            previous_version=previous,
            before=before,
            after=after,
            note=note,
            details={"parent_state": state},
        )
        derived = self._refresh_derived(updated)
        self._invalidate_parent(updated)
        return {
            "artifact": self._normalize_artifact_document(updated),
            "changed": True,
            "version": int(version),
            "previous_version": previous,
            "derived": derived,
        }

    def delete_version(
        self,
        artifact_id: str,
        version: int,
        principal: Dict[str, Any],
        *,
        purge: bool = False,
    ) -> Dict[str, Any]:
        """
        Soft-delete (or, admin only, purge) a version that is not active.

        Serialized against activation on the artifact document: the version is
        marked first, then the artifact is written conditionally on the state
        in which the version was seen inactive. If an activation of this very
        version won that race, the mark is undone and the delete refused, so
        `active_version` never points at a deleted or purged version. A purge
        removes the file only after that write succeeded.
        """
        if purge and not is_admin(principal):
            raise AuthorizationError("Only an admin may purge a version's file.")

        self.get(artifact_id, viewer=principal, include_unapproved=True)
        actor = actor_fields(principal)
        number = int(version)

        status = None  # the version's status before this call touched it
        original: Dict[str, Any] = {}
        marked = False
        doc: Dict[str, Any] = {}
        for _ in range(_WRITE_RETRIES):
            doc, seq_no, primary_term = self._read_live(artifact_id)
            if effective_active_version(doc) == number:
                if marked:
                    # An activation of this very version won: undo and refuse.
                    self._restore_version_status(artifact_id, number, status, original)
                    raise ConflictError(
                        f"Version {number} was activated while it was being deleted."
                    )
                raise ConflictError(
                    f"Version {number} is the active version of artifact {artifact_id}; "
                    "activate another version before deleting it."
                )

            if not marked:
                read = self.versions.read_version(artifact_id, number)
                if read is None:
                    raise NotFoundError(f"Version {number} of artifact {artifact_id} not found.")
                version_doc, v_seq, v_term = read
                status = version_doc.get("status")
                if status == VERSION_PURGED:
                    raise ConflictError(f"Version {number} has already been purged.")
                if status == VERSION_PENDING and not is_pending_stale(version_doc):
                    raise ConflictError(f"Version {number} is still being uploaded.")
                if status == VERSION_DELETED and not purge:
                    raise ConflictError(f"Version {number} is already deleted.")
                original = dict(version_doc)
                try:
                    self.versions.write_version(
                        {
                            **version_doc,
                            "status": VERSION_DELETED,
                            "deleted_at": version_doc.get("deleted_at") or now_iso(),
                            "deleted_by": version_doc.get("deleted_by") or actor["actor"],
                        },
                        v_seq,
                        v_term,
                    )
                except StaleWrite:
                    continue  # the version changed under us: look again
                marked = True

            # Commit on the artifact, conditionally on the state in which the
            # version was just seen inactive. An unrelated concurrent write
            # (a title edit, another upload) only means: read again, retry.
            try:
                self.versions.write_artifact(
                    {**doc, "updated_at": now_iso()}, seq_no, primary_term
                )
                break
            except StaleWrite:
                continue
        else:
            if marked:
                self._restore_version_status(artifact_id, number, status, original)
            raise ConflictError(
                f"Artifact {artifact_id} kept changing while version {number} was being deleted; retry."
            )

        if purge:
            self._purge_version(artifact_id, number, actor)
            final_status, event = VERSION_PURGED, EVENT_VERSION_PURGED
        else:
            final_status, event = VERSION_DELETED, EVENT_VERSION_DELETED
        self._record(
            doc,
            event,
            actor,
            version=number,
            before={"status": status},
            after={"status": final_status},
        )
        return {"artifact_id": artifact_id, "version": number, "status": final_status}

    def _restore_version_status(
        self, artifact_id: str, number: int, status: str, original: Dict[str, Any]
    ) -> None:
        for _ in range(_WRITE_RETRIES):
            read = self.versions.read_version(artifact_id, number)
            if read is None:
                return
            doc, seq_no, primary_term = read
            try:
                self.versions.write_version(
                    {
                        **doc,
                        "status": status,
                        "deleted_at": original.get("deleted_at"),
                        "deleted_by": original.get("deleted_by"),
                    },
                    seq_no,
                    primary_term,
                )
                return
            except StaleWrite:
                continue

    def _purge_version(
        self, artifact_id: str, number: int, actor: Dict[str, Optional[str]]
    ) -> None:
        """
        Remove a version's file and mark it purged. The status write is
        conditional and the removal repeated on conflict, so an upload that
        stored its object meanwhile cannot leave a file behind.
        """
        for _ in range(_WRITE_RETRIES):
            read = self.versions.read_version(artifact_id, number)
            if read is None:
                return
            doc, seq_no, primary_term = read
            self._remove_objects([doc.get("file_s3_url")])
            if doc.get("status") == VERSION_PURGED:
                return
            now = now_iso()
            try:
                self.versions.write_version(
                    {
                        **doc,
                        "status": VERSION_PURGED,
                        "deleted_at": doc.get("deleted_at") or now,
                        "deleted_by": doc.get("deleted_by") or actor.get("actor"),
                        "purged_at": now,
                        "purged_by": actor.get("actor"),
                    },
                    seq_no,
                    primary_term,
                )
                return
            except StaleWrite:
                continue
        raise ConflictError(f"Version {number} of artifact {artifact_id} kept changing; retry the purge.")

    def history(
        self,
        artifact_id: str,
        viewer: Dict[str, Any] | None = None,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """The artifact's events, newest first. Readable after deletion."""
        self.get(artifact_id, viewer=viewer, include_deleted=True)
        events, total = self.versions.list_events(artifact_id, limit=limit, offset=offset)
        return {
            "artifact_id": artifact_id,
            "total": total,
            "limit": limit,
            "offset": offset,
            "results": [
                ArtifactEventSchema.model_validate(event).model_dump(mode="json")
                for event in events
            ],
        }

    # ------------------------------------------------------------------ #
    # Derived data
    # ------------------------------------------------------------------ #

    def _refresh_derived(self, artifact: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        After the active version changed: flag textbook passages cut from
        another version, and report guideline page refs that cite another
        version. Never raises — the activation has already happened, and
        `derived_status` recomputes the same picture from the pinned versions.
        """
        parent_urn = artifact.get("parent_urn")
        ptype = parent_type_of(parent_urn)
        artifact_id = str(artifact["id"])
        active = effective_active_version(artifact)
        try:
            if ptype == "textbook":
                result = self.versions.mark_passages(artifact_id, active)
                self._invalidate_passage_cache(parent_urn, artifact_id)
                return {"textbook_passages": result}
            if ptype == "guide":
                return {
                    "guideline_source_refs": self.versions.guideline_refs_summary(
                        parent_urn, artifact_id, active
                    )
                }
        except Exception as e:
            logger.exception("artifact.derived_refresh_failed artifact=%s", artifact_id)
            return {"error": f"Derived data could not be refreshed: {e}"}
        return None

    def _invalidate_passage_cache(self, textbook_urn: str, artifact_id: str) -> None:
        if not config.settings.get("CACHE_ENABLED", False):
            return
        from entities.textbook_passages import TEXTBOOK_PASSAGE

        for passage_id in TEXTBOOK_PASSAGE._list_cached_ids_for_scope(
            textbook_urn, artifact_id
        ):
            TEXTBOOK_PASSAGE.invalidate_cache(passage_id)

    def derived_status(
        self, artifact_id: str, viewer: Dict[str, Any] | None = None
    ) -> Dict[str, Any]:
        """Derived records of this artifact against its active version."""
        artifact = self.get(artifact_id, viewer=viewer, include_unapproved=True)
        parent_urn = artifact.get("parent_urn")
        ptype = parent_type_of(parent_urn)
        active = effective_active_version(artifact)
        result: Dict[str, Any] = {
            "artifact_id": artifact_id,
            "parent_urn": parent_urn,
            "active_version": active,
        }
        if ptype == "textbook":
            result["textbook_passages"] = self.versions.passage_counts(artifact_id, active)
        elif ptype == "guide":
            result["guideline_source_refs"] = self.versions.guideline_refs_summary(
                parent_urn, artifact_id, active
            )
        return result

    def derivation_version(
        self, artifact: Dict[str, Any], requested: Optional[int]
    ) -> Tuple[int, bool]:
        """
        The version a derived record (passage) is cut from, and whether that
        makes it stale. `requested` is what the extractor says it read; it must
        be a version this artifact can serve. Defaults to the active version.
        """
        active = effective_active_version(artifact)
        if requested is None:
            return active, False
        requested = int(requested)
        if requested != active:
            stored = self.versions.get_version(str(artifact["id"]), requested)
            if stored is None or stored.get("status") != VERSION_AVAILABLE:
                raise DataError(
                    f"artifact_version {requested} is not an available version of artifact {artifact['id']}."
                )
        return requested, requested != active

    def active_versions_for(self, artifacts: List[Dict[str, Any]]) -> Dict[str, Dict[str, Optional[int]]]:
        """id -> {active_version, latest_version} for source-ref pinning."""
        return {
            str(artifact["id"]): {
                "active_version": artifact.get("active_version"),
                "latest_version": artifact.get("latest_version"),
            }
            for artifact in artifacts
        }

    # ------------------------------------------------------------------ #
    # Download / presign
    # ------------------------------------------------------------------ #

    def _served_file(
        self,
        artifact: Dict[str, Any],
        version: Optional[int],
        viewer: Dict[str, Any] | None,
        *,
        include_unapproved: bool = False,
    ) -> Dict[str, Any]:
        """
        The file a download serves: the active version unless `version` names
        another one. Non-active versions are staged (unreviewed) or superseded
        files, so only admins and experts get them; everyone else gets the same
        404 a hidden artifact gives.
        """
        artifact_id = str(artifact["id"])
        active = effective_active_version(artifact)
        if version is None or int(version) == active:
            return {
                "version": active,
                "file_s3_url": artifact.get("file_s3_url"),
                "sha256": artifact.get("sha256"),
                "file_type": artifact.get("file_type"),
                "content_type": artifact.get("content_type"),
                "original_filename": artifact.get("original_filename"),
                "active": True,
            }
        if not self._viewer_can_access_all(viewer, include_unapproved=include_unapproved):
            raise NotFoundError(f"Version {version} of artifact {artifact_id} not found.")
        version_doc = self.versions.get_version(artifact_id, int(version))
        if version_doc is None or version_doc.get("status") != VERSION_AVAILABLE:
            raise NotFoundError(f"Version {version} of artifact {artifact_id} not found.")
        return {
            "version": int(version),
            "file_s3_url": version_doc.get("file_s3_url"),
            "sha256": version_doc.get("sha256"),
            "file_type": version_doc.get("file_type"),
            "content_type": version_doc.get("content_type"),
            "original_filename": version_doc.get("original_filename"),
            "active": False,
        }

    def download_with_meta(
        self,
        id: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
        version: Optional[int] = None,
    ):
        """
        Download a file of the artifact (the active version by default).

        :return: (stream, filename, content_type, {"version", "sha256"})
        """
        artifact = self.get(
            id,
            viewer=viewer,
            include_unapproved=include_unapproved,
        )
        served = self._served_file(
            artifact, version, viewer, include_unapproved=include_unapproved
        )

        minio_client = self._get_storage_client()

        # Extract bucket and object name from file_s3_url
        try:
            bucket_name, object_name = self._parse_s3_url(served["file_s3_url"], id)
        except Exception as e:
            raise DataError(f"Failed to parse S3 URL for artifact {id}: {e}")

        try:
            response = minio_client.get_object(bucket_name, object_name)
            # Don't read() or close() - return the response object directly
        except S3Error as e:
            logger.error(f"Failed to download file from MinIO: {e}")
            raise InternalError(f"Failed to download file from storage: {e}")

        if served["active"]:
            filename = self._artifact_download_name(artifact, object_name)
        else:
            filename = served.get("original_filename") or object_name.split("/")[-1]
        content_type = self._guess_download_content_type(
            filename,
            served.get("content_type") or served.get("file_type"),
        )
        return response, filename, content_type, {
            "version": served["version"],
            "sha256": served.get("sha256"),
        }

    def download(
        self,
        id: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
        version: Optional[int] = None,
    ):
        """
        Download the file associated with the artifact.

        :param id: The ID of the artifact.
        :return: Tuple of (file_content, filename, content_type)
        """
        response, filename, content_type, _ = self.download_with_meta(
            id, viewer, include_unapproved=include_unapproved, version=version
        )
        return response, filename, content_type

    def presign(
        self,
        id: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
        version: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Generate a temporary presigned URL for a file of the artifact (the
        active version by default).

        :param id: The ID of the artifact.
        :return: Dict with the presigned URL and expiry information.
        """
        artifact = self.get(
            id,
            viewer=viewer,
            include_unapproved=include_unapproved,
        )
        served = self._served_file(
            artifact, version, viewer, include_unapproved=include_unapproved
        )

        try:
            bucket_name, object_name = self._parse_s3_url(served["file_s3_url"], id)
        except Exception as e:
            raise DataError(f"Failed to parse S3 URL for artifact {id}: {e}")

        expires_in = self._get_presign_expiry_seconds()
        minio_client = self._get_public_storage_client()

        try:
            url = minio_client.presigned_get_object(
                bucket_name,
                object_name,
                expires=timedelta(seconds=expires_in),
            )
        except S3Error as e:
            logger.error(f"Failed to presign file from MinIO: {e}")
            raise InternalError(f"Failed to presign file from storage: {e}")

        return {
            "artifact_id": str(artifact["id"]),
            "url": url,
            "expires_in": expires_in,
            "version": served["version"],
            "sha256": served.get("sha256"),
        }

    # ------------------------------------------------------------------ #
    # Metadata
    # ------------------------------------------------------------------ #

    def patch(self, urn, spec):
        raise NotImplementedError(
            "Use Artifact.update_metadata(id, spec, principal): every change is attributed."
        )

    def update_metadata(
        self, artifact_id: str, spec: Dict[str, Any], principal: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Change title / description / language (and, for artifacts without a
        stored file, file_type). Never creates a version; recorded in history
        with before and after.
        """
        try:
            data = self.update_schema.model_validate(spec)
        except Exception as e:
            raise DataError(f"Invalid data for updating artifact: {e}")
        updates = data.model_dump(mode="json", exclude_unset=True)

        # A title cannot be removed, only replaced.
        if updates.get("title") is None:
            updates.pop("title", None)

        for _ in range(_WRITE_RETRIES):
            doc, seq_no, primary_term = self._read_live(artifact_id)
            self._ensure_parent_visible(doc.get("parent_urn", ""), principal)
            candidate = dict(updates)
            # file_type follows the stored file (its extension); it changes by
            # uploading a version. The console always sends the current value.
            if candidate.get("file_type") is None or parse_s3_url(doc.get("file_s3_url")):
                candidate.pop("file_type", None)
            else:
                candidate["file_type"] = self._normalize_file_type(
                    candidate["file_type"], strict=True
                )

            before, after = metadata_changes(doc, candidate)
            if not after:
                return self._normalize_artifact_document(doc)

            ptype, state = self._parent_state(doc)
            if state == PARENT_PUBLISHED:
                raise ConflictError(
                    "Published guides cannot be modified. Unpublish the guide first."
                )

            updated = {**doc, **after, "updated_at": now_iso()}
            try:
                self.versions.write_artifact(updated, seq_no, primary_term)
            except StaleWrite:
                continue
            self._record(
                updated,
                EVENT_METADATA_UPDATED,
                actor_fields(principal),
                version=updated.get("active_version"),
                before=before,
                after=after,
            )
            self._invalidate_parent(updated)
            return self._normalize_artifact_document(updated)

        raise ConflictError(
            f"Artifact {artifact_id} kept changing while it was being updated; reload and retry."
        )

    # ------------------------------------------------------------------ #
    # Deletion
    # ------------------------------------------------------------------ #

    def _remove_objects(self, urls: List[Optional[str]]) -> int:
        """Remove storage objects; already-missing ones count as removed."""
        minio_client = None
        removed = 0
        for url in {u for u in urls if u}:
            parsed = parse_s3_url(url)
            if parsed is None:
                continue
            minio_client = minio_client or self._get_storage_client()
            try:
                minio_client.remove_object(parsed[0], parsed[1])
                removed += 1
            except S3Error as e:
                if getattr(e, "code", None) in ("NoSuchKey", "NoSuchObject"):
                    continue
                logger.error("Failed to delete storage object %s: %s", url, e)
                raise InternalError(f"Failed to delete file from storage: {e}")
        return removed

    def delete_entity(
        self,
        urn: str,
        actor: Dict[str, Any] | None = None,
        *,
        purge: bool = False,
        reason: Optional[str] = None,
        enforce_parent_rules: bool = True,
    ):
        identifier = self.get_identifier(urn)
        self.invalidate_cache(identifier)
        return self.delete(
            identifier,
            actor=actor,
            purge=purge,
            reason=reason,
            enforce_parent_rules=enforce_parent_rules,
        )

    def delete(
        self,
        urn: str,
        actor: Dict[str, Any] | None = None,
        *,
        purge: bool = False,
        reason: Optional[str] = None,
        enforce_parent_rules: bool = True,
    ) -> Dict[str, Any]:
        """
        Soft-delete an artifact: it disappears from its parent and from every
        read, while its files, versions and history are kept. `purge` (admin)
        also removes every stored file of every version.

        Deleting changes what the parent serves, so it follows the activation
        rule (admin only on reviewed or active parents, refused on a published
        guide). A parent's own deletion cascades here with
        `enforce_parent_rules=False`: the parent's rules already applied.
        """
        if purge and actor is not None and not is_admin(actor):
            raise AuthorizationError("Only an admin may purge an artifact's files.")

        artifact = self.get(urn, include_unapproved=True, include_deleted=purge)
        parent_urn = artifact.get("parent_urn")
        artifact_id = str(artifact.get("id"))
        who = actor_fields(actor)
        already_deleted = artifact.get("status") == ARTIFACT_DELETED

        if enforce_parent_rules and not already_deleted:
            self._enforce_served_file_rules(
                parent_urn, actor, action="remove a file from", hint="Ask an admin."
            )

        if parent_urn and str(parent_urn).startswith("urn:textbook:"):
            from entities.textbook_passages import TEXTBOOK_PASSAGE

            TEXTBOOK_PASSAGE.delete_for_textbook(parent_urn, artifact_id=artifact_id)

        # The artifact is marked first, so an upload that is still running
        # finds it gone (and, after a purge, removes its own late file).
        updated = None
        for _ in range(_WRITE_RETRIES):
            read = self.versions.read_artifact(artifact_id)
            if read is None:
                raise NotFoundError(f"Artifact with ID {urn} not found.")
            doc, seq_no, primary_term = read
            updated = {
                **doc,
                "status": ARTIFACT_DELETED,
                "deleted_at": doc.get("deleted_at") or now_iso(),
                "deleted_by": doc.get("deleted_by") or who["actor"],
                "updated_at": now_iso(),
            }
            if purge:
                updated["purged_at"] = doc.get("purged_at") or now_iso()
            try:
                self.versions.write_artifact(updated, seq_no, primary_term)
                break
            except StaleWrite:
                updated = None
                continue
        if updated is None:
            raise ConflictError(f"Artifact {urn} kept changing while it was being deleted; retry.")

        removed = 0
        if purge:
            removed = self._purge_all_versions(updated, who)

        self._record(
            updated,
            EVENT_ARTIFACT_PURGED if purge else EVENT_ARTIFACT_DELETED,
            who,
            version=updated.get("active_version"),
            before={"status": artifact.get("status")},
            after={"status": ARTIFACT_DELETED},
            details={"reason": reason, "objects_removed": removed} if (reason or purge) else None,
        )

        if parent_urn:
            self.invalidate_cache(parent_urn)

        result = {"deleted": urn}
        if purge:
            result["purged"] = True
            result["objects_removed"] = removed
        return result

    def _purge_all_versions(
        self, artifact: Dict[str, Any], who: Dict[str, Optional[str]]
    ) -> int:
        """
        Remove every file of the artifact and leave purged tombstones. Lists
        again after a pass, to catch a version reserved by an upload that
        started before the artifact was marked deleted. Returns how many
        distinct files were removed (the active one is mirrored on the
        artifact and counted once).
        """
        artifact_id = str(artifact["id"])
        removed_urls = set()
        if parse_s3_url(artifact.get("file_s3_url")):
            self._remove_objects([artifact.get("file_s3_url")])
            removed_urls.add(artifact.get("file_s3_url"))
        if not is_versioned(artifact) and self.versions.get_version(artifact_id, 1) is None:
            # Never migrated: leave a v1 tombstone so its history says so.
            tombstone = legacy_version_one(artifact)
            tombstone.update(
                status=VERSION_PURGED,
                deleted_at=artifact.get("deleted_at"),
                deleted_by=who.get("actor"),
                purged_at=artifact.get("purged_at"),
                purged_by=who.get("actor"),
            )
            self.versions.reserve_version(tombstone)
        for _ in range(3):
            pending = [
                v for v in self.versions.list_versions(artifact_id)
                if v.get("status") != VERSION_PURGED
            ]
            if not pending:
                break
            for version_doc in pending:
                self._purge_version(artifact_id, int(version_doc["version"]), who)
                if parse_s3_url(version_doc.get("file_s3_url")):
                    removed_urls.add(version_doc.get("file_s3_url"))
        return len(removed_urls)

ARTIFACT = Artifact()
