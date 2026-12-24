"""
Artifact versions and history: Elasticsearch persistence.

The rules live in ``artifact_versioning`` (no backend imports); this module
only stores and reads. Three kinds of writes happen here:

- version documents in ``artifact_versions`` — created with ``op_type=create``
  under the deterministic id ``{artifact_id}:v{n}``, which is what reserves a
  version number against a concurrent upload;
- events in ``artifact_events`` — independent append-only documents, so two
  writers never conflict;
- the artifact document itself — always written conditionally on the
  ``_seq_no``/``_primary_term`` it was read at, so a concurrent change is a
  ``StaleWrite`` instead of a silently lost update.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Mapping, Optional, Tuple

from artifact_versioning import (
    EVENTS_INDEX,
    STALE_REASON_VERSION_CHANGED,
    VERSIONS_INDEX,
    now_iso,
    summarize_source_refs,
    version_doc_id,
)
from backend.elastic import ELASTIC_CLIENT

logger = logging.getLogger(__name__)

ARTIFACTS_INDEX = "artifacts"
PASSAGES_INDEX = "textbook_passages"
GUIDELINES_INDEX = "guidelines"

# Generic "set these fields" script for update_by_query: the fields travel as
# params, so one script serves every bulk flag change.
_SET_FIELDS_SCRIPT = (
    "for (entry in params.fields.entrySet()) "
    "{ ctx._source[entry.getKey()] = entry.getValue(); }"
)
# Upper bound on documents one derived-data refresh may rewrite.
_MAX_DERIVED_DOCS = 200_000
# Version and event writes refresh their (small, rarely written) index at once:
# "wait_for" would park each of an upload's several sequential writes until the
# next scheduled refresh, up to a second apiece. Artifact writes keep
# "wait_for", like every other entity write in this service.
_SMALL_INDEX_REFRESH = True


class StaleWrite(Exception):
    """The artifact document changed between our read and our write."""


def _status_of(exc: Exception) -> Optional[int]:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "meta", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _hits(response: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], int]:
    hits = response.get("hits", {})
    total = hits.get("total", 0)
    if isinstance(total, Mapping):
        total = total.get("value", 0)
    return [dict(hit.get("_source") or {}) for hit in hits.get("hits", [])], int(total or 0)


def _current_version_clause(active_version: int) -> Dict[str, Any]:
    """Derived records cut from the active version (absent = version 1)."""
    exact = {"term": {"artifact_version": int(active_version)}}
    if int(active_version) != 1:
        return exact
    return {
        "bool": {
            "should": [
                exact,
                {"bool": {"must_not": {"exists": {"field": "artifact_version"}}}},
            ],
            "minimum_should_match": 1,
        }
    }


class ArtifactVersionStore:
    versions_index = VERSIONS_INDEX
    events_index = EVENTS_INDEX
    artifacts_index = ARTIFACTS_INDEX

    @property
    def es(self):
        return ELASTIC_CLIENT.client

    # ------------------------------------------------------------------ #
    # Artifact document (conditional writes)
    # ------------------------------------------------------------------ #

    def read_artifact(self, artifact_id: str) -> Optional[Tuple[Dict[str, Any], int, int]]:
        try:
            response = self.es.get(index=self.artifacts_index, id=str(artifact_id))
        except Exception as e:
            if _status_of(e) == 404:
                return None
            raise
        return (
            dict(response["_source"]),
            response["_seq_no"],
            response["_primary_term"],
        )

    def write_artifact(
        self, document: Dict[str, Any], seq_no: int, primary_term: int
    ) -> None:
        try:
            self.es.index(
                index=self.artifacts_index,
                id=str(document["id"]),
                document=document,
                if_seq_no=seq_no,
                if_primary_term=primary_term,
                refresh="wait_for",
            )
        except Exception as e:
            if _status_of(e) == 409:
                raise StaleWrite(str(document["id"])) from e
            raise

    # ------------------------------------------------------------------ #
    # Versions
    # ------------------------------------------------------------------ #

    def reserve_version(self, document: Dict[str, Any]) -> bool:
        """Create a version document; False if that number is already taken."""
        try:
            self.es.index(
                index=self.versions_index,
                id=document["id"],
                document=document,
                op_type="create",
                refresh=_SMALL_INDEX_REFRESH,
            )
            return True
        except Exception as e:
            if _status_of(e) == 409:
                return False
            raise

    def save_version(self, document: Dict[str, Any]) -> None:
        self.es.index(
            index=self.versions_index,
            id=document["id"],
            document=document,
            refresh=_SMALL_INDEX_REFRESH,
        )

    def delete_version_doc(self, artifact_id: str, version: int) -> None:
        try:
            self.es.delete(
                index=self.versions_index,
                id=version_doc_id(artifact_id, version),
                refresh=_SMALL_INDEX_REFRESH,
            )
        except Exception as e:
            if _status_of(e) != 404:
                raise

    def read_version(
        self, artifact_id: str, version: int
    ) -> Optional[Tuple[Dict[str, Any], int, int]]:
        """A version with the sequence numbers a conditional write needs."""
        try:
            response = self.es.get(
                index=self.versions_index, id=version_doc_id(artifact_id, version)
            )
        except Exception as e:
            if _status_of(e) == 404:
                return None
            raise
        return (
            dict(response["_source"]),
            response["_seq_no"],
            response["_primary_term"],
        )

    def write_version(
        self, document: Dict[str, Any], seq_no: int, primary_term: int
    ) -> None:
        """Change a version only if nobody changed it since it was read: a
        status transition must not overwrite a concurrent purge (or the
        reverse)."""
        try:
            self.es.index(
                index=self.versions_index,
                id=document["id"],
                document=document,
                if_seq_no=seq_no,
                if_primary_term=primary_term,
                refresh=_SMALL_INDEX_REFRESH,
            )
        except Exception as e:
            if _status_of(e) == 409:
                raise StaleWrite(str(document["id"])) from e
            raise

    def get_version(self, artifact_id: str, version: int) -> Optional[Dict[str, Any]]:
        try:
            response = self.es.get(
                index=self.versions_index, id=version_doc_id(artifact_id, version)
            )
        except Exception as e:
            if _status_of(e) == 404:
                return None
            raise
        return dict(response["_source"])

    def list_versions(self, artifact_id: str) -> List[Dict[str, Any]]:
        response = self.es.search(
            index=self.versions_index,
            query={"bool": {"filter": [{"term": {"artifact_id": str(artifact_id)}}]}},
            sort=[{"version": {"order": "asc"}}],
            size=10_000,
        )
        return _hits(response)[0]

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #

    @staticmethod
    def new_event_id() -> str:
        return str(uuid.uuid4())

    def append_event(self, event: Dict[str, Any], *, create_only: bool = False) -> bool:
        """
        Append one history entry. `create_only` makes a deterministic id
        idempotent (the migration event): an existing one is left alone.
        """
        kwargs: Dict[str, Any] = {}
        if create_only:
            kwargs["op_type"] = "create"
        try:
            self.es.index(
                index=self.events_index,
                id=event["id"],
                document=event,
                refresh=_SMALL_INDEX_REFRESH,
                **kwargs,
            )
            return True
        except Exception as e:
            if create_only and _status_of(e) == 409:
                return False
            raise

    def list_events(
        self, artifact_id: str, *, limit: int = 50, offset: int = 0
    ) -> Tuple[List[Dict[str, Any]], int]:
        response = self.es.search(
            index=self.events_index,
            query={"bool": {"filter": [{"term": {"artifact_id": str(artifact_id)}}]}},
            sort=[{"at": {"order": "desc"}}, {"id": {"order": "desc"}}],
            size=int(limit),
            from_=int(offset),
            track_total_hits=True,
        )
        return _hits(response)

    # ------------------------------------------------------------------ #
    # Derived data
    # ------------------------------------------------------------------ #

    def mark_passages(self, artifact_id: str, active_version: int) -> Dict[str, Any]:
        """
        Flag the artifact's passages against its active version.

        Passages cut from another version become stale; passages cut from this
        one stop being stale (a rollback un-stales them). Only documents whose
        flag actually changes are rewritten, so `stale_since` keeps the first
        time a passage went out of date.
        """
        artifact_filter = {"term": {"artifact_id": str(artifact_id)}}
        current = _current_version_clause(active_version)
        now = now_iso()

        marked = ELASTIC_CLIENT.update_by_query(
            PASSAGES_INDEX,
            {
                "bool": {
                    "filter": [artifact_filter],
                    "must_not": [current, {"term": {"stale": True}}],
                }
            },
            script_source=_SET_FIELDS_SCRIPT,
            params={
                "fields": {
                    "stale": True,
                    "stale_since": now,
                    "stale_reason": STALE_REASON_VERSION_CHANGED,
                }
            },
            max_docs=_MAX_DERIVED_DOCS,
        )
        cleared = ELASTIC_CLIENT.update_by_query(
            PASSAGES_INDEX,
            {"bool": {"filter": [artifact_filter, current, {"term": {"stale": True}}]}},
            script_source=_SET_FIELDS_SCRIPT,
            params={"fields": {"stale": False, "stale_since": None, "stale_reason": None}},
            max_docs=_MAX_DERIVED_DOCS,
        )
        counts = self.passage_counts(artifact_id, active_version)
        counts["newly_stale"] = int(marked.get("updated", 0))
        counts["no_longer_stale"] = int(cleared.get("updated", 0))
        return counts

    def passage_counts(self, artifact_id: str, active_version: int) -> Dict[str, Any]:
        artifact_filter = {"term": {"artifact_id": str(artifact_id)}}
        total = ELASTIC_CLIENT.count_by_query(
            PASSAGES_INDEX, {"bool": {"filter": [artifact_filter]}}
        )
        current = ELASTIC_CLIENT.count_by_query(
            PASSAGES_INDEX,
            {"bool": {"filter": [artifact_filter, _current_version_clause(active_version)]}},
        )
        return {
            "total": total,
            "from_active_version": current,
            "from_other_versions": max(total - current, 0),
            "active_version": int(active_version),
        }

    def guideline_refs_summary(
        self, guide_urn: str, artifact_id: str, active_version: int
    ) -> Dict[str, Any]:
        """Read-only: guidelines are editorial records, a new file does not rewrite them."""
        guidelines = ELASTIC_CLIENT.search_documents(
            GUIDELINES_INDEX,
            {"bool": {"filter": [{"term": {"guide_urn": guide_urn}}]}},
            size=10_000,
            source_includes=["id", "source_refs"],
        )
        summary = summarize_source_refs(guidelines, artifact_id, active_version)
        summary["active_version"] = int(active_version)
        return summary


ARTIFACT_VERSIONS = ArtifactVersionStore()
