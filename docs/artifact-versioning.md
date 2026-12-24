# Artifact versioning in the data catalog

Status: designed and implemented on `feat/artifact-versioning` (not merged, not deployed).
Audit base: `origin/main` at `ebb07dc`.

An *artifact* is a file attached to a catalog entity (a guide's PDF, a
textbook's PDF, an article's full text, an FCT spreadsheet). This document
records how artifacts worked before this change, what was missing, the design
chosen for versions / provenance / history / an active version, and what is
left for other repositories and for operations.

---

## 1. Current state (before this change)

### 1.1 Who talks to the artifact API

| Caller | Transport | What it does |
| --- | --- | --- |
| Console UI (`wisefood-ui`) | **Directly to the catalog**, not through the gateway. `wisefoodApiUrl` is "Data Catalog API: https://wisefood.gr/dc/api" (`wisefood-ui/nuxt.config.ts:88`, `app/utils/runtimeConfig.ts:3,58`); ingress maps `/dc(/|$)(.*)` to the catalog (`platform-deployment/lib/ingress.libsonnet:156`, `CONTEXT_PATH: "/dc"` in `lib/catalog.libsonnet:35`). | upload (`app/services/objectStorageApi.ts:206`), presign (`:161`), download (`:182`), metadata PATCH (`app/services/catalogApi.ts:960-962`, used by `pages/console/assets/guides/[urn].vue:2208-2240`), reads artifacts hydrated into guides/textbooks. |
| `wisefood-client` / MCP tools | Directly to the catalog | `artifacts.download_to(id, path)` (`src/wisefood/entities/artifacts.py:97-147`), upload (`:149-180`), `save()` = PATCH (`:68-95`); `extract_textbook_passages` downloads the PDF and calls passage bulk-replace (`src/wisefood_mcp/tools/writes.py:314-375`). |
| FoodScholar | Downloads with `wisefood-client` (`foodscholar/src/services/guideline_jobs.py:243-265`); the gateway only proxies FoodScholar's own job routes keyed by artifact uuid (`wisefood-api/src/routers/foodscholar.py:512-560`: `/guidelines/storage|extract|import/{artifact_uuid}`). | Extracts guidelines from a guide's PDF; stores extraction results in its own Postgres keyed by artifact uuid (`guideline_jobs.py:116-150`); imports them as guidelines whose `source_refs` point at the artifact id. |

So the UI needs **no gateway route** for artifact versions; only FoodScholar's
job routes go through the gateway, and those are keyed by artifact uuid.

### 1.2 Data model

* Elasticsearch index `artifacts`, document id = artifact uuid
  (`backend/elastic.py:413-420` indexes by `urn` falling back to `id`; artifacts have no urn).
* Mapping `es_schema.py:201-263`: `id, urn, parent_urn, type, title, description,
  creator, language, file_url, file_s3_url, file_type, file_size, created_at,
  updated_at, content, embedding, embedded_at, extras(enabled:false)`.
  **Not `dynamic: strict`** — no index in this service sets `dynamic`, so ES
  defaults to `dynamic: true` and an undeclared string field would be mapped as
  `text`+`.keyword`. Startup (`backend/elastic.py:145-168`) creates missing
  indices and `_ensure_mapping_fields` (`:170-225`) pushes **only new top-level**
  properties to existing indices; a new sub-property of an existing `nested`/object
  field (e.g. `guidelines.source_refs.*`) was never pushed.
* Pydantic `ArtifactSchema` (`schemas/schemas.py:470-507`) is `extra="forbid"`
  and `Artifact.fetch()` validates every stored document through it
  (`entities/artifacts.py:138-145`). Any field written to an artifact document
  that the running code does not know makes every guide/textbook/article read
  that hydrates artifacts fail. Same for `TextbookPassageSchema`
  (`schemas.py:2285-2322`) and `GuidelineSourceReferenceSchema` (`schemas.py:876-900`).
* `ArtifactUpdateSchema` (`schemas.py:539-554`) requires `file_type`.
* `entity.py:515-983` contains a generic `VersionedEntity` that nothing uses; it
  calls `ELASTIC_CLIENT.index_entity(id=…, body=…)` / `update_entity(id=…)`,
  signatures the ES wrapper does not have (`backend/elastic.py:413,425`), so it
  cannot work as written. Not reused.

### 1.3 Lifecycle as implemented

| Operation | Route / code | Effect |
| --- | --- | --- |
| Upload | `POST /api/v1/artifacts/upload` (`routers/artifacts.py:66-110`, admin/expert) → `Artifact.upload` (`entities/artifacts.py:469-580`) | Reads the whole file into memory (≤1 GiB), new uuid, MinIO key `{parent_type}/{parent_slug}/{uuid}{ext}` (`:528-534`, or `artifacts/{uuid}{ext}`), `put_object` with the client-sent content type, then indexes a **new artifact** (`file_type` = extension, `file_size`, `creator` = `preferred_username` from Keycloak introspection `kutils.current_user`). If indexing fails the object is removed (`:573-580`). **Every upload is a new artifact**; there is no way to replace an artifact's file. |
| Create from metadata | `POST /api/v1/artifacts` (`routers/artifacts.py:43-53`) → `Artifact.create` (`:344-374`) | Artifact pointing at an external `file_url`, no S3 object; download/presign then fail with "does not reference an S3 object" (`:177-190`). |
| Read | `GET /artifacts/{id}` (`:16-23`), hydrated in parents via `Artifact.fetch` (`:106-145`, max 1000 per parent) | Visibility via `_ensure_parent_visible` (`:80-104`): guides must be verified or active, textbooks public and verified/active; **articles, FCTs, collections are not checked at all**. |
| Download | `GET /artifacts/{id}/download` (`routers/artifacts.py:26-40`, `entities/artifacts.py:376-421`) | Streams `file_s3_url`. Download name = title if it has a suffix, else `artifact["filename"]` — a field that never exists — so the object basename (`{uuid}.pdf`) (`:254-262`). The header is built as `filename="{filename}"` (`routers/artifacts.py:38`): a non-Latin-1 title (Greek) makes Starlette fail encoding the header (500). |
| Presign | `GET /artifacts/{id}/presign` (`:56-63`, `entities/artifacts.py:423-466`) | Public-endpoint presigned GET for `file_s3_url`. |
| Patch | `PATCH /artifacts/{id}` (`routers/artifacts.py:113-121`) | **No-op: the handler body is `return`**, and `Artifact.patch` raises `NotImplementedError` (`entities/artifacts.py:582-583`). The console's "Artifact updated" toast (`guides/[urn].vue:2222-2228`) and `wisefood-client`'s `save()` silently lose every edit. |
| Delete | `DELETE /artifacts/{id}` (`routers/artifacts.py:124-132`) → `Artifact.delete` (`entities/artifacts.py:613-633`) | Hard delete: textbook passages of that artifact are deleted (`:618-621`), the MinIO object is removed (`:585-611,623`), the ES document is deleted. No parent-state check (an artifact of a published guide can be deleted). Guide and textbook deletion cascade into it (`entities/guides.py:520-536`, `entities/textbooks.py:375-388`). |
| One file per textbook | `_ensure_parent_allows_new_artifact` (`entities/artifacts.py:308-330`) | A textbook with an artifact refuses another upload, so "replacing" a textbook PDF means delete (which destroys its passages) then upload (new uuid). |

Who may do what: reads (`get`, `download`, `presign`) need any authenticated
token plus parent visibility; create/upload/patch/delete need `admin` or
`expert` (`routers/artifacts.py:45,68,115,126`). No rule looks at the parent's
editorial state (unlike guides, where a published guide cannot be modified,
`entities/guides.py:180-190`, and only an admin may put unreviewed content into
service, `entities/guides.py:45-48,87-90`).

### 1.4 Derived data that references artifacts

* **Textbook passages** (`entities/textbook_passages.py`) carry `artifact_id`
  (`es_schema.py:884-917`). They are produced *outside* this service — by the
  MCP `extract_textbook_passages` tool or a pasted chunker output — and stored
  through `replace_for_textbook` (`:408-490`), which deletes and rewrites the
  artifact's passages. Nothing records which file contents they were cut from.
* **Guidelines** point at the guide's artifacts through
  `source_refs[].artifact_id` + page numbers (`schemas.py:876-900`, nested in
  `es_schema.py:489-501`); `_normalize_source_refs` only checks the artifact is
  attached to the guide (`entities/guidelines.py:332-383`). Page numbers are only
  meaningful for one specific file, and nothing records which.
* **FoodScholar** keys extraction jobs, workspaces and results by artifact uuid
  (§1.1). A new file under the same uuid would be indistinguishable from the old one.
* **Embeddings**: none are derived from artifact bytes in this service. The
  embedding worker embeds entity text (guideline `rule_text`, article text,
  `workers/embedding_worker.py`); `artifact_index` has an `embedding` field that
  nothing writes. Passages have no vectors here.

### 1.5 Gaps

1. **No history.** A file can only be replaced by delete + upload: new uuid,
   old object removed from MinIO, textbook passages deleted, guideline
   `source_refs` left dangling, FoodScholar results orphaned. Nothing records
   who replaced what, when, or why.
2. **No provenance.** No checksum, no content type (only an extension), no
   original filename, no source, no change note; `creator` is the only actor.
3. **Metadata edits are silently dropped** (PATCH no-op, §1.3).
4. **Derived data cannot say what it was derived from** (§1.4), so there is no
   way to know passages or page refs are out of date.
5. **Deletion is destructive and unaudited**, including through parent cascades.
6. **No parent-state rules on artifact changes**; a reviewed or published
   guide's file can change without review.
7. Robustness/security found on the way: non-Latin-1 download names 500
   (fixed here); artifacts of articles/FCTs/collections skip visibility checks
   (not changed, §4); whole-file in-memory upload (fixed later: uploads now
   stream from the spooled temp file, see §2.9); `ArtifactSchema`
   `extra="forbid"` makes schema additions a rolling-deploy hazard (§3.3).

---

## 2. Design

### 2.1 Version model

* Every file upload creates an **immutable version**, numbered `1..n` per
  artifact; numbers are **never reused** (a failed or deleted version keeps its
  number). The artifact document carries `latest_version` (highest number ever
  allocated) and `active_version`.
* Each version has **its own MinIO object, never overwritten**:
  `{parent_type}/{parent_slug}/{artifact_id}/v{n}{ext}`. Allocation reserves the
  number first by creating the version document with id `{artifact_id}:v{n}`
  and `op_type=create` (ES refuses a second writer with 409; the loser moves to
  `n+1`), and only then writes the object, so two concurrent uploads can never
  target the same key. Pre-versioning artifacts keep their legacy key as
  version 1 (no copying).
* Provenance on every version: `sha256`, `file_size`, `content_type` (as sent),
  `file_type` (extension), `original_filename`, `uploaded_by`
  (`preferred_username`, falling back to email/sub) and `uploaded_by_sub` **from
  the verified JWT principal**, `uploaded_at`, `source`
  (`upload` | `import` from callers; `url` for metadata-only artifacts;
  `migration` for backfilled v1), optional `source_url` (recorded, never
  fetched — no server-side URL fetching, so no SSRF surface), `change_note`,
  `derived_from_version` (must be an existing version of the same artifact) and
  `derived_from_source` (free text: DOI, URL, "scanned from print").
  `identical_to_version` is set when the bytes match an earlier version.
* Version `status`: `pending` (number reserved, object being written),
  `available`, `failed` (object write failed; number burned), `deleted`
  (soft-deleted, object kept), `purged` (object removed, tombstone kept).
* **Metadata-only patches (`title`, `description`, `language`, `file_type`)
  never create a file version.** They are recorded in history with before/after.

### 2.2 Active version

* One pointer per artifact: `active_version`. The artifact document **mirrors
  the active version's file fields** (`file_s3_url`, `file_size`, `file_type`,
  `sha256`, `content_type`, `original_filename`), so every existing reader —
  UI, `wisefood-client`, FoodScholar, `file_url` → `/download` — keeps working
  unchanged and gets the active file.
* `download` / `presign` serve the active version by default; `?version=n`
  serves a specific one. Visibility: the same parent-visibility rules as the
  artifact itself, plus **a non-active version is only served to
  `admin`/`expert`** (staged versions on a reviewed guide are unreviewed
  content; previous versions are not what readers should cite). Others get 404,
  exactly like a hidden guide. `deleted`/`purged`/`pending`/`failed` versions
  are never served. Downloads carry `X-Artifact-Version`, `X-Artifact-Sha256` and
  a strong `ETag` (the sha256); presign returns `version` and `sha256`.
* **Activation** (`POST /artifacts/{id}/versions/{n}/activate`) is explicit,
  needs `admin`/`expert` (the roles that may upload today), the version must be
  `available`, and it is recorded (`version_activated`, from/to, before/after of
  the mirrored fields). Activating the already-active version is a no-op
  (`changed: false`, no event).
* **Parent state decides auto-activation and who may activate**, following the
  catalog's existing approval rules:

  | Parent state | Upload of a new version | Activation |
  | --- | --- | --- |
  | **draft** — a guide or textbook whose `review_status` is not `verified`, and **every article, FCT, collection or organization** | becomes active automatically | admin or expert |
  | **live** — a guide or textbook with `review_status=verified` | **staged** (not active) unless `activate=true` and the caller may activate | **admin only** — mirrors `ADMIN_ACTIVATION_ROLES` (`entities/guides.py:45-48`): an expert curates, an admin decides unreviewed content goes into service. A new file is unreviewed content; swapping it under a verified record would silently put it in front of FoodChat, FoodScholar and readers. |
  | **published guide** — a verified guide with `status=active` and `visibility=public` | staged | **refused (409)** for everyone: "Published guides cannot be modified. Unpublish the guide first." — the same rule guide PATCH/DELETE apply (`entities/guides.py:186-190`). |

  The state is keyed on **review**, never on `status` alone: `status: active`
  is the schema default for guides, articles, FCTs and collections and says
  nothing about review. Only guides and textbooks have an editorial review
  workflow, so only they are gated; for every other parent type experts keep
  attaching, activating and removing files as before. An internally activated
  but unverified guide (an admin's override) counts as draft.

  Who is affected (read-only counts to run before release; there was no
  catalog dump to count from here):
  `GET guides/_count?q=review_status:verified AND status:active AND visibility:public`
  (published), `GET guides/_count?q=review_status:verified` and
  `GET textbooks/_count?q=review_status:verified` (live, published included).

  `activate` on upload is tri-state: absent = the table above; `true` = activate
  now if the caller may (otherwise 403/409, and nothing is stored); `false` =
  always stage. Artifact metadata PATCH follows the published-guide rule as
  well (it changes what readers of that guide see).
* A **brand-new artifact** (`POST /artifacts/upload` without `artifact_id`,
  or `POST /artifacts`) starts with version 1 active — there is nothing else to
  serve. Because attaching it changes what the parent serves, it follows the
  same table: on a draft parent admin or expert; on a reviewed/active parent
  **admin only** (403 for experts, who can upload a new version of the existing
  artifact for an admin to activate); on a published guide **refused** (409).
  Without this, an expert could replace a reviewed or published file in two
  calls — upload a new artifact, delete the old one (on a textbook: delete,
  then upload) — and the activation rule would mean nothing.

### 2.3 Deletion

* `DELETE /artifacts/{id}/versions/{n}` soft-deletes a version (status
  `deleted`, object kept). **Deleting the active version is refused (409)**:
  activate another first. `?purge=true` (admin only) also removes the object
  and leaves a `purged` tombstone. A version stuck in `pending` (an upload that
  died after writing its object) can be deleted or purged once it is older than
  30 minutes. A soft delete never removes a file: if that upload was in fact
  still running, it finishes into the deleted version (its file kept) and gets
  a 409; only a purge removes files. Deleting non-active versions does not
  change what the parent serves, so it needs no parent-state check.
* Version delete is **serialized with activation** on the artifact document:
  the version is marked `deleted` first, then the artifact is written
  conditionally on the state in which the version was seen inactive. If an
  activation of that same version won the race, the mark is undone and the
  delete gets a 409; if the delete won, the activation's conditional write
  fails with a 409. An unrelated concurrent artifact write (a title edit,
  another upload) only makes the delete re-read and retry its commit; the
  history event is always written, with the version's status from before the
  call. A purge removes the object only after that commit. So
  `active_version` never points at a deleted or purged version.
* `DELETE /artifacts/{id}` (existing route) becomes a **soft delete**: the
  artifact gets `status: deleted` + `deleted_at/by`, disappears from every read
  and from its parent (`fetch` filters `NOT status:deleted`; the textbook
  one-file rule ignores deleted artifacts, so a fresh upload still works), its
  objects and versions are kept, history records `artifact_deleted`. Textbook
  passages of that artifact are still deleted, as today (they are derived and
  can be re-extracted). Deleting an artifact changes what the parent serves, so
  it follows the §2.2 table (admin only on reviewed/active parents, refused on a
  published guide). Parent cascades (guide/textbook delete) soft-delete too and
  record who deleted the parent; they skip the table, because the parent's own
  delete rules already applied. `?purge=true` (admin only) removes every object
  of every version (and the legacy object), marks versions `purged` (an
  unmigrated artifact gets a `purged` v1 tombstone) and records
  `artifact_purged`.
* Purge and a concurrent upload: the artifact is marked deleted before any
  file is removed, every version's `purged` status is written conditionally
  (the removal is repeated if the version changed), purge lists versions again
  after a pass, and an upload moves its version out of `pending` only with a
  conditional write — if a purge got there first, or the artifact is found
  purged when the upload records it, the upload removes its own object and
  answers 404. A purged artifact's file cannot come back.
* The event log itself is never deleted by the API: it holds no file content
  and is the audit trail. (If a record ever has to be erased for legal reasons
  it is a manual delete-by-query on `artifact_versions` / `artifact_events` by
  `artifact_id`.) A scheduled purge job for long-deleted versions is optional
  and not part of this change (§4).

### 2.4 History

* Append-only event log, one document per event:
  `created` (new artifact; v1 uploaded and active), `version_uploaded`,
  `version_activated`, `metadata_updated`, `version_deleted`, `version_purged`,
  `artifact_deleted`, `artifact_purged`, `migration` (backfilled v1). Each has
  `artifact_id`, `parent_urn`, `version`, `previous_version` (activation: from),
  `actor`, `actor_sub`, `at`, `before`, `after`, `note`, `details`.
* **Storage: two separate indices, `artifact_versions` and `artifact_events`,
  both `dynamic: strict`**, rather than nested arrays inside the artifact
  document, because:
  - artifact documents are hydrated into every guide/textbook/article read and
    validated by an `extra="forbid"` schema; unbounded history inside them would
    bloat every read and couple every history field to that schema;
  - ES documents are immutable — appending to a nested array rewrites the whole
    artifact document, and two concurrent appends lose one another;
  - a separate index pages and filters history (by artifact, actor, time,
    event type) and supports audit queries across artifacts;
  - deterministic version ids + `op_type=create` give uniqueness of version
    numbers for free;
  - `dynamic: strict` makes an unexpected field fail loudly instead of being
    mapped as `text`; `before`/`after`/`details` are `enabled: false` objects
    (stored, not indexed), so arbitrary snapshots do not trip strictness.
  Size: a handful of versions and events per artifact; thousands of documents
  in total.
* Artifact-document writes (upload, activation, patch, delete) use **optimistic
  concurrency** (`if_seq_no`/`if_primary_term`): a concurrent writer gets a 409
  ("changed while you were editing; retry") instead of a silent lost update.
  Uploads, metadata patches and deletes re-read and retry; an activation
  surfaces the 409, because the caller chose it from a state they saw.

### 2.5 Derived data

* **Pinning.** Derived records record the artifact version they came from:
  - textbook passages get `artifact_version` (and `stale`, `stale_since`,
    `stale_reason`). `replace_for_textbook` and passage create accept an explicit
    `artifact_version` (the version the extractor actually read — validated to
    exist and be `available`) and default to the active version;
  - guideline `source_refs[]` get `artifact_version`. New refs (create, bulk
    import, refs added in a patch) default to the artifact's active version;
    refs carried over in a patch keep their version, matched on
    `(artifact_id, page_start, page_end)` even when a client (the console) does
    not round-trip the field. Refs are pinned to a **version**, not to
    "active": a page number only means something in one file.
  - Missing `artifact_version` means "written before versioning", i.e. version 1
    (every pre-existing artifact becomes v1). The migration therefore does not
    rewrite passages or guidelines — touching ~2.7k guidelines would bump
    `updated_at` past `embedded_at` and mark every guideline embedding stale.
* **On activation** the catalog
  - marks the artifact's passages `stale` when their version ≠ the new active
    version and clears the flag when it matches (so a rollback un-stales), via
    one bounded `update_by_query` each, and drops those passages from the Redis
    cache;
  - reports guideline source refs pinned to another version (count + ids,
    read-only: guidelines are editorial records and are not rewritten by a file
    change);
  - returns both in the activation response, and `GET /artifacts/{id}/derived`
    recomputes the same summary from the pinned versions at any time (the
    `stale` flag is a cached hint; the pinned version is the truth).
* **Re-derivation is not queued from the catalog**: no extractor runs in this
  service. Passages come from the MCP/console chunker and guidelines from
  FoodScholar, which the catalog has no client for. Writing new passages for
  the active version clears staleness; re-extracting guidelines is a FoodScholar
  job (§4). There are no artifact-derived embeddings to invalidate (§1.4).

### 2.6 API

All under `/api/v1/artifacts`. Responses use the usual `{help, success, result}` envelope.

| Method & path | Roles | Purpose |
| --- | --- | --- |
| `GET /{id}` | any (visibility) | unchanged; now includes `active_version`, `latest_version`, `sha256`, `content_type`, `original_filename` |
| `GET /{id}/download[?version=n]` | any (visibility; non-active versions admin/expert) | active by default; version headers |
| `GET /{id}/presign[?version=n]` | same | adds `version`, `sha256` |
| `POST /upload` | admin, expert (+ parent rules for a new artifact) | unchanged for a new artifact (v1 active); **optional form field `artifact_id`** uploads a new version of that artifact instead (plus optional `change_note`, `activate`), returning the artifact |
| `POST /{id}/versions` | admin, expert | multipart: `file`, `change_note?`, `source?` (`upload`/`import`), `source_url?`, `derived_from_version?`, `derived_from_source?`, `activate?` → `{artifact, version, activated, policy, parent_state, derived}` |
| `GET /{id}/versions` | admin, expert | all versions (incl. deleted/purged tombstones), `is_active` flag |
| `GET /{id}/versions/{n}` | admin, expert | one version |
| `POST /{id}/versions/{n}/activate` | admin, expert (+ parent rules) | body `{note?}` → `{artifact, changed, previous_version, derived}` |
| `DELETE /{id}/versions/{n}[?purge=true]` | admin, expert; purge admin | soft delete / purge a non-active version |
| `GET /{id}/history?limit&offset` | admin, expert | newest first; works for deleted artifacts; `offset + limit` ≤ 10 000 (422 beyond) |
| `GET /{id}/derived` | admin, expert | passages cut from the active vs other versions; guideline refs by version and the guidelines citing another version |
| `PATCH /{id}` | admin, expert | **now implemented**: `title`, `description`, `language`; `file_type` is accepted (the console always sends it) but only changes artifacts without a stored file — otherwise it follows the file and changes by uploading a version. Records `metadata_updated` with before/after; returns the artifact; refused on a published guide |
| `DELETE /{id}[?purge=true]` | admin, expert (+ parent rules); purge admin | soft delete / purge |

Backward compatibility: existing routes keep their paths, parameters and
response shapes; the artifact document only gains optional fields. All write
routes check the token with Keycloak as well as locally (revoked sessions are
refused), like the other routers' writes; reads stay local. A blank `file_type`
in a PATCH means "unset" (the console sends its emptied text field).

### 2.7 Migration / backfill

`scripts/migrate_artifact_versions.py` (standalone: talks to ES and MinIO with
the same env vars as the service, does not import the app):

* **Dry run is the default** (`--dry-run` explicit, `--apply` to write).
* Refuses to apply unless the new code has already created `artifact_versions`,
  `artifact_events` and the new `artifacts` fields (deploy first, then migrate).
* For every artifact without `active_version`: stat + stream the existing object
  (chunked, never whole in memory) to compute `sha256`/size, create
  `{id}:v1` (`op_type=create`; an existing one is reused) with the **existing
  object key**, `source: migration`, `uploaded_by` = the artifact's `creator`,
  `uploaded_at` = its `created_at`; then set `active_version=1`,
  `latest_version=1` and the mirrors with `if_seq_no` (a concurrent live write
  wins and the artifact is retried); write the `migration` event under the
  deterministic id `{id}:migration` (`op_type=create`). Artifacts without an S3
  object (external URL) get a v1 with no object; a missing object or a size
  mismatch is reported (the actual size wins).
* Second pass: fills `sha256` on any `available` version that lacks one (v1s
  adopted lazily by the service — see below), mirroring it onto the artifact
  when that version is active.
* Running twice changes nothing (already-versioned artifacts are skipped; ids
  are deterministic); it is safe on a live system because every artifact write
  is conditional and every create is idempotent. `--artifact`, `--parent`,
  `--limit` narrow the run; the summary is printed as JSON.
* The service does not depend on the migration having run: reads of a legacy
  artifact show a synthesized version 1 built from the artifact document
  (nothing is written by a read), and the first new-version upload **adopts**
  it as a stored v1 on the spot (no checksum; the migration fills it later).

### 2.8 Deploy order, rollout and rollback

1. Deploy the new image. On startup it creates `artifact_versions`,
   `artifact_events` and `catalog_markers`, adds the new top-level fields to
   `artifacts` and `textbook_passages`, and `artifact_version` inside the nested
   `guidelines.source_refs` (startup mapping sync now recurses into existing
   object/nested fields; it still never changes a field's type). Each new pod
   then keeps a heartbeat document fresh (`catalog_markers/artifact-versioning`:
   `started_at`, `heartbeat_at`, every 60 s; `src/deployment_marker.py`).
2. Then run the migration (dry run, read the report, `--apply`). It **refuses
   to write unless the new code is the code serving**: the heartbeat must be
   fresh (not older than 3 minutes: otherwise no new pod is running — never
   deployed, or rolled back) and the current run of new pods must have started
   at least 15 minutes ago (otherwise a rolling update may still have an old pod
   serving). `--confirm-no-old-pods` skips only the second check. During
   `--apply` the heartbeat is checked again every 25 artifacts or 60 s, and the
   run stops (`aborted` in the summary, exit 1) if it went stale. Mapping fields
   alone could not tell: they appear when the first new pod starts and stay
   after a rollback.

   What the heartbeat cannot see: any process running this code against the
   same ES keeps it fresh (a local run over a port-forward, a second
   deployment); it stays fresh for up to 3 minutes after a rollback; and the
   15-minute settle only covers a rolling update when new pods serve as soon
   as they start — with readiness probes (the deployment change adds them) an
   alive-but-unready new pod would heartbeat while the old pod still serves.
   So the runbook prefers an **explicit `--confirm-no-old-pods` after
   `kubectl get pods` shows only pods of the new image**, and treats the
   settle wait as a fallback. The marker records the pod's image when the
   deployment sets `CATALOG_IMAGE`, and the migration prints the marker, so
   it can be compared with `kubectl get deploy data-catalog -o
   jsonpath='{..image}'`.

**Rollout hazard.** Old pods validate artifact, passage and guideline documents
with `extra="forbid"` schemas, so a document written by a new pod (new fields)
makes an old pod fail reads of its parent (500) until it is replaced, and an
old pod's writes during the overlap are the old kind (hard deletes, unversioned
uploads). The catalog runs one replica with the default RollingUpdate, so the
overlap is the seconds both pods run. **Recommended for this release:
`strategy: Recreate`** (a few seconds of downtime, no overlap); otherwise avoid
console edits of artifacts, passages and guidelines during the rollout.

**Rollback is not "strip the new fields".** The old image has no notion of a
soft-deleted artifact (no `status` filter in `fetch`/`get`, no versions), so:

- Soft-deleted artifacts **reappear** on the old image — without their
  textbook passages, which were deleted with them — and a textbook that went
  through delete-then-upload shows two artifacts, after which the old one-file
  rule refuses every upload to it.
- The old image's `DELETE` and its guide/textbook cascades hard-delete the
  artifact document and remove only the object in `file_s3_url`: the other
  versions' objects and the `artifact_versions` / `artifact_events` documents
  stay behind as orphans. The same happens for deletes by an old pod during a
  rolling-update overlap.
- The old image cannot read documents with the new fields at all.

So a rollback needs a **patched old image**: `extra="ignore"` on
`ArtifactSchema`, `TextbookPassageSchema`, `GuidelineSourceReferenceSchema`,
**and** `NOT status:deleted` in `Artifact.fetch`/`get` and in the textbook
one-file rule. Before switching, purge (or hard-delete) the soft-deleted
artifacts you do not want back — `DELETE /api/v1/artifacts/{id}?purge=true` per
artifact while the new image still runs; list them with an ES query on
`artifacts` for `status:deleted`. After rolling forward again, reconcile
orphans: `artifact_versions` documents whose `artifact_id` has no `artifacts`
document belong to artifacts the old image hard-deleted; their objects can be
removed and the documents marked `purged`. The migration refuses to run while
the old image serves (stale heartbeat), so it cannot widen the problem.

### 2.9 Upload streaming and body caps

Uploads are never read into memory as one bytes object. The multipart parser
spools each part to a temporary file; the route hashes it in 1 MiB chunks
(sha256 and size in one pass, off the event loop), rewinds it and hands the file
object to MinIO, so a 1 GiB upload costs disk, not RAM, and does not block the
event loop. An ASGI middleware (`src/body_limit.py`) caps request bodies
before FastAPI reads them (FastAPI parses a body before the token check):
1 GiB + 1 MiB only for the two multipart upload routes, `POST
/api/v1/artifacts/upload` and `POST /api/v1/artifacts/{id}/versions`, which
also need an `Authorization: Bearer` header before any byte is read (401
otherwise); 32 MiB for every other route, the JSON routes under
`/api/v1/artifacts` included (`MAX_UPLOAD_BODY_BYTES`,
`MAX_REQUEST_BODY_BYTES`). Over the cap: 413 — a declared `Content-Length` at
once, a chunked body when it crosses the cap. The middleware sits inside CORS,
so a browser sees the 413 rather than a CORS error. Downloads stream the object and give its connection back to
the pool (`release_conn()`) when the response ends.

---

## 3. Implementation notes

(See §5 for the file list and tests.)

### 3.1 Where things live

* `src/artifact_versioning.py` — pure rules with no backend imports (testable
  like `embedding_policy.py`): ids/keys, actor extraction, parent state and
  activation policy, metadata diff, version/event document builders, legacy-v1
  adoption, migration planning, derived-data summaries.
* `src/entities/artifact_versions.py` — ES persistence: versions, events,
  optimistic artifact writes, derived-data marking.
* `src/entities/artifacts.py` — the artifact lifecycle wired to MinIO and ES.

### 3.2 Concurrency

Version numbers: reserve-then-write (§2.1). Artifact document: conditional
writes; uploads, patches and deletes re-read and retry up to five times,
activation surfaces 409. Events are independent documents, so they never
conflict; a failed event append is logged, not raised (the change it describes
has already happened).

### 3.3 Schema compatibility

Every new field is optional in the Pydantic schemas and declared in the ES
mappings before it is written. See §2.8 for the old-pod hazard.

---

## 4. Follow-ups outside this repository

* **Console UI (`wisefood-ui`)** — reaches the catalog directly, so it needs no
  gateway work:
  - a **Versions panel** on `pages/console/assets/guides/[urn].vue` and
    `textbooks/[urn].vue` per artifact: list `GET /v1/artifacts/{id}/versions`
    (version, status, active badge, uploaded_by/at, size, sha256 short,
    change note, `identical_to_version`), "Upload new version" (multipart to
    `POST /v1/artifacts/{id}/versions` with `change_note`, optional
    `activate`), "Activate" (`POST …/versions/{n}/activate`; show the 403/409
    messages, which explain the admin/unpublish rules), "Delete version", a
    download link per version (`/download?version=n`), and a History tab
    (`GET …/history`).
  - After activation show the `derived` summary: "N passages were cut from
    another version — re-extract" (textbooks: run the passage chunker for the
    artifact; it now records the version) / "M guidelines cite pages of another
    version — re-run extraction" (guides).
  - `objectStorageApi.uploadCatalogArtifact` may pass `artifact_id` to
    `/v1/artifacts/upload` to replace a file in place; the textbook page's
    "attach PDF" should offer "upload new version" when a PDF is already
    attached (the one-file rule otherwise refuses).
  - `catalogApi.updateArtifact` now gets the updated artifact back (it used to
    get `null`); `CatalogArtifact` can gain the new optional fields.
  - Optional: show `stale` on passages in the textbook passage list.
* **`wisefood-client` / MCP**: `extract_textbook_passages` should read
  `X-Artifact-Version` from the download and send it as `artifact_version` to
  passage bulk-replace (otherwise the active version at replace time is
  assumed); add `artifacts.versions(id)`, `upload_version(id, file, …)`,
  `activate(id, n)`, `history(id)`, and `download(id, version=n)`.
* **FoodScholar** (`foodscholar/src/services/guideline_jobs.py`): record the
  `X-Artifact-Version`/`X-Artifact-Sha256` of the PDF it downloaded in the
  extraction job/result, key results by `(artifact_uuid, version)` (or sha256)
  instead of uuid alone so a new version is not answered from a stale result,
  and send `artifact_version` in each imported guideline's `source_refs`.
  The gateway routes (`wisefood-api/src/routers/foodscholar.py:512-560`) then
  need an optional `version` query parameter passed through; no other gateway
  change is required.
* **Retrieval** (FoodChat/FoodScholar QA reading textbook passages): prefer
  non-stale passages, or surface staleness.
* **Policy decision left open** (unchanged behaviour, flagged by the audit):
  should artifacts of unpublished articles/FCTs/collections be hidden from
  non-privileged readers (today they are not)? (Deleting an artifact of a
  published guide is now refused, and uploads now stream; see §2.3, §2.9.)
* **`wisefood-client`**: passage `save()` may send the catalog's read-only
  version fields back; the catalog now accepts and ignores them, but adding
  `artifact_version`, `stale`, `stale_since`, `stale_reason` to the client's
  `IMMUTABLE_FIELDS` is cleaner.
* **Optional purge job**: purge `deleted` versions / artifacts older than N days
  (`DELETE …?purge=true` per artifact, or a script over `artifact_versions`
  where `status=deleted`), and mark `pending` versions older than an hour as
  `failed`.

---

## 5. What was implemented and tested

### 5.1 Files

| File | What |
| --- | --- |
| `src/artifact_versioning.py` (new) | rules and document shapes, no backend imports |
| `src/entities/artifact_versions.py` (new) | ES persistence: versions, events, conditional artifact writes, passage staleness, guideline-ref summary |
| `src/entities/artifacts.py` | versioned upload, `upload_version`, `activate_version`, `delete_version`, `history`, `derived_status`, `update_metadata`, soft delete/purge, versioned download/presign, legacy adoption |
| `src/routers/artifacts.py` | the routes of §2.6; RFC 6266 download names; principal from the verified token |
| `src/es_schema.py`, `src/backend/elastic.py` | new indices and fields; recursive mapping sync (`missing_mapping_properties`) |
| `src/schemas/schemas.py` | optional versioning fields; `ArtifactVersionSchema`, `ArtifactEventSchema`, `ArtifactActivationSchema`; `artifact_version` on passages and source refs |
| `src/entities/textbook_passages.py` | passages pinned to a version; staleness on write; replace now also returns `deleted_count` (the console already printed it) |
| `src/entities/guidelines.py` | source refs pinned on create/import/patch, stored refs keep their version |
| `src/entities/guides.py`, `src/entities/textbooks.py` | cascade deletes record a reason |
| `src/main.py` | CORS: `PATCH` allowed; version headers exposed |
| `scripts/migrate_artifact_versions.py` (new), `Dockerfile` | the migration; `scripts/` shipped in the image |
| `scripts/check_mapping_sync.py` (new) | read-only pre-deploy report of the indices startup will create and the mapping properties it will push |
| `src/deployment_marker.py` (new), `src/main.py` | the heartbeat that tells the migration the new code is serving and settled |
| `src/body_limit.py` (new), `src/main.py` | request-body caps (413) before FastAPI reads a body |
| `src/entity.py`, `src/routers/guides.py`, `src/routers/textbooks.py` | parent deletes pass the actor into the artifact cascade |
| `tests/catalog_fakes.py` (new) | in-memory ES (conditional writes, create conflicts, DSL/fq subset) and MinIO, module stubs |
| `tests/test_artifact_versioning_rules.py`, `test_artifact_versions_service.py`, `test_artifact_versions_api.py`, `test_artifact_migration.py`, `test_artifact_review_fixes.py` (new) | 127 tests |

### 5.2 Tests

`python -m pytest -q` → 241 passed, 2 failed. The two failures are
`tests/test_embedding_worker_resilience.py` and fail identically on
`origin/main` (`ebb07dc`) in this environment: importing
`sentence_transformers` raises `TypeError: 'NoneType' object is not
subscriptable` from `importlib_metadata` — an environment issue, not related.

Covered: v1/v2 get distinct objects with correct provenance and v1 is never
overwritten; numbers are never reused (purged, failed, concurrently reserved);
download defaults to the active version and `?version=` is curator-only (404
for readers, also for presign, also when the parent is hidden); activation is
admin-only on reviewed/active parents, refused on published guides, recorded
with before/after, a no-op when already active, and a refused activation
records nothing; explicit `activate=true` is checked before anything is
stored; a concurrent artifact write raises instead of being lost; metadata
patch records before/after and creates no version; the active version cannot
be deleted; soft delete keeps files and history; purge is admin-only and
removes files; legacy artifacts read fine, show a synthesized v1 without
writes, and are adopted on their first new version; passages go stale on
activation and back on rollback, re-extraction clears it, an extractor can pin
a staged version, an unknown version leaves existing passages intact; the
textbook one-file rule ignores deleted artifacts; guideline refs are pinned
and carried refs keep their version; activation reports guidelines citing
another version; HTTP role gates, status codes, headers (incl. a Greek file
name) and the old response shapes; the migration's dry run writes nothing,
apply backfills v1 with the existing key and computed checksum, a second run
changes nothing, it refuses to write before deploy, reports missing objects
and size mismatches, honours filters, loses a race to a live write without
clobbering it, and fills checksums of adopted versions; the mapping-sync
check writes nothing and reports new indices and missing nested sub-properties,
and its index list matches the service's.

Review fixes (`test_artifact_review_fixes.py`, the reviewer's scenarios
ported as assertions): an expert can neither attach a new file to nor remove
one from a reviewed/active guide or textbook, nobody can on a published guide,
draft parents are unchanged, and a textbook delete still cascades and records
its actor; a purge inside an activation leaves v1 active and the activation
refused, an activation inside a delete wins and the delete is undone with the
file intact; a purge during an upload (while the object is written, or after
the version is recorded) leaves the version purged and no object; the
migration refuses mid-rollout (unless confirmed), after a rollback (even if
confirmed) and before the new code ever started, its dry run downloads
nothing, `--limit` caps the checksum pass, a missing object is noted on v1;
`file_url` follows the active version both ways; downloads use the served
file's extension; a purged unmigrated artifact lists a purged v1; a stale
`pending` version can be purged; a blank `file_type` is accepted; a passage
PATCH ignores the read-only version fields; a revoked token cannot write
(reads stay local); history offsets are bounded; a 3 MiB upload streams to
storage with the right checksum; body caps answer 413 (declared and chunked);
downloads release their connection.

### 5.3 Operational steps

0. Before deploying, see what startup will change in the live mappings
   (read-only; from a checkout of this branch with ES reachable, e.g. a
   port-forward): `ELASTIC_HOST=http://localhost:9200 python scripts/check_mapping_sync.py`.
   Expected: `create` = `artifact_versions`, `artifact_events`,
   `catalog_markers`; `push` = the new
   `artifacts` and `textbook_passages` fields and
   `guidelines.source_refs.artifact_version` — plus any older sub-properties
   that earlier releases declared but never reached the live index (startup
   now pushes those too; review them).
1. Build and deploy the image the usual way (it now contains `scripts/`).
   Prefer `strategy: Recreate` for this release, or at least a moment without
   console edits (§2.8). Startup creates `artifact_versions` and
   `artifact_events` and adds the new fields; check the log line
   "Added N mapping field(s) to existing index …" for `artifacts`,
   `textbook_passages` and `guidelines`.
2. Dry run in the pod:
   `kubectl exec deploy/data-catalog -- python /app/scripts/migrate_artifact_versions.py --dry-run`
   (add `--context`/`-n` for the cluster). It only stats objects (no download;
   `--hash-in-dry-run` to hash too). Read `would_migrate`, `object_missing`,
   `size_mismatch`, `preflight_problems`.
3. Apply: check that only new-image pods run (`kubectl get pods -l
   app.kubernetes.io/component=data-catalog -o wide` and the image in
   `kubectl get deploy data-catalog -o jsonpath='{..image}'`), then run with
   `--apply --confirm-no-old-pods`. Without the flag it waits for 15 minutes
   after the new pods started. It refuses while the heartbeat is missing or
   stale, and stops mid-run if the heartbeat goes stale. `--limit N`
   bounds both passes for a trial run. Re-running is harmless. The exit code is
   1 if it refused or hit errors; the JSON summary lists them.
4. Spot-check one guide and one textbook in the console (artifacts still
   download) and `GET /api/v1/artifacts/{id}/versions` for a migrated id.

Rollback: see §2.8 — it needs a patched old image (ignore extra fields *and*
filter soft-deleted artifacts) and a decision about soft-deleted artifacts;
removing the fields is not enough.
