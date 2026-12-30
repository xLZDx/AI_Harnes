import threading


class Quota:
    """Allows at most `limit` price changes per user. Shared by all request threads."""

    def __init__(self, limit):
        self.limit = limit
        self._used = {}
        self._lock = threading.Lock()

    def try_take(self, user_id):
        with self._lock:
            used = self._used.get(user_id, 0)
        if used >= self.limit:
            return False
        with self._lock:
            self._used[user_id] = used + 1
        return True
