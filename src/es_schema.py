# es_schema.py

from typing import Any, Dict


# ---------------------------------------------------------------------------
# Common settings & helpers
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS: Dict[str, Any] = {
    "analysis": {
        "analyzer": {
            # General-purpose analyzer for text fields
            "default_text": {
                "tokenizer": "standard",
                "filter": ["lowercase", "asciifolding"],
            },
            # Autocomplete analyzer for titles / names, etc.
            "autocomplete": {
                "tokenizer": "standard",
                "filter": [
                    "lowercase",
                    "asciifolding",
                    "edge_ngram_filter",
                ],
            },
        },
        "filter": {
            "edge_ngram_filter": {
                "type": "edge_ngram",
                "min_gram": 2,
                "max_gram": 20,
            }
        },
    }
}


def _embedding_field(dim: int) -> Dict[str, Any]:
    """Helper to define a dense_vector embedding field."""
    return {
        "type": "dense_vector",
        "dims": dim,
        "index": True,
        "similarity": "cosine",
    }


# ---------------------------------------------------------------------------
# Recipe collection
# ---------------------------------------------------------------------------


def recipe_collection_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "urn": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "ingredients": {
                    "type": "nested",
                    "properties": {
                        "name": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                            "fields": {
                                "keyword": {"type": "keyword"},
                            },
                        },
                        "quantity": {"type": "text"},
                    },
                },
                "instructions": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "tags": {"type": "keyword"},
                # semantic vector on the constructed recipe text
                "embedding": _embedding_field(dim),
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Recipe source collection metadata
# ---------------------------------------------------------------------------


def rcollection_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "tags": {"type": "keyword"},
                "status": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "url": {"type": "keyword"},
                "license": {"type": "keyword"},
                "language": {"type": "keyword"},
                "source_type": {"type": "keyword"},
                "image_url": {"type": "keyword"},
                "organization_urn": {"type": "keyword"},
                "recipe_count": {"type": "integer"},
                "cuisines": {"type": "keyword"},
                "meal_types": {"type": "keyword"},
                "dietary_patterns": {"type": "keyword"},
                "geographic_coverage": {"type": "keyword"},
                "has_nutritional_data": {"type": "boolean"},
                "has_images": {"type": "boolean"},
                "data_completeness": {"type": "keyword"},
                "is_curated": {"type": "boolean"},
                "curation_notes": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "review_status": {"type": "keyword"},
                "verifier_user_id": {"type": "keyword"},
                "visibility": {"type": "keyword"},
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "type": {"type": "keyword"},
                "extras": {
                    "type": "object",
                    "enabled": False,
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Artifact index
# ---------------------------------------------------------------------------


def artifact_index(dim: int) -> Dict[str, Any]:
    """
    Elasticsearch mapping for artifacts.
    """
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "id": {"type": "keyword"},
                "urn": {"type": "keyword"},
                "parent_urn": {"type": "keyword"},  # base entity URN
                "type": {"type": "keyword"},
                # Core metadata
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "creator": {"type": "keyword"},
                "language": {"type": "keyword"},
                # File info
                "file_url": {"type": "keyword"},
                "file_s3_url": {"type": "keyword"},
                "file_type": {"type": "keyword"},
                "file_size": {"type": "long"},
                # Versioning: the pointer, the number allocator, and the
                # provenance of the active version (mirrored from
                # artifact_versions so existing readers need no second call).
                "active_version": {"type": "integer"},
                "latest_version": {"type": "integer"},
                "sha256": {"type": "keyword"},
                "content_type": {"type": "keyword"},
                "original_filename": {"type": "keyword"},
                # Absent = live; "deleted" = soft-deleted (objects and history kept).
                "status": {"type": "keyword"},
                "deleted_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "deleted_by": {"type": "keyword"},
                "purged_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                # Optional extracted content for semantic search
                "content": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                # ----------------------------
                # Arbitrary metadata (stored only)
                # ----------------------------
                "extras": {
                    "type": "object",
                    "enabled": False,
                },

            }
        },
    }


# ---------------------------------------------------------------------------
# Artifact versions and artifact events
#
# Separate indices rather than arrays inside the artifact document: artifact
# documents are hydrated into every parent read and validated by a strict
# schema, appending to a nested array rewrites the whole document (and two
# concurrent appends lose one), and history has to page and filter on its
# own. Both are `dynamic: strict` so an unexpected field fails loudly instead
# of being mapped as text; snapshots (`before`, `after`, `details`) are stored
# but not indexed, so their shape is free.
# ---------------------------------------------------------------------------

_DATE = {"type": "date", "format": "strict_date_optional_time||epoch_millis"}


def artifact_version_index(dim: int) -> Dict[str, Any]:
    """One immutable document per uploaded file; id = `{artifact_id}:v{n}`."""
    del dim
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "id": {"type": "keyword"},
                "artifact_id": {"type": "keyword"},
                "parent_urn": {"type": "keyword"},
                "version": {"type": "integer"},
                "status": {"type": "keyword"},
                "file_s3_url": {"type": "keyword"},
                "file_type": {"type": "keyword"},
                "content_type": {"type": "keyword"},
                "file_size": {"type": "long"},
                "sha256": {"type": "keyword"},
                "original_filename": {"type": "keyword"},
                "source": {"type": "keyword"},
                "source_url": {"type": "keyword"},
                "change_note": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "derived_from_version": {"type": "integer"},
                "derived_from_source": {"type": "keyword"},
                "identical_to_version": {"type": "integer"},
                "uploaded_by": {"type": "keyword"},
                "uploaded_by_sub": {"type": "keyword"},
                "uploaded_at": _DATE,
                "deleted_at": _DATE,
                "deleted_by": {"type": "keyword"},
                "purged_at": _DATE,
                "purged_by": {"type": "keyword"},
            },
        },
    }


def artifact_event_index(dim: int) -> Dict[str, Any]:
    """Append-only history of every artifact change."""
    del dim
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "id": {"type": "keyword"},
                "artifact_id": {"type": "keyword"},
                "parent_urn": {"type": "keyword"},
                "event": {"type": "keyword"},
                "version": {"type": "integer"},
                "previous_version": {"type": "integer"},
                "actor": {"type": "keyword"},
                "actor_sub": {"type": "keyword"},
                "at": _DATE,
                "note": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "before": {"type": "object", "enabled": False},
                "after": {"type": "object", "enabled": False},
                "details": {"type": "object", "enabled": False},
            },
        },
    }


def catalog_marker_index(dim: int) -> Dict[str, Any]:
    """Operational markers, e.g. the artifact-versioning heartbeat
    (deployment_marker.py). One document per marker."""
    del dim
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "dynamic": "strict",
            "properties": {
                "id": {"type": "keyword"},
                "schema_version": {"type": "integer"},
                "started_at": _DATE,
                "heartbeat_at": _DATE,
                "hostname": {"type": "keyword"},
                # The image the pod runs (CATALOG_IMAGE), to compare with
                # `kubectl get deploy` before migrating.
                "image": {"type": "keyword"},
            },
        },
    }


# ---------------------------------------------------------------------------
# Guide index
# ---------------------------------------------------------------------------


def guide_index(dim: int) -> Dict[str, Any]:
    """
    Elasticsearch index mapping for GuideSchema.
    Aligns with GuideCreationSchema and GuideSchema fields.
    """
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                # System-generated fields
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "publication_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "publication_year": {"type": "integer"},
                "page_count": {"type": "integer"},
                "organization_urn": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "short_title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "issuing_authority": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "responsible_ministry": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "tags": {"type": "keyword"},
                "status": {"type": "keyword"},
                "review_status": {"type": "keyword"},
                "verifier_user_id": {"type": "keyword"},
                "visibility": {"type": "keyword"},
                "applicability_status": {"type": "keyword"},
                "applicability_start_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "applicability_end_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "url": {"type": "keyword"},
                "license": {"type": "keyword"},
                "region": {"type": "keyword"},
                "language": {"type": "keyword"},
                # Guide-specific fields
                "content": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "topic": {"type": "keyword"},
                "audience": {"type": "keyword"},
                "document_type": {"type": "keyword"},
                "legal_status": {"type": "keyword"},
                "target_audiences": {"type": "keyword"},
                "graphical_model": {"type": "keyword"},
                "evidence_basis": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "notes": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "revision": {
                    "properties": {
                        "previous_guide_urn": {"type": "keyword"},
                        "previous_guide_label": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                            "fields": {"keyword": {"type": "keyword"}},
                        },
                        "previous_publication_year": {"type": "integer"},
                    }
                },
                "identifiers": {
                    "type": "nested",
                    "properties": {
                        "scheme": {"type": "keyword"},
                        "value": {"type": "keyword"},
                        "url": {"type": "keyword"},
                    },
                },
                "guidelines": {"type": "keyword"},
                "type": {"type": "keyword"},
                # Nested artifacts (denormalized)
                "artifacts": {
                    "type": "nested",
                    "properties": {
                        "urn": {"type": "keyword"},
                        "id": {"type": "keyword"},
                        "title": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                        },
                        "description": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                        },
                        "file_url": {"type": "keyword"},
                        "file_type": {"type": "keyword"},
                        "file_size": {"type": "long"},
                        "created_at": {
                            "type": "date",
                            "format": "strict_date_optional_time||epoch_millis",
                        },
                        "updated_at": {
                            "type": "date",
                            "format": "strict_date_optional_time||epoch_millis",
                        },
                        "type": {"type": "keyword"},
                    },
                },
                # Semantic embedding over selected guide fields
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                # ----------------------------
                # Arbitrary metadata (stored only)
                # ----------------------------
                "extras": {
                    "type": "object",
                    "enabled": False,
                },

            }
        },
    }


# ---------------------------------------------------------------------------
# Guideline index
# ---------------------------------------------------------------------------


def guideline_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "id": {"type": "keyword"},
                "guide_urn": {"type": "keyword"},
                "guide_region": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "rule_text": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "sequence_no": {"type": "integer"},
                "page_no": {"type": "integer"},
                "action_type": {"type": "keyword"},
                "target_populations": {"type": "keyword"},
                "frequency": {"type": "keyword"},
                "food_groups": {"type": "keyword"},
                "quantity": {
                    "properties": {
                        "operator": {"type": "keyword"},
                        "value": {"type": "float"},
                        "unit": {"type": "keyword"},
                        "period": {"type": "keyword"},
                        "raw_text": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                        },
                    }
                },
                "source_refs": {
                    "type": "nested",
                    "properties": {
                        "artifact_id": {"type": "keyword"},
                        # The artifact version the pages refer to. Absent on
                        # refs written before versioning, which means 1.
                        "artifact_version": {"type": "integer"},
                        "page_start": {"type": "integer"},
                        "page_end": {"type": "integer"},
                        "section_label": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                            "fields": {"keyword": {"type": "keyword"}},
                        },
                    },
                },
                "notes": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                # Context the rule was extracted from. Searchable so a query can
                # match a rule through what surrounded it, not only its own
                # short sentence.
                "page_summary": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "section_label": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                # ----------------------------
                # Enrichment facets
                # ----------------------------
                "life_stage": {"type": "keyword"},
                "age_min_months": {"type": "integer"},
                "age_max_months": {"type": "integer"},
                "setting": {"type": "keyword"},
                "health_conditions": {"type": "keyword"},
                "nutrients": {"type": "keyword"},
                "guideline_type": {"type": "keyword"},
                "topic": {"type": "keyword"},
                "audience": {"type": "keyword"},
                "applicable_regions": {"type": "keyword"},
                # ----------------------------
                # Extraction / enrichment provenance
                # ----------------------------
                "extractor_name": {"type": "keyword"},
                "extractor_run_id": {"type": "keyword"},
                "extraction_model": {"type": "keyword"},
                "enrichment_version": {"type": "integer"},
                "enrichment_confidence": {"type": "float"},
                "ai_generated_fields": {"type": "keyword"},
                "enhancements": {
                    "type": "object",
                    "enabled": False,
                },
                # Semantic embedding over rule text + facet labels
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "status": {"type": "keyword"},
                "review_status": {"type": "keyword"},
                "verifier_user_id": {"type": "keyword"},
                "visibility": {"type": "keyword"},
                "applicability_status": {"type": "keyword"},
                "applicability_start_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "applicability_end_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Article index
# ---------------------------------------------------------------------------


def article_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                # ----------------------------
                # Identity & governance (never AI)
                # ----------------------------
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "external_id": {"type": "keyword"},
                "url": {"type": "keyword"},
                "license": {"type": "keyword"},
                "open_access": {"type": "boolean"},
                "citationCount": {"type": "integer"},
                "referenceCount": {"type": "integer"},
                "influentialCitationCount": {"type": "integer"},
                "type": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "status": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },

                # ----------------------------
                # Core content (human source, AI may enhance but not invent)
                # ----------------------------
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "abstract": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "content": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },

                "key_takeaways": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },

                "ai_key_takeaways": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },

                # ----------------------------
                # Bibliographic metadata (AI-assisted only)
                # ----------------------------
                "authors": {"type": "keyword"},
                "venue": {"type": "keyword"},
                "organization_urn": {"type": "keyword"},
                "doi": {"type": "keyword"},
                "publication_year": {
                    "type": "date",
                    "format": "yyyy||strict_date_optional_time||epoch_millis",
                },

                # ----------------------------
                # Human-authoritative classification
                # ----------------------------
                "tags": {"type": "keyword"},
                "category": {"type": "keyword"},
                "region": {"type": "keyword"},
                "language": {"type": "keyword"},

                # ----------------------------
                # Study metadata (structured, filterable)
                # ----------------------------
                # ----------------------------
                # Editorial controls (human-authoritative)
                # ----------------------------
                # Documents indexed before these fields existed simply omit
                # them; every reader/query treats an absent value as
                # "public" with no tier, so legacy articles keep behaving
                # exactly as they did.
                "reader_visibility": {"type": "keyword"},
                "indexing_tier": {"type": "keyword"},
                "ai_indexing_tier": {"type": "keyword"},

                "keywords": {"type": "keyword"},
                "reader_group": {"type": "keyword"},
                "age_group": {"type": "keyword"},
                "population_group": {"type": "keyword"},
                "geographic_context": {
                    "properties": {
                        "country_or_region": {"type": "keyword"},
                        "income_setting": {"type": "keyword"},
                    }
                },
                "biological_model": {"type": "keyword"},
                "topics": {"type": "keyword"},
                "study_type": {"type": "keyword"},
                "hard_exclusion_flags": {"type": "keyword"},
                "annotation_confidence": {"type": "float"},

                # ----------------------------
                # AI-derived classification (never edited by humans)
                # ----------------------------
                "ai_tags": {"type": "keyword"},
                "ai_category": {"type": "keyword"},
                "ai_region": {"type": "keyword"},
                # language is deterministic → no ai_language

                # ----------------------------
                # AI provenance & auditability
                # ----------------------------
                "ai_generated_fields": {"type": "keyword"},
                "enhancements": {
                    "type": "nested",
                    "properties": {
                        "agent": {"type": "keyword"},
                        "run_id": {"type": "keyword"},
                        "enhanced_at": {
                            "type": "date",
                            "format": "strict_date_optional_time||epoch_millis",
                        },
                        "fields": {"type": "keyword"},

                        # stored for audit/diff only
                        "before": {
                            "type": "object",
                            "enabled": False,
                        },
                        "after": {
                            "type": "object",
                            "enabled": False,
                        },
                    },
                },

                # ----------------------------
                # Semantic search
                # ----------------------------
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },

                # ----------------------------
                # Arbitrary metadata (stored only)
                # ----------------------------
                "extras": {
                    "type": "object",
                    "enabled": False,
                },
            }
        },
    }


def textbook_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "publication_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "publication_year": {"type": "integer"},
                "organization_urn": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "subtitle": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {"keyword": {"type": "keyword"}},
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "authors": {"type": "keyword"},
                "editors": {"type": "keyword"},
                "publisher": {"type": "keyword"},
                "edition": {"type": "keyword"},
                "isbn10": {"type": "keyword"},
                "isbn13": {"type": "keyword"},
                "doi": {"type": "keyword"},
                "topics": {"type": "keyword"},
                "keywords": {"type": "keyword"},
                "audience": {"type": "keyword"},
                "tags": {"type": "keyword"},
                "status": {"type": "keyword"},
                "review_status": {"type": "keyword"},
                "verifier_user_id": {"type": "keyword"},
                "visibility": {"type": "keyword"},
                "applicability_status": {"type": "keyword"},
                "applicability_start_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "applicability_end_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "url": {"type": "keyword"},
                "license": {"type": "keyword"},
                "region": {"type": "keyword"},
                "language": {"type": "keyword"},
                "page_count": {"type": "integer"},
                "structure_tree": {
                    "type": "object",
                    "enabled": False,
                },
                "artifacts": {
                    "type": "nested",
                    "properties": {
                        "urn": {"type": "keyword"},
                        "id": {"type": "keyword"},
                        "title": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                        },
                        "description": {
                            "type": "text",
                            "analyzer": "default_text",
                            "search_analyzer": "default_text",
                        },
                        "file_url": {"type": "keyword"},
                        "file_type": {"type": "keyword"},
                        "file_size": {"type": "long"},
                        "created_at": {
                            "type": "date",
                            "format": "strict_date_optional_time||epoch_millis",
                        },
                        "updated_at": {
                            "type": "date",
                            "format": "strict_date_optional_time||epoch_millis",
                        },
                        "type": {"type": "keyword"},
                    },
                },
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "type": {"type": "keyword"},
            }
        },
    }


def textbook_passage_index(dim: int) -> Dict[str, Any]:
    del dim
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "id": {"type": "keyword"},
                "textbook_urn": {"type": "keyword"},
                "artifact_id": {"type": "keyword"},
                # The artifact version the passage was cut from (absent = 1),
                # and whether that is no longer the active version.
                "artifact_version": {"type": "integer"},
                "stale": {"type": "boolean"},
                "stale_since": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "stale_reason": {"type": "keyword"},
                "page_no": {"type": "integer"},
                "sequence_no": {"type": "integer"},
                "text": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "char_start": {"type": "integer"},
                "char_end": {"type": "integer"},
                "structure_node_id": {"type": "keyword"},
                "structure_path": {"type": "keyword"},
                "extractor_name": {"type": "keyword"},
                "extractor_run_id": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }



# ---------------------------------------------------------------------------
# Engagement index (ratings / reactions / comments)
# ---------------------------------------------------------------------------


def engagement_index(dim: int) -> Dict[str, Any]:
    # dim unused here, but kept for a consistent function signature
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "id": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "target_urn": {"type": "keyword"},
                "target_type": {
                    "type": "keyword"
                },  # guide | article | recipe | foodtable | organization | person
                "user_id": {"type": "keyword"},
                # Engagement payload
                "rating": {"type": "float"},  # numeric rating (optional)
                "reaction": {"type": "keyword"},  # like/love/etc (optional)
                "comment": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                # Classification & moderation
                "kind": {"type": "keyword"},  # rating | comment | reaction
                "status": {"type": "keyword"},  # pending | approved | rejected
            }
        },
    }


# ---------------------------------------------------------------------------
# Food table index
# ---------------------------------------------------------------------------
def fctable_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                # ------------------------------------------------------------------
                # Base entity metadata (consistent with BaseSchema-based entities)
                # ------------------------------------------------------------------
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "title": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "tags": {"type": "keyword"},
                "status": {"type": "keyword"},
                "creator": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "url": {"type": "keyword"},
                "license": {"type": "keyword"},
                "language": {"type": "keyword"},
                "region": {"type": "keyword"},
                # ------------------------------------------------------------------
                # Version metadata (for VersionedEntity active snapshot)
                # ------------------------------------------------------------------
                "version_label": {"type": "keyword"},
                "release_date": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                # ------------------------------------------------------------------
                # FCT-specific structured metadata
                # ------------------------------------------------------------------
                "compiling_institution": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "database_name": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "classification_schemes": {"type": "keyword"},
                "standardization_schemes": {"type": "keyword"},
                "measurement_units": {"type": "keyword"},
                "reference_portions": {"type": "keyword"},
                "completeness_percent": {"type": "float"},
                "completeness_description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "nutrient_coverage": {"type": "keyword"},
                "data_formats": {"type": "keyword"},
                "tasks_supported": {"type": "keyword"},
                "number_of_entries": {"type": "integer"},
                "min_nutrients_per_item": {"type": "integer"},
                "max_nutrients_per_item": {"type": "integer"},
                # ------------------------------------------------------------------
                # Semantic embedding (optional, consistent with other entities)
                # ------------------------------------------------------------------
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Organization index (merged / canonical version)
# ---------------------------------------------------------------------------


def organization_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "urn": {"type": "keyword"},
                "id": {"type": "keyword"},
                "name": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "description": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "industry": {"type": "keyword"},
                "image_url": {"type": "keyword"},
                "location": {"type": "keyword"},
                "tags": {"type": "keyword"},
                "url": {"type": "keyword"},
                "contact_email": {"type": "keyword"},
                "status": {"type": "keyword"},
                "type": {"type": "keyword"},
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Person index
# ---------------------------------------------------------------------------


def person_index(dim: int) -> Dict[str, Any]:
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                "urn": {"type": "keyword"},
                "name": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                        "autocomplete": {
                            "type": "text",
                            "analyzer": "autocomplete",
                            "search_analyzer": "default_text",
                        },
                    },
                },
                "bio": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "role": {"type": "keyword"},
                # URN or ID of organization
                "organization": {"type": "keyword"},
                "image_url": {"type": "keyword"},
                "tags": {"type": "keyword"},
                "embedding": _embedding_field(dim),
                "embedded_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# RAG chunk index (for semantic retrieval & citations)
# ---------------------------------------------------------------------------

from typing import Any, Dict

# assuming you already have these in your module:
# DEFAULT_SETTINGS and _embedding_field(dim)


def rag_chunk_index(dim: int) -> Dict[str, Any]:
    """
    Index optimized for RAG chunks.
    One document = one text chunk, linked back to a base entity via base_urn.
    """
    return {
        "settings": DEFAULT_SETTINGS,
        "mappings": {
            "properties": {
                # Identity / linking
                "chunk_id": {"type": "keyword"},  # unique ID for this chunk
                "base_urn": {"type": "keyword"},  # URN of guide/article/recipe/etc.
                "base_type": {
                    "type": "keyword"
                },  # guide | article | recipe | foodtable | person | organization
                "organization_urn": {
                    "type": "keyword"
                },  # optional: for org-based filters
                # For citations
                "title": {  # base entity title (for display/citations)
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                    "fields": {
                        "keyword": {"type": "keyword"},
                    },
                },
                "url": {"type": "keyword"},
                # Structural anchors
                "section": {
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "paragraph_start": {"type": "integer"},
                "paragraph_end": {"type": "integer"},
                # Optional content-based anchor for robustness
                "anchor_start": {  # first N tokens of the chunk
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                # Locale filters
                "language": {"type": "keyword"},
                "region": {"type": "keyword"},
                # Actual text used in RAG
                "text": {  # full chunk text fed to the LLM
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                "snippet": {  # shorter preview / UI snippet (optional)
                    "type": "text",
                    "analyzer": "default_text",
                    "search_analyzer": "default_text",
                },
                # Embedding for semantic search
                "embedding": _embedding_field(dim),
                # Timestamps (optional but handy)
                "created_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
                "updated_at": {
                    "type": "date",
                    "format": "strict_date_optional_time||epoch_millis",
                },
            }
        },
    }


# ---------------------------------------------------------------------------
# Mapping sync
# ---------------------------------------------------------------------------


def missing_mapping_properties(
    desired: Dict[str, Any], live: Dict[str, Any]
) -> Dict[str, Any]:
    """
    The part of `desired` that the live mapping lacks, ready for put_mapping.

    Recurses into object and nested fields that exist on both sides, so a new
    sub-property of an existing nested field (e.g. guidelines.source_refs) is
    pushed too; the parent's `type: nested` is repeated because ES requires it.
    Never proposes a type change: a field whose type differs, or whose object is
    disabled on either side, is left alone.
    """
    missing: Dict[str, Any] = {}
    for field, definition in (desired or {}).items():
        if field not in (live or {}):
            missing[field] = definition
            continue
        live_definition = live[field] or {}
        desired_props = definition.get("properties")
        if not desired_props:
            continue
        if definition.get("enabled", True) is False or live_definition.get("enabled", True) is False:
            continue
        if definition.get("type", "object") != live_definition.get("type", "object"):
            continue
        sub = missing_mapping_properties(
            desired_props, live_definition.get("properties") or {}
        )
        if sub:
            entry: Dict[str, Any] = {"properties": sub}
            if definition.get("type") == "nested":
                entry["type"] = "nested"
            missing[field] = entry
    return missing
