import secrets
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(
    sys,
    "path",
    [str(ROOT / "control-plane/tasks"), str(ROOT / "trust-engine"), *sys.path],
):
    from store import Store


class TaskPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.sqlite"
        self.admin = secrets.token_urlsafe(32)
        self.db = Store(self.path, self.admin)
        self.run_op = self.db.run
        self.run_op(self.admin, "publish", tenant="org", enabled=True, ceiling=500)
        for role in ("agent", "user", "reviewer"):
            token = self.run_op(
                self.admin, "issue", id=role, tenant="org", role=role, ttl=3600
            )["token"]
            setattr(self, role, token)
        self.run_op(
            self.admin,
            "ticket",
            tenant="org",
            ticket="case",
            owner="user",
            balance=1000,
        )
        self.task = self.run_op(
            self.user, "delegate", agent="agent", ticket="case", ceiling=500, ttl=900
        )["task"]

    def approve(self):
        action = self.run_op(self.agent, "propose", task=self.task, amount=300)[
            "action"
        ]
        self.assertEqual(
            self.run_op(self.reviewer, "review", action=action, approve=True)[
                "outcome"
            ],
            "approved",
        )
        return action

    def test_separate_approvals_share_budget(self):
        actions = [self.approve(), self.approve()]
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(
                    lambda action: self.run_op(self.agent, "execute", action=action)[
                        "outcome"
                    ],
                    actions,
                )
            )
        self.assertCountEqual(results, ["executed", "denied"])
        db = Store(self.path, self.admin)
        self.assertEqual(db.run(self.agent, "read", task=self.task)["balance"], 700)
        self.assertEqual(
            db.run(self.agent, "execute", action=actions[0])["outcome"], "denied"
        )

    def test_approval_expires_before_task(self):
        action = self.approve()
        with patch("time.time", return_value=time.time() + 310):
            self.assertEqual(
                self.run_op(self.agent, "execute", action=action)["reason"],
                "approval_inactive",
            )
            self.assertEqual(
                self.run_op(self.agent, "read", task=self.task)["balance"], 1000
            )

    def test_disable_owner(self):
        action = self.approve()
        self.run_op(self.admin, "disable", tenant="org", id="user")
        self.assertEqual(
            self.run_op(self.agent, "execute", action=action)["reason"],
            "inactive_identity",
        )
        self.assertEqual(
            self.run_op(self.agent, "read", task=self.task)["outcome"], "denied"
        )

    def test_policy_rollback_does_not_restore_grant(self):
        action = self.approve()
        for enabled in (False, True):
            self.run_op(
                self.admin, "publish", tenant="org", enabled=enabled, ceiling=500
            )
            self.assertEqual(
                self.run_op(self.agent, "execute", action=action)["reason"],
                "inactive_policy",
            )
