"""BRONZE — store exactly what each source sent, as immutable envelopes.

No business logic here. The writer is idempotent on
(source, object, source_id, content_hash, op), so re-running ingestion or
receiving duplicate events never creates duplicates (D-011).
"""

from __future__ import annotations

from kb.connectors.base import SnapshotDiffConnector
from kb.db import dumps, now
from kb.pipeline.events import log_event


def ingest(conn, run_id: str, connectors: list[SnapshotDiffConnector]) -> list[int]:
    """Pull change events from every connector and append them to bronze.
    Returns the bronze sequence numbers written in this run."""
    written: list[int] = []
    for conn_ in connectors:
        seen = {
            r["source_id"]: r["content_hash"]
            for r in conn.execute(
                "SELECT source_id, content_hash FROM connector_state WHERE source=? AND object=?",
                (conn_.source, conn_.object),
            )
        }
        for ev in conn_.changes(seen):
            cur = conn.execute(
                "INSERT OR IGNORE INTO bronze (source, object, source_id, op, extracted_at, content_hash, acl_raw, payload)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (ev.source, ev.object, ev.source_id, ev.op, now(), ev.content_hash, dumps(ev.acl_raw), dumps(ev.payload)),
            )
            if cur.rowcount:
                written.append(cur.lastrowid)
                log_event(conn, run_id, "bronze", f"{ev.source}:{ev.object}:{ev.source_id}", ev.op,
                          f"hash={ev.content_hash}")
            if ev.op == "delete":
                conn.execute("DELETE FROM connector_state WHERE source=? AND object=? AND source_id=?",
                             (ev.source, ev.object, ev.source_id))
            else:
                conn.execute("INSERT OR REPLACE INTO connector_state VALUES (?,?,?,?)",
                             (ev.source, ev.object, ev.source_id, ev.content_hash))
    return written
