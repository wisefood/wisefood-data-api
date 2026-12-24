"""
Guide Entity
------------------
The Guide entity inherits from the base Entity class and provides
methods to manage dietary guide data, including retrieval, creation,
updating, and deletion of dietary guides. Collection operations such as
LIST, FETCH and SEARCH are implemented in the parent class. This class
consolidates and applies schemas specific to dietary guides for data validation
and serialization. It implements the CRUD operations while leveraging
the underlying infrastructure provided by the Entity base class.
"""

from typing import Optional, List, Dict, Any

from backend.elastic import ELASTIC_CLIENT
from backend.redis import REDIS
from catalog_access import (
    apply_catalog_visibility_filter,
    can_view_unapproved_catalog,
    extract_roles,
    is_approved_or_active,
)
from exceptions import (
    DataError,
    InternalError,
    NotFoundError,
    ConflictError,
)
import logging
from schemas import (
    GuideCreationSchema,
    GuideUpdateSchema,
    GuideSchema,
    validate_editorial_state,
    validate_guide_publication,
)
from main import config

from entity import Entity
from entities.artifacts import ARTIFACT
from entities.guidelines import GUIDELINE

logger = logging.getLogger(__name__)

# Roles permitted to activate a guide that review has not verified. Narrower
# than PRIVILEGED_CATALOG_ROLES on purpose: an expert curates and requests
# review, an admin decides something may be used before review concludes.
ADMIN_ACTIVATION_ROLES = frozenset({"admin"})


class Guide(Entity):
    def __init__(self):
        super().__init__(
            "guide", "guides", GuideSchema, GuideCreationSchema, GuideUpdateSchema
        )

    @staticmethod
    def _resolve_actor_id(actor: dict | None) -> str | None:
        if not actor:
            return None
        return actor.get("sub") or actor.get("id") or actor.get("preferred_username")

    def _apply_verifier_metadata(
        self,
        guide_dict: Dict[str, Any],
        actor: dict | None,
        *,
        review_status_explicit: bool,
        current_verifier_user_id: str | None = None,
    ) -> Dict[str, Any]:
        if guide_dict.get("review_status") == "verified" and (
            review_status_explicit or not current_verifier_user_id
        ):
            verifier_user_id = self._resolve_actor_id(actor)
            if not verifier_user_id:
                raise DataError(
                    "A verifier user ID is required when setting review_status='verified'."
                )
            guide_dict["verifier_user_id"] = verifier_user_id
        elif review_status_explicit and guide_dict.get("review_status") != "verified":
            guide_dict["verifier_user_id"] = None
        elif current_verifier_user_id is not None:
            guide_dict["verifier_user_id"] = current_verifier_user_id

        return guide_dict

    @staticmethod
    def _actor_may_activate_unverified(actor: dict | None) -> bool:
        """Only an admin may put an unverified guide into service."""
        return bool(extract_roles(actor) & ADMIN_ACTIVATION_ROLES)

    #: The fields whose combination this gate exists to police.
    _EDITORIAL_STATE_FIELDS = ("status", "review_status", "visibility")

    @classmethod
    def _editorial_state_unchanged(
        cls, current: Dict[str, Any] | None, merged: Dict[str, Any]
    ) -> bool:
        if not current:
            return False
        return all(
            current.get(field) == merged.get(field)
            for field in cls._EDITORIAL_STATE_FIELDS
        )

    def _ensure_guide_can_be_active(
        self,
        guide_dict: Dict[str, Any],
        *,
        actor: dict | None = None,
        current: Dict[str, Any] | None = None,
    ) -> None:
        if guide_dict.get("status") != "active":
            return

        # Only the transition is gated, never the standing state.
        #
        # This runs on the merged result of every PATCH, so re-checking an
        # unchanged editorial state would re-ask "may this actor activate?" of
        # whoever edits next. After an admin activated an unverified guide, an
        # expert fixing its title would be refused for a transition they were
        # not making — locking every non-admin out of exactly the guides that
        # had been put into service.
        if self._editorial_state_unchanged(current, guide_dict):
            return

        # Downstream consumers (FoodChat retrieval, enrichment) read `active`,
        # not `verified`, so review had become a gate on usefulness rather than
        # on publication: a guide could not be exercised at all until it had
        # been through a ceremony meant for putting it in front of readers.
        #
        # An admin may therefore activate an unverified guide, but only while it
        # stays out of the public catalog. Public still means reviewed — that
        # gate is the one this override deliberately does not touch, and
        # `validate_editorial_state` enforces it independently.
        internal_admin_activation = (
            guide_dict.get("visibility") != "public"
            and self._actor_may_activate_unverified(actor)
        )

        if guide_dict.get("review_status") != "verified":
            if not internal_admin_activation:
                raise ConflictError(
                    "Guide must be verified before it can be published as active."
                )
        elif not guide_dict.get("verifier_user_id"):
            raise ConflictError(
                "Guide must have a verifier user ID before it can be published as active."
            )

        if (
            ELASTIC_CLIENT.get_entity(
                index_name=self.collection_name, urn=guide_dict["urn"]
            )
            is None
        ):
            return

        # The same reasoning covers the children: an internal activation whose
        # guidelines are still unreviewed is exactly the state this override
        # exists to allow. Publication still requires the whole tree.
        if internal_admin_activation:
            return

        require_public_guidelines = guide_dict.get("visibility") == "public"
        if GUIDELINE.has_non_publishable_for_guide(
            guide_dict["urn"], require_public_visibility=require_public_guidelines
        ):
            if require_public_guidelines:
                raise ConflictError(
                    "Guide cannot be active and public while it has guidelines "
                    "that are not active, verified, and public."
                )
            raise ConflictError(
                "Guide cannot be active while it has guidelines that are not "
                "active and verified."
            )

    @staticmethod
    def _is_published(guide_dict: Dict[str, Any]) -> bool:
        return (
            guide_dict.get("status") == "active"
            and guide_dict.get("visibility") == "public"
        )

    def _ensure_not_published_for_mutation(self, guide_dict: Dict[str, Any]) -> None:
        if self._is_published(guide_dict):
            raise ConflictError(
                "Published guides cannot be modified. Unpublish the guide first."
            )

    @staticmethod
    def _viewer_can_access_all(
        viewer: Dict[str, Any] | None, *, include_unapproved: bool = False
    ) -> bool:
        """Allow unrestricted reads only for privileged viewers or explicit internal bypasses."""
        return include_unapproved or can_view_unapproved_catalog(viewer)

    def _ensure_visible_to_viewer(
        self,
        guide_dict: Dict[str, Any],
        viewer: Dict[str, Any] | None,
        *,
        include_unapproved: bool = False,
    ) -> None:
        """Raise not found when a caller tries to read a hidden guide directly."""
        if self._viewer_can_access_all(
            viewer, include_unapproved=include_unapproved
        ) or is_approved_or_active(guide_dict):
            return
        raise NotFoundError(f"Guide with URN {guide_dict['urn']} not found.")

    def _apply_viewer_filter(
        self,
        query: Dict[str, Any],
        viewer: Dict[str, Any] | None,
        *,
        include_unapproved: bool = False,
    ) -> Dict[str, Any]:
        """Constrain list/fetch/search queries to public guides for non-privileged viewers."""
        if self._viewer_can_access_all(viewer, include_unapproved=include_unapproved):
            return query
        return apply_catalog_visibility_filter(query, exclude_deleted=True)

    def _hydrate_guide(
        self,
        entity: Dict[str, Any],
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> Dict[str, Any]:
        """Attach linked artifacts and guideline IDs using the same viewer visibility rules."""
        hydrated = dict(entity)
        if "urn" not in hydrated:
            return hydrated
        hydrated["artifacts"] = ARTIFACT.fetch(
            parent_urn=hydrated["urn"],
            viewer=viewer,
            include_unapproved=include_unapproved,
        )
        hydrated["guidelines"] = GUIDELINE.list_ids_for_guide(
            hydrated["urn"],
            viewer=viewer,
            include_unapproved=include_unapproved,
        )
        return hydrated

    def get(
        self,
        urn: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> Dict[str, Any]:
        """Fetch a single guide and enforce read visibility before returning it."""
        identifier = self.get_identifier(urn)
        entity = self.get_cached(identifier)
        self._ensure_visible_to_viewer(
            entity, viewer, include_unapproved=include_unapproved
        )
        return self._hydrate_guide(
            entity, viewer=viewer, include_unapproved=include_unapproved
        )

    def get_cached(self, urn: str) -> Dict[str, Any]:
        identifier = self.get_identifier(urn)
        obj = None

        if config.settings.get("CACHE_ENABLED", False):
            try:
                obj = REDIS.get(identifier)
            except Exception as e:
                logger.error(f"Failed to get cached guide {identifier}: {e}")

        if obj is None:
            obj = ELASTIC_CLIENT.get_entity(index_name=self.collection_name, urn=identifier)
            if obj is None:
                raise NotFoundError(f"Guide with URN {identifier} not found.")
            self.cache(identifier, obj)

        return self.dump_schema.model_validate(
            self._strip_search_metadata(obj)
        ).model_dump(mode="json")

    def get_entity(
        self,
        urn: str,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> Dict[str, Any]:
        """
        Resolve guide identifiers through the entity helper entrypoint while avoiding
        the generic cache, because guide visibility and hydration are viewer-specific.
        """
        identifier = self.get_identifier(urn)
        return self.get(
            identifier, viewer=viewer, include_unapproved=include_unapproved
        )

    def fetch(
        self,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch guides while applying viewer-specific visibility rules at query time."""
        if self._viewer_can_access_all(viewer, include_unapproved=include_unapproved):
            guides = super().fetch(limit=limit, offset=offset)
            return [
                self._hydrate_guide(
                    guide, viewer=viewer, include_unapproved=include_unapproved
                )
                for guide in guides
            ]

        response = super().search(
            query=self._apply_viewer_filter(
                {"limit": limit or 100, "offset": offset or 0},
                viewer,
                include_unapproved=include_unapproved,
            )
        )
        return [
            self._hydrate_guide(
                self._strip_search_metadata(guide),
                viewer=viewer,
                include_unapproved=include_unapproved,
            )
            for guide in response.get("results", [])
        ]

    def list(
        self,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> List[str]:
        """List visible guide URNs for the current viewer."""
        if self._viewer_can_access_all(viewer, include_unapproved=include_unapproved):
            return super().list(limit=limit, offset=offset)

        response = super().search(
            query=self._apply_viewer_filter(
                {
                    "limit": limit or 100,
                    "offset": offset or 0,
                    "fl": ["urn"],
                },
                viewer,
                include_unapproved=include_unapproved,
            )
        )
        return [
            self._strip_search_metadata(guide)["urn"]
            for guide in response.get("results", [])
            if "urn" in self._strip_search_metadata(guide)
        ]

    def list_entities(
        self,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> List[str]:
        return self.list(
            limit=limit,
            offset=offset,
            viewer=viewer,
            include_unapproved=include_unapproved,
        )

    def search(
        self,
        query: Dict[str, Any],
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ):
        """Search guides and hydrate only the rows visible to the caller."""
        response = super().search(
            query=self._apply_viewer_filter(
                query, viewer, include_unapproved=include_unapproved
            )
        )
        response["results"] = [
            self._hydrate_guide(
                self._strip_search_metadata(guide),
                viewer=viewer,
                include_unapproved=include_unapproved,
            )
            for guide in response.get("results", [])
        ]
        return response

    def fetch_entities(
        self,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ) -> List[Dict[str, Any]]:
        return self.fetch(
            limit=limit,
            offset=offset,
            viewer=viewer,
            include_unapproved=include_unapproved,
        )

    def search_entities(
        self,
        query: Dict[str, Any],
        viewer: Dict[str, Any] | None = None,
        *,
        include_unapproved: bool = False,
    ):
        return self.search(
            query=query,
            viewer=viewer,
            include_unapproved=include_unapproved,
        )

    def create_entity(self, spec, creator) -> Dict[str, Any]:
        self.create(spec, creator)
        identifier = self.get_identifier(spec.get("urn", spec.get("id")))
        return self.get_entity(identifier, viewer=creator, include_unapproved=True)

    def create(self, spec: GuideCreationSchema, creator: dict) -> Dict[str, Any]:
        # Validate input data
        try:
            guide_data = self.creation_schema.model_validate(spec)
        except Exception as e:
            raise DataError(f"Invalid data for creating guide: {e}")

        # Check if guide with same URN already exists
        try:
            self.validate_existence("urn:guide:" + guide_data.urn)

            raise ConflictError(f"Guide with URN {guide_data.urn} already exists.")
        except NotFoundError:
            pass  # Expected if guide does not exist

        # Convert to dict and store in Elasticsearch
        guide_dict = guide_data.model_dump(mode="json")
        guide_dict["creator"] = creator["preferred_username"]
        guide_dict = self.upsert_system_fields(guide_dict, update=False)
        guide_dict = self._apply_verifier_metadata(
            guide_dict, creator, review_status_explicit=True
        )
        validate_editorial_state(guide_dict)
        validate_guide_publication(guide_dict)
        self._ensure_guide_can_be_active(guide_dict, actor=creator)
        try:
            ELASTIC_CLIENT.index_entity(
                index_name=self.collection_name, document=guide_dict
            )
        except Exception as e:
            raise InternalError(f"Failed to create guide: {e}")

    def patch_entity(
        self, urn: str, spec: Dict[str, Any], actor: dict | None = None
    ):
        identifier = self.get_identifier(urn)
        self.patch(identifier, spec, actor=actor)
        self.invalidate_cache(identifier)
        return self.get_entity(identifier, viewer=actor, include_unapproved=True)

    def patch(self, urn: str, spec: GuideUpdateSchema, actor: dict | None = None):
        """Partially update an existing guide."""
        try:
            guide_data = self.update_schema.model_validate(spec)
        except Exception as e:
            raise DataError(f"Invalid data for updating guide: {e}")

        current = self.get_cached(urn)
        self._ensure_not_published_for_mutation(current)

        # Convert to dict and update in Elasticsearch
        normalized_update_dict = guide_data.model_dump(mode="json", exclude_unset=True)
        update_dict = guide_data.model_dump(
            mode="json", exclude_unset=True, exclude_none=True
        )
        if (
            "publication_year" in normalized_update_dict
            and normalized_update_dict["publication_year"] is None
        ):
            update_dict["publication_year"] = None
        merged_guide = {**current, **update_dict, "urn": urn}
        merged_guide = self._apply_verifier_metadata(
            merged_guide,
            actor,
            review_status_explicit="review_status" in update_dict,
            current_verifier_user_id=current.get("verifier_user_id"),
        )
        validate_editorial_state(merged_guide)
        validate_guide_publication(merged_guide)
        self._ensure_guide_can_be_active(merged_guide, actor=actor, current=current)

        guide_dict = self.upsert_system_fields(update_dict, update=True)
        if "verifier_user_id" in merged_guide:
            guide_dict["verifier_user_id"] = merged_guide.get("verifier_user_id")
        guide_dict["urn"] = urn
        try:
            ELASTIC_CLIENT.update_entity(
                index_name=self.collection_name, document=guide_dict
            )
        except Exception as e:
            raise InternalError(f"Failed to update guide: {e}")

        if "region" in update_dict:
            GUIDELINE.sync_parent_metadata(urn)

    def delete(self, urn: str, actor: dict | None = None) -> bool:
        current = self.get(urn, include_unapproved=True)
        self._ensure_not_published_for_mutation(current)

        GUIDELINE.delete_for_guide(urn)

        for artifact in ARTIFACT.fetch(
            parent_urn=urn, include_unapproved=True
        ):
            ARTIFACT.delete_entity(
                artifact["id"],
                actor=actor,
                reason=f"guide {urn} deleted",
                # The guide's own delete rules already applied.
                enforce_parent_rules=False,
            )

        try:
            ELASTIC_CLIENT.delete_entity(index_name=self.collection_name, urn=urn)
        except Exception as e:
            raise InternalError(f"Failed to delete guide: {e}")

        return {"deleted": urn}


GUIDE = Guide()
