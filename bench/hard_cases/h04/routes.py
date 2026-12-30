import handlers

ROUTES = {
    "/health": handlers.health,
    "/me": handlers.me,
    "/reports": handlers.reports,
    "/admin/users": handlers.admin_users,
    "/admin/export": handlers.admin_export,
}
