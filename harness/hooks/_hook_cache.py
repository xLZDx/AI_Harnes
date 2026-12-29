"""Compiled code of the hook files, kept between hook starts (B159).

Every hook call is a new Python process. The desktop app starts Claude Code with PYTHONDONTWRITEBYTECODE=1, so Python
itself keeps no bytecode and compiled every file again. This cache does not depend on that variable.

Why not ordinary .pyc files: they are matched by time and size, so a changed source can be answered by old bytecode, and
damaged ones can raise an error that ends the hook with exit code 1, which the client reads as a pass. Here an entry
counts only when it holds the sha256 of this exact source, path and Python version, and the sha256 of its own content.
Anything else, also any error of the cache, means: compile the source. It guards against damage and mix-ups, not against
someone who can write to this folder; they could change the hooks themselves.
"""
from __future__ import annotations

import hashlib
import marshal
import os
import sys
import types
from importlib.machinery import SOURCE_SUFFIXES, FileFinder, SourceFileLoader
from importlib.util import MAGIC_NUMBER

FORMAT = b"harness-hook-code-1\0"


class CachedLoader(SourceFileLoader):
    def get_code(self, fullname):
        path = self.get_filename(fullname)
        source = self.get_data(path)
        key = hashlib.sha256(b"\0".join((FORMAT, MAGIC_NUMBER, str(sys.flags.optimize).encode(),
                                         os.fsencode(path), source))).digest()
        folder, name = os.path.split(path)
        entry = os.path.join(folder, "__pycache__", f"{name}.{sys.implementation.cache_tag}.hkc")
        try:
            with open(entry, "rb") as f:
                blob = f.read()
            if blob[:32] == key and blob[32:64] == hashlib.sha256(key + blob[64:]).digest():
                code = marshal.loads(blob[64:])
                if isinstance(code, types.CodeType):
                    return code
        except Exception:
            pass
        code = self.source_to_code(source, path)
        _store(entry, key, code)
        return code


def _store(entry: str, key: bytes, code: types.CodeType) -> None:
    """Whole file or nothing; parallel hooks may write the same entry, and the last one wins with equal content."""
    part = f"{entry}.{os.getpid()}.part"
    try:
        body = marshal.dumps(code)
        os.makedirs(os.path.dirname(entry), exist_ok=True)
        with open(part, "wb") as f:
            f.write(key + hashlib.sha256(key + body).digest() + body)
        os.replace(part, entry)
    except Exception:  # a read-only folder, a full disk, an entry another process holds open
        try:
            os.unlink(part)
        except OSError:
            pass


def install(folder) -> None:
    """Imports from this one folder go through the cache; every other import is untouched."""
    wanted = os.path.normcase(os.path.realpath(folder))

    def hook(path):
        if os.path.normcase(os.path.realpath(path)) != wanted:
            raise ImportError("not the hooks folder")
        return FileFinder(path, (CachedLoader, SOURCE_SUFFIXES))

    sys.path_hooks.insert(0, hook)
    for path in list(sys.path_importer_cache):
        if os.path.normcase(os.path.realpath(path)) == wanted:
            del sys.path_importer_cache[path]
