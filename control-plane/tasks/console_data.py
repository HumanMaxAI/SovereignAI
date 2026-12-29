"""Tenant-scoped read model. No tokens, key hashes or registry lookups."""

DEFAULT_TASK_LIMIT = 200
MAX_TASK_LIMIT = 500
DEFAULT_ACTION_LIMIT = 200
MAX_ACTION_LIMIT = 500
DEFAULT_QUEUE_LIMIT = 200
MAX_QUEUE_LIMIT = 500
MAX_PAGE_OFFSET = 1_000_000


def queue_page(ctx, limit, offset):
    rows = ctx.db.execute(
        """SELECT a.id,a.amount,a.expires,t.id task,t.owner,t.agent,t.ticket,t.revision,
        l.parent parent_task,COALESCE(l.root,t.id) root_task
        FROM actions a JOIN tasks t ON t.id=a.task LEFT JOIN lineage l ON l.child=t.id
        WHERE t.tenant=? AND t.revision=? AND t.revoked=0 AND a.state='pending' AND a.expires>?
        ORDER BY a.rowid DESC LIMIT ? OFFSET ?""",
        (ctx.tenant, ctx.revision, ctx.now, limit + 1, offset),
    ).fetchall()
    return [dict(row) for row in rows[:limit]], len(rows) > limit


def snapshot(
    ctx,
    task_limit=DEFAULT_TASK_LIMIT,
    action_limit=DEFAULT_ACTION_LIMIT,
    action_offset=0,
):
    tenant, uid, role = ctx.tenant, ctx.actor["id"], ctx.actor["role"]

    def rows(query, *args):
        return [dict(row) for row in ctx.db.execute(query, (tenant, *args))]

    data = {
        "outcome": "allowed",
        "role": role,
        "id": uid,
        "tenant": tenant,
        "now": ctx.now,
        "revision": ctx.revision,
        "linked": ctx.linked,
    }
    if role != "admin":
        data["expires"] = ctx.actor["expires"]
    if role == "reviewer":
        pending, truncated = queue_page(ctx, action_limit, action_offset)
        data["actions"] = [dict(row, state="pending") for row in pending]
        data["actions_limit"] = action_limit
        data["actions_offset"] = action_offset
        data["actions_truncated"] = truncated
        data["actions_next_offset"] = (
            action_offset + action_limit if truncated else None
        )
        return data
    admin = role == "admin"
    owner = None if admin else uid
    data["tickets"] = rows(
        "SELECT id,owner,balance FROM tickets WHERE tenant=? AND (? IS NULL OR owner=?) ORDER BY rowid DESC",
        owner,
        owner,
    )
    task_rows = rows(
        """SELECT t.id,t.owner,t.agent,t.ticket,t.ceiling,t.revision,t.expires,t.revoked,l.parent
        FROM tasks t LEFT JOIN lineage l ON l.child=t.id
        WHERE t.tenant=? AND (? IS NULL OR t.owner=?) ORDER BY t.rowid DESC LIMIT ?""",
        owner,
        owner,
        task_limit + 1,
    )
    data["tasks"] = task_rows[:task_limit]
    data["task_limit"] = task_limit
    data["tasks_truncated"] = len(task_rows) > task_limit
    if not admin:
        data["agents"] = rows(
            "SELECT id FROM principals WHERE tenant=? AND role='agent' AND disabled=0 AND expires>?",
            ctx.now,
        )
        data["resources"] = rows(
            "SELECT agent,name FROM resources WHERE tenant=? AND owner=? AND revision=?",
            uid,
            ctx.revision,
        )
        data["delegates"] = rows(
            "SELECT agent FROM delegation_policy WHERE tenant=? AND revision=?",
            ctx.revision,
        )
        return data
    data["identities"] = rows(
        """SELECT p.id,p.role,p.expires,p.disabled,b.alias FROM principals p
        LEFT JOIN bindings b ON p.id=b.agent WHERE p.tenant=? ORDER BY p.rowid DESC"""
    )
    data.update(ctx.dispatch("policies"))
    action_rows = rows(
        """SELECT a.id,a.task,a.amount,a.reviewer,a.expires,t.owner,t.agent,t.ticket,t.revision,
        CASE WHEN a.state IN ('pending','approved') AND
        (t.revoked OR t.revision<>?2 OR a.expires<=?3) THEN 'inactive' ELSE a.state END state
        FROM actions a JOIN tasks t ON a.task=t.id WHERE t.tenant=?1
        ORDER BY a.rowid DESC LIMIT ?4 OFFSET ?5""",
        ctx.revision,
        ctx.now,
        action_limit + 1,
        action_offset,
    )
    data["actions"] = action_rows[:action_limit]
    data["actions_limit"] = action_limit
    data["actions_offset"] = action_offset
    data["actions_truncated"] = len(action_rows) > action_limit
    data["actions_next_offset"] = (
        action_offset + action_limit if len(action_rows) > action_limit else None
    )
    data["events"] = rows(
        """SELECT seq,ts,actor,op,task,action,revision,outcome,target FROM events
        WHERE tenant=? ORDER BY seq DESC LIMIT 500"""
    )
    return data
