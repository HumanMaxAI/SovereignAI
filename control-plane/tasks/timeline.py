"""Tenant-scoped evidence. Never include tool arguments or upstream bodies."""

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing

from registry import RegistryUnavailable

PAGE = 100


def timeline(store, token, tenant, task, after=0):
    digest_value = hashlib.sha256(token.encode()).hexdigest()
    if not secrets.compare_digest(digest_value, store.admin):
        with closing(store._connect_read()) as db:
            actor = db.execute(
                "SELECT id, tenant FROM principals WHERE token=? AND expires>? AND disabled=0",
                (digest_value, int(time.time())),
            ).fetchone()
        if actor:
            store.record_event(
                tenant=actor["tenant"],
                actor=actor["id"],
                op="timeline",
                task=task,
                outcome="wrong_role",
            )
        return {"outcome": "denied", "reason": "wrong_role"}
    with closing(store._connect_read()) as db:
        db.execute("BEGIN")
        root = db.execute(
            """SELECT coalesce(l.root,t.id) FROM tasks t LEFT JOIN lineage l ON t.id=l.child
            WHERE t.tenant=? AND t.id=?""",
            (tenant, task),
        ).fetchone()
        rows = []
        if root:
            rows = db.execute(
                """SELECT e.seq,e.ts,e.actor,e.op,e.task,e.action,e.revision,e.outcome,
              t.agent,t.revision task_revision,l.parent parent_task,i.id trace_id,i.status tool_status,
              x.elapsed_ms,x.export_status,x.fingerprint
            FROM events e JOIN tasks t ON e.task=t.id AND e.tenant=t.tenant
            LEFT JOIN lineage l ON l.child=t.id
            LEFT JOIN invocations i ON i.id=e.action AND i.task=t.id
            LEFT JOIN call_evidence x ON x.id=i.id
            WHERE e.tenant=? AND coalesce(l.root,t.id)=? AND e.seq>?
            ORDER BY e.seq LIMIT ?""",
                (tenant, root[0], after, PAGE + 1),
            ).fetchall()
    if not root:
        store.record_event(
            tenant=tenant,
            actor="admin",
            op="timeline",
            task=task,
            outcome="unknown_task",
        )
        return {"outcome": "denied", "reason": "unknown_task"}
    events = [dict(r) for r in rows[:PAGE]]
    ids = {}
    for event in events:
        fp = event.pop("fingerprint")
        if event["trace_id"] and fp:
            ids[event["trace_id"]] = fp
    status = {}
    missing = "not_configured"
    if store.registry and ids:
        try:
            status = store.registry.evidence(ids)
            missing = "not_found"
        except RegistryUnavailable:
            missing = "unavailable"
    for event in events:
        trace = event["trace_id"]
        if trace:
            event["gateway_status"] = status.get(
                trace, missing if trace in ids else "unverified"
            )
    return {
        "outcome": "allowed",
        "root_task": root[0],
        "events": events,
        "next_after": events[-1]["seq"] if len(rows) > PAGE else None,
    }
