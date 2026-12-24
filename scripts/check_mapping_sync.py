#!/usr/bin/env python
"""
Read-only: what will this version's startup do to the live index mappings?

Startup (backend/elastic.py `_bootstrap`) creates missing indices and pushes
mapping properties the code declares but the live index lacks — including,
since artifact versioning, new sub-properties of existing object/nested
fields. Run this against the cluster *before* deploying to see exactly which
indices would be created and which properties pushed. It never writes.

    ELASTIC_HOST=http://localhost:9200 python scripts/check_mapping_sync.py

Prints JSON: {"create": [...], "push": {index: properties}} and exits 0.
It deliberately does not import backend.elastic, whose import runs the
bootstrap (and so writes).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import es_schema  # noqa: E402

# Keep in step with INDEX_BUILDERS in src/backend/elastic.py.
INDEX_BUILDERS = {
    "rcollections": es_schema.rcollection_index,
    "guides": es_schema.guide_index,
    "guidelines": es_schema.guideline_index,
    "textbooks": es_schema.textbook_index,
    "textbook_passages": es_schema.textbook_passage_index,
    "artifacts": es_schema.artifact_index,
    "artifact_versions": es_schema.artifact_version_index,
    "artifact_events": es_schema.artifact_event_index,
    "catalog_markers": es_schema.catalog_marker_index,
    "articles": es_schema.article_index,
    "organizations": es_schema.organization_index,
    "persons": es_schema.person_index,
    "fctables": es_schema.fctable_index,
    "rag_chunks": es_schema.rag_chunk_index,
}


def plan(es, dim: int) -> dict:
    result = {"create": [], "push": {}}
    for name, builder in INDEX_BUILDERS.items():
        desired = (builder(dim).get("mappings") or {}).get("properties") or {}
        if not es.indices.exists(index=name):
            result["create"].append(name)
            continue
        live = es.indices.get_mapping(index=name)[name]["mappings"].get("properties", {})
        missing = es_schema.missing_mapping_properties(desired, live)
        if missing:
            result["push"][name] = missing
    return result


def main() -> int:  # pragma: no cover - needs a cluster
    from elasticsearch import Elasticsearch

    es = Elasticsearch(hosts=os.getenv("ELASTIC_HOST", "http://elasticsearch:9200"))
    print(json.dumps(plan(es, int(os.getenv("ES_DIM", 384))), indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
