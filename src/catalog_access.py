"""Shared helpers for catalog visibility and role-based viewing rules."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple


# `pipeline` is FoodScholar's guideline pipeline (see SERVICE_CLIENT_ROLES):
# it imports and enriches guides that are not yet reviewed, so it must see them.
PRIVILEGED_CATALOG_ROLES = frozenset({"admin", "expert", "pipeline"})
APPROVED_OR_ACTIVE_FILTER = "(review_status:verified OR status:active)"
PUBLIC_CATALOG_FILTER = "(visibility:public AND (review_status:verified OR status:active))"

# Reader-facing article visibility (see schemas.ReaderVisibility). This is a
# different axis from `visibility`, which gates staff/API access: it describes
# which *readers* an article is appropriate for.
#
# Every clause below is phrased as an exclusion. Articles indexed before
# `reader_visibility` existed have no value for it, and a positive clause
# (`reader_visibility:public`) would drop every one of them; an exclusion keeps
# them, which is the intended default.
EXCLUDE_NON_PUBLIC_READER_FILTER = "NOT reader_visibility:(expert_only OR hidden)"
EXCLUDE_HIDDEN_READER_FILTER = "NOT reader_visibility:hidden"

# Reader expertise levels that may see `expert_only` articles. Mirrors
# FoodScholar's QA `expertise_level` vocabulary (beginner|intermediate|expert).
EXPERT_READER_LEVELS = frozenset({"expert"})


def _settings() -> Dict[str, Any]:
    try:
        from main import config

        return config.settings
    except Exception:  # pragma: no cover - only outside the service
        return {}


def service_account_roles(
    claims: Dict[str, Any] | None, settings: Dict[str, Any] | None = None
) -> set[str]:
    """
    Catalog roles SERVICE_CLIENT_ROLES grants a platform service.

    Only to that service's own service account: the token's authorized party
    (`azp`, or `client_id` in an introspection reply) must be the client, and
    the subject must be its service-account user. A person who signed in
    through the same client gets nothing from this.
    """
    if not claims:
        return set()
    settings = _settings() if settings is None else settings
    mapping = settings.get("SERVICE_CLIENT_ROLES") or {}
    client = claims.get("azp") or claims.get("client_id")
    if not client or client not in mapping:
        return set()
    username = str(claims.get("preferred_username") or claims.get("username") or "")
    if username.lower() != f"service-account-{client}".lower():
        return set()
    return {str(role).strip().lower() for role in mapping[client] if role}


def extract_roles(claims: Dict[str, Any] | None) -> set[str]:
    """
    The roles this catalog honours, normalized.

    Realm roles, plus client roles of THIS API's client (KEYCLOAK_CLIENT_ID)
    only, plus service_account_roles(). Client roles of any other client are
    ignored: a role named `admin` or `expert` on some unrelated client of the
    realm (MinIO, an app client) used to grant catalog writes.
    """
    if not claims:
        return set()

    settings = _settings()
    roles = set()
    realm_access = claims.get("realm_access") or {}
    roles.update(str(role).strip().lower() for role in (realm_access.get("roles") or []))

    client_id = settings.get("KEYCLOAK_CLIENT_ID") or "wisefood-api"
    resource_access = claims.get("resource_access") or {}
    own_client = resource_access.get(client_id) or {}
    roles.update(str(role).strip().lower() for role in (own_client.get("roles") or []))

    roles.update(service_account_roles(claims, settings))
    return {role for role in roles if role}


def require_roles(
    actor: Dict[str, Any] | None, allowed: Iterable[str], action: str
) -> None:
    """
    Entity-layer authorization: raise unless `actor` holds one of `allowed`.

    The routes already check the same roles; this keeps an entity method from
    being a write path for anyone if it is ever called from somewhere else.
    """
    from exceptions import AuthorizationError

    if not (extract_roles(actor) & {r.lower() for r in allowed}):
        raise AuthorizationError(detail=f"Insufficient permissions to {action}")


def can_view_unapproved_catalog(claims: Dict[str, Any] | None) -> bool:
    """Return whether the caller may bypass public catalog visibility filters."""
    return bool(extract_roles(claims) & PRIVILEGED_CATALOG_ROLES)


def is_approved_or_active(entity: Dict[str, Any] | None) -> bool:
    """Treat verified or active records as visible to non-privileged viewers."""
    if not entity:
        return False
    return (
        entity.get("review_status") == "verified"
        or entity.get("status") == "active"
    )


def apply_catalog_visibility_filter(
    query: Dict[str, Any], *, exclude_deleted: bool = False
) -> Dict[str, Any]:
    """Append the public visibility clause to an Elasticsearch-style search query."""
    filtered_query = dict(query)
    fq = list(filtered_query.get("fq") or [])
    fq.append(APPROVED_OR_ACTIVE_FILTER)
    if exclude_deleted and "NOT status:deleted" not in fq:
        fq.append("NOT status:deleted")
    filtered_query["fq"] = fq
    return filtered_query


def is_publicly_visible(entity: Dict[str, Any] | None) -> bool:
    """Return whether a catalog entity is publicly visible to non-privileged viewers."""
    if not entity:
        return False

    return (
        entity.get("visibility") == "public"
        and (
            entity.get("review_status") == "verified"
            or entity.get("status") == "active"
        )
    )


def is_expert_reader(reader_level: str | None) -> bool:
    """Whether a reader's expertise level may see `expert_only` articles."""
    if not reader_level:
        return False
    return str(reader_level).strip().lower() in EXPERT_READER_LEVELS


def reader_visibility_clause(reader_level: str | None) -> str:
    """The filter clause that hides articles this reader should not see."""
    if is_expert_reader(reader_level):
        return EXCLUDE_HIDDEN_READER_FILTER
    return EXCLUDE_NON_PUBLIC_READER_FILTER


def is_visible_to_reader(
    entity: Dict[str, Any] | None, reader_level: str | None
) -> bool:
    """
    Whether an article may be shown to a reader at this expertise level.

    An absent `reader_visibility` means `public`, so articles predating the
    field stay readable.
    """
    if not entity:
        return False

    visibility = entity.get("reader_visibility") or "public"
    if visibility == "hidden":
        return False
    if visibility == "expert_only":
        return is_expert_reader(reader_level)
    return True


def apply_reader_visibility_filter(
    query: Dict[str, Any], reader_level: str | None
) -> Dict[str, Any]:
    """Append the reader-visibility clause to an Elasticsearch-style query."""
    filtered_query = dict(query)
    fq = list(filtered_query.get("fq") or [])
    clause = reader_visibility_clause(reader_level)
    if clause not in fq:
        fq.append(clause)
    filtered_query["fq"] = fq
    return filtered_query


# Enrichment bookkeeping fields that are always writable by an enrichment pass:
# they describe the pass itself, not the guideline's content.
ENRICHMENT_METADATA_FIELDS = frozenset({"enrichment_version", "enrichment_confidence"})


def select_enrichable_updates(
    current: Dict[str, Any],
    fields: Dict[str, Any],
    force_fields: Iterable[str] | None = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """
    Split a machine enrichment payload into (writable, skipped) field sets.

    The no-clobber rule: a content field may be written only when its current
    value is empty, or it was machine-written in a previous pass (listed in the
    doc's ``ai_generated_fields``), or the caller explicitly forced it. Human
    edits therefore survive re-enrichment by default.
    """
    machine_written = set(current.get("ai_generated_fields") or [])
    forced = {str(name) for name in (force_fields or [])}

    writable: Dict[str, Any] = {}
    skipped: List[str] = []
    for name, value in fields.items():
        name = str(name)
        if name in ENRICHMENT_METADATA_FIELDS:
            writable[name] = value
            continue

        current_value = current.get(name)
        is_empty = current_value is None or current_value == [] or current_value == {} or current_value == ""
        if is_empty or name in machine_written or name in forced:
            writable[name] = value
        else:
            skipped.append(name)

    return writable, skipped


def retain_human_edited_fields(
    current_ai_fields: Iterable[str] | None,
    edited_fields: Iterable[str],
) -> List[str]:
    """
    ``ai_generated_fields`` after a human edit: any machine-written field the
    editor just touched becomes human-owned, so future enrichment passes leave
    it alone.
    """
    edited = {str(name) for name in edited_fields}
    return [name for name in (current_ai_fields or []) if str(name) not in edited]


def apply_public_catalog_filter(
    query: Dict[str, Any], *, exclude_deleted: bool = False
) -> Dict[str, Any]:
    """Append the explicit public visibility clause to an Elasticsearch-style search query."""
    filtered_query = dict(query)
    fq = list(filtered_query.get("fq") or [])
    fq.append(PUBLIC_CATALOG_FILTER)
    if exclude_deleted and "NOT status:deleted" not in fq:
        fq.append("NOT status:deleted")
    filtered_query["fq"] = fq
    return filtered_query
