from roles import required_roles
from routes import ROUTES
from tokens import read_token


def handle(path, headers, secret):
    handler = ROUTES.get(path)
    if handler is None:
        return 404, "not found"
    needed = required_roles(path)
    if not needed:
        return 200, handler(None)
    claims = read_token(headers.get("Authorization", "").removeprefix("Bearer "), secret)
    if claims is None:
        return 401, "unauthorized"
    if not needed & set(claims.get("roles", [])):
        return 403, "forbidden"
    return 200, handler(claims)
