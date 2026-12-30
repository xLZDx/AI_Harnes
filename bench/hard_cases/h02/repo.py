"""Job queue on SQLite, shared by several worker processes."""
import time


def claim_next(conn, worker_id):
    row = conn.execute(
        "SELECT id, payload, attempts FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'running', owner = ?, claimed_at = ? WHERE id = ?",
            (worker_id, time.time(), row[0]),
        )
    return {"id": row[0], "payload": row[1], "attempts": row[2]}


def reclaim_stale(conn, lease_seconds):
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'pending', owner = NULL WHERE status = 'running' AND claimed_at < ?",
            (time.time() - lease_seconds,),
        )


def mark_done(conn, job_id, worker_id):
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'done' WHERE id = ? AND owner = ? AND status = 'running'", (job_id, worker_id)
        )


def mark_failed(conn, job_id, worker_id, attempts, final):
    with conn:
        conn.execute(
            "UPDATE jobs SET status = ?, attempts = ?, owner = NULL WHERE id = ? AND owner = ?",
            ("dead" if final else "pending", attempts, job_id, worker_id),
        )
