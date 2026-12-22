"""Local reference implementation. One transaction covers authorization, ledger and evidence."""

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

from task_policy import validate, validate_approval


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_id():
    return uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS principals(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, role TEXT NOT NULL, token TEXT UNIQUE,
 expires INTEGER NOT NULL, disabled INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS policies(
 tenant TEXT, revision INTEGER, ceiling INTEGER, enabled INTEGER,
 PRIMARY KEY(tenant,revision));
CREATE TABLE IF NOT EXISTS tickets(
 tenant TEXT, id TEXT, owner TEXT, balance INTEGER, PRIMARY KEY(tenant,id));
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, agent TEXT, ticket TEXT,
 ceiling INTEGER, revision INTEGER, expires INTEGER, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS actions(
 id TEXT PRIMARY KEY, task TEXT, amount INTEGER, state TEXT,
 reviewer TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, ts INTEGER, tenant TEXT, actor TEXT, op TEXT,
 task TEXT, action TEXT, revision INTEGER, outcome TEXT, target TEXT);
"""


class Denied(Exception):
    pass


class Store:
    def __init__(self, path, admin):
        self.path = path
        self.admin = digest(admin)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)

    def run(self, token, op, **args):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            key = digest(token)
            if secrets.compare_digest(key, self.admin):
                actor = {"id": "admin", "tenant": args.get("tenant"), "role": "admin"}
            else:
                actor = db.execute(
                    "SELECT * FROM principals WHERE token=? AND expires>? AND disabled=0",
                    (key, now),
                ).fetchone()
            if not actor:
                return {"outcome": "denied", "reason": "unauthenticated"}
            ctx = Request(db, actor, now, args)
            db.execute("SAVEPOINT operation")
            try:
                result = ctx.dispatch(op)
            except Denied as e:
                db.execute("ROLLBACK TO operation")
                result = {"outcome": "denied", "reason": str(e)}
            if op not in ("audit", "queue", "authenticate") or result.get("reason"):
                db.execute(
                    "INSERT INTO events(ts,tenant,actor,op,task,action,revision,outcome,target) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        now,
                        ctx.tenant,
                        actor["id"],
                        op,
                        ctx.task_id,
                        ctx.action_id,
                        ctx.revision,
                        result.get("reason", result["outcome"]),
                        args.get("id") or args.get("ticket"),
                    ),
                )
            return result


class Request:
    def __init__(self, db, actor, now, args):
        self.db, self.actor, self.now, self.args = db, actor, now, args
        self.tenant = actor["tenant"]
        self.task_id = self.action_id = None
        self.policy = self.one(
            "SELECT * FROM policies WHERE tenant=? ORDER BY revision DESC LIMIT 1",
            self.tenant,
        )
        self.revision = self.policy["revision"] if self.policy else 0

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def principal(self, uid):
        return self.one(
            "SELECT * FROM principals WHERE tenant=? AND id=? AND expires>? AND disabled=0",
            self.tenant,
            uid,
            self.now,
        )

    def require(self, role):
        if self.actor["role"] != role:
            raise Denied("wrong_role")

    def dispatch(self, op):
        a, db, t = self.args, self.db, self.tenant
        uid = self.actor["id"]
        ok = {"outcome": "allowed"}
        if op in (
            "issue",
            "rotate",
            "disable",
            "publish",
            "policies",
            "ticket",
            "audit",
        ):
            self.require("admin")
            if op == "issue":
                if a["id"] == "admin" or self.one(
                    "SELECT 1 FROM principals WHERE id=?", a["id"]
                ):
                    raise Denied("duplicate_identity")
                token = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO principals(id,tenant,role,token,expires) VALUES(?,?,?,?,?)",
                    (a["id"], t, a["role"], digest(token), self.now + a["ttl"]),
                )
                return dict(ok, token=token)
            if op == "rotate":
                token = secrets.token_urlsafe(32)
                if not db.execute(
                    "UPDATE principals SET token=?,expires=? WHERE tenant=? AND id=? AND disabled=0",
                    (digest(token), self.now + a["ttl"], t, a["id"]),
                ).rowcount:
                    raise Denied("unknown_identity")
                return dict(ok, token=token)
            if op == "policies":
                return dict(
                    ok,
                    policies=[
                        dict(r)
                        for r in db.execute(
                            "SELECT revision,ceiling,enabled FROM policies WHERE tenant=? ORDER BY revision DESC",
                            (t,),
                        )
                    ],
                )
            if op == "disable":
                if not db.execute(
                    "UPDATE principals SET disabled=1 WHERE tenant=? AND id=?",
                    (t, a["id"]),
                ).rowcount:
                    raise Denied("unknown_identity")
                return ok
            if op == "publish":
                self.revision += 1
                db.execute(
                    "INSERT INTO policies VALUES(?,?,?,?)",
                    (t, self.revision, a["ceiling"], a["enabled"]),
                )
                return dict(ok, revision=self.revision)
            if op == "ticket":
                owner = self.principal(a["owner"])
                if (
                    not owner
                    or owner["role"] != "user"
                    or self.one(
                        "SELECT 1 FROM tickets WHERE tenant=? AND id=?", t, a["ticket"]
                    )
                ):
                    raise Denied("invalid_ticket")
                db.execute(
                    "INSERT INTO tickets VALUES(?,?,?,?)",
                    (t, a["ticket"], a["owner"], a["balance"]),
                )
                return ok
            return dict(
                ok,
                events=[
                    dict(row)
                    for row in db.execute(
                        """SELECT e.*,t.owner,t.agent,t.ticket,t.revision task_revision,a.amount
                        FROM events e LEFT JOIN tasks t ON e.task=t.id AND e.tenant=t.tenant
                        LEFT JOIN actions a ON a.id=e.action AND a.task=t.id
                        WHERE e.tenant=? AND e.seq>? ORDER BY seq LIMIT 500""",
                        (t, a["after"]),
                    )
                ],
            )
        if op == "authenticate":
            self.require("agent")
            return ok
        if op == "queue":
            self.require("reviewer")
            rows = db.execute(
                """SELECT a.id,a.amount,a.expires,t.id task,t.owner,t.agent,t.ticket,t.revision
                FROM actions a JOIN tasks t ON t.id=a.task WHERE t.tenant=? AND t.revision=?
                AND t.revoked=0 AND a.state='pending' AND a.expires>?""",
                (t, self.revision, self.now),
            )
            return dict(ok, pending=[dict(row) for row in rows])
        if op == "delegate":
            self.require("user")
            agent = self.principal(a["agent"])
            ticket = self.one(
                "SELECT * FROM tickets WHERE tenant=? AND id=? AND owner=?",
                t,
                a["ticket"],
                uid,
            )
            if not agent or agent["role"] != "agent" or not ticket:
                raise Denied("out_of_scope")
            if (
                not self.policy
                or not self.policy["enabled"]
                or a["ceiling"] > self.policy["ceiling"]
            ):
                raise Denied("policy_denied")
            self.task_id = new_id()
            expires = min(self.now + a["ttl"], self.actor["expires"], agent["expires"])
            db.execute(
                "INSERT INTO tasks(id,tenant,owner,agent,ticket,ceiling,revision,expires) VALUES(?,?,?,?,?,?,?,?)",
                (
                    self.task_id,
                    t,
                    uid,
                    agent["id"],
                    ticket["id"],
                    a["ceiling"],
                    self.revision,
                    expires,
                ),
            )
            return dict(ok, task=self.task_id, revision=self.revision, expires=expires)

        action = None
        if op in ("review", "execute"):
            action = self.one(
                """SELECT a.* FROM actions a JOIN tasks t ON a.task=t.id WHERE t.tenant=? AND a.id=?""",
                t,
                a["action"],
            )
            if not action:
                raise Denied("unknown_action")
            self.action_id = action["id"]
        task = self.one(
            "SELECT * FROM tasks WHERE tenant=? AND id=?",
            t,
            action["task"] if action else a["task"],
        )
        if not task:
            raise Denied("unknown_task")
        self.task_id = task["id"]
        if op == "revoke":
            self.require("user")
            if uid != task["owner"]:
                raise Denied("wrong_owner")
            db.execute("UPDATE tasks SET revoked=1 WHERE id=?", (self.task_id,))
            return ok

        self.require("reviewer" if op == "review" else "agent")
        if not self.principal(task["owner"]) or not self.principal(task["agent"]):
            raise Denied("inactive_identity")
        ticket = self.one(
            "SELECT * FROM tickets WHERE tenant=? AND id=?", t, task["ticket"]
        )
        amount = action["amount"] if action else a.get("amount")
        reason = validate(
            task,
            ticket,
            self.policy,
            task["agent"] if op == "review" else uid,
            self.now,
            amount,
        )
        if reason:
            raise Denied(reason)
        if op == "read":
            return dict(ok, ticket=ticket["id"], balance=ticket["balance"])
        if op == "propose":
            self.action_id = new_id()
            db.execute(
                "INSERT INTO actions VALUES(?,?,?,'pending',NULL,?)",
                (
                    self.action_id,
                    self.task_id,
                    amount,
                    min(task["expires"], self.now + 300),
                ),
            )
            return {"outcome": "approval_required", "action": self.action_id}
        if op == "review":
            if (
                action["state"] != "pending"
                or self.now >= action["expires"]
                or uid == task["owner"]
            ):
                raise Denied("not_reviewable")
            state = "approved" if a["approve"] else "rejected"
            db.execute(
                "UPDATE actions SET reviewer=?,state=?,expires=min(expires,?) WHERE id=?",
                (uid, state, self.actor["expires"], self.action_id),
            )
            return {"outcome": state}
        if op != "execute":
            raise Denied("unknown_operation")
        reason = validate_approval(
            action, task, self.principal(action["reviewer"]), self.now
        )
        if reason:
            raise Denied(reason)
        db.execute(
            "UPDATE tasks SET ceiling=ceiling-? WHERE id=?", (amount, self.task_id)
        )
        db.execute(
            "UPDATE tickets SET balance=balance-? WHERE tenant=? AND id=?",
            (amount, t, ticket["id"]),
        )
        db.execute("UPDATE actions SET state='executed' WHERE id=?", (self.action_id,))
        return {"outcome": "executed", "action": self.action_id, "amount": amount}
