from fastapi import APIRouter, Request, Depends, UploadFile, Form, File
from fastapi.responses import StreamingResponse
from routers.generic import render
from schemas import FoodCompositionTableCreationSchema, FoodCompositionTableUpdateSchema, SearchSchema, FoodCompositionTableAutocompleteSchema
import kutils
from exceptions import DataError
from entities.fctables import FCTABLE
from auth import auth
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/fctables", tags=["Food Composition Tables Management Operations"])

# Food composition tables are reference data that guides and recipes rely on.
# Anyone signed in may read them; only editors may change them, as with guides.
# These routes used to check only for a valid token, so a self-registered user
# or an anonymous guest could create, rewrite or permanently delete any table.
EDITOR_ROLES = ("admin", "expert")


@router.get(
    "",
    dependencies=[Depends(auth())],
    summary="List Food Composition Tables",
    description="Retrieve a paginated list of food composition tables from the database."
)
@render()
def api_list_fctables(request: Request, limit: int = 100, offset: int = 0):
    return FCTABLE.list_entities(limit=limit, offset=offset)


@router.get(
    "/autocomplete",
    dependencies=[Depends(auth())],
    summary="Autocomplete Food Composition Tables",
    description="Search food composition tables by title prefix and return minimal representations for dropdown display.",
)
@render()
def api_autocomplete_fctables(request: Request, q: str = "", limit: int = 15):
    query = {"q": q, "limit": limit, "fl": ["urn", "title", "compiling_institution", "region"]}
    response = FCTABLE.search_entities(query=query)
    results = response.get("results", []) if isinstance(response, dict) else response
    return [FoodCompositionTableAutocompleteSchema.model_validate(r).model_dump(mode="json") for r in results]


@router.get(
    "/fetch",
    dependencies=[Depends(auth())],
    summary="Fetch Food Composition Tables",
    description="Fetch a paginated collection of food composition tables with detailed information."
)
@render()
def api_fetch_fctables(request: Request, limit: int = 100, offset: int = 0):
    return FCTABLE.fetch_entities(limit=limit, offset=offset)


@router.get(
    "/{urn}",
    dependencies=[Depends(auth())],
    summary="Get food composition table details",
    description="Retrieve details of a specific food composition table by its URN.",
)
@render()
def api_get_fctable(request: Request, urn: str):
    return FCTABLE.get_entity(urn)

@router.post(
    "",
    summary="Create a new food composition table",
    description="Create a new food composition table in the system using the provided data. Admin or expert.",
)
@render()
def api_create_fctable(
    request: Request,
    a: FoodCompositionTableCreationSchema,
    viewer: dict = Depends(auth(EDITOR_ROLES)),
):
    return FCTABLE.create_entity(a.model_dump(mode="json"), viewer)

@router.post(
    "/search",
    dependencies=[Depends(auth())],
    summary="Search food composition tables",
    description="Search for food composition tables based on specified criteria."
)
@render()
def api_search_fctables(request: Request, q: SearchSchema):
    return FCTABLE.search_entities(query=q)


@router.patch(
    "/{urn}",
    summary="Update food composition table details",
    description="Update the details of an existing food composition table by its URN. Admin or expert.",
)
@render()
def api_patch_fctable(
    request: Request,
    urn: str,
    a: FoodCompositionTableUpdateSchema,
    viewer: dict = Depends(auth(EDITOR_ROLES)),
):
    return FCTABLE.patch_entity(urn, a.model_dump(mode="json"), actor=viewer)


@router.delete(
    "/{urn}",
    summary="Delete a food composition table",
    description=(
        "Mark a food composition table as deleted (status `deleted`; it can be "
        "restored by setting its status back). Admin or expert. "
        "`purge=true` removes it permanently and is admin only."
    ),
)
@render()
def api_delete_fctable(
    request: Request,
    urn: str,
    purge: bool = False,
    viewer: dict = Depends(auth(EDITOR_ROLES)),
):
    return FCTABLE.delete_entity(urn, actor=viewer, purge=purge)
