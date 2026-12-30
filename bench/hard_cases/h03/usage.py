from periods import month_bounds


def units_used(conn, account_id, year, month):
    start, end = month_bounds(year, month)
    row = conn.execute(
        "SELECT COALESCE(SUM(units), 0) FROM usage_events "
        "WHERE account_id = ? AND happened_at BETWEEN ? AND ?",
        (account_id, start.isoformat(), end.isoformat()),
    ).fetchone()
    return row[0]
