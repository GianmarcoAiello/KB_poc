"""The three mock-source connectors. Each source has a different shape and access
method, which is the point of the exercise:

* CRM      -> JSON "API" responses (records with source-native roles as ACL)
* Jira     -> a relational database (SQLite) with project-level permissions
* Wiki     -> a folder of markdown files with YAML front matter (space permissions)
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import yaml

from kb.config import LIVE_SOURCES
from kb.connectors.base import SnapshotDiffConnector


# ── Sales: CRM ───────────────────────────────────────────────────────────────
class _CrmConnector(SnapshotDiffConnector):
    source = "crm"
    contract_file = "crm.yaml"
    filename = ""

    def _records(self) -> dict[str, dict]:
        data = json.loads((LIVE_SOURCES / "crm" / self.filename).read_text())
        return {r["Id"]: r for r in data}

    def list_ids(self) -> list[str]:
        return list(self._records())

    def get(self, source_id: str) -> dict | None:
        rec = self._records().get(source_id)
        if rec is None:
            return None
        return {k: v for k, v in rec.items() if k not in ("OwnerRole", "SharedWith")}

    def acl(self, source_id: str) -> dict:
        rec = self._records()[source_id]
        return {"owner_role": rec.get("OwnerRole"), "shared_with": rec.get("SharedWith", [])}


class CrmAccountConnector(_CrmConnector):
    object = "Account"
    filename = "accounts.json"


class CrmOpportunityConnector(_CrmConnector):
    object = "Opportunity"
    filename = "opportunities.json"


# ── Engineering: Jira ────────────────────────────────────────────────────────
class JiraIssueConnector(SnapshotDiffConnector):
    source = "jira"
    object = "Issue"
    contract_file = "jira.yaml"

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(LIVE_SOURCES / "jira" / "jira.sqlite")
        conn.row_factory = sqlite3.Row
        return conn

    def list_ids(self) -> list[str]:
        with self._conn() as c:
            return [r["key"] for r in c.execute("SELECT key FROM issue")]

    def get(self, source_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM issue WHERE key = ?", (source_id,)).fetchone()
        return dict(row) if row else None

    def acl(self, source_id: str) -> dict:
        with self._conn() as c:
            row = c.execute(
                "SELECT p.permission_groups FROM issue i JOIN project p ON p.key = i.project WHERE i.key = ?",
                (source_id,),
            ).fetchone()
        return {"project_groups": row["permission_groups"].split(",") if row else []}


# ── Product: wiki (markdown + front matter) ──────────────────────────────────
class WikiDocConnector(SnapshotDiffConnector):
    source = "wiki"
    object = "Page"
    contract_file = "wiki.yaml"

    def _dir(self) -> Path:
        return LIVE_SOURCES / "docs"

    def list_ids(self) -> list[str]:
        return [p.stem for p in self._dir().glob("*.md")]

    def _parse(self, source_id: str) -> tuple[dict, str] | None:
        path = self._dir() / f"{source_id}.md"
        if not path.exists():
            return None
        _, front, body = path.read_text().split("---", 2)
        return yaml.safe_load(front), body.strip()

    def get(self, source_id: str) -> dict | None:
        parsed = self._parse(source_id)
        if parsed is None:
            return None
        meta, body = parsed
        meta = {k: v for k, v in meta.items() if k != "space_permissions"}
        return {**meta, "body_markdown": body}

    def acl(self, source_id: str) -> dict:
        meta, _ = self._parse(source_id)
        return {"space": meta.get("space"), "space_permissions": meta.get("space_permissions", [])}


ALL_CONNECTORS = [CrmAccountConnector(), CrmOpportunityConnector(), JiraIssueConnector(), WikiDocConnector()]


# Registry used by the gateway's generic live read-through: (source, object) -> connector.
CONNECTORS = {(c.source, c.object): c for c in (CrmAccountConnector, CrmOpportunityConnector,
                                                  JiraIssueConnector, WikiDocConnector)}
