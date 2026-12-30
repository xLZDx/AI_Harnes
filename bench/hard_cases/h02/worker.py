import logging
import time
import uuid

import config
import repo

log = logging.getLogger(__name__)


def run_one(conn, worker_id, handler):
    repo.reclaim_stale(conn, config.LEASE_SECONDS)
    job = repo.claim_next(conn, worker_id)
    if job is None:
        return False
    try:
        handler(job["payload"], timeout=config.HANDLER_TIMEOUT_SECONDS)
    except Exception:
        log.exception("job %s failed", job["id"])
        attempts = job["attempts"] + 1
        repo.mark_failed(conn, job["id"], worker_id, attempts, final=attempts >= config.MAX_ATTEMPTS)
    else:
        repo.mark_done(conn, job["id"], worker_id)
    return True


def main(conn, handler):
    worker_id = uuid.uuid4().hex
    while True:
        if not run_one(conn, worker_id, handler):
            time.sleep(config.POLL_SECONDS)
