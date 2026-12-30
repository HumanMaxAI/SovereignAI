"""Read-only policy comparison. No external identity, gateway or tool calls."""

from task_policy import canonical_arguments, grant_policy_reason


def rules_by_name(resources):
    result = {}
    for row in resources:
        rule = dict(row)
        if not isinstance(rule["arguments"], str):
            rule["arguments"] = canonical_arguments(rule["arguments"])
        result[rule["name"]] = rule
    return result


def probe(policy, delegates, resources, request):
    reason = grant_policy_reason(
        policy, request.get("ceiling", 0), request.get("delegates", []), delegates
    )
    if reason:
        return reason
    for name in request.get("resources", []):
        rule = resources.get(name)
        if (
            not rule
            or rule["owner"] != request["owner"]
            or rule["agent"] != request["agent"]
        ):
            return "resource_denied"
    return "policy_allows"


def preview(db, current, proposed, now):
    tenant = proposed["tenant"]
    revision = current["revision"] if current else 0
    params = (tenant, revision)
    old = rules_by_name(
        db.execute(
            """SELECT name,owner,agent,server_id,tool,arguments FROM resources
        WHERE tenant=? AND revision=?""",
            params,
        )
    )
    new = rules_by_name(proposed.get("resources", []))
    prior = {
        r[0]
        for r in db.execute(
            "SELECT agent FROM delegation_policy WHERE tenant=? AND revision=?", params
        )
    }
    future = set(proposed.get("delegates", []))
    counts = db.execute(
        """WITH affected AS (
       SELECT id FROM tasks WHERE tenant=? AND revision=? AND revoked=0 AND expires>?
    )
    SELECT (SELECT count(*) FROM affected) AS tasks,
           (SELECT count(*) FROM lineage JOIN affected ON child=affected.id) AS subtasks,
           (SELECT count(*) FROM grants JOIN affected ON task=affected.id) AS resource_grants,
           (SELECT count(*) FROM actions a JOIN affected t ON a.task=t.id WHERE a.state='pending' AND a.expires>?) AS pending,
           (SELECT count(*) FROM actions a JOIN affected t ON a.task=t.id WHERE a.state='approved' AND a.expires>?) AS approved
    """,
        (*params, now, now, now),
    ).fetchone()
    return {
        "outcome": "preview",
        "base_revision": revision,
        "next_revision": revision + 1,
        "enabled": {
            "before": bool(current and current["enabled"]),
            "after": proposed["enabled"],
        },
        "ceiling": {
            "before": current["ceiling"] if current else None,
            "after": proposed["ceiling"],
        },
        "resources": {
            "added": sorted(new.keys() - old.keys()),
            "removed": sorted(old.keys() - new.keys()),
            "changed": sorted(k for k in new.keys() & old.keys() if new[k] != old[k]),
        },
        "delegates": {
            "added": sorted(future - prior),
            "removed": sorted(prior - future),
        },
        "invalidated": dict(counts),
        "simulations": [
            {
                "index": i,
                "before": probe(current, prior, old, sample),
                "after": probe(proposed, future, new, sample),
            }
            for i, sample in enumerate(proposed.get("samples", []))
        ],
    }
