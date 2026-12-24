"""Every route of every router, with the roles its auth() dependencies require."""

from fastapi.routing import APIRoute

from routers import (
    articles,
    artifacts,
    core,
    fctables,
    guidelines,
    guides,
    organizations,
    rcollections,
    textbook_passages,
    textbooks,
)

ROUTERS = (
    articles, artifacts, core, fctables, guidelines, guides,
    organizations, rcollections, textbook_passages, textbooks,
)
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Public on purpose: logins (they ARE the authentication) and system status.
PUBLIC_ROUTES = {
    ("GET", "/api/v1/system/ping"),
    ("GET", "/api/v1/system/info"),
    ("GET", "/api/v1/system/health"),
    ("POST", "/api/v1/system/login"),
    ("POST", "/api/v1/system/mtm"),
}


def declared_roles(dependant):
    """Every auth() dependency of a route, as the tuple of roles it requires."""
    found = []
    for dependency in dependant.dependencies:
        roles = getattr(dependency.call, "required_roles", None)
        if roles is not None:
            found.append(roles)
        found.extend(declared_roles(dependency))
    return found


def all_routes():
    for module in ROUTERS:
        for route in module.router.routes:
            if isinstance(route, APIRoute):
                for method in route.methods:
                    yield method, route.path, declared_roles(route.dependant)
