"""Pipeline event log: a human-readable trail of what each run did per layer."""

from kb.db import now


def log_event(conn, run_id: str, layer: str, key: str, action: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO pipeline_event (run_id, at, layer, key, action, detail) VALUES (?,?,?,?,?,?)",
        (run_id, now(), layer, key, action, detail),
    )
