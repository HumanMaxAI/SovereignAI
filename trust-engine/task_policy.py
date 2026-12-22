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
