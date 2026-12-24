"""
In-memory stand-ins for Elasticsearch and MinIO, and the module stubs that let
the catalog entities import without a cluster.

`backend.elastic` connects at import time and `main` starts the embedding
worker, so tests that exercise `entities.artifacts` install these first. The
fakes implement only what the artifact, passage and guideline code paths use,
but implement it faithfully: conditional writes (`if_seq_no`), `op_type=create`
conflicts, the query DSL subset those paths send (bool / term / terms /
exists / match_all), query_string `fq` filters of the form `field:"value"` and
`NOT field:value`, sorting and paging.

Import this module before anything under `entities`.
"""

from __future__ import annotations

import copy
import io
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

SETTINGS = {
    "MINIO_BUCKET": "catalog",
    "MINIO_PRESIGNED_URL_EXPIRY_SECONDS": 3600,
    "APP_EXT_DOMAIN": "https://wisefood.test",
    "CONTEXT_PATH": "/dc",
    "CACHE_ENABLED": False,
    "KEYCLOAK_URL": "http://keycloak:8080",
    "KEYCLOAK_REALM": "master",
    "KEYCLOAK_CLIENT_ID": "wisefood-api",
    "KEYCLOAK_CLIENT_SECRET": "secret",
    "KEYCLOAK_ISSUER_URL": "https://auth.wisefood.test/realms/master",
    "MTM_TRUSTED_CLIENTS": ["foodchat", "foodscholar"],
}


# --------------------------------------------------------------------------- #
# Errors shaped like the real clients' (only `status_code` is relied on)
# --------------------------------------------------------------------------- #


class FakeApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _s3_error(code: str, key: str):
    from minio.error import S3Error

    return S3Error(None, code, f"{code}: {key}", key, "req-1", "host-1")


# --------------------------------------------------------------------------- #
# Query evaluation
# --------------------------------------------------------------------------- #


def _as_list(value) -> List[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _get_path(doc: Dict[str, Any], field: str):
    value: Any = doc
    for part in field.split("."):
        if isinstance(value, list):
            value = [v.get(part) for v in value if isinstance(v, dict)]
        elif isinstance(value, dict):
            value = value.get(part)
        else:
            return None
    return value


def _equal(doc_value, wanted) -> bool:
    if isinstance(doc_value, list):
        return any(_equal(v, wanted) for v in doc_value)
    if isinstance(wanted, bool) or isinstance(doc_value, bool):
        return isinstance(doc_value, bool) and isinstance(wanted, bool) and doc_value is wanted
    if doc_value is None:
        return False
    return doc_value == wanted or str(doc_value) == str(wanted)


def matches(doc: Dict[str, Any], query: Optional[Dict[str, Any]]) -> bool:
    if not query or "match_all" in query:
        return True
    if "bool" in query:
        clause = query["bool"]
        required = _as_list(clause.get("filter")) + _as_list(clause.get("must"))
        if not all(matches(doc, q) for q in required):
            return False
        if any(matches(doc, q) for q in _as_list(clause.get("must_not"))):
            return False
        should = _as_list(clause.get("should"))
        if should:
            minimum = clause.get("minimum_should_match", 0 if required else 1)
            if sum(1 for q in should if matches(doc, q)) < int(minimum):
                return False
        return True
    if "term" in query:
        field, wanted = next(iter(query["term"].items()))
        if isinstance(wanted, dict):
            wanted = wanted.get("value")
        return _equal(_get_path(doc, field), wanted)
    if "terms" in query:
        field, values = next(iter(query["terms"].items()))
        return any(_equal(_get_path(doc, field), v) for v in values)
    if "exists" in query:
        value = _get_path(doc, query["exists"]["field"])
        return value is not None and value != []
    raise NotImplementedError(f"fake ES does not support query {query}")


_FQ = re.compile(r'^(?P<neg>NOT\s+)?(?P<field>[\w.]+):(?P<value>"[^"]*"|\S+)$')


def matches_fq(doc: Dict[str, Any], fq: str) -> bool:
    found = _FQ.match(fq.strip())
    if not found:
        raise NotImplementedError(f"fake ES does not support fq {fq!r}")
    value = found.group("value").strip('"')
    hit = _equal(_get_path(doc, found.group("field")), value)
    return not hit if found.group("neg") else hit


def _sort(docs: List[Dict[str, Any]], spec: List[tuple]) -> List[Dict[str, Any]]:
    for field, order in reversed(spec):
        present = [d for d in docs if _get_path(d, field) is not None]
        missing = [d for d in docs if _get_path(d, field) is None]
        present.sort(key=lambda d: _get_path(d, field), reverse=(order == "desc"))
        docs = present + missing
    return docs


def _parse_sort(sort) -> List[tuple]:
    if not sort:
        return []
    if isinstance(sort, str):
        tokens = sort.replace(",", " ").split()
        out, i = [], 0
        while i < len(tokens):
            order = "asc"
            if i + 1 < len(tokens) and tokens[i + 1].lower() in ("asc", "desc"):
                order = tokens[i + 1].lower()
                out.append((tokens[i], order))
                i += 2
            else:
                out.append((tokens[i], order))
                i += 1
        return out
    out = []
    for item in sort:
        if isinstance(item, str):
            field, _, order = item.partition(":")
            out.append((field, order or "asc"))
        else:
            field, spec = next(iter(item.items()))
            out.append((field, (spec or {}).get("order", "asc")))
    return out


# --------------------------------------------------------------------------- #
# Elasticsearch
# --------------------------------------------------------------------------- #


class _FakeIndices:
    def __init__(self, es: "FakeElastic"):
        self.es = es

    def refresh(self, index=None, **_):
        return {}

    def exists(self, index=None, **_):
        return index in self.es.indices_present

    def get_mapping(self, index=None, **_):
        return {index: {"mappings": {"properties": self.es.mappings.get(index, {})}}}


class FakeRawES:
    """The low-level `ELASTIC_CLIENT.client` surface."""

    def __init__(self, es: "FakeElastic"):
        self._es = es
        self.indices = _FakeIndices(es)

    def get(self, index, id, **_):
        record = self._es.docs.get(index, {}).get(str(id))
        if record is None:
            raise FakeApiError(404, f"{index}/{id} not found")
        return {
            "_id": str(id),
            "_source": copy.deepcopy(record["source"]),
            "_seq_no": record["seq_no"],
            "_primary_term": 1,
        }

    def index(
        self,
        index,
        id,
        document,
        op_type=None,
        if_seq_no=None,
        if_primary_term=None,
        refresh=None,
        **_,
    ):
        bucket = self._es.docs.setdefault(index, {})
        existing = bucket.get(str(id))
        if op_type == "create" and existing is not None:
            raise FakeApiError(409, f"{index}/{id} already exists")
        if if_seq_no is not None:
            if existing is None or existing["seq_no"] != if_seq_no:
                raise FakeApiError(409, f"{index}/{id} version conflict")
        self._es.write(index, str(id), document)
        self._es.indices_present.add(index)
        return {"_id": str(id), "result": "created" if existing is None else "updated"}

    def delete(self, index, id, **_):
        if self._es.docs.get(index, {}).pop(str(id), None) is None:
            raise FakeApiError(404, f"{index}/{id} not found")
        return {"result": "deleted"}

    def search(
        self,
        index,
        query=None,
        sort=None,
        size=10,
        from_=0,
        body=None,
        track_total_hits=None,
        source=None,
        **_,
    ):
        if body:
            query = body.get("query", query)
            sort = body.get("sort", sort)
            size = body.get("size", size)
            from_ = body.get("from", from_)
        docs = [
            copy.deepcopy(r["source"])
            for r in self._es.docs.get(index, {}).values()
            if matches(r["source"], query)
        ]
        docs = _sort(docs, _parse_sort(sort))
        page = docs[int(from_ or 0): int(from_ or 0) + int(size)]
        return {
            "hits": {
                "total": {"value": len(docs), "relation": "eq"},
                "hits": [{"_id": d.get("id"), "_source": d} for d in page],
            }
        }


class FakeElastic:
    """The `backend.elastic.ELASTIC_CLIENT` surface the artifact paths use."""

    def __init__(self):
        self.docs: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.mappings: Dict[str, Dict[str, Any]] = {}
        self.indices_present: set = set()
        self._seq = 0
        self.client = FakeRawES(self)

    # helpers for tests ------------------------------------------------------
    def reset(self):
        self.docs.clear()
        self.mappings.clear()
        self.indices_present.clear()
        self._seq = 0

    def write(self, index: str, id_: str, document: Dict[str, Any]) -> None:
        self._seq += 1
        self.docs.setdefault(index, {})[id_] = {
            "source": copy.deepcopy(document),
            "seq_no": self._seq,
        }

    def put(self, index: str, document: Dict[str, Any], id_field: str = "id") -> None:
        """Seed a document directly."""
        self.write(index, str(document.get("urn", document.get(id_field))), document)
        self.indices_present.add(index)

    def source(self, index: str, id_: str) -> Optional[Dict[str, Any]]:
        record = self.docs.get(index, {}).get(str(id_))
        return copy.deepcopy(record["source"]) if record else None

    def all(self, index: str) -> List[Dict[str, Any]]:
        return [copy.deepcopy(r["source"]) for r in self.docs.get(index, {}).values()]

    def snapshot(self) -> Dict[str, Any]:
        return copy.deepcopy({i: {k: r["source"] for k, r in d.items()} for i, d in self.docs.items()})

    # ELASTIC_CLIENT API -----------------------------------------------------
    def get_entity(self, index_name, urn):
        return self.source(index_name, urn)

    def index_entity(self, index_name, document):
        self.write(index_name, str(document.get("urn", document.get("id"))), document)
        self.indices_present.add(index_name)

    def update_entity(self, index_name, document, *, refresh="wait_for"):
        identifier = str(document.get("urn", document.get("id")))
        existing = self.source(index_name, identifier)
        if not existing:
            return
        self.write(index_name, identifier, {**existing, **document})

    def delete_entity(self, index_name, urn):
        self.docs.get(index_name, {}).pop(str(urn), None)

    def delete_by_query(self, index_name, query):
        bucket = self.docs.get(index_name, {})
        for key in [k for k, r in bucket.items() if matches(r["source"], query)]:
            bucket.pop(key)

    def count_by_query(self, index_name, query):
        return sum(1 for r in self.docs.get(index_name, {}).values() if matches(r["source"], query))

    def search_documents(self, index_name, query, *, size=25, source_includes=None):
        docs = [
            copy.deepcopy(r["source"])
            for r in self.docs.get(index_name, {}).values()
            if matches(r["source"], query)
        ][:size]
        if source_includes:
            docs = [{k: d.get(k) for k in source_includes if k in d} for d in docs]
        return docs

    def update_by_query(self, index_name, query, *, script_source, params=None, max_docs=None):
        if "params.fields" not in script_source:
            raise NotImplementedError("fake ES only runs the set-fields script")
        fields = (params or {}).get("fields") or {}
        updated = 0
        for key, record in list(self.docs.get(index_name, {}).items()):
            if max_docs is not None and updated >= max_docs:
                break
            if matches(record["source"], query):
                self.write(index_name, key, {**record["source"], **fields})
                updated += 1
        return {"total": updated, "updated": updated, "version_conflicts": 0, "failures": []}

    def bulk_index(self, index_name, documents, *, id_field="urn", refresh=True, chunk_size=500):
        for document in documents:
            self.write(index_name, str(document.get(id_field)), document)
        return {"indexed": len(documents)}

    def search_entities(self, index_name, qspec):
        q = qspec.model_dump() if hasattr(qspec, "model_dump") else dict(qspec)
        docs = [
            copy.deepcopy(r["source"])
            for r in self.docs.get(index_name, {}).values()
            if all(matches_fq(r["source"], fq) for fq in (q.get("fq") or []))
        ]
        docs = _sort(docs, _parse_sort(q.get("sort")))
        offset = int(q.get("offset") or 0)
        limit = int(q.get("limit") or 10)
        return {"results": docs[offset: offset + limit], "total": len(docs), "facets": {}}


# --------------------------------------------------------------------------- #
# MinIO
# --------------------------------------------------------------------------- #


class _Stat:
    def __init__(self, size: int, content_type: Optional[str]):
        self.size = size
        self.content_type = content_type


class _Body(io.BytesIO):
    """What get_object returns: readable, streamable, releasable."""

    def __init__(self, data: bytes, owner: "FakeMinio" = None):
        super().__init__(data)
        self.owner = owner

    def stream(self, amt: int = 65536) -> Iterable[bytes]:
        while True:
            chunk = self.read(amt)
            if not chunk:
                return
            yield chunk

    def release_conn(self):
        if self.owner is not None:
            self.owner.released += 1


class FakeMinio:
    def __init__(self):
        self.objects: Dict[tuple, Dict[str, Any]] = {}
        self.fail_puts = False
        self.puts: List[tuple] = []
        self.gets = 0
        self.released = 0

    def reset(self):
        self.objects.clear()
        self.fail_puts = False
        self.puts.clear()
        self.gets = 0
        self.released = 0

    def put_object(self, bucket_name, object_name, data, length, content_type=None, **_):
        if self.fail_puts:
            raise _s3_error("InternalError", object_name)
        self.puts.append((bucket_name, object_name))
        self.objects[(bucket_name, object_name)] = {
            "data": data.read(),
            "content_type": content_type,
        }

    def get_object(self, bucket_name, object_name, **_):
        found = self.objects.get((bucket_name, object_name))
        if found is None:
            raise _s3_error("NoSuchKey", object_name)
        self.gets += 1
        return _Body(found["data"], self)

    def stat_object(self, bucket_name, object_name, **_):
        found = self.objects.get((bucket_name, object_name))
        if found is None:
            raise _s3_error("NoSuchKey", object_name)
        return _Stat(len(found["data"]), found["content_type"])

    def remove_object(self, bucket_name, object_name, **_):
        self.objects.pop((bucket_name, object_name), None)

    def presigned_get_object(self, bucket_name, object_name, expires=None, **_):
        seconds = int(expires.total_seconds()) if expires else 0
        return f"https://s3.wisefood.test/{bucket_name}/{object_name}?X-Amz-Expires={seconds}"

    def data(self, s3_url: str) -> Optional[bytes]:
        bucket, key = s3_url[5:].split("/", 1)
        found = self.objects.get((bucket, key))
        return found["data"] if found else None


# --------------------------------------------------------------------------- #
# Module stubs
# --------------------------------------------------------------------------- #

FAKE_ES = FakeElastic()
FAKE_MINIO = FakeMinio()


def _install() -> None:
    main = sys.modules.get("main")
    if main is None:
        main = types.ModuleType("main")
        main.config = types.SimpleNamespace(settings={})
        sys.modules["main"] = main
    for key, value in SETTINGS.items():
        main.config.settings.setdefault(key, value)

    elastic = sys.modules.get("backend.elastic")
    if elastic is None:
        elastic = types.ModuleType("backend.elastic")
        sys.modules["backend.elastic"] = elastic
    elastic.ELASTIC_CLIENT = FAKE_ES

    minio_mod = sys.modules.get("backend.minio")
    if minio_mod is None:
        minio_mod = types.ModuleType("backend.minio")
        sys.modules["backend.minio"] = minio_mod
    minio_mod.MINIO_CLIENT = lambda: FAKE_MINIO
    minio_mod.MINIO_PUBLIC_CLIENT = lambda: FAKE_MINIO
    # The real module also exports these; routers imported later in the same
    # run (e.g. routers.core via the route-authorization inventory) need them.
    for name in ("MINIO", "MINIO_ADMIN", "MINIO_CONFIG"):
        if not hasattr(minio_mod, name):
            setattr(minio_mod, name, types.SimpleNamespace(get_client=lambda: FAKE_MINIO,
                                                           get_public_client=lambda: FAKE_MINIO))


_install()


# --------------------------------------------------------------------------- #
# Principals and helpers
# --------------------------------------------------------------------------- #

ADMIN = {"preferred_username": "ada", "sub": "sub-ada", "realm_access": {"roles": ["admin"]}}
EXPERT = {"preferred_username": "eve", "sub": "sub-eve", "realm_access": {"roles": ["expert"]}}
READER = {"preferred_username": "ray", "sub": "sub-ray", "realm_access": {"roles": ["user"]}}


class Upload:
    """What FastAPI's UploadFile offers the entity: a name and a type."""

    def __init__(self, filename: str, content_type: str = "application/pdf"):
        self.filename = filename
        self.content_type = content_type


def reset() -> None:
    FAKE_ES.reset()
    FAKE_MINIO.reset()


def seed_guide(urn="urn:guide:greek-2014", **fields) -> str:
    FAKE_ES.put(
        "guides",
        {
            "urn": urn,
            "id": "11111111-1111-4111-8111-111111111111",
            "title": "Greek dietary guide",
            "status": "draft",
            "review_status": "unreviewed",
            "visibility": "internal",
            **fields,
        },
    )
    return urn


def seed_textbook(urn="urn:textbook:nutrition-101", **fields) -> str:
    FAKE_ES.put(
        "textbooks",
        {
            "urn": urn,
            "id": "22222222-2222-4222-8222-222222222222",
            "title": "Nutrition 101",
            "status": "draft",
            "review_status": "unreviewed",
            "visibility": "internal",
            "page_count": 300,
            **fields,
        },
    )
    return urn


def set_parent(index: str, urn: str, **fields) -> None:
    current = FAKE_ES.source(index, urn)
    FAKE_ES.write(index, urn, {**current, **fields})
