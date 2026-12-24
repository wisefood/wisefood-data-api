#!/usr/bin/env python
"""
Backfill artifact versions: every artifact uploaded before versioning becomes
its own version 1.

For each artifact without an `active_version`:

- stream its stored object once (chunked, never whole in memory) to get the
  sha256 and the real size;
- create version 1 under the deterministic id `{artifact_id}:v1` with
  `op_type=create`, **keeping the existing object key** (nothing is copied or
  moved), `source: migration`, uploaded_by = the artifact's creator,
  uploaded_at = its created_at;
- set `active_version=1`, `latest_version=1` and the mirrored provenance on the
  artifact, conditionally on the `_seq_no` it was read at (a live write that
  happens in between wins, and the artifact is re-read);
- append a `migration` event under the deterministic id `{artifact_id}:migration`.

A second pass fills the checksum of any available version that has none (the
service adopts legacy artifacts as v1 without hashing them during a request).

Safe to run twice and on a live system: versioned artifacts are skipped, every
create is idempotent, every artifact write is conditional. It refuses to write
unless the new code is the code serving: its indices and fields must exist,
and its heartbeat (deployment_marker.py) must be fresh and older than the
settle period of a rolling update. So the order is always: deploy, wait for the
rollout to finish, then migrate; and it refuses after a rollback.

The dry run only stats objects (no download) unless --hash-in-dry-run.

Dry run is the default. Run inside the catalog pod, which already has the
environment (ELASTIC_HOST, MINIO_ENDPOINT, MINIO_ROOT, MINIO_ROOT_PASSWORD):

    python /app/scripts/migrate_artifact_versions.py --dry-run
    python /app/scripts/migrate_artifact_versions.py --apply

Options: --artifact ID (repeatable), --parent URN, --limit N (both passes),
--skip-checksums, --hash-in-dry-run, --confirm-no-old-pods (skip only the
rollout settle wait, after `kubectl rollout status`), --actor NAME (recorded
on the events).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import deployment_marker  # noqa: E402
from artifact_versioning import (  # noqa: E402
    EVENT_MIGRATION,
    EVENTS_INDEX,
    VERSION_AVAILABLE,
    VERSIONS_INDEX,
    build_event,
    is_versioned,
    migration_event_id,
    parse_s3_url,
    plan_artifact_migration,
    sha256_stream,
    version_doc_id,
)

logger = logging.getLogger("migrate_artifact_versions")

ARTIFACTS_INDEX = "artifacts"
# Fields the new service adds to `artifacts` at startup. If they are missing
# the old code is still running, and writing them now would break its reads.
REQUIRED_ARTIFACT_FIELDS = ("active_version", "latest_version", "sha256", "status")
PAGE_SIZE = 200
CHUNK = 1024 * 1024
WRITE_RETRIES = 3
# During --apply the heartbeat is checked again this often, so a rollback that
# starts mid-run stops the run.
RECHECK_EVERY_ARTIFACTS = 25
RECHECK_EVERY_SECONDS = 60


def _status(exc: Exception) -> Optional[int]:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "meta", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


class Migration:
    def __init__(
        self,
        es,
        storage,
        *,
        apply: bool,
        actor: str = "migration",
        artifact_ids: Optional[Iterable[str]] = None,
        parent_urn: Optional[str] = None,
        limit: Optional[int] = None,
        fill_checksums: bool = True,
        hash_in_dry_run: bool = False,
        confirm_no_old_pods: bool = False,
        echo: Callable[[str], None] = lambda line: None,
    ):
        self.es = es
        self.storage = storage
        self.apply = apply
        self.actor = {"actor": actor, "actor_sub": None}
        self.artifact_ids = [str(a) for a in artifact_ids] if artifact_ids else None
        self.parent_urn = parent_urn
        self.limit = limit
        self.fill_checksums = fill_checksums
        self.hash_objects = apply or hash_in_dry_run
        self.confirm_no_old_pods = confirm_no_old_pods
        self.echo = echo
        self.summary: Dict[str, Any] = {
            "mode": "apply" if apply else "dry-run",
            "scanned": 0,
            "already_versioned": 0,
            "migrated" if apply else "would_migrate": 0,
            "without_stored_object": 0,
            "object_missing": 0,
            "size_mismatch": 0,
            "lost_race_skipped": 0,
            "checksums_filled" if apply else "checksums_would_fill": 0,
            "warnings": [],
            "errors": [],
        }

    # ------------------------------------------------------------------ #
    # Preflight
    # ------------------------------------------------------------------ #

    def preflight(self) -> List[str]:
        problems = []
        for index in (VERSIONS_INDEX, EVENTS_INDEX, ARTIFACTS_INDEX):
            try:
                if not self.es.indices.exists(index=index):
                    problems.append(f"index {index} does not exist")
            except Exception as e:  # pragma: no cover - network
                problems.append(f"cannot check index {index}: {e}")
        try:
            mapping = self.es.indices.get_mapping(index=ARTIFACTS_INDEX)
            properties = mapping[ARTIFACTS_INDEX]["mappings"].get("properties", {})
            for field in REQUIRED_ARTIFACT_FIELDS:
                if field not in properties:
                    problems.append(f"artifacts mapping lacks {field}")
        except Exception as e:
            problems.append(f"cannot read the artifacts mapping: {e}")
        try:
            marker = deployment_marker.read_marker(self.es)
        except Exception as e:
            marker = None
            problems.append(f"cannot read the deployment marker: {e}")
        self.summary["marker"] = marker
        problems.extend(
            deployment_marker.assess(marker, allow_unsettled=self.confirm_no_old_pods)
        )
        return problems

    def still_serving(self) -> List[str]:
        """Mid-run re-check: the new code must still be heartbeating (the
        settle period was checked before the run started)."""
        try:
            marker = deployment_marker.read_marker(self.es)
        except Exception as e:
            return [f"cannot read the deployment marker: {e}"]
        return deployment_marker.assess(marker, allow_unsettled=True)

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #

    def _query(self) -> Dict[str, Any]:
        filters: List[Dict[str, Any]] = []
        if self.artifact_ids:
            filters.append({"terms": {"id": self.artifact_ids}})
        if self.parent_urn:
            filters.append({"term": {"parent_urn": self.parent_urn}})
        return {"bool": {"filter": filters}} if filters else {"match_all": {}}

    def iter_artifact_ids(self) -> Iterable[str]:
        offset = 0
        seen = 0
        while True:
            response = self.es.search(
                index=ARTIFACTS_INDEX,
                query=self._query(),
                sort=[{"id": {"order": "asc"}}],
                size=PAGE_SIZE,
                from_=offset,
            )
            hits = response["hits"]["hits"]
            if not hits:
                return
            for hit in hits:
                source = hit.get("_source") or {}
                identifier = source.get("id") or hit.get("_id")
                if identifier is None:
                    continue
                yield str(identifier)
                seen += 1
                if self.limit is not None and seen >= self.limit:
                    return
            if len(hits) < PAGE_SIZE:
                return
            offset += len(hits)

    def _get(self, index: str, identifier: str):
        try:
            return self.es.get(index=index, id=identifier)
        except Exception as e:
            if _status(e) == 404:
                return None
            raise

    def object_info(self, s3_url: Optional[str]) -> Optional[Dict[str, Any]]:
        """None when there is no stored object to look at."""
        parsed = parse_s3_url(s3_url)
        if parsed is None:
            return None
        bucket, key = parsed
        try:
            stat = self.storage.stat_object(bucket, key)
        except Exception as e:
            if getattr(e, "code", None) in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
                return {"exists": False}
            raise
        if not self.hash_objects:
            # Dry run: existence and size are enough to report, and reading
            # every object of a live MinIO just to print a summary is not.
            return {
                "exists": True,
                "size": getattr(stat, "size", None),
                "sha256": None,
                "content_type": getattr(stat, "content_type", None),
            }
        response = self.storage.get_object(bucket, key)
        try:
            if hasattr(response, "stream"):
                chunks = response.stream(CHUNK)
            else:  # pragma: no cover - minio always offers stream()
                chunks = iter(lambda: response.read(CHUNK), b"")
            digest, size = sha256_stream(chunks)
        finally:
            for closer in ("close", "release_conn"):
                if hasattr(response, closer):
                    try:
                        getattr(response, closer)()
                    except Exception:
                        pass
        return {
            "exists": True,
            "size": size,
            "sha256": digest,
            "content_type": getattr(stat, "content_type", None),
        }

    # ------------------------------------------------------------------ #
    # One artifact
    # ------------------------------------------------------------------ #

    def migrate_one(self, artifact_id: str) -> None:
        info_cache: Dict[str, Any] = {}
        for _ in range(WRITE_RETRIES):
            got = self._get(ARTIFACTS_INDEX, artifact_id)
            if got is None:
                return
            artifact = dict(got["_source"])
            if is_versioned(artifact):
                self.summary["already_versioned"] += 1
                return

            if "info" not in info_cache:
                info_cache["info"] = self.object_info(artifact.get("file_s3_url"))
            info = info_cache["info"]
            existing = self._get(VERSIONS_INDEX, version_doc_id(artifact_id, 1))
            plan = plan_artifact_migration(
                artifact,
                existing_v1=existing["_source"] if existing else None,
                object_info=info,
            )
            if plan["action"] == "skip":
                self.summary["already_versioned"] += 1
                return

            if info is None:
                self.summary["without_stored_object"] += 1
            for warning in plan["warnings"]:
                if warning == "object_missing":
                    self.summary["object_missing"] += 1
                elif warning.startswith("size_mismatch"):
                    self.summary["size_mismatch"] += 1
                self.summary["warnings"].append({"artifact_id": artifact_id, "warning": warning})

            if not self.apply:
                self.summary["would_migrate"] += 1
                self.echo(f"would migrate {artifact_id} ({artifact.get('parent_urn')})")
                return

            if plan["version_doc"] is not None:
                try:
                    self.es.index(
                        index=VERSIONS_INDEX,
                        id=plan["version_doc"]["id"],
                        document=plan["version_doc"],
                        op_type="create",
                        refresh=False,
                    )
                except Exception as e:
                    if _status(e) != 409:
                        raise
                    continue  # someone created v1 meanwhile: re-plan with it
            elif existing and plan.get("existing_v1_patch"):
                current_v1 = dict(existing["_source"])
                patch = {
                    k: v
                    for k, v in plan["existing_v1_patch"].items()
                    if v is not None and current_v1.get(k) in (None, "")
                }
                if patch:
                    try:
                        self.es.index(
                            index=VERSIONS_INDEX,
                            id=current_v1["id"],
                            document={**current_v1, **patch},
                            if_seq_no=existing["_seq_no"],
                            if_primary_term=existing["_primary_term"],
                            refresh=False,
                        )
                    except Exception as e:
                        if _status(e) != 409:
                            raise
                        continue

            updated = {**artifact, **plan["artifact_update"]}
            try:
                self.es.index(
                    index=ARTIFACTS_INDEX,
                    id=artifact_id,
                    document=updated,
                    if_seq_no=got["_seq_no"],
                    if_primary_term=got["_primary_term"],
                    refresh=False,
                )
            except Exception as e:
                if _status(e) == 409:
                    continue  # a live write won; re-read and decide again
                raise

            try:
                self.es.index(
                    index=EVENTS_INDEX,
                    id=migration_event_id(artifact_id),
                    document=build_event(
                        artifact_id=artifact_id,
                        parent_urn=artifact.get("parent_urn"),
                        event=EVENT_MIGRATION,
                        actor=self.actor,
                        event_id=migration_event_id(artifact_id),
                        version=1,
                        note="Backfilled as version 1 (existing object kept).",
                        after={
                            "sha256": updated.get("sha256"),
                            "file_size": updated.get("file_size"),
                            "file_s3_url": updated.get("file_s3_url"),
                        },
                        details={"warnings": plan["warnings"]},
                    ),
                    op_type="create",
                    refresh=False,
                )
            except Exception as e:
                if _status(e) != 409:
                    raise
            self.summary["migrated"] += 1
            self.echo(f"migrated {artifact_id}")
            return
        self.summary["lost_race_skipped"] += 1
        self.summary["warnings"].append(
            {"artifact_id": artifact_id, "warning": "kept changing; run again"}
        )

    # ------------------------------------------------------------------ #
    # Checksums of versions adopted without one
    # ------------------------------------------------------------------ #

    def fill_missing_checksums(self) -> None:
        filters: List[Dict[str, Any]] = [
            {"term": {"status": VERSION_AVAILABLE}},
            {"exists": {"field": "file_s3_url"}},
        ]
        if self.artifact_ids:
            filters.append({"terms": {"artifact_id": self.artifact_ids}})
        if self.parent_urn:
            filters.append({"term": {"parent_urn": self.parent_urn}})
        query = {"bool": {"filter": filters, "must_not": [{"exists": {"field": "sha256"}}]}}
        try:
            response = self.es.search(index=VERSIONS_INDEX, query=query, size=10_000)
        except Exception as e:
            if _status(e) == 404:
                return
            raise
        key = "checksums_filled" if self.apply else "checksums_would_fill"
        for hit in response["hits"]["hits"]:
            if self.limit is not None and self.summary[key] >= self.limit:
                break
            version_doc = dict(hit["_source"])
            if not self.apply:
                self.summary[key] += 1
                continue
            info = self.object_info(version_doc.get("file_s3_url"))
            if not info or not info.get("exists"):
                self.summary["warnings"].append(
                    {"artifact_id": version_doc.get("artifact_id"), "warning": f"v{version_doc.get('version')} object_missing"}
                )
                continue
            got = self._get(VERSIONS_INDEX, version_doc["id"])
            if got is None:
                continue
            current = dict(got["_source"])
            if current.get("sha256"):
                continue
            current["sha256"] = info["sha256"]
            current["file_size"] = info["size"]
            current["content_type"] = current.get("content_type") or info.get("content_type")
            try:
                self.es.index(
                    index=VERSIONS_INDEX,
                    id=current["id"],
                    document=current,
                    if_seq_no=got["_seq_no"],
                    if_primary_term=got["_primary_term"],
                    refresh=False,
                )
            except Exception as e:
                if _status(e) == 409:
                    continue
                raise
            self._mirror_checksum(current)
            self.summary[key] += 1

    def _mirror_checksum(self, version_doc: Dict[str, Any]) -> None:
        for _ in range(WRITE_RETRIES):
            got = self._get(ARTIFACTS_INDEX, str(version_doc["artifact_id"]))
            if got is None:
                return
            artifact = dict(got["_source"])
            if artifact.get("active_version") != version_doc.get("version") or artifact.get("sha256"):
                return
            artifact["sha256"] = version_doc["sha256"]
            artifact["file_size"] = version_doc["file_size"]
            artifact["content_type"] = artifact.get("content_type") or version_doc.get("content_type")
            try:
                self.es.index(
                    index=ARTIFACTS_INDEX,
                    id=str(artifact["id"]),
                    document=artifact,
                    if_seq_no=got["_seq_no"],
                    if_primary_term=got["_primary_term"],
                    refresh=False,
                )
                return
            except Exception as e:
                if _status(e) != 409:
                    raise

    # ------------------------------------------------------------------ #

    def run(self) -> Dict[str, Any]:
        problems = self.preflight()
        if problems:
            self.summary["preflight_problems"] = problems
            if self.apply:
                self.summary["refused"] = (
                    "The new catalog version has not created its indices/fields yet. "
                    "Deploy it first, then run the migration."
                )
                return self.summary
        last_check = time.monotonic()
        for artifact_id in self.iter_artifact_ids():
            if self.apply and (
                self.summary["scanned"] % RECHECK_EVERY_ARTIFACTS == 0
                or time.monotonic() - last_check > RECHECK_EVERY_SECONDS
            ) and self.summary["scanned"]:
                last_check = time.monotonic()
                problems = self.still_serving()
                if problems:
                    self.summary["aborted"] = problems
                    self._refresh()
                    return self.summary
            self.summary["scanned"] += 1
            try:
                self.migrate_one(artifact_id)
            except Exception as e:
                logger.exception("migration failed for %s", artifact_id)
                self.summary["errors"].append({"artifact_id": artifact_id, "error": str(e)})
        # Writes above skip per-document refreshes (reads here are by id, which
        # is real-time); make them searchable once, before the checksum pass
        # searches for versions without one.
        self._refresh()
        if self.fill_checksums:
            try:
                self.fill_missing_checksums()
            except Exception as e:
                logger.exception("checksum pass failed")
                self.summary["errors"].append({"pass": "checksums", "error": str(e)})
            self._refresh()
        return self.summary

    def _refresh(self) -> None:
        if not self.apply:
            return
        for index in (ARTIFACTS_INDEX, VERSIONS_INDEX, EVENTS_INDEX):
            try:
                self.es.indices.refresh(index=index)
            except Exception:
                logger.warning("could not refresh %s", index, exc_info=True)


def _clients():  # pragma: no cover - needs a cluster
    from elasticsearch import Elasticsearch
    from minio import Minio

    es = Elasticsearch(hosts=os.getenv("ELASTIC_HOST", "http://elasticsearch:9200"))
    raw_endpoint = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
    storage = Minio(
        raw_endpoint.replace("https://", "").replace("http://", "").rstrip("/"),
        access_key=os.getenv("MINIO_ROOT", "root"),
        secret_key=os.getenv("MINIO_ROOT_PASSWORD", ""),
        secure=raw_endpoint.startswith("https://"),
        region=os.getenv("MINIO_REGION", "us-east-1"),
    )
    return es, storage


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover - CLI
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (the default)")
    mode.add_argument("--apply", action="store_true", help="write the versions")
    parser.add_argument("--artifact", action="append", help="only this artifact id (repeatable)")
    parser.add_argument("--parent", help="only artifacts of this parent URN")
    parser.add_argument("--limit", type=int, help="stop after N artifacts")
    parser.add_argument("--skip-checksums", action="store_true", help="skip the checksum pass")
    parser.add_argument("--hash-in-dry-run", action="store_true", help="read and hash objects in a dry run too")
    parser.add_argument(
        "--confirm-no-old-pods",
        action="store_true",
        help="skip the rollout settle wait (check `kubectl rollout status` first)",
    )
    parser.add_argument("--actor", default="migration", help="name recorded on the events")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    es, storage = _clients()
    migration = Migration(
        es,
        storage,
        apply=bool(args.apply),
        actor=args.actor,
        artifact_ids=args.artifact,
        parent_urn=args.parent,
        limit=args.limit,
        fill_checksums=not args.skip_checksums,
        hash_in_dry_run=args.hash_in_dry_run,
        confirm_no_old_pods=args.confirm_no_old_pods,
        echo=print if args.verbose else (lambda line: None),
    )
    if not args.apply:
        print("Dry run: nothing will be written. Pass --apply to migrate.", file=sys.stderr)
    summary = migration.run()
    print(json.dumps(summary, indent=2, default=str))
    return 1 if summary.get("refused") or summary.get("aborted") or summary.get("errors") else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
