"""
Artifact versioning end to end through the entity layer.

`entities.artifacts` runs for real against the in-memory Elasticsearch and
MinIO in catalog_fakes (conditional writes and create-conflicts behave like
the real clients). Covered: versions get distinct objects and provenance;
download serves the active version and `version=n` only to curators;
activation is gated by role and parent state and recorded; metadata patches
record before/after without a version; the active version cannot be deleted;
soft delete keeps files and history; legacy artifacts are adopted; derived
passages and guideline refs follow the active version.

Run with:  python -m pytest tests/test_artifact_versions_service.py
"""

import unittest

import catalog_fakes as cf  # noqa: F401  (installs the stubs first)
from catalog_fakes import ADMIN, EXPERT, FAKE_ES, FAKE_MINIO, READER, Upload

import artifact_versioning as av
from entities.artifact_versions import StaleWrite
from entities.artifacts import ARTIFACT
from entities.guidelines import GUIDELINE
from entities.textbook_passages import TEXTBOOK_PASSAGE
from exceptions import AuthorizationError, ConflictError, DataError, NotFoundError

PDF1 = b"%PDF-1.7 first edition"
PDF2 = b"%PDF-1.7 second edition, corrected"
PDF3 = b"%PDF-1.7 third edition"
PASSAGE_ID = "9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"


def events(artifact_id):
    return [e for e in FAKE_ES.all("artifact_events") if e["artifact_id"] == artifact_id]


def event_names(artifact_id):
    return sorted(e["event"] for e in events(artifact_id))


class Base(unittest.TestCase):
    def setUp(self):
        cf.reset()
        self.guide = cf.seed_guide()

    def upload_v1(self, parent=None, data=PDF1, filename="guide.pdf", principal=EXPERT):
        return ARTIFACT.upload(
            Upload(filename), data, parent or self.guide, None, "First edition", "en", principal
        )

    def new_version(self, artifact_id, data=PDF2, principal=EXPERT, **kwargs):
        return ARTIFACT.upload_version(
            artifact_id,
            filename=kwargs.pop("filename", "guide-v2.pdf"),
            content_type="application/pdf",
            file_content=data,
            principal=principal,
            **kwargs,
        )


class UploadTests(Base):
    def test_new_artifact_is_version_one_with_provenance(self):
        artifact = self.upload_v1()
        artifact_id = artifact["id"]

        self.assertEqual(artifact["active_version"], 1)
        self.assertEqual(artifact["latest_version"], 1)
        self.assertEqual(artifact["sha256"], av.sha256_hex(PDF1))
        self.assertEqual(artifact["original_filename"], "guide.pdf")
        self.assertEqual(artifact["content_type"], "application/pdf")
        self.assertEqual(artifact["creator"], "eve")
        self.assertTrue(artifact["file_s3_url"].endswith(f"{artifact_id}/v1.pdf"))
        self.assertEqual(FAKE_MINIO.data(artifact["file_s3_url"]), PDF1)

        v1 = FAKE_ES.source("artifact_versions", f"{artifact_id}:v1")
        self.assertEqual(v1["status"], "available")
        self.assertEqual(v1["uploaded_by"], "eve")
        self.assertEqual(v1["uploaded_by_sub"], "sub-eve")
        self.assertEqual(v1["source"], "upload")
        self.assertEqual(v1["file_size"], len(PDF1))
        self.assertEqual(event_names(artifact_id), ["created"])

    def test_second_version_has_its_own_object_and_provenance(self):
        artifact_id = self.upload_v1()["id"]
        result = self.new_version(
            artifact_id,
            change_note="Corrected table 3",
            source="import",
            source_url="https://example.org/guide.pdf",
            derived_from_version=1,
            derived_from_source="doi:10.1000/xyz",
        )

        v1 = FAKE_ES.source("artifact_versions", f"{artifact_id}:v1")
        v2 = FAKE_ES.source("artifact_versions", f"{artifact_id}:v2")
        self.assertNotEqual(v1["file_s3_url"], v2["file_s3_url"])
        self.assertEqual(FAKE_MINIO.data(v1["file_s3_url"]), PDF1)  # never overwritten
        self.assertEqual(FAKE_MINIO.data(v2["file_s3_url"]), PDF2)
        self.assertEqual(v2["sha256"], av.sha256_hex(PDF2))
        self.assertEqual(v2["change_note"], "Corrected table 3")
        self.assertEqual(v2["source"], "import")
        self.assertEqual(v2["source_url"], "https://example.org/guide.pdf")
        self.assertEqual(v2["derived_from_version"], 1)
        self.assertEqual(v2["derived_from_source"], "doi:10.1000/xyz")
        self.assertEqual(v2["original_filename"], "guide-v2.pdf")

        # Draft parent: active automatically.
        self.assertTrue(result["activated"])
        self.assertEqual(result["policy"], av.POLICY_AUTO)
        artifact = FAKE_ES.source("artifacts", artifact_id)
        self.assertEqual(artifact["active_version"], 2)
        self.assertEqual(artifact["latest_version"], 2)
        self.assertEqual(artifact["file_s3_url"], v2["file_s3_url"])
        self.assertEqual(artifact["sha256"], v2["sha256"])
        self.assertEqual(
            event_names(artifact_id), ["created", "version_activated", "version_uploaded"]
        )

    def test_identical_bytes_are_flagged(self):
        artifact_id = self.upload_v1()["id"]
        result = self.new_version(artifact_id, data=PDF1)
        self.assertEqual(result["version"]["identical_to_version"], 1)

    def test_numbers_are_never_reused(self):
        artifact_id = self.upload_v1()["id"]
        self.new_version(artifact_id)
        ARTIFACT.delete_version(artifact_id, 1, ADMIN, purge=True)
        third = self.new_version(artifact_id, data=PDF3)
        self.assertEqual(third["version"]["version"], 3)

    def test_a_taken_number_moves_the_upload_to_the_next_one(self):
        artifact_id = self.upload_v1()["id"]
        # A concurrent upload reserved v2 but has not recorded it on the artifact yet.
        FAKE_ES.put(
            "artifact_versions",
            av.build_version_doc(
                artifact_id=artifact_id, parent_urn=self.guide, version=2,
                status="pending", file_s3_url=None, file_type="pdf", content_type=None,
                file_size=1, sha256=None, original_filename=None, source="upload",
                actor={"actor": "other", "actor_sub": None},
            ),
        )
        result = self.new_version(artifact_id)
        self.assertEqual(result["version"]["version"], 3)
        self.assertTrue(result["version"]["file_s3_url"].endswith("/v3.pdf"))

    def test_failed_storage_write_burns_the_number(self):
        artifact_id = self.upload_v1()["id"]
        FAKE_MINIO.fail_puts = True
        with self.assertRaises(Exception):
            self.new_version(artifact_id)
        FAKE_MINIO.fail_puts = False
        self.assertEqual(FAKE_ES.source("artifact_versions", f"{artifact_id}:v2")["status"], "failed")
        self.assertEqual(FAKE_ES.source("artifacts", artifact_id)["active_version"], 1)
        self.assertEqual(self.new_version(artifact_id)["version"]["version"], 3)

    def test_wrong_parent_and_bad_derivation_are_refused(self):
        artifact_id = self.upload_v1()["id"]
        with self.assertRaises(DataError):
            self.new_version(artifact_id, expected_parent_urn="urn:guide:other")
        with self.assertRaises(DataError):
            self.new_version(artifact_id, derived_from_version=7)
        with self.assertRaises(DataError):
            self.new_version(artifact_id, source="migration")
        self.assertIsNone(FAKE_ES.source("artifact_versions", f"{artifact_id}:v2"))


class DownloadTests(Base):
    def setUp(self):
        super().setUp()
        # Reviewed guide: readers may see its artifacts; uploads are staged.
        cf.set_parent("guides", self.guide, review_status="verified", verifier_user_id="sub-ada")
        # Attaching a file to a reviewed guide is an admin's call.
        self.artifact_id = self.upload_v1(principal=ADMIN)["id"]
        self.new_version(self.artifact_id, principal=ADMIN, activate=True)  # v2 active
        self.new_version(self.artifact_id, data=PDF3, principal=EXPERT)  # v3 staged

    def read(self, viewer, version=None):
        stream, _, _, meta = ARTIFACT.download_with_meta(self.artifact_id, viewer, version=version)
        return stream.read(), meta

    def test_default_download_is_the_active_version(self):
        data, meta = self.read(READER)
        self.assertEqual(data, PDF2)
        self.assertEqual(meta, {"version": 2, "sha256": av.sha256_hex(PDF2)})

    def test_curators_can_download_any_available_version(self):
        self.assertEqual(self.read(EXPERT, version=1)[0], PDF1)
        self.assertEqual(self.read(EXPERT, version=3)[0], PDF3)  # staged
        self.assertEqual(self.read(READER, version=2)[0], PDF2)  # = active

    def test_readers_cannot_reach_other_versions(self):
        for version in (1, 3):
            with self.assertRaises(NotFoundError):
                self.read(READER, version=version)
            with self.assertRaises(NotFoundError):
                ARTIFACT.presign(self.artifact_id, READER, version=version)

    def test_hidden_parent_hides_every_version(self):
        cf.set_parent("guides", self.guide, review_status="unreviewed")
        with self.assertRaises(NotFoundError):
            self.read(READER)

    def test_deleted_versions_are_not_served(self):
        ARTIFACT.delete_version(self.artifact_id, 1, EXPERT)
        with self.assertRaises(NotFoundError):
            self.read(EXPERT, version=1)

    def test_presign_names_the_version(self):
        signed = ARTIFACT.presign(self.artifact_id, EXPERT, version=1)
        self.assertEqual(signed["version"], 1)
        self.assertIn("/v1.pdf", signed["url"])
        self.assertEqual(ARTIFACT.presign(self.artifact_id, READER)["version"], 2)


class ActivationTests(Base):
    def setUp(self):
        super().setUp()
        self.artifact_id = self.upload_v1()["id"]

    def test_staged_on_live_parent_and_admin_only_activation(self):
        cf.set_parent("guides", self.guide, review_status="verified", visibility="internal")
        staged = self.new_version(self.artifact_id)
        self.assertFalse(staged["activated"])
        self.assertEqual(staged["policy"], av.POLICY_STAGED_LIVE)
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["active_version"], 1)

        before = len(events(self.artifact_id))
        with self.assertRaises(AuthorizationError):
            ARTIFACT.activate_version(self.artifact_id, 2, EXPERT)
        self.assertEqual(len(events(self.artifact_id)), before)  # refusal not recorded as a change
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["active_version"], 1)

        result = ARTIFACT.activate_version(self.artifact_id, 2, ADMIN, note="Reviewed the corrections")
        self.assertTrue(result["changed"])
        self.assertEqual(result["previous_version"], 1)
        artifact = FAKE_ES.source("artifacts", self.artifact_id)
        self.assertEqual(artifact["active_version"], 2)
        self.assertEqual(FAKE_MINIO.data(artifact["file_s3_url"]), PDF2)

        [activation] = [e for e in events(self.artifact_id) if e["event"] == "version_activated"]
        self.assertEqual(activation["actor"], "ada")
        self.assertEqual(activation["actor_sub"], "sub-ada")
        self.assertEqual(activation["version"], 2)
        self.assertEqual(activation["previous_version"], 1)
        self.assertEqual(activation["note"], "Reviewed the corrections")
        self.assertEqual(activation["before"]["sha256"], av.sha256_hex(PDF1))
        self.assertEqual(activation["after"]["sha256"], av.sha256_hex(PDF2))

    def test_rollback(self):
        self.new_version(self.artifact_id)
        ARTIFACT.activate_version(self.artifact_id, 1, EXPERT)
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["active_version"], 1)
        data = ARTIFACT.download(self.artifact_id, EXPERT)[0].read()
        self.assertEqual(data, PDF1)

    def test_published_guide_refuses_activation_even_for_admins(self):
        self.new_version(self.artifact_id, activate=False)
        cf.set_parent("guides", self.guide, status="active", visibility="public", review_status="verified")
        with self.assertRaises(ConflictError):
            ARTIFACT.activate_version(self.artifact_id, 2, ADMIN)
        staged = self.new_version(self.artifact_id, data=PDF3, principal=ADMIN)
        self.assertFalse(staged["activated"])
        self.assertEqual(staged["policy"], av.POLICY_STAGED_PUBLISHED)

    def test_explicit_activation_request_is_checked_before_storing(self):
        cf.set_parent("guides", self.guide, review_status="verified")
        with self.assertRaises(AuthorizationError):
            self.new_version(self.artifact_id, activate=True)  # expert on a live parent
        self.assertIsNone(FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v2"))

    def test_activating_the_active_version_changes_nothing(self):
        before = len(events(self.artifact_id))
        result = ARTIFACT.activate_version(self.artifact_id, 1, EXPERT)
        self.assertFalse(result["changed"])
        self.assertEqual(len(events(self.artifact_id)), before)

    def test_only_available_versions_can_be_activated(self):
        self.new_version(self.artifact_id, activate=False)
        ARTIFACT.delete_version(self.artifact_id, 2, EXPERT)
        with self.assertRaises(ConflictError):
            ARTIFACT.activate_version(self.artifact_id, 2, EXPERT)
        with self.assertRaises(NotFoundError):
            ARTIFACT.activate_version(self.artifact_id, 9, EXPERT)

    def test_concurrent_artifact_write_is_a_conflict_not_a_lost_update(self):
        store = ARTIFACT.versions
        doc, seq_no, primary_term = store.read_artifact(self.artifact_id)
        ARTIFACT.update_metadata(self.artifact_id, {"title": "Someone else"}, ADMIN)
        with self.assertRaises(StaleWrite):
            store.write_artifact({**doc, "title": "Mine"}, seq_no, primary_term)
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["title"], "Someone else")


class MetadataTests(Base):
    def setUp(self):
        super().setUp()
        self.artifact_id = self.upload_v1()["id"]

    def test_patch_records_before_and_after_without_a_version(self):
        updated = ARTIFACT.update_metadata(
            self.artifact_id,
            {"title": "Greek guide 2014", "description": None, "file_type": "pdf", "language": "el"},
            EXPERT,
        )
        self.assertEqual(updated["title"], "Greek guide 2014")
        self.assertIsNone(updated["description"])
        self.assertEqual(updated["language"], "el")

        artifact = FAKE_ES.source("artifacts", self.artifact_id)
        self.assertEqual(artifact["latest_version"], 1)
        self.assertEqual(len(FAKE_ES.all("artifact_versions")), 1)

        [change] = [e for e in events(self.artifact_id) if e["event"] == "metadata_updated"]
        self.assertEqual(
            change["before"], {"title": "guide.pdf", "description": "First edition", "language": "en"}
        )
        self.assertEqual(
            change["after"], {"title": "Greek guide 2014", "description": None, "language": "el"}
        )
        self.assertEqual(change["actor"], "eve")

    def test_no_change_no_event(self):
        before = len(events(self.artifact_id))
        ARTIFACT.update_metadata(self.artifact_id, {"title": "guide.pdf", "file_type": "pdf"}, EXPERT)
        self.assertEqual(len(events(self.artifact_id)), before)

    def test_file_type_follows_the_stored_file(self):
        ARTIFACT.update_metadata(self.artifact_id, {"file_type": "docx"}, EXPERT)
        self.assertEqual(FAKE_ES.source("artifacts", self.artifact_id)["file_type"], "pdf")

    def test_published_guide_metadata_is_frozen(self):
        cf.set_parent("guides", self.guide, status="active", visibility="public", review_status="verified")
        with self.assertRaises(ConflictError):
            ARTIFACT.update_metadata(self.artifact_id, {"title": "New"}, ADMIN)


class DeletionTests(Base):
    def setUp(self):
        super().setUp()
        self.artifact_id = self.upload_v1()["id"]
        self.new_version(self.artifact_id)  # v2 active

    def test_active_version_cannot_be_deleted(self):
        with self.assertRaises(ConflictError):
            ARTIFACT.delete_version(self.artifact_id, 2, ADMIN)

    def test_soft_delete_keeps_the_file_and_purge_removes_it(self):
        v1_url = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v1")["file_s3_url"]
        result = ARTIFACT.delete_version(self.artifact_id, 1, EXPERT)
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(FAKE_MINIO.data(v1_url), PDF1)
        with self.assertRaises(ConflictError):
            ARTIFACT.delete_version(self.artifact_id, 1, EXPERT)

        with self.assertRaises(AuthorizationError):
            ARTIFACT.delete_version(self.artifact_id, 1, EXPERT, purge=True)
        ARTIFACT.delete_version(self.artifact_id, 1, ADMIN, purge=True)
        self.assertIsNone(FAKE_MINIO.data(v1_url))
        tombstone = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v1")
        self.assertEqual(tombstone["status"], "purged")
        self.assertEqual(tombstone["purged_by"], "ada")
        self.assertIn("version_purged", event_names(self.artifact_id))

    def test_deleting_the_artifact_keeps_files_and_history(self):
        ARTIFACT.delete_entity(self.artifact_id, actor=EXPERT)
        with self.assertRaises(NotFoundError):
            ARTIFACT.get(self.artifact_id, viewer=ADMIN)
        self.assertEqual(ARTIFACT.fetch(self.guide, viewer=ADMIN), [])
        self.assertEqual(len(FAKE_MINIO.objects), 2)
        history = ARTIFACT.history(self.artifact_id, viewer=ADMIN)
        self.assertEqual(history["results"][0]["event"], "artifact_deleted")
        self.assertEqual(history["results"][0]["actor"], "eve")
        self.assertEqual(len(ARTIFACT.list_versions(self.artifact_id, viewer=ADMIN)), 2)

    def test_purging_the_artifact_removes_every_file(self):
        with self.assertRaises(AuthorizationError):
            ARTIFACT.delete_entity(self.artifact_id, actor=EXPERT, purge=True)
        ARTIFACT.delete_entity(self.artifact_id, actor=EXPERT)
        result = ARTIFACT.delete_entity(self.artifact_id, actor=ADMIN, purge=True)
        self.assertTrue(result["purged"])
        self.assertEqual(FAKE_MINIO.objects, {})
        statuses = {v["status"] for v in FAKE_ES.all("artifact_versions")}
        self.assertEqual(statuses, {"purged"})
        self.assertIn("artifact_purged", event_names(self.artifact_id))

    def test_parent_cascade_soft_deletes_with_a_reason(self):
        ARTIFACT.delete_entity(self.artifact_id, reason=f"guide {self.guide} deleted")
        [deleted] = [e for e in events(self.artifact_id) if e["event"] == "artifact_deleted"]
        self.assertIsNone(deleted["actor"])
        self.assertEqual(deleted["details"]["reason"], f"guide {self.guide} deleted")


class LegacyArtifactTests(Base):
    """Artifacts uploaded before versioning, before the migration has run."""

    def setUp(self):
        super().setUp()
        self.artifact_id = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
        self.legacy_url = f"s3://catalog/guide/greek-2014/{self.artifact_id}.pdf"
        FAKE_MINIO.objects[("catalog", f"guide/greek-2014/{self.artifact_id}.pdf")] = {
            "data": PDF1, "content_type": "application/pdf",
        }
        FAKE_ES.put(
            "artifacts",
            {
                "id": self.artifact_id,
                "parent_urn": self.guide,
                "title": "legacy.pdf",
                "creator": "curator",
                "created_at": "2025-01-01T09:00:00",
                "updated_at": "2025-01-01T09:00:00",
                "file_url": f"https://wisefood.test/dc/api/v1/artifacts/{self.artifact_id}/download",
                "file_s3_url": self.legacy_url,
                "file_type": "pdf",
                "file_size": len(PDF1),
                "type": "artifact",
            },
        )

    def test_reads_work_and_show_a_synthesized_version_one(self):
        cf.set_parent("guides", self.guide, review_status="verified")
        stream, _, _, meta = ARTIFACT.download_with_meta(self.artifact_id, READER)
        self.assertEqual(stream.read(), PDF1)
        self.assertEqual(meta, {"version": 1, "sha256": None})
        self.assertEqual(len(ARTIFACT.fetch(self.guide, viewer=EXPERT)), 1)
        [v1] = ARTIFACT.list_versions(self.artifact_id, viewer=EXPERT)
        self.assertEqual(v1["version"], 1)
        self.assertFalse(v1["stored"])
        self.assertTrue(v1["is_active"])
        self.assertEqual(v1["file_s3_url"], self.legacy_url)
        self.assertEqual(FAKE_ES.all("artifact_versions"), [])  # a read writes nothing

    def test_first_new_version_adopts_the_legacy_file(self):
        result = self.new_version(self.artifact_id)
        self.assertEqual(result["version"]["version"], 2)
        v1 = FAKE_ES.source("artifact_versions", f"{self.artifact_id}:v1")
        self.assertEqual(v1["file_s3_url"], self.legacy_url)  # not copied
        self.assertEqual(v1["source"], "migration")
        self.assertEqual(v1["uploaded_by"], "curator")
        self.assertIsNone(v1["sha256"])  # the migration fills it
        self.assertIn("migration", event_names(self.artifact_id))
        self.assertEqual(FAKE_MINIO.data(self.legacy_url), PDF1)

    def test_active_version_of_a_legacy_artifact_cannot_be_deleted(self):
        with self.assertRaises(ConflictError):
            ARTIFACT.delete_version(self.artifact_id, 1, ADMIN)


class TextbookTests(Base):
    def setUp(self):
        super().setUp()
        self.textbook = cf.seed_textbook()
        self.artifact_id = self.upload_v1(parent=self.textbook, filename="book.pdf")["id"]

    def replace(self, **extra):
        return TEXTBOOK_PASSAGE.replace_for_textbook(
            self.textbook,
            {
                "artifact_id": self.artifact_id,
                "extractor_name": "chunker",
                "passages": [
                    {"page_no": 1, "text": "Protein is...", "char_start": 0, "char_end": 12},
                    {"page_no": 2, "text": "Fat is...", "char_start": 0, "char_end": 9},
                ],
                **extra,
            },
            EXPERT,
        )

    def passages(self):
        return FAKE_ES.all("textbook_passages")

    def test_passages_record_their_version_and_go_stale_on_activation(self):
        result = self.replace()
        self.assertEqual(result["artifact_version"], 1)
        self.assertFalse(result["stale"])
        self.assertTrue(all(p["artifact_version"] == 1 and p["stale"] is False for p in self.passages()))

        activated = self.new_version(self.artifact_id)  # draft textbook: auto-activates
        derived = activated["derived"]["textbook_passages"]
        self.assertEqual(derived["from_other_versions"], 2)
        self.assertEqual(derived["newly_stale"], 2)
        for passage in self.passages():
            self.assertTrue(passage["stale"])
            self.assertEqual(passage["stale_reason"], av.STALE_REASON_VERSION_CHANGED)
            self.assertIsNotNone(passage["stale_since"])

        # Rolling back makes them current again.
        rolled = ARTIFACT.activate_version(self.artifact_id, 1, EXPERT)
        self.assertEqual(rolled["derived"]["textbook_passages"]["no_longer_stale"], 2)
        self.assertTrue(all(p["stale"] is False for p in self.passages()))

        # Re-extracting from the new version clears staleness for good.
        ARTIFACT.activate_version(self.artifact_id, 2, EXPERT)
        self.replace()
        self.assertTrue(all(p["artifact_version"] == 2 and not p["stale"] for p in self.passages()))
        status = ARTIFACT.derived_status(self.artifact_id, viewer=EXPERT)
        self.assertEqual(status["textbook_passages"]["from_other_versions"], 0)

    def test_legacy_passages_count_as_version_one(self):
        FAKE_ES.put("textbook_passages", {
            "id": PASSAGE_ID, "textbook_urn": self.textbook, "artifact_id": self.artifact_id,
            "page_no": 1, "sequence_no": 1, "text": "old", "char_start": 0, "char_end": 3,
            "created_at": "2025-01-01T00:00:00", "updated_at": "2025-01-01T00:00:00",
        })
        self.assertEqual(
            ARTIFACT.derived_status(self.artifact_id, viewer=EXPERT)["textbook_passages"]["from_active_version"], 1
        )
        self.new_version(self.artifact_id)
        self.assertTrue(FAKE_ES.source("textbook_passages", PASSAGE_ID)["stale"])
        # The schema accepts the flags on read.
        self.assertTrue(TEXTBOOK_PASSAGE.get(PASSAGE_ID, viewer=EXPERT)["stale"])

    def test_extractor_can_pin_a_staged_version(self):
        self.new_version(self.artifact_id, activate=False)  # v2 staged
        result = self.replace(artifact_version=2)
        self.assertEqual(result["artifact_version"], 2)
        self.assertTrue(result["stale"])  # cut from a version that is not active

    def test_unknown_version_leaves_existing_passages_alone(self):
        self.replace()
        with self.assertRaises(DataError):
            self.replace(artifact_version=5)
        self.assertEqual(len(self.passages()), 2)

    def test_one_file_rule_ignores_deleted_artifacts_and_points_to_versions(self):
        with self.assertRaises(DataError) as refused:
            self.upload_v1(parent=self.textbook, filename="other.pdf")
        self.assertIn(f"/artifacts/{self.artifact_id}/versions", str(refused.exception.detail))
        ARTIFACT.delete_entity(self.artifact_id, actor=EXPERT)
        self.assertEqual(self.passages(), [])  # derived from a file no longer served
        fresh = self.upload_v1(parent=self.textbook, filename="other.pdf")
        self.assertNotEqual(fresh["id"], self.artifact_id)


class GuidelineRefTests(Base):
    def setUp(self):
        super().setUp()
        self.artifact_id = self.upload_v1()["id"]

    def test_new_refs_are_pinned_and_carried_refs_keep_their_version(self):
        refs = GUIDELINE._normalize_source_refs(self.guide, [{"page_start": 3, "page_end": 3}])
        self.assertEqual(refs[0]["artifact_id"], self.artifact_id)
        self.assertEqual(refs[0]["artifact_version"], 1)

        self.new_version(self.artifact_id)  # v2 active
        carried = GUIDELINE._normalize_source_refs(
            self.guide,
            [{"artifact_id": self.artifact_id, "page_start": 3, "page_end": 3}],
            carried=refs,
        )
        self.assertEqual(carried[0]["artifact_version"], 1)
        fresh = GUIDELINE._normalize_source_refs(
            self.guide, [{"artifact_id": self.artifact_id, "page_start": 8, "page_end": 9}]
        )
        self.assertEqual(fresh[0]["artifact_version"], 2)
        with self.assertRaises(DataError):
            GUIDELINE._normalize_source_refs(
                self.guide, [{"artifact_id": self.artifact_id, "page_start": 1, "artifact_version": 4}]
            )

    def test_activation_reports_guidelines_citing_another_version(self):
        FAKE_ES.put("guidelines", {
            "id": "g-old", "guide_urn": self.guide,
            "source_refs": [{"artifact_id": self.artifact_id, "page_start": 2, "page_end": 2}],
        })
        FAKE_ES.put("guidelines", {
            "id": "g-new", "guide_urn": self.guide,
            "source_refs": [{"artifact_id": self.artifact_id, "artifact_version": 2, "page_start": 4, "page_end": 4}],
        })
        result = self.new_version(self.artifact_id)
        refs = result["derived"]["guideline_source_refs"]
        self.assertEqual(refs["guidelines_citing_other_versions"], 1)
        self.assertEqual(refs["guideline_ids"], ["g-old"])
        self.assertEqual(refs["refs_by_version"], {"1": 1, "2": 1})
        # Guidelines themselves are not rewritten by a file change.
        self.assertNotIn("stale", FAKE_ES.source("guidelines", "g-old"))


if __name__ == "__main__":
    unittest.main()
