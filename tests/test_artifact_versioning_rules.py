"""
The artifact versioning rules, without any backend.

`artifact_versioning` imports nothing from the backends on purpose, so the
policy (who may change the active file of what), the document shapes, the
migration plan and the source-ref pinning are tested here directly. The
behaviour against storage is in test_artifact_versions_service.py.

Run with:  python -m pytest tests/test_artifact_versioning_rules.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import artifact_versioning as av  # noqa: E402
from es_schema import missing_mapping_properties  # noqa: E402

ARTIFACT_ID = "5b0c7f1e-8a59-4c3e-9a51-0d6f1c2b9e10"


class StorageKeyTests(unittest.TestCase):
    def test_every_version_has_its_own_key(self):
        v1 = av.version_object_name("urn:guide:greek-2014", ARTIFACT_ID, 1, "Guide.PDF")
        v2 = av.version_object_name("urn:guide:greek-2014", ARTIFACT_ID, 2, "Guide.PDF")
        self.assertEqual(v1, f"guide/greek-2014/{ARTIFACT_ID}/v1.pdf")
        self.assertNotEqual(v1, v2)

    def test_unparseable_parent_uses_the_legacy_folder(self):
        self.assertEqual(
            av.version_object_name("weird", ARTIFACT_ID, 3, None),
            f"artifacts/{ARTIFACT_ID}/v3",
        )

    def test_version_ids_are_deterministic(self):
        self.assertEqual(av.version_doc_id(ARTIFACT_ID, 4), f"{ARTIFACT_ID}:v4")
        self.assertEqual(av.migration_event_id(ARTIFACT_ID), f"{ARTIFACT_ID}:migration")

    def test_stream_hash_matches_whole_hash(self):
        data = b"x" * 5000 + b"y" * 3
        digest, size = av.sha256_stream([data[:1000], b"", data[1000:]])
        self.assertEqual(digest, av.sha256_hex(data))
        self.assertEqual(size, len(data))


class ParentStateTests(unittest.TestCase):
    def test_published_guide(self):
        guide = {"status": "active", "visibility": "public", "review_status": "verified"}
        self.assertEqual(av.parent_state("guide", guide), av.PARENT_PUBLISHED)

    def test_verified_is_live_and_status_active_alone_is_not(self):
        self.assertEqual(
            av.parent_state("guide", {"status": "draft", "review_status": "verified"}),
            av.PARENT_LIVE,
        )
        self.assertEqual(
            av.parent_state("textbook", {"status": "draft", "review_status": "verified"}),
            av.PARENT_LIVE,
        )
        # `status: active` is a schema default, not a review.
        self.assertEqual(
            av.parent_state("guide", {"status": "active", "visibility": "internal"}),
            av.PARENT_DRAFT,
        )
        self.assertEqual(
            av.parent_state("guide", {"status": "active", "visibility": "public"}),
            av.PARENT_DRAFT,
        )

    def test_parents_without_a_review_workflow_are_always_draft(self):
        for parent_type in ("article", "fctable", "rcollection", "organization"):
            self.assertEqual(
                av.parent_state(
                    parent_type,
                    {"status": "active", "review_status": "verified", "visibility": "public"},
                ),
                av.PARENT_DRAFT,
                parent_type,
            )

    def test_public_active_textbook_is_live_not_published(self):
        # Only guides have the "published cannot be modified" rule.
        textbook = {"status": "active", "visibility": "public", "review_status": "verified"}
        self.assertEqual(av.parent_state("textbook", textbook), av.PARENT_LIVE)

    def test_draft_and_missing_parents(self):
        self.assertEqual(
            av.parent_state("guide", {"status": "draft", "review_status": "unreviewed"}),
            av.PARENT_DRAFT,
        )
        self.assertEqual(av.parent_state("organization", None), av.PARENT_DRAFT)


class ActivationPolicyTests(unittest.TestCase):
    def test_draft_auto_activates(self):
        self.assertEqual(
            av.resolve_upload_activation(None, "guide", av.PARENT_DRAFT, {"expert"}),
            (True, av.POLICY_AUTO),
        )

    def test_live_and_published_stage(self):
        self.assertEqual(
            av.resolve_upload_activation(None, "guide", av.PARENT_LIVE, {"admin"}),
            (False, av.POLICY_STAGED_LIVE),
        )
        self.assertEqual(
            av.resolve_upload_activation(None, "guide", av.PARENT_PUBLISHED, {"admin"}),
            (False, av.POLICY_STAGED_PUBLISHED),
        )

    def test_explicit_false_always_stages(self):
        self.assertEqual(
            av.resolve_upload_activation(False, "guide", av.PARENT_DRAFT, {"admin"}),
            (False, av.POLICY_STAGED_REQUESTED),
        )

    def test_explicit_true_needs_the_right_to_activate(self):
        self.assertEqual(
            av.resolve_upload_activation(True, "guide", av.PARENT_LIVE, {"admin"}),
            (True, av.POLICY_EXPLICIT),
        )
        with self.assertRaises(av.ActivationRefused) as refused:
            av.resolve_upload_activation(True, "guide", av.PARENT_LIVE, {"expert"})
        self.assertEqual(refused.exception.kind, "forbidden")

    def test_published_guide_refuses_everyone(self):
        with self.assertRaises(av.ActivationRefused) as refused:
            av.check_activation_allowed("guide", av.PARENT_PUBLISHED, {"admin"})
        self.assertEqual(refused.exception.kind, "conflict")
        self.assertIn("Unpublish", refused.exception.message)

    def test_live_parent_needs_an_admin(self):
        with self.assertRaises(av.ActivationRefused):
            av.check_activation_allowed("textbook", av.PARENT_LIVE, {"expert"})
        av.check_activation_allowed("textbook", av.PARENT_LIVE, {"admin"})

    def test_draft_parent_accepts_curators_only(self):
        av.check_activation_allowed("guide", av.PARENT_DRAFT, {"expert"})
        with self.assertRaises(av.ActivationRefused):
            av.check_activation_allowed("guide", av.PARENT_DRAFT, {"user"})

    def test_form_booleans(self):
        self.assertIsNone(av.parse_optional_bool(None))
        self.assertIsNone(av.parse_optional_bool(""))
        self.assertTrue(av.parse_optional_bool("true"))
        self.assertFalse(av.parse_optional_bool("0"))
        with self.assertRaises(ValueError):
            av.parse_optional_bool("maybe")


class ActorTests(unittest.TestCase):
    def test_actor_comes_from_the_verified_token(self):
        principal = {"preferred_username": "ada", "sub": "s-1", "email": "a@x"}
        self.assertEqual(av.actor_fields(principal), {"actor": "ada", "actor_sub": "s-1"})
        self.assertEqual(av.actor_fields({"sub": "s-2"}), {"actor": "s-2", "actor_sub": "s-2"})
        self.assertEqual(av.actor_fields(None), {"actor": None, "actor_sub": None})

    def test_roles_from_realm_and_clients(self):
        principal = {
            "realm_access": {"roles": ["Admin"]},
            "resource_access": {"x": {"roles": ["expert"]}},
        }
        self.assertEqual(av.roles_of(principal), {"admin", "expert"})
        self.assertTrue(av.is_admin(principal))


class MetadataDiffTests(unittest.TestCase):
    def test_only_changed_metadata_fields(self):
        current = {"title": "Old", "description": "Same", "language": None, "file_size": 3}
        before, after = av.metadata_changes(
            current,
            {"title": "New", "description": "Same", "language": "el", "file_size": 9},
        )
        self.assertEqual(before, {"title": "Old", "language": None})
        self.assertEqual(after, {"title": "New", "language": "el"})


class LegacyAndMigrationTests(unittest.TestCase):
    def legacy(self, **fields):
        return {
            "id": ARTIFACT_ID,
            "parent_urn": "urn:guide:greek-2014",
            "title": "guide.pdf",
            "creator": "curator",
            "created_at": "2025-03-01T10:00:00",
            "file_url": "https://wisefood.test/dc/api/v1/artifacts/x/download",
            "file_s3_url": f"s3://catalog/guide/greek-2014/{ARTIFACT_ID}.pdf",
            "file_type": "pdf",
            "file_size": 10,
            **fields,
        }

    def test_version_one_keeps_the_existing_key_and_uploader(self):
        v1 = av.legacy_version_one(self.legacy(), sha256="abc", file_size=10)
        self.assertEqual(v1["file_s3_url"], f"s3://catalog/guide/greek-2014/{ARTIFACT_ID}.pdf")
        self.assertEqual(v1["uploaded_by"], "curator")
        self.assertEqual(v1["uploaded_at"], "2025-03-01T10:00:00")
        self.assertEqual(v1["source"], av.SOURCE_MIGRATION)
        self.assertEqual(v1["status"], av.VERSION_AVAILABLE)

    def test_external_link_artifact_gets_a_version_without_object(self):
        v1 = av.legacy_version_one(self.legacy(file_s3_url=None))
        self.assertIsNone(v1["file_s3_url"])
        self.assertEqual(v1["source_url"], self.legacy()["file_url"])

    def test_plan_skips_versioned_artifacts(self):
        plan = av.plan_artifact_migration(
            self.legacy(active_version=2), existing_v1=None, object_info=None
        )
        self.assertEqual(plan["action"], "skip")

    def test_plan_migrates_with_the_stored_object_facts(self):
        plan = av.plan_artifact_migration(
            self.legacy(),
            existing_v1=None,
            object_info={"exists": True, "size": 12, "sha256": "f00", "content_type": "application/pdf"},
        )
        self.assertEqual(plan["action"], "migrate")
        self.assertEqual(plan["version_doc"]["sha256"], "f00")
        self.assertEqual(plan["artifact_update"]["active_version"], 1)
        self.assertEqual(plan["artifact_update"]["file_size"], 12)
        self.assertEqual(plan["warnings"], ["size_mismatch: recorded 10, stored object 12"])

    def test_plan_reuses_a_half_written_version_one(self):
        existing = av.legacy_version_one(self.legacy())
        plan = av.plan_artifact_migration(
            self.legacy(),
            existing_v1=existing,
            object_info={"exists": True, "size": 10, "sha256": "f00", "content_type": None},
        )
        self.assertIsNone(plan["version_doc"])
        self.assertEqual(plan["existing_v1_patch"]["sha256"], "f00")

    def test_missing_object_is_a_warning_not_a_failure(self):
        plan = av.plan_artifact_migration(
            self.legacy(), existing_v1=None, object_info={"exists": False}
        )
        self.assertEqual(plan["warnings"], ["object_missing"])
        self.assertIsNone(plan["version_doc"]["sha256"])


class SourceRefPinningTests(unittest.TestCase):
    active = {ARTIFACT_ID: 3}
    latest = {ARTIFACT_ID: 3}

    def stamp(self, refs, carried=None):
        return av.stamp_source_ref_versions(
            refs, active_versions=self.active, latest_versions=self.latest, carried=carried
        )

    def test_new_refs_cite_the_active_version(self):
        [ref] = self.stamp([{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 4}])
        self.assertEqual(ref["artifact_version"], 3)

    def test_carried_legacy_ref_stays_unversioned(self):
        # Stored before versioning (= v1); the console sends it back without
        # the field. It must not be re-pinned to the newer active file.
        stored = [{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 4}]
        [ref] = self.stamp(
            [{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 4, "artifact_version": None}],
            carried=stored,
        )
        self.assertIsNone(ref.get("artifact_version"))

    def test_carried_versioned_ref_keeps_its_version(self):
        stored = [{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 5, "artifact_version": 2}]
        [ref] = self.stamp(
            [{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 5}], carried=stored
        )
        self.assertEqual(ref["artifact_version"], 2)

    def test_changed_pages_are_a_new_ref(self):
        stored = [{"artifact_id": ARTIFACT_ID, "page_start": 4, "page_end": 5, "artifact_version": 2}]
        [ref] = self.stamp(
            [{"artifact_id": ARTIFACT_ID, "page_start": 7, "page_end": 7}], carried=stored
        )
        self.assertEqual(ref["artifact_version"], 3)

    def test_unknown_version_is_refused(self):
        with self.assertRaises(ValueError):
            self.stamp([{"artifact_id": ARTIFACT_ID, "page_start": 1, "artifact_version": 9}])

    def test_unmigrated_artifact_only_has_version_one(self):
        kwargs = dict(active_versions={ARTIFACT_ID: None}, latest_versions={ARTIFACT_ID: None})
        ok = av.stamp_source_ref_versions(
            [{"artifact_id": ARTIFACT_ID, "page_start": 1, "artifact_version": 1}], **kwargs
        )
        self.assertEqual(ok[0]["artifact_version"], 1)
        with self.assertRaises(ValueError):
            av.stamp_source_ref_versions(
                [{"artifact_id": ARTIFACT_ID, "page_start": 1, "artifact_version": 2}], **kwargs
            )

    def test_unmigrated_artifact_leaves_the_version_unset(self):
        refs = av.stamp_source_ref_versions(
            [{"artifact_id": ARTIFACT_ID, "page_start": 1, "page_end": 1}],
            active_versions={ARTIFACT_ID: None},
            latest_versions={ARTIFACT_ID: None},
        )
        self.assertIsNone(refs[0].get("artifact_version"))


class DerivedSummaryTests(unittest.TestCase):
    def test_refs_grouped_by_version(self):
        guidelines = [
            {"id": "g1", "source_refs": [{"artifact_id": ARTIFACT_ID, "page_start": 1}]},
            {"id": "g2", "source_refs": [{"artifact_id": ARTIFACT_ID, "artifact_version": 2, "page_start": 3}]},
            {"id": "g3", "source_refs": [{"artifact_id": "other", "page_start": 3}]},
        ]
        summary = av.summarize_source_refs(guidelines, ARTIFACT_ID, 2)
        self.assertEqual(summary["refs"], 2)
        self.assertEqual(summary["refs_by_version"], {"1": 1, "2": 1})
        self.assertEqual(summary["guideline_ids"], ["g1"])

    def test_passage_staleness(self):
        self.assertFalse(av.passage_is_stale(None, 1))
        self.assertTrue(av.passage_is_stale(None, 2))
        self.assertFalse(av.passage_is_stale(2, 2))


class MappingSyncTests(unittest.TestCase):
    def test_new_nested_sub_property_is_pushed_with_its_parent_type(self):
        desired = {
            "source_refs": {
                "type": "nested",
                "properties": {
                    "artifact_id": {"type": "keyword"},
                    "artifact_version": {"type": "integer"},
                },
            },
            "brand_new": {"type": "keyword"},
        }
        live = {"source_refs": {"type": "nested", "properties": {"artifact_id": {"type": "keyword"}}}}
        self.assertEqual(
            missing_mapping_properties(desired, live),
            {
                "source_refs": {
                    "type": "nested",
                    "properties": {"artifact_version": {"type": "integer"}},
                },
                "brand_new": {"type": "keyword"},
            },
        )

    def test_type_changes_and_disabled_objects_are_left_alone(self):
        desired = {
            "a": {"type": "nested", "properties": {"x": {"type": "keyword"}}},
            "extras": {"type": "object", "enabled": False},
        }
        live = {"a": {"type": "object", "properties": {}}, "extras": {"type": "object", "enabled": False}}
        self.assertEqual(missing_mapping_properties(desired, live), {})

    def test_version_indices_are_strict(self):
        from es_schema import artifact_event_index, artifact_version_index

        self.assertEqual(artifact_version_index(384)["mappings"]["dynamic"], "strict")
        events = artifact_event_index(384)["mappings"]
        self.assertEqual(events["dynamic"], "strict")
        self.assertFalse(events["properties"]["before"]["enabled"])


if __name__ == "__main__":
    unittest.main()
