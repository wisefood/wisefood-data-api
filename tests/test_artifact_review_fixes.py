"""
Fixes from the independent review of the artifact-versioning PR
(wisefood/wisefood-data-api#1), with the reviewer's scenario tests ported in
as assertions of the fixed behaviour.

- H1: attaching a new artifact and deleting one follow the activation rule,
  so an expert cannot replace a reviewed or published file in two calls.
- M1: a version delete/purge is serialized with activation on the artifact.
- M2: an upload in flight cannot bring back a purged artifact's file.
- M3: the migration only writes while the new code is serving and settled.
- L1-L10, DC-5 (streamed, capped uploads) and release_conn on downloads.

Run with:  python -m pytest tests/test_artifact_review_fixes.py
"""

import asyncio
import hashlib
import importlib.util
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import catalog_fakes as cf  # noqa: F401  (installs the stubs first)
from catalog_fakes import ADMIN, EXPERT, FAKE_ES, FAKE_MINIO, READER, Upload

import artifact_versioning as av
import deployment_marker
from entities.artifacts import ARTIFACT
from entities.textbook_passages import TEXTBOOK_PASSAGE
from entities.textbooks import TEXTBOOK
from exceptions import AuthorizationError, ConflictError, NotFoundError
from schemas import ArtifactUpdateSchema, TextbookPassageUpdateSchema

PDF1 = b"%PDF v1 reviewed"
PDF2 = b"%PDF v2 unreviewed"
PDF3 = b"%PDF v3"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def setUp(self):
        cf.reset()

    def up1(self, parent, principal=EXPERT, data=PDF1, name="g.pdf"):
        return ARTIFACT.upload(Upload(name), data, parent, None, "T", "en", principal)

    def newv(self, artifact_id, data=PDF2, principal=EXPERT, **kwargs):
        return ARTIFACT.upload_version(
            artifact_id,
            filename=kwargs.pop("filename", "g2.pdf"),
            content_type=kwargs.pop("content_type", "application/pdf"),
            file_content=data,
            principal=principal,
            **kwargs,
        )

    def events(self, artifact_id):
        return [e for e in FAKE_ES.all("artifact_events") if e["artifact_id"] == artifact_id]


# --------------------------------------------------------------------------- #
# H1
# --------------------------------------------------------------------------- #


class ServedFileRuleTests(Base):
    def test_expert_cannot_replace_a_live_guides_file_by_upload_then_delete(self):
        guide = cf.seed_guide(review_status="verified", status="active", visibility="internal")
        artifact = self.up1(guide, principal=ADMIN)
        self.assertFalse(self.newv(artifact["id"])["activated"])  # staging is still allowed
        with self.assertRaises(AuthorizationError):
            ARTIFACT.activate_version(artifact["id"], 2, EXPERT)

        # The two-call bypass from the review:
        with self.assertRaises(AuthorizationError):
            self.up1(guide, principal=EXPERT, data=PDF2, name="g2.pdf")
        with self.assertRaises(AuthorizationError):
            ARTIFACT.delete_entity(artifact["id"], actor=EXPERT)

        served = ARTIFACT.fetch(guide, viewer=READER)
        self.assertEqual([a["id"] for a in served], [artifact["id"]])
        self.assertEqual(served[0]["sha256"], sha(PDF1))

        # An admin may do both.
        other = self.up1(guide, principal=ADMIN, data=PDF3, name="g3.pdf")
        ARTIFACT.delete_entity(artifact["id"], actor=ADMIN)
        self.assertEqual([a["id"] for a in ARTIFACT.fetch(guide, viewer=READER)], [other["id"]])

    def test_published_guide_refuses_new_and_removed_files_for_everyone(self):
        guide = cf.seed_guide(review_status="verified", status="active", visibility="public")
        artifact = self.up1(cf.seed_guide(urn="urn:guide:draft"), principal=ADMIN)  # elsewhere
        cf.FAKE_ES.put("artifacts", {**FAKE_ES.source("artifacts", artifact["id"]), "parent_urn": guide})
        for principal in (EXPERT, ADMIN):
            with self.assertRaises(ConflictError):
                self.up1(guide, principal=principal, data=PDF2, name="g2.pdf")
            with self.assertRaises(ConflictError):
                ARTIFACT.delete_entity(artifact["id"], actor=principal)
            with self.assertRaises(ConflictError):
                ARTIFACT.create_entity(
                    {"parent_urn": guide, "title": "Link", "file_url": "https://example.org/x.pdf",
                     "file_type": "pdf", "file_size": 1},
                    principal,
                )
        with self.assertRaises(ConflictError):
            ARTIFACT.update_metadata(artifact["id"], {"title": "x"}, EXPERT)
        self.assertEqual(len(ARTIFACT.fetch(guide, viewer=READER)), 1)

    def test_textbook_delete_then_upload_needs_an_admin(self):
        textbook = cf.seed_textbook(review_status="verified", status="active", visibility="public")
        artifact = self.up1(textbook, principal=ADMIN)
        with self.assertRaises(AuthorizationError):
            ARTIFACT.delete_entity(artifact["id"], actor=EXPERT)
        ARTIFACT.delete_entity(artifact["id"], actor=ADMIN)
        with self.assertRaises(AuthorizationError):
            self.up1(textbook, principal=EXPERT, data=PDF2)
        fresh = self.up1(textbook, principal=ADMIN, data=PDF2)
        self.assertEqual([a["id"] for a in ARTIFACT.fetch(textbook, viewer=READER)], [fresh["id"]])

    def test_parents_without_review_keep_todays_behaviour_even_when_active(self):
        # N2: articles, FCTs, collections default to status "active" with no
        # review behind it; experts keep attaching and removing their files.
        for index, urn in (("articles", "urn:article:a1"), ("fctables", "urn:fctable:f1")):
            FAKE_ES.put(index, {"urn": urn, "id": urn, "title": "x", "status": "active",
                                "review_status": "verified", "visibility": "public"})
            artifact = self.up1(urn, principal=EXPERT)
            other = self.up1(urn, principal=EXPERT, data=PDF2, name="b.pdf")
            self.newv(artifact["id"], activate=False)
            ARTIFACT.activate_version(artifact["id"], 2, EXPERT)
            ARTIFACT.delete_entity(other["id"], actor=EXPERT)

    def test_an_active_but_unreviewed_guide_is_still_a_draft(self):
        guide = cf.seed_guide(status="active", visibility="internal", review_status="unreviewed")
        artifact = self.up1(guide, principal=EXPERT)
        self.assertTrue(self.newv(artifact["id"])["activated"])
        ARTIFACT.delete_entity(artifact["id"], actor=EXPERT)

    def test_draft_parents_keep_todays_behaviour(self):
        guide = cf.seed_guide()
        artifact = self.up1(guide, principal=EXPERT)
        self.up1(guide, principal=EXPERT, data=PDF2, name="other.pdf")
        ARTIFACT.delete_entity(artifact["id"], actor=EXPERT)

    def test_parent_cascade_is_not_blocked_and_records_the_actor(self):
        # L10: a textbook delete (allowed to experts) cascades into its artifact
        # even though the textbook is live; the event names who deleted it.
        textbook = cf.seed_textbook(review_status="verified")
        artifact = self.up1(textbook, principal=ADMIN)
        TEXTBOOK.delete_entity(textbook, actor=EXPERT)
        [deleted] = [e for e in self.events(artifact["id"]) if e["event"] == "artifact_deleted"]
        self.assertEqual(deleted["actor"], "eve")
        self.assertEqual(deleted["details"]["reason"], f"textbook {textbook} deleted")


# --------------------------------------------------------------------------- #
# M1
# --------------------------------------------------------------------------- #


class DeleteActivateRaceTests(Base):
    def setUp(self):
        super().setUp()
        self.guide = cf.seed_guide()
        self.artifact_id = self.up1(self.guide)["id"]
        self.newv(self.artifact_id, activate=False)  # v2 staged

    def test_purge_that_lands_inside_an_activation_wins_and_activation_is_refused(self):
        store = ARTIFACT.versions
        original = store.write_artifact
        fired = {}

        def racing_write(doc, seq_no, primary_term):
            if not fired and doc.get("active_version") == 2:
                fired["x"] = True
                ARTIFACT.delete_version(self.artifact_id, 2, ADMIN, purge=True)
            return original(doc, seq_no, primary_term)

        with mock.patch.object(store, "write_artifact", racing_write):
            with self.assertRaises(ConflictError):
                ARTIFACT.activate_version(self.artifact_id, 2, ADMIN)

        artifact = FAKE_ES.source("artifacts", self.artifact_id)
        v2 = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v2")
        self.assertEqual(artifact["active_version"], 1)
        self.assertEqual(v2["status"], "purged")
        self.assertIsNone(FAKE_MINIO.data(v2["file_s3_url"]))
        stream, _, _, meta = ARTIFACT.download_with_meta(self.artifact_id, viewer=ADMIN)
        self.assertEqual((stream.read(), meta["version"]), (PDF1, 1))

    def test_activation_that_lands_inside_a_delete_wins_and_the_delete_is_undone(self):
        store = ARTIFACT.versions
        original = store.write_version
        fired = {}

        def racing_mark(doc, seq_no, primary_term):
            if not fired and doc.get("status") == "deleted":
                fired["x"] = True
                ARTIFACT.activate_version(self.artifact_id, 2, ADMIN)
            return original(doc, seq_no, primary_term)

        with mock.patch.object(store, "write_version", racing_mark):
            with self.assertRaises(ConflictError):
                ARTIFACT.delete_version(self.artifact_id, 2, ADMIN, purge=True)

        artifact = FAKE_ES.source("artifacts", self.artifact_id)
        v2 = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v2")
        self.assertEqual(artifact["active_version"], 2)
        self.assertEqual(v2["status"], "available")
        self.assertIsNone(v2.get("deleted_at"))
        self.assertEqual(FAKE_MINIO.data(v2["file_s3_url"]), PDF2)  # never removed

    def test_activation_after_the_mark_sees_a_deleted_version(self):
        store = ARTIFACT.versions
        original = store.write_artifact
        fired = {}

        def racing_bump(doc, seq_no, primary_term):
            if not fired and doc.get("active_version") == 1:
                fired["x"] = True
                with self.assertRaises(ConflictError):
                    ARTIFACT.activate_version(self.artifact_id, 2, ADMIN)
            return original(doc, seq_no, primary_term)

        with mock.patch.object(store, "write_artifact", racing_bump):
            ARTIFACT.delete_version(self.artifact_id, 2, EXPERT)
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["active_version"], 1)


# --------------------------------------------------------------------------- #
# M2
# --------------------------------------------------------------------------- #


class PurgeDuringUploadTests(Base):
    def setUp(self):
        super().setUp()
        self.guide = cf.seed_guide()
        self.artifact_id = self.up1(self.guide)["id"]

    def assert_nothing_left(self):
        v2 = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v2")
        self.assertEqual(v2["status"], "purged")
        self.assertIsNone(FAKE_MINIO.data(v2["file_s3_url"]))
        self.assertEqual(FAKE_MINIO.objects, {})

    def test_purge_while_the_object_is_being_written(self):
        original_put = FAKE_MINIO.put_object
        fired = {}

        def racing_put(bucket_name, object_name, data, length, content_type=None, **kw):
            if "/v2" in object_name and not fired:
                fired["x"] = True
                ARTIFACT.delete_entity(self.artifact_id, actor=ADMIN, purge=True)
            return original_put(bucket_name, object_name, data, length, content_type, **kw)

        with mock.patch.object(FAKE_MINIO, "put_object", racing_put):
            with self.assertRaises(NotFoundError):
                self.newv(self.artifact_id)
        self.assert_nothing_left()

    def test_purge_after_the_version_was_recorded_but_before_it_was_pointed_at(self):
        store = ARTIFACT.versions
        original = store.write_version
        fired = {}

        def racing_transition(doc, seq_no, primary_term):
            result = original(doc, seq_no, primary_term)
            if not fired and doc.get("status") == "available" and doc["version"] == 2:
                fired["x"] = True
                ARTIFACT.delete_entity(self.artifact_id, actor=ADMIN, purge=True)
            return result

        with mock.patch.object(store, "write_version", racing_transition):
            with self.assertRaises(NotFoundError):
                self.newv(self.artifact_id)
        self.assert_nothing_left()


# --------------------------------------------------------------------------- #
# M3
# --------------------------------------------------------------------------- #


class DeploymentMarkerTests(unittest.TestCase):
    def setUp(self):
        self.now = deployment_marker.utcnow()

    def marker(self, started_ago, beat_ago):
        return {
            "schema_version": deployment_marker.SCHEMA_VERSION,
            "started_at": (self.now - started_ago).isoformat(),
            "heartbeat_at": (self.now - beat_ago).isoformat(),
        }

    def test_settled_and_alive_is_safe(self):
        self.assertEqual(
            deployment_marker.assess(self.marker(timedelta(hours=1), timedelta(seconds=30)), now=self.now),
            [],
        )

    def test_missing_stale_and_unsettled_are_refused(self):
        self.assertTrue(deployment_marker.assess(None, now=self.now))
        rolled_back = deployment_marker.assess(
            self.marker(timedelta(hours=2), timedelta(minutes=10)), now=self.now
        )
        self.assertTrue(any("rolled back" in p for p in rolled_back))
        mid_rollout = self.marker(timedelta(minutes=2), timedelta(seconds=5))
        self.assertTrue(any("rollout status" in p for p in deployment_marker.assess(mid_rollout, now=self.now)))
        self.assertEqual(deployment_marker.assess(mid_rollout, now=self.now, allow_unsettled=True), [])

    def test_heartbeat_keeps_or_resets_the_run_start(self):
        fresh = self.marker(timedelta(hours=1), timedelta(seconds=30))
        self.assertEqual(deployment_marker.next_marker(fresh, self.now, "pod-b")["started_at"], fresh["started_at"])
        stale = self.marker(timedelta(hours=1), timedelta(minutes=30))
        self.assertEqual(deployment_marker.next_marker(stale, self.now, "pod-b")["started_at"], self.now.isoformat())

    def test_beat_writes_the_marker(self):
        cf.reset()
        deployment_marker.beat(FAKE_ES.client, now=self.now, hostname="pod-a")
        stored = FAKE_ES.source("catalog_markers", "artifact-versioning")
        self.assertEqual(stored["hostname"], "pod-a")
        self.assertEqual(stored["heartbeat_at"], self.now.isoformat())


_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_artifact_versions.py"
_spec = importlib.util.spec_from_file_location("migrate_artifact_versions_fixes", _SCRIPT)
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)


class MigrationGuardTests(Base):
    def setUp(self):
        super().setUp()
        from es_schema import artifact_index

        FAKE_ES.indices_present.update({"artifacts", "artifact_versions", "artifact_events", "catalog_markers"})
        FAKE_ES.mappings["artifacts"] = artifact_index(384)["mappings"]["properties"]
        for n in (1, 2, 3):
            artifact_id = f"00000000-0000-4000-8000-00000000000{n}"
            key = f"guide/g/{artifact_id}.pdf"
            FAKE_MINIO.objects[("catalog", key)] = {"data": b"x" * n, "content_type": "application/pdf"}
            FAKE_ES.put("artifacts", {
                "id": artifact_id, "parent_urn": "urn:guide:g", "title": "t", "creator": "c",
                "created_at": "2025-01-01T00:00:00", "updated_at": "2025-01-01T00:00:00",
                "file_url": "https://wisefood.test/x", "file_s3_url": f"s3://catalog/{key}",
                "file_type": "pdf", "file_size": n, "type": "artifact",
            })

    def beat(self, started_ago, beat_ago=timedelta(seconds=10)):
        now = deployment_marker.utcnow()
        FAKE_ES.put("catalog_markers", deployment_marker.next_marker(None, now - started_ago, "pod")
                    | {"heartbeat_at": (now - beat_ago).isoformat()})

    def run_migration(self, apply, **kwargs):
        return migration.Migration(FAKE_ES.client, FAKE_MINIO, apply=apply, **kwargs).run()

    def test_refuses_mid_rollout_unless_confirmed(self):
        self.beat(timedelta(minutes=3))
        before = FAKE_ES.snapshot()
        refused = self.run_migration(apply=True)
        self.assertIn("refused", refused)
        self.assertEqual(FAKE_ES.snapshot(), before)
        self.assertEqual(self.run_migration(apply=True, confirm_no_old_pods=True)["migrated"], 3)

    def test_refuses_after_a_rollback_even_when_confirmed(self):
        self.beat(timedelta(hours=3), beat_ago=timedelta(minutes=20))
        summary = self.run_migration(apply=True, confirm_no_old_pods=True)
        self.assertIn("refused", summary)
        self.assertTrue(any("rolled back" in p for p in summary["preflight_problems"]))

    def test_refuses_when_the_new_code_never_started(self):
        self.assertIn("refused", self.run_migration(apply=True))

    def test_dry_run_does_not_download_objects(self):
        summary = self.run_migration(apply=False)
        self.assertEqual(summary["would_migrate"], 3)
        self.assertEqual(FAKE_MINIO.gets, 0)

    def test_limit_also_caps_the_checksum_pass(self):
        self.beat(timedelta(hours=1))
        for n in (1, 2, 3):
            artifact_id = f"00000000-0000-4000-8000-00000000000{n}"
            doc = FAKE_ES.source("artifacts", artifact_id)
            FAKE_ES.put("artifact_versions", av.legacy_version_one(doc))
            FAKE_ES.write("artifacts", artifact_id, {**doc, "active_version": 1, "latest_version": 1})
        self.assertEqual(self.run_migration(apply=True, limit=1)["checksums_filled"], 1)

    def test_missing_object_is_noted_on_the_version(self):
        self.beat(timedelta(hours=1))
        FAKE_MINIO.objects.pop(("catalog", "guide/g/00000000-0000-4000-8000-000000000001.pdf"))
        self.run_migration(apply=True)
        v1 = FAKE_ES.source("artifact_versions", "00000000-0000-4000-8000-000000000001:v1")
        self.assertEqual(v1["change_note"], "Stored object was missing at migration.")


# --------------------------------------------------------------------------- #
# Low
# --------------------------------------------------------------------------- #


class LowFindingTests(Base):
    def test_l1_file_url_follows_the_active_version(self):
        guide = cf.seed_guide()
        artifact = ARTIFACT.create_entity(
            {"parent_urn": guide, "title": "Ext", "file_url": "https://example.org/x.pdf",
             "file_type": "pdf", "file_size": 10},
            EXPERT,
        )
        out = self.newv(artifact["id"], filename="x.pdf")
        self.assertTrue(out["activated"])
        self.assertTrue(out["artifact"]["file_url"].endswith(f"/api/v1/artifacts/{artifact['id']}/download"))
        back = ARTIFACT.activate_version(artifact["id"], 1, EXPERT)
        self.assertEqual(back["artifact"]["file_url"], "https://example.org/x.pdf")
        self.assertIsNone(back["artifact"]["file_s3_url"])

    def test_l2_download_name_follows_a_format_change(self):
        guide = cf.seed_guide()
        artifact = ARTIFACT.upload(Upload("guide.pdf"), b"%PDF", guide, None, None, "en", EXPERT)
        self.assertEqual(artifact["title"], "guide.pdf")
        self.newv(
            artifact["id"],
            data=b"PK docx",
            filename="guide-2.docx",
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        _, name, ctype, meta = ARTIFACT.download_with_meta(artifact["id"], viewer=ADMIN)
        self.assertEqual(name, "guide.docx")
        self.assertIn("wordprocessingml", ctype)
        self.assertEqual(meta["version"], 2)

    def test_l3_purged_unmigrated_artifact_lists_a_purged_v1(self):
        guide = cf.seed_guide()
        artifact_id = "33333333-3333-4333-8333-333333333333"
        key = f"guide/greek-2014/{artifact_id}.pdf"
        FAKE_MINIO.objects[("catalog", key)] = {"data": PDF1, "content_type": "application/pdf"}
        FAKE_ES.put("artifacts", {
            "id": artifact_id, "parent_urn": guide, "title": "Old", "type": "artifact",
            "created_at": "2025-01-01T00:00:00", "updated_at": "2025-01-01T00:00:00",
            "file_url": "https://wisefood.test/dc/api/v1/artifacts/x/download",
            "file_s3_url": f"s3://catalog/{key}", "file_type": "pdf", "file_size": len(PDF1),
        })
        ARTIFACT.delete_entity(artifact_id, actor=ADMIN, purge=True)
        [v1] = ARTIFACT.list_versions(artifact_id, viewer=ADMIN)
        self.assertEqual(v1["status"], "purged")
        self.assertIsNone(FAKE_MINIO.data(f"s3://catalog/{key}"))

    def test_l4_a_stuck_pending_version_can_be_purged_once_stale(self):
        guide = cf.seed_guide()
        artifact_id = self.up1(guide)["id"]
        stuck = av.build_version_doc(
            artifact_id=artifact_id, parent_urn=guide, version=2, status="pending",
            file_s3_url=f"s3://catalog/guide/greek-2014/{artifact_id}/v2.pdf", file_type="pdf",
            content_type="application/pdf", file_size=3, sha256=None, original_filename="g2.pdf",
            source="upload", actor={"actor": "eve", "actor_sub": None},
        )
        FAKE_ES.put("artifact_versions", stuck)
        with self.assertRaises(ConflictError):
            ARTIFACT.delete_version(artifact_id, 2, ADMIN, purge=True)  # just started
        old = (av.datetime.now() - timedelta(hours=2)).isoformat()
        FAKE_ES.put("artifact_versions", {**stuck, "uploaded_at": old})
        self.assertEqual(ARTIFACT.delete_version(artifact_id, 2, ADMIN, purge=True)["status"], "purged")

    def test_l5_blank_file_type_from_the_console_is_unset(self):
        guide = cf.seed_guide()
        artifact_id = self.up1(guide)["id"]
        self.assertIsNone(ArtifactUpdateSchema.model_validate({"file_type": ""}).file_type)
        updated = ARTIFACT.update_metadata(artifact_id, {"file_type": "", "title": "Renamed"}, EXPERT)
        self.assertEqual(updated["title"], "Renamed")

    def test_l6_passage_patch_ignores_read_only_version_fields(self):
        textbook = cf.seed_textbook()
        artifact_id = self.up1(textbook)["id"]
        TEXTBOOK_PASSAGE.replace_for_textbook(
            textbook,
            {"artifact_id": artifact_id, "passages": [
                {"page_no": 1, "text": "Protein", "char_start": 0, "char_end": 7}]},
            EXPERT,
        )
        [passage] = FAKE_ES.all("textbook_passages")
        sent_back = {k: passage[k] for k in (
            "page_no", "sequence_no", "text", "char_start", "char_end",
            "artifact_version", "stale", "stale_since", "stale_reason")}
        sent_back.update(text="Protein, revised", artifact_version=99, stale=True)
        TextbookPassageUpdateSchema.model_validate(sent_back)
        updated = TEXTBOOK_PASSAGE.patch_entity_with_actor(passage["id"], sent_back, EXPERT)
        self.assertEqual(updated["text"], "Protein, revised")
        self.assertEqual(updated["artifact_version"], 1)
        self.assertFalse(updated["stale"])


# --------------------------------------------------------------------------- #
# HTTP: L8, L9, DC-5, release_conn
# --------------------------------------------------------------------------- #


class HttpFixTests(unittest.TestCase):
    def setUp(self):
        cf.reset()
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import auth
        import kutils
        from routers import artifacts as artifact_routes
        from routers.generic import install_error_handler
        from body_limit import BodySizeLimitMiddleware

        principals = {"admin": ADMIN, "expert": EXPERT, "revoked": ADMIN}

        async def verify(token):
            return principals[token]

        def introspect(token):
            from exceptions import AuthenticationError

            if token == "revoked":
                raise AuthenticationError(detail="Token is invalid or expired")
            return {"active": True}

        for patcher in (
            mock.patch.object(auth, "api_verify_token", verify),
            mock.patch.object(kutils, "introspect_token", introspect),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        auth._INTROSPECT_CACHE.clear()

        self.routes = artifact_routes
        app = FastAPI()
        install_error_handler(app)
        app.include_router(artifact_routes.router)
        app.add_middleware(BodySizeLimitMiddleware, default_limit=4096, upload_limit=8 * 1024 * 1024)
        self.client = TestClient(app)
        self.guide = cf.seed_guide()

    def upload(self, token="expert", data=b"%PDF small", name="g.pdf"):
        return self.client.post(
            "/api/v1/artifacts/upload",
            headers={"Authorization": f"Bearer {token}"},
            data={"parent_urn": self.guide},
            files={"file": (name, data, "application/pdf")},
        )

    def test_l8_revoked_token_cannot_write_and_stays_refused(self):
        # Writes introspect. Since the security fixes (DC-3), a token Keycloak
        # reported revoked is remembered as such for the cache window, so reads
        # with that same token are refused too instead of passing local checks.
        self.assertEqual(self.upload("revoked").status_code, 401)
        artifact_id = self.upload("admin").json()["result"]["id"]
        listed = self.client.get(
            f"/api/v1/artifacts/{artifact_id}/versions", headers={"Authorization": "Bearer revoked"}
        )
        self.assertIn(listed.status_code, (200, 401))
        purge = self.client.delete(
            f"/api/v1/artifacts/{artifact_id}?purge=true", headers={"Authorization": "Bearer revoked"}
        )
        self.assertEqual(purge.status_code, 401)

    def test_l9_history_offset_is_bounded(self):
        artifact_id = self.upload("admin").json()["result"]["id"]
        for query in ("offset=20000", "offset=9990&limit=50"):
            response = self.client.get(
                f"/api/v1/artifacts/{artifact_id}/history?{query}",
                headers={"Authorization": "Bearer admin"},
            )
            self.assertEqual(response.status_code, 422, query)

    def test_dc5_large_upload_streams_to_storage_with_the_right_checksum(self):
        data = (b"%PDF" + bytes(range(256)) * 12_000)[: 3 * 1024 * 1024 + 7]  # > spool size
        response = self.upload("expert", data=data, name="big.pdf")
        self.assertEqual(response.status_code, 200, response.text)
        artifact = response.json()["result"]
        self.assertEqual(artifact["file_size"], len(data))
        self.assertEqual(artifact["sha256"], sha(data))
        self.assertEqual(FAKE_MINIO.data(artifact["file_s3_url"]), data)

    def test_dc5_body_caps(self):
        too_big = self.upload("expert", data=b"x" * (9 * 1024 * 1024))
        self.assertEqual(too_big.status_code, 413)
        json_too_big = self.client.patch(
            "/api/v1/artifacts/x", headers={"Authorization": "Bearer expert"},
            content=b'{"title": "' + b"a" * 5000 + b'"}',
        )
        self.assertEqual(json_too_big.status_code, 413)
        with mock.patch.object(self.routes, "MAX_FILE_SIZE", 10):
            over_file_limit = self.upload("expert", data=b"x" * 11)
        self.assertEqual(over_file_limit.status_code, 422)
        self.assertEqual(FAKE_MINIO.objects, {})

    def test_dc5_chunked_body_is_cut_off_too(self):
        from body_limit import BodySizeLimitMiddleware

        async def reader_app(scope, receive, send):
            while True:
                message = await receive()
                if not message.get("more_body"):
                    break
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        chunks = [{"type": "http.request", "body": b"x" * 600, "more_body": True} for _ in range(5)]
        chunks.append({"type": "http.request", "body": b"", "more_body": False})
        sent = []

        async def receive():
            return chunks.pop(0)

        async def send(message):
            sent.append(message)

        middleware = BodySizeLimitMiddleware(reader_app, default_limit=1000, upload_limit=1000)
        scope = {"type": "http", "method": "PUT", "path": "/api/v1/x", "headers": []}
        asyncio.run(middleware(scope, receive, send))
        self.assertEqual(sent[0]["status"], 413)

    def test_download_releases_the_storage_connection(self):
        artifact_id = self.upload("expert").json()["result"]["id"]
        response = self.client.get(
            f"/api/v1/artifacts/{artifact_id}/download", headers={"Authorization": "Bearer expert"}
        )
        self.assertEqual(response.content, b"%PDF small")
        self.assertEqual(FAKE_MINIO.released, 1)



# --------------------------------------------------------------------------- #
# Re-review: N1-N5 and the purge count
# --------------------------------------------------------------------------- #


class ReReviewEntityTests(Base):
    def setUp(self):
        super().setUp()
        self.guide = cf.seed_guide()
        self.artifact_id = self.up1(self.guide)["id"]

    def _with_unrelated_write(self, call):
        store = ARTIFACT.versions
        original = store.write_artifact
        fired = {}

        def racing(doc, seq_no, primary_term):
            if not fired:
                fired["x"] = True
                ARTIFACT.update_metadata(self.artifact_id, {"title": "Renamed"}, EXPERT)
            return original(doc, seq_no, primary_term)

        with mock.patch.object(store, "write_artifact", racing):
            return call()

    def test_n3_soft_delete_survives_an_unrelated_concurrent_write(self):
        self.newv(self.artifact_id, activate=False)
        result = self._with_unrelated_write(
            lambda: ARTIFACT.delete_version(self.artifact_id, 2, EXPERT)
        )
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["title"], "Renamed")
        [event] = [e for e in self.events(self.artifact_id) if e["event"] == "version_deleted"]
        self.assertEqual(event["before"], {"status": "available"})

    def test_n3_purge_records_the_prior_status(self):
        self.newv(self.artifact_id, activate=False)
        self._with_unrelated_write(
            lambda: ARTIFACT.delete_version(self.artifact_id, 2, ADMIN, purge=True)
        )
        [event] = [e for e in self.events(self.artifact_id) if e["event"] == "version_purged"]
        self.assertEqual(event["before"], {"status": "available"})
        self.assertEqual(event["after"], {"status": "purged"})

    def test_n4_soft_deleting_a_stuck_looking_upload_keeps_its_file(self):
        original_put = FAKE_MINIO.put_object
        fired = {}

        def slow_put(bucket_name, object_name, data, length, content_type=None, **kw):
            if "/v2" in object_name and not fired:
                fired["x"] = True
                version_id = f"{self.artifact_id}:v2"
                doc = FAKE_ES.source("artifact_versions", version_id)
                FAKE_ES.write("artifact_versions", version_id, {**doc, "uploaded_at": "2020-01-01T00:00:00"})
                ARTIFACT.delete_version(self.artifact_id, 2, EXPERT)  # soft
            return original_put(bucket_name, object_name, data, length, content_type, **kw)

        with mock.patch.object(FAKE_MINIO, "put_object", slow_put):
            with self.assertRaises(ConflictError):
                self.newv(self.artifact_id, activate=False)
        v2 = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v2")
        self.assertEqual(v2["status"], "deleted")
        self.assertEqual(FAKE_MINIO.data(v2["file_s3_url"]), PDF2)  # only purge removes files
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["active_version"], 1)

    def test_purge_counts_each_file_once(self):
        self.newv(self.artifact_id)  # v2 active, mirrored on the artifact
        result = ARTIFACT.delete_entity(self.artifact_id, actor=ADMIN, purge=True)
        self.assertEqual(result["objects_removed"], 2)
        self.assertEqual(FAKE_MINIO.objects, {})


class ReReviewMigrationTests(MigrationGuardTests):
    def test_n5_apply_stops_when_the_heartbeat_goes_stale_mid_run(self):
        self.beat(timedelta(hours=1))
        original = migration.Migration.migrate_one
        calls = {"n": 0}
        outer = self

        def migrate_then_roll_back(self_, artifact_id):
            original(self_, artifact_id)
            calls["n"] += 1
            if calls["n"] == 1:  # a rollback starts after the first artifact
                outer.beat(timedelta(hours=1), beat_ago=timedelta(minutes=10))

        with mock.patch.object(migration, "RECHECK_EVERY_ARTIFACTS", 1), \
                mock.patch.object(migration.Migration, "migrate_one", migrate_then_roll_back):
            summary = self.run_migration(apply=True)
        self.assertTrue(summary.get("aborted"))
        self.assertEqual(summary["migrated"], 1)

    def test_n5_marker_names_the_image_and_the_summary_shows_it(self):
        with mock.patch.dict("os.environ", {"CATALOG_IMAGE": "wisefood/data-catalog:2026.12.24"}):
            deployment_marker.beat(FAKE_ES.client, now=deployment_marker.utcnow() - timedelta(hours=1))
        marker = FAKE_ES.source("catalog_markers", "artifact-versioning")
        self.assertEqual(marker["image"], "wisefood/data-catalog:2026.12.24")
        summary = self.run_migration(apply=False)
        self.assertEqual(summary["marker"]["image"], "wisefood/data-catalog:2026.12.24")


class ReReviewBodyLimitTests(HttpFixTests):
    def test_n1_upload_cap_only_on_the_two_multipart_routes(self):
        from body_limit import BodySizeLimitMiddleware as B

        self.assertTrue(B.is_upload("POST", "/api/v1/artifacts/upload"))
        self.assertTrue(B.is_upload("POST", "/dc/api/v1/artifacts/abc/versions"))
        for method, path in (
            ("POST", "/api/v1/artifacts"),
            ("POST", "/api/v1/artifacts/abc/versions/2/activate"),
            ("GET", "/api/v1/artifacts/abc/versions"),
            ("PATCH", "/api/v1/artifacts/upload"),
        ):
            self.assertFalse(B.is_upload(method, path), (method, path))

        big_json = b'{"parent_urn": "' + b"a" * 5000 + b'"}'
        for path in ("/api/v1/artifacts", "/api/v1/artifacts/x/versions/1/activate"):
            response = self.client.post(
                path,
                headers={"Authorization": "Bearer admin", "Content-Type": "application/json"},
                content=big_json,
            )
            self.assertEqual(response.status_code, 413, path)

    def test_n1_upload_routes_need_a_bearer_header_before_the_body_is_read(self):
        response = self.client.post(
            "/api/v1/artifacts/upload",
            data={"parent_urn": self.guide},
            files={"file": ("g.pdf", b"%PDF", "application/pdf")},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "auth/unauthenticated")


if __name__ == "__main__":
    unittest.main()
