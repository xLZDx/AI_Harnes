import threading


class Cache:
    """Thread-safe read-through cache; writers call invalidate() after they change the source."""

    def __init__(self):
        self._data = {}
        self._lock = threading.Lock()

    def get_or_load(self, key, loader):
        with self._lock:
            if key in self._data:
                return self._data[key]
        value = loader(key)
        with self._lock:
            self._data[key] = value
        return value

    def invalidate(self, key):
        with self._lock:
            self._data.pop(key, None)
