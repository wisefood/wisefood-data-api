"""
The artifact-versions backfill (scripts/migrate_artifact_versions.py).

It must turn every pre-versioning artifact into version 1 without copying a
byte, write nothing in dry-run mode, change nothing the second time, refuse to
write before the new service has created its indices, and never clobber a
live write that lands in the middle.

Run with:  python -m pytest tests/test_artifact_migration.py
"""

import importlib.util
import unittest
from pathlib import Path

import catalog_fakes as cf  # noqa: F401
from catalog_fakes import FAKE_ES, FAKE_MINIO

from datetime import timedelta

import artifact_versioning as av
import deployment_marker
from es_schema import artifact_index

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_artifact_versions.py"
_spec = importlib.util.spec_from_file_location("migrate_artifact_versions", _SCRIPT)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

GUIDE = "urn:guide:greek-2014"
A1 = "00000000-0000-4000-8000-000000000001"
A2 = "00000000-0000-4000-8000-000000000002"
A3 = "00000000-0000-4000-8000-000000000003"
DATA = {A1: b"%PDF one", A2: b"%PDF two two"}


def seed_legacy(artifact_id, *, data=None, file_size=None, s3=True):
    key = f"guide/greek-2014/{artifact_id}.pdf"
    if data is not None:
        FAKE_MINIO.objects[("catalog", key)] = {"data": data, "content_type": "application/pdf"}
    FAKE_ES.put(
        "artifacts",
        {
            "id": artifact_id,
            "parent_urn": GUIDE,
            "title": f"{artifact_id}.pdf",
            "creator": "curator",
            "created_at": "2025-02-02T10:00:00",
            "updated_at": "2025-02-02T10:00:00",
            "file_url": f"https://wisefood.test/dc/api/v1/artifacts/{artifact_id}/download",
            "file_s3_url": f"s3://catalog/{key}" if s3 else None,
            "file_type": "pdf",
            "file_size": file_size if file_size is not None else len(data or b""),
            "type": "artifact",
        },
    )


def deploy_new_indices(settled=True):
    """What the new service does at startup, and its heartbeat once the
    rollout has settled (or just now, mid-rollout)."""
    FAKE_ES.indices_present.update(
        {"artifacts", "artifact_versions", "artifact_events", "catalog_markers"}
    )
    FAKE_ES.mappings["artifacts"] = artifact_index(384)["mappings"]["properties"]
    now = deployment_marker.utcnow()
    started = now - timedelta(hours=1) if settled else now - timedelta(minutes=2)
    FAKE_ES.put(
        "catalog_markers",
        deployment_marker.next_marker(None, started, "pod-a") | {"heartbeat_at": now.isoformat()},
    )


def run(apply, **kwargs):
    return migration.Migration(FAKE_ES.client, FAKE_MINIO, apply=apply, **kwargs).run()


class MigrationTests(unittest.TestCase):
    def setUp(self):
        cf.reset()
        seed_legacy(A1, data=DATA[A1])
        seed_legacy(A2, data=DATA[A2], file_size=3)  # recorded size is wrong
        seed_legacy(A3, s3=False)  # external link, no stored object
        deploy_new_indices()

    def test_dry_run_writes_nothing(self):
        before = FAKE_ES.snapshot()
        summary = run(apply=False)
        self.assertEqual(FAKE_ES.snapshot(), before)
        self.assertEqual(summary["mode"], "dry-run")
        self.assertEqual(summary["would_migrate"], 3)
        self.assertEqual(summary["size_mismatch"], 1)
        self.assertEqual(summary["without_stored_object"], 1)

    def test_apply_turns_each_artifact_into_version_one(self):
        summary = run(apply=True, actor="ops")
        self.assertEqual(summary["migrated"], 3, summary)
        self.assertEqual(summary["errors"], [])

        for artifact_id in (A1, A2):
            artifact = FAKE_ES.source("artifacts", artifact_id)
            v1 = FAKE_ES.source("artifact_versions", f"{artifact_id}:v1")
            legacy_url = f"s3://catalog/guide/greek-2014/{artifact_id}.pdf"
            self.assertEqual(v1["file_s3_url"], legacy_url)  # no copy
            self.assertEqual(v1["sha256"], av.sha256_hex(DATA[artifact_id]))
            self.assertEqual(v1["file_size"], len(DATA[artifact_id]))
            self.assertEqual(v1["uploaded_by"], "curator")
            self.assertEqual(v1["uploaded_at"], "2025-02-02T10:00:00")
            self.assertEqual(v1["source"], "migration")
            self.assertEqual(artifact["active_version"], 1)
            self.assertEqual(artifact["latest_version"], 1)
            self.assertEqual(artifact["sha256"], v1["sha256"])
            self.assertEqual(artifact["file_s3_url"], legacy_url)
            event = FAKE_ES.source("artifact_events", f"{artifact_id}:migration")
            self.assertEqual(event["event"], "migration")
            self.assertEqual(event["actor"], "ops")

        self.assertEqual(FAKE_ES.source("artifacts", A2)["file_size"], len(DATA[A2]))
        external = FAKE_ES.source("artifact_versions", f"{A3}:v1")
        self.assertIsNone(external["file_s3_url"])
        self.assertEqual(FAKE_ES.source("artifacts", A3)["active_version"], 1)
        self.assertEqual(len(FAKE_MINIO.puts), 0)  # nothing uploaded or copied

    def test_second_run_changes_nothing(self):
        run(apply=True)
        after_first = FAKE_ES.snapshot()
        summary = run(apply=True)
        self.assertEqual(FAKE_ES.snapshot(), after_first)
        self.assertEqual(summary["already_versioned"], 3)
        self.assertEqual(summary["migrated"], 0)

    def test_refuses_to_write_before_the_new_service_is_deployed(self):
        FAKE_ES.indices_present.discard("artifact_versions")
        FAKE_ES.mappings["artifacts"] = {"id": {"type": "keyword"}}
        before = FAKE_ES.snapshot()
        summary = run(apply=True)
        self.assertIn("refused", summary)
        self.assertTrue(summary["preflight_problems"])
        self.assertEqual(FAKE_ES.snapshot(), before)
        # A dry run still reports.
        self.assertEqual(run(apply=False)["would_migrate"], 3)

    def test_missing_object_is_reported_and_migrated(self):
        FAKE_MINIO.objects.pop(("catalog", f"guide/greek-2014/{A1}.pdf"))
        summary = run(apply=True)
        self.assertEqual(summary["object_missing"], 1)
        self.assertIsNone(FAKE_ES.source("artifact_versions", f"{A1}:v1")["sha256"])
        self.assertEqual(FAKE_ES.source("artifacts", A1)["active_version"], 1)

    def test_filters_and_limit(self):
        self.assertEqual(run(apply=True, artifact_ids=[A2])["migrated"], 1)
        self.assertIsNone(FAKE_ES.source("artifacts", A1).get("active_version"))
        self.assertEqual(run(apply=False, limit=1)["scanned"], 1)

    def test_a_live_write_in_between_wins(self):
        original_index = FAKE_ES.client.index
        state = {"raced": False}

        def racing_index(index, id, document, **kwargs):
            if index == "artifacts" and id == A1 and not state["raced"]:
                state["raced"] = True
                current = FAKE_ES.source("artifacts", A1)
                FAKE_ES.write("artifacts", A1, {**current, "title": "edited meanwhile"})
            return original_index(index=index, id=id, document=document, **kwargs)

        FAKE_ES.client.index = racing_index
        try:
            summary = run(apply=True, artifact_ids=[A1])
        finally:
            FAKE_ES.client.index = original_index
        artifact = FAKE_ES.source("artifacts", A1)
        self.assertEqual(artifact["title"], "edited meanwhile")  # not clobbered
        self.assertEqual(artifact["active_version"], 1)  # and still migrated
        self.assertEqual(summary["migrated"], 1)

    def test_checksum_pass_fills_versions_adopted_by_the_service(self):
        # The service adopted A1 as v1 (no checksum) before the migration ran.
        v1 = av.legacy_version_one(FAKE_ES.source("artifacts", A1))
        FAKE_ES.put("artifact_versions", v1)
        artifact = FAKE_ES.source("artifacts", A1)
        FAKE_ES.write("artifacts", A1, {**artifact, "active_version": 1, "latest_version": 1})

        self.assertEqual(run(apply=False)["checksums_would_fill"], 1)
        summary = run(apply=True)
        self.assertEqual(summary["checksums_filled"], 1)
        self.assertEqual(
            FAKE_ES.source("artifact_versions", f"{A1}:v1")["sha256"], av.sha256_hex(DATA[A1])
        )
        self.assertEqual(FAKE_ES.source("artifacts", A1)["sha256"], av.sha256_hex(DATA[A1]))
        self.assertEqual(run(apply=True)["checksums_filled"], 0)


if __name__ == "__main__":
    unittest.main()


_CHECK = Path(__file__).resolve().parents[1] / "scripts" / "check_mapping_sync.py"
_check_spec = importlib.util.spec_from_file_location("check_mapping_sync", _CHECK)
check_mapping_sync = importlib.util.module_from_spec(_check_spec)
_check_spec.loader.exec_module(check_mapping_sync)


class MappingSyncCheckTests(unittest.TestCase):
    """The read-only pre-deploy check of what startup will push."""

    def setUp(self):
        cf.reset()

    def test_reports_new_indices_and_missing_sub_properties(self):
        from es_schema import guideline_index

        for name in check_mapping_sync.INDEX_BUILDERS:
            if name in ("artifact_versions", "artifact_events", "catalog_markers"):
                continue
            FAKE_ES.indices_present.add(name)
            props = check_mapping_sync.INDEX_BUILDERS[name](384)["mappings"]["properties"]
            FAKE_ES.mappings[name] = props
        # The live guidelines index predates source_refs.artifact_version.
        live = guideline_index(384)["mappings"]["properties"]
        live["source_refs"]["properties"].pop("artifact_version")
        FAKE_ES.mappings["guidelines"] = live

        before = FAKE_ES.snapshot()
        plan = check_mapping_sync.plan(FAKE_ES.client, 384)
        self.assertEqual(FAKE_ES.snapshot(), before)
        self.assertEqual(
            sorted(plan["create"]), ["artifact_events", "artifact_versions", "catalog_markers"]
        )
        self.assertEqual(
            plan["push"],
            {
                "guidelines": {
                    "source_refs": {
                        "type": "nested",
                        "properties": {"artifact_version": {"type": "integer"}},
                    }
                }
            },
        )

    def test_index_list_matches_the_service_bootstrap(self):
        import ast

        source = (Path(__file__).resolve().parents[1] / "src" / "backend" / "elastic.py").read_text()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == "INDEX_BUILDERS" for t in node.targets
            ):
                keys = {k.value for k in node.value.keys}
                break
        else:
            self.fail("INDEX_BUILDERS not found in backend/elastic.py")
        self.assertEqual(keys, set(check_mapping_sync.INDEX_BUILDERS))
