"""Pure checks for the local customer-service workflow. No database or network."""


def validate(task, ticket, policy, agent, now, amount=None):
    if not task or task["agent"] != agent:
        return "wrong_agent"
    if task["revoked"] or task["expires"] <= now:
        return "inactive_task"
    if not ticket or ticket["owner"] != task["owner"]:
        return "wrong_resource"
    if not policy or not policy["enabled"] or policy["revision"] != task["revision"]:
        return "inactive_policy"
    if amount is not None and not 0 < amount <= min(
        task["ceiling"], policy["ceiling"], ticket["balance"]
    ):
        return "amount_denied"
    return None


def validate_approval(action, task, reviewer, now):
    if action["state"] != "approved" or action["expires"] <= now:
        return "approval_inactive"
    if (
        not reviewer
        or reviewer["role"] != "reviewer"
        or reviewer["id"] == task["owner"]
    ):
        return "reviewer_inactive"
    return None


def canonical_arguments(arguments):
    """Preserve JSON types so True, 1 and 1.0 cannot authorize one another."""
    import json

    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)


def authorize_resource(rule, owner, agent, arguments):
    if not rule or rule["owner"] != owner or rule["agent"] != agent:
        return "resource_denied"
    try:
        if rule["arguments"] != canonical_arguments(arguments):
            return "arguments_denied"
    except (ValueError, TypeError, RecursionError):
        return "arguments_denied"
    return None


MAX_AGENT_CHAIN = 4


def validate_delegation(chain, child, ceiling, successors, permitted):
    """Chain is ordered from the calling Agent back to the user-issued task."""
    if len(chain) >= MAX_AGENT_CHAIN:
        return "delegation_depth"
    ancestors = {task["agent"] for task in chain}
    if child in ancestors or successors & (ancestors | {child}):
        return "delegation_cycle"
    if child not in permitted or not successors <= permitted:
        return "delegation_denied"
    if not 0 <= ceiling <= min(task["ceiling"] for task in chain):
        return "amount_denied"
    return None


def grant_policy_reason(policy, ceiling, requested, permitted):
    """Common static checks for previews and user-issued grants."""
    if not policy or not policy["enabled"] or ceiling > policy["ceiling"]:
        return "policy_denied"
    if not set(requested) <= permitted:
        return "delegation_denied"
    return None
