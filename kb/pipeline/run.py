"""Run one incremental ingestion: sources -> bronze -> silver -> gold -> views.

    uv run python -m kb.pipeline.run

Each stage only processes what changed since the previous run, and passes the
changed keys downstream. That chain of changed keys IS the self-maintenance
mechanism (D-050): no stage ever needs a full rebuild.
"""

from __future__ import annotations

import uuid

from kb.connectors.sources import ALL_CONNECTORS
from kb.db import session
from kb.pipeline import bronze, gold, silver, views
from kb.pipeline.events import log_event


def run() -> dict:
    run_id = "ingest-" + uuid.uuid4().hex[:8]
    with session() as conn:
        seqs = bronze.ingest(conn, run_id, ALL_CONNECTORS)
        silver_changes = silver.apply(conn, run_id, seqs)
        gold_changes = gold.apply(conn, run_id, silver_changes)
        views.recompute(conn, run_id, gold_changes)
        log_event(conn, run_id, "run", run_id, "done",
                  f"bronze={len(seqs)} silver={len(silver_changes)} gold={len(gold_changes)}")
    return {"run_id": run_id, "bronze": len(seqs), "silver": len(silver_changes), "gold": len(gold_changes)}


if __name__ == "__main__":
    print(run())
