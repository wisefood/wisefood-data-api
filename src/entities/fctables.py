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

import re
from typing import Optional, List, Dict, Any
from backend.elastic import ELASTIC_CLIENT
from exceptions import (
    DataError,
    InternalError,
    NotFoundError,
    ConflictError,
)
import logging
from schemas import (
    FoodCompositionTableCreationSchema,
    FoodCompositionTableUpdateSchema,
    FoodCompositionTableSchema,
    SearchSchema,
)

from entity import Entity
from entities.artifacts import ARTIFACT
from catalog_access import require_roles

logger = logging.getLogger(__name__)

# Who may change a table (the routes check the same; see routers/fctables.py).
EDITOR_ROLES = ("admin", "expert")
# Who may remove one permanently.
PURGE_ROLES = ("admin",)

# A filter that already names `status` decides on deleted tables itself.
_MENTIONS_STATUS = re.compile(r"(?:^|[\s(+!-])status\s*:")


class FoodCompositionTable(Entity):
    def __init__(self):
        super().__init__(
            "fctable", 
            "fctables", 
            FoodCompositionTableSchema, 
            FoodCompositionTableCreationSchema, 
            FoodCompositionTableUpdateSchema
        )

    def get(self, urn: str) -> Dict[str, Any]:
        entity = ELASTIC_CLIENT.get_entity(index_name=self.collection_name, urn=urn)
        if entity is None:
            raise NotFoundError(f"Food Composition Table with URN {urn} not found.")
        else:
            # Fetch and attach artifacts
            artifacts = ARTIFACT.fetch(parent_urn=urn)
            entity["artifacts"] = artifacts
        return entity

    def search(self, query) -> Dict[str, Any]:
        """Search, leaving out deleted tables unless the filters ask about status."""
        if hasattr(query, "model_dump"):
            query = query.model_dump(mode="json", exclude_none=True)
        query = dict(query or {})
        fq = list(query.get("fq") or [])
        if not any(_MENTIONS_STATUS.search(clause) for clause in fq):
            fq.append("NOT status:deleted")
        query["fq"] = fq
        return super().search(query)

    def create(self, spec: FoodCompositionTableCreationSchema, creator: dict) -> Dict[str, Any]:
        require_roles(creator, EDITOR_ROLES, "create a food composition table")
        # Validate input data
        try:
            fctable_data = self.creation_schema.model_validate(spec)
        except Exception as e:
            raise DataError(f"Invalid data for creating food composition table: {e}")

        # Check if food composition table with same URN already exists
        try:
            self.validate_existence("urn:fctable:" + fctable_data.urn)
            raise ConflictError(f"Food Composition Table with URN {fctable_data.urn} already exists.")
        except NotFoundError:
            pass  # Expected if food composition table does not exist

        # Convert to dict and store in Elasticsearch
        fctable_dict = fctable_data.model_dump(mode="json")
        fctable_dict["creator"] = creator["preferred_username"]
        fctable_dict = self.upsert_system_fields(fctable_dict, update=False)
        try:
            ELASTIC_CLIENT.index_entity(
                index_name=self.collection_name, document=fctable_dict
            )
        except Exception as e:
            raise InternalError(f"Failed to create food composition table: {e}")

    def patch_entity(self, urn: str, spec, actor: Optional[dict] = None) -> Dict[str, Any]:
        require_roles(actor, EDITOR_ROLES, "change a food composition table")
        return super().patch_entity(urn, spec)

    def patch(self, urn: str, spec: FoodCompositionTableUpdateSchema):
        """Partially update an existing food composition table."""
        try:
            fctable_data = self.update_schema.model_validate(spec)
        except Exception as e:
            raise DataError(f"Invalid data for updating food composition table: {e}")

        # Check if food composition table exists
        self.validate_existence(urn)

        # Convert to dict and update in Elasticsearch
        fctable_dict = fctable_data.model_dump(
            mode="json", exclude_unset=True, exclude_none=True
        )
        fctable_dict = self.upsert_system_fields(fctable_dict, update=True)
        fctable_dict["urn"] = urn
        try:
            ELASTIC_CLIENT.update_entity(
                index_name=self.collection_name, document=fctable_dict
            )
        except Exception as e:
            raise InternalError(f"Failed to update food composition table: {e}")

    def delete_entity(
        self, urn: str, actor: Optional[dict] = None, purge: bool = False
    ) -> Dict[str, Any]:
        require_roles(
            actor,
            PURGE_ROLES if purge else EDITOR_ROLES,
            "permanently delete a food composition table"
            if purge
            else "delete a food composition table",
        )
        identifier = self.get_identifier(urn)
        self.invalidate_cache(identifier)
        return self.delete(identifier, purge=purge)

    def delete(self, urn: str, purge: bool = False) -> Dict[str, Any]:
        """
        Mark the table deleted (recoverable), or remove it with ``purge``.

        A deleted table drops out of list, fetch and search, and comes back
        when its status is set to anything else.
        """
        self.validate_existence(urn)
        if purge:
            try:
                ELASTIC_CLIENT.delete_entity(index_name=self.collection_name, urn=urn)
            except Exception as e:
                raise InternalError(f"Failed to delete food composition table: {e}")
            return {"deleted": urn, "purged": True}

        document = self.upsert_system_fields({"status": "deleted"}, update=True)
        document["urn"] = urn
        try:
            ELASTIC_CLIENT.update_entity(
                index_name=self.collection_name, document=document
            )
        except Exception as e:
            raise InternalError(f"Failed to delete food composition table: {e}")
        return {"deleted": urn, "purged": False}


FCTABLE = FoodCompositionTable()
