"""Policy decision point (D-031).

    effective permission = source ACL  ∩  narrowing overlay  ∩  agent scope

* Row visibility  : the caller's groups must intersect the object's ACL (source-derived).
* Overlay (narrow): commercial amounts are masked for callers outside COMMERCIAL_GROUPS.
* Agent scope     : an agent may only call the tools and action types it was granted.
* Actions         : the *user* must hold the action's required groups (user ∩ agent).

Every function returns (allowed, rule) so the rule that fired is always auditable.
"""

from __future__ import annotations

from dataclasses import dataclass

from kb.config import ACTION_TYPES, AGENTS, COMMERCIAL_GROUPS, PERSONAS


@dataclass(frozen=True)
class Caller:
    user: str                 # persona id (stand-in for an IdP subject)
    agent: str | None = None  # None = a human using the gateway directly
    run_id: str | None = None

    @property
    def groups(self) -> set[str]:
        return set(PERSONAS.get(self.user, {}).get("groups", []))


def can_see(caller: Caller, acl: list[str]) -> bool:
    return bool(caller.groups & set(acl or []))


def sees_commercial(caller: Caller) -> bool:
    return bool(caller.groups & COMMERCIAL_GROUPS)


def check_tool(caller: Caller, tool: str) -> tuple[bool, str]:
    if caller.user not in PERSONAS:
        return False, "unknown_user"
    if caller.agent is None:
        return True, "human_direct_access"
    scope = AGENTS.get(caller.agent)
    if scope is None:
        return False, f"unknown_agent:{caller.agent}"
    if tool not in scope["read_tools"]:
        return False, f"agent_scope:{caller.agent} lacks tool {tool}"
    return True, f"agent_scope:{caller.agent} grants {tool}"


def visible_tools(agent: str) -> list[str]:
    """What tools/list shows an agent: its read tools, plus propose/execute only if it has action types."""
    scope = AGENTS.get(agent)
    if scope is None:
        return []
    return [*scope["read_tools"], *(["propose_action", "execute_action"] if scope.get("action_types") else [])]


def check_action(caller: Caller, action_type: str) -> tuple[bool, str]:
    spec = ACTION_TYPES.get(action_type)
    if spec is None:
        return False, f"unknown_action:{action_type}"
    if caller.agent is not None and action_type not in AGENTS.get(caller.agent, {}).get("action_types", []):
        return False, f"agent_scope:{caller.agent} lacks action {action_type}"
    missing = set(spec["required_groups"]) - caller.groups
    if missing:
        return False, f"user_groups:{caller.user} lacks {sorted(missing)} for {action_type}"
    return True, f"user∩agent grants {action_type} (level={spec['level']})"


def check_approver(user: str, action_type: str, requested_by: str) -> tuple[bool, str]:
    if user == requested_by:
        return False, f"separation_of_duties: {user} requested this action and cannot approve it"
    group = ACTION_TYPES[action_type]["approver_group"]
    ok = group in PERSONAS.get(user, {}).get("groups", [])
    return ok, f"approver_group:{group} {'held' if ok else 'not held'} by {user}"


def check_execute(caller: Caller, action: dict) -> tuple[bool, str]:
    """Only the run that proposed an action may execute it, and the requester must still hold the rights."""
    if caller.user != action["requested_by"] or caller.run_id != action["run_id"] or caller.agent != action["agent"]:
        return False, "execute_scope: only the proposing run may execute this action"
    return check_action(caller, action["type"])
