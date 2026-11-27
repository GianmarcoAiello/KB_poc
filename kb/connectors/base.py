"""Connector SDK (D-010).

Every connector implements the same four methods regardless of how the source is
reached (managed, open-source or custom in production):

    list_ids()          -> ids currently present in the source
    get(id)             -> the raw record exactly as the source returns it
    acl(id)             -> the source-native permissions of that record
    changes(state)      -> create / update / delete events since the last run

The POC uses ONE change-detection strategy for all sources: snapshot + content
hash diff. It is the most general one (works even for sources with no events
and no "updated_since" cursor) and it detects deletes. Webhooks/CDC/polling are
described in design document §3 and plug into the same `changes()` signature.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass
class ChangeEvent:
    source: str
    object: str
    source_id: str
    op: str                 # create | update | delete
    content_hash: str
    payload: dict | None    # None for deletes (tombstone)
    acl_raw: dict | None


def content_hash(payload: dict, acl: dict) -> str:
    blob = json.dumps({"payload": payload, "acl": acl}, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


class SnapshotDiffConnector:
    """Base class: derive change events by diffing a full snapshot against the
    last seen content hashes. Subclasses only implement list_ids/get/acl."""

    source: str = ""
    object: str = ""
    contract_file: str = ""

    def list_ids(self) -> list[str]:  # pragma: no cover - interface
        raise NotImplementedError

    def get(self, source_id: str) -> dict | None:  # pragma: no cover - interface
        raise NotImplementedError

    def acl(self, source_id: str) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def contract(self) -> dict:
        return yaml.safe_load((Path(__file__).parent / "contracts" / self.contract_file).read_text())

    def changes(self, seen_hashes: dict[str, str]) -> list[ChangeEvent]:
        """`seen_hashes` maps source_id -> hash from the previous run."""
        events: list[ChangeEvent] = []
        current_ids = set(self.list_ids())
        for sid in sorted(current_ids):
            payload, acl = self.get(sid), self.acl(sid)
            h = content_hash(payload, acl)
            if sid not in seen_hashes:
                events.append(ChangeEvent(self.source, self.object, sid, "create", h, payload, acl))
            elif seen_hashes[sid] != h:
                events.append(ChangeEvent(self.source, self.object, sid, "update", h, payload, acl))
        for sid in sorted(set(seen_hashes) - current_ids):  # disappeared -> tombstone
            events.append(ChangeEvent(self.source, self.object, sid, "delete", "tombstone", None, None))
        return events
