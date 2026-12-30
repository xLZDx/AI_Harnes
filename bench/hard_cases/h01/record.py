"""Record an approval from the reviewer's reply."""
import re
import time

from store import write_approval

HEAD_LINE = re.compile(r"^HEAD:\s*([0-9a-f]+)\s*$", re.M)


def record_reply(path, reply):
    if reply.get("verdict") != "APPROVE":
        return False
    found = HEAD_LINE.search(reply.get("text", ""))
    if not found:
        return False
    write_approval(path, {"head": found.group(1), "at": time.time()})
    return True
