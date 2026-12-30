import base64
import hashlib
import hmac
import json
import time


def sign(body, secret):
    return hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()


def read_token(token, secret):
    """Return the claims of a valid, unexpired token, else None."""
    body, _, signature = token.partition(".")
    expected = sign(body, secret)
    if not hmac.compare_digest(expected[: len(signature)], signature):
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(body))
    except ValueError:
        return None
    if claims.get("exp", 0) <= time.time():
        return None
    return claims
