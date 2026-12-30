REQUIRED_ROLES = {
    "/health": set(),
    "/me": {"user", "admin"},
    "/reports": {"analyst", "admin"},
    "/admin/users": {"admin"},
    "/admin/exports": {"admin"},
}


def required_roles(path):
    return REQUIRED_ROLES.get(path, set())
