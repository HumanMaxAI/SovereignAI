"""Local reference implementation. One transaction covers authorization, ledger and evidence."""

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from uuid import uuid4

from console_data import (
    DEFAULT_ACTION_LIMIT,
    DEFAULT_QUEUE_LIMIT,
    DEFAULT_TASK_LIMIT,
    MAX_ACTION_LIMIT,
    MAX_PAGE_OFFSET,
    MAX_QUEUE_LIMIT,
    MAX_TASK_LIMIT,
    queue_page,
    snapshot,
)
from impact import preview
from registry import RegistryUnavailable
from task_policy import (
    MAX_AGENT_CHAIN,
    authorize_resource,
    canonical_arguments,
    grant_policy_reason,
    validate,
    validate_approval,
    validate_delegation,
)
from volume_lock import acquire_volume_lock, release_volume_lock


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_id():
    return uuid4().hex


MAX_AGENT_CONCURRENCY = 4
MAX_REVOKE_CONCURRENCY = 2
MAX_PENDING_ACTIONS_PER_TASK = 64
LOCK_TIMEOUT_SECONDS = 0.2
LOCK_RETRY_BUDGET_SECONDS = 2.0
COMMIT_BUSY_TIMEOUT_MS = 5000
READ_TIMEOUT_SECONDS = 1.0
CONTROL_OPERATION_BUDGET_SECONDS = 10.0
SCHEMA_INIT_RETRY_SECONDS = 10.0
# One event per identity and kind of refusal in this time, so that repeated
# requests neither fill the audit log nor compete for the write lock.
REFUSAL_EVENT_SECONDS = 60.0
REFUSAL_EVENT_RETRY_SECONDS = 5.0
CONTROL_OPS = frozenset({"revoke", "disable"})
REGISTRY_OPS = frozenset(
    {
        "issue",
        "rotate",
        "rebind",
        "delegate",
        "subdelegate",
        "review",
        "execute",
        "read",
        "propose",
        "invoke",
    }
)
_REGISTRY_FAILED = object()


def _is_locked_error(error):
    text = str(error).lower()
    return "locked" in text or "busy" in text


def _valid_limit(value, maximum):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= maximum
    )


def _valid_offset(value):
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_PAGE_OFFSET
    )


class _NoopCursor:
    rowcount = 1

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def __iter__(self):
        return iter(())


class _CollectDB:
    """Read-only connection view used only to discover registry lookups."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        try:
            return self.connection.execute(sql, params)
        except sqlite3.OperationalError as error:
            if "readonly" in str(error).lower() or "read-only" in str(error).lower():
                return _NoopCursor()
            raise

    def executemany(self, sql, params):
        return _NoopCursor()


class _AgentSlots:
    """Process-wide per-principal admission slots shared by Store instances."""

    def __init__(self):
        self.lock = threading.Lock()
        self.counts = {}

    def acquire(self, key, limit):
        with self.lock:
            if self.counts.get(key, 0) >= limit:
                return False
            self.counts[key] = self.counts.get(key, 0) + 1
            return True

    def release(self, key):
        with self.lock:
            remaining = self.counts.get(key, 0) - 1
            if remaining > 0:
                self.counts[key] = remaining
            else:
                self.counts.pop(key, None)


_AGENT_SLOTS = _AgentSlots()


SCHEMA = """
CREATE TABLE IF NOT EXISTS principals(
 id TEXT PRIMARY KEY, tenant TEXT NOT NULL, role TEXT NOT NULL, token TEXT UNIQUE,
 expires INTEGER NOT NULL, disabled INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS bindings(
 agent TEXT PRIMARY KEY, alias TEXT NOT NULL, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS policies(
 tenant TEXT, revision INTEGER, ceiling INTEGER, enabled INTEGER,
 PRIMARY KEY(tenant,revision));
CREATE TABLE IF NOT EXISTS resources(
 tenant TEXT, revision INTEGER, name TEXT, owner TEXT, agent TEXT, server_id TEXT,
 tool TEXT, arguments TEXT, PRIMARY KEY(tenant,revision,name));
CREATE TABLE IF NOT EXISTS grants(
 task TEXT, resource TEXT, PRIMARY KEY(task,resource));
CREATE TABLE IF NOT EXISTS invocations(
 id TEXT PRIMARY KEY, task TEXT, resource TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS tickets(
 tenant TEXT, id TEXT, owner TEXT, balance INTEGER, PRIMARY KEY(tenant,id));
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, tenant TEXT, owner TEXT, agent TEXT, ticket TEXT,
 ceiling INTEGER, revision INTEGER, expires INTEGER, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS delegation_policy(
 tenant TEXT, revision INTEGER, agent TEXT, PRIMARY KEY(tenant,revision,agent));
CREATE TABLE IF NOT EXISTS successors(
 task TEXT, agent TEXT, PRIMARY KEY(task,agent));
CREATE TABLE IF NOT EXISTS lineage(
 child TEXT PRIMARY KEY, parent TEXT NOT NULL, root TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lineage_parent ON lineage(parent);
CREATE TABLE IF NOT EXISTS actions(
 id TEXT PRIMARY KEY, task TEXT, amount INTEGER, state TEXT,
 reviewer TEXT, expires INTEGER);
CREATE INDEX IF NOT EXISTS actions_task_state_expires ON actions(task,state,expires);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, ts INTEGER, tenant TEXT, actor TEXT, op TEXT,
 task TEXT, action TEXT, revision INTEGER, outcome TEXT, target TEXT);
CREATE TABLE IF NOT EXISTS call_evidence(
 id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, elapsed_ms INTEGER, export_status TEXT);
CREATE INDEX IF NOT EXISTS tenant_events ON events(tenant, seq);
"""


class Denied(Exception):
    pass


class Store:
    def __init__(
        self,
        path,
        admin,
        registry=None,
        max_agent_concurrency=None,
        max_revoke_concurrency=None,
    ):
        self.registry = registry
        self.path = path
        self.admin = digest(admin)
        if max_agent_concurrency is None:
            raw = os.environ.get("L3_AGENT_CONCURRENCY")
            if raw is None:
                max_agent_concurrency = MAX_AGENT_CONCURRENCY
            elif raw.isascii() and raw.isdigit() and int(raw) >= 1:
                max_agent_concurrency = int(raw)
            else:
                raise RuntimeError("L3_AGENT_CONCURRENCY must be a positive integer")
        elif (
            not isinstance(max_agent_concurrency, int)
            or isinstance(max_agent_concurrency, bool)
            or max_agent_concurrency < 1
        ):
            raise ValueError("max_agent_concurrency must be a positive integer")
        self.max_agent_concurrency = max_agent_concurrency
        if max_revoke_concurrency is None:
            max_revoke_concurrency = MAX_REVOKE_CONCURRENCY
        elif (
            not isinstance(max_revoke_concurrency, int)
            or isinstance(max_revoke_concurrency, bool)
            or max_revoke_concurrency < 1
        ):
            raise ValueError("max_revoke_concurrency must be a positive integer")
        self.max_revoke_concurrency = max_revoke_concurrency
        self._refusal_lock = threading.Lock()
        self._refusal_next = {}
        self._volume_lock_dir = None
        if path != ":memory:":
            self._volume_lock_dir = acquire_volume_lock(
                os.path.dirname(os.path.abspath(path))
            )
        self._initialize_database()

    def _initialize_database(self):
        # executescript() is idempotent: tables/indexes use IF NOT EXISTS, so
        # existing volumes from older releases also automatically get the
        # actions(task,state,expires) index on first startup. A large table's
        # CREATE INDEX runs in SQLite's own transaction; if another connection
        # briefly holds the database lock, retry within a bounded budget.
        deadline = time.monotonic() + SCHEMA_INIT_RETRY_SECONDS
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                with closing(
                    sqlite3.connect(
                        self.path, timeout=min(2.0, max(0.05, remaining))
                    )
                ) as db:
                    db.executescript(SCHEMA)
                    if self.registry is not None:
                        with db:
                            db.execute(
                                "INSERT OR IGNORE INTO settings VALUES('registry_required')"
                            )
                return
            except sqlite3.OperationalError as error:
                if not _is_locked_error(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.1, remaining))

    def close(self):
        directory = self._volume_lock_dir
        self._volume_lock_dir = None
        if directory is not None:
            release_volume_lock(directory)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _connect_read(self, timeout=READ_TIMEOUT_SECONDS):
        db = sqlite3.connect(self.path, timeout=timeout)
        db.row_factory = sqlite3.Row
        return db

    def _connect_write(self, budget=LOCK_RETRY_BUDGET_SECONDS, deadline=None):
        unified = deadline is not None
        if deadline is None:
            deadline = time.monotonic() + budget
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise sqlite3.OperationalError("database is locked")
            timeout = min(LOCK_TIMEOUT_SECONDS, remaining) if unified else LOCK_TIMEOUT_SECONDS
            db = sqlite3.connect(self.path, timeout=max(0.01, timeout))
            db.row_factory = sqlite3.Row
            try:
                db.execute("BEGIN IMMEDIATE")
                # The write lock is held now; allow COMMIT to wait for readers.
                if unified:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise sqlite3.OperationalError("database is locked")
                    db.execute(f"PRAGMA busy_timeout={max(1, int(left * 1000))}")
                else:
                    db.execute(f"PRAGMA busy_timeout={COMMIT_BUSY_TIMEOUT_MS}")
                return db
            except sqlite3.OperationalError as error:
                db.close()
                if not _is_locked_error(error):
                    raise
                attempt += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.02 * attempt, 0.1, remaining))

    @staticmethod
    def _insert_event(
        db, tenant, actor, op, task, action, revision, outcome, target, now
    ):
        db.execute(
            "INSERT INTO events(ts,tenant,actor,op,task,action,revision,outcome,target) VALUES(?,?,?,?,?,?,?,?,?)",
            (now, tenant, actor, op, task, action, revision, outcome, target),
        )

    @staticmethod
    def _known_tenants(db):
        rows = db.execute(
            """SELECT tenant FROM principals WHERE tenant IS NOT NULL
            UNION SELECT tenant FROM tasks WHERE tenant IS NOT NULL
            UNION SELECT tenant FROM policies WHERE tenant IS NOT NULL
            UNION SELECT tenant FROM tickets WHERE tenant IS NOT NULL
            UNION SELECT tenant FROM events WHERE tenant IS NOT NULL
            ORDER BY tenant"""
        ).fetchall()
        return [row[0] for row in rows]

    def record_event(
        self,
        tenant,
        actor,
        op,
        task=None,
        action=None,
        outcome=None,
        revision=0,
        target=None,
        now=None,
    ):
        now = int(time.time()) if now is None else now
        db = self._connect_write()
        with closing(db):
            try:
                self._insert_event(
                    db, tenant, actor, op, task, action, revision, outcome, target, now
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def report_export(self, call_id, status):
        db = self._connect_write()
        with closing(db):
            try:
                db.execute(
                    "UPDATE call_evidence SET export_status=? WHERE id=?",
                    (status, call_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def finish_call(self, call_id, success, elapsed_ms=None):
        db = self._connect_write()
        with closing(db):
            try:
                db.execute(
                    "UPDATE invocations SET status=? WHERE id=? AND status='authorized'",
                    ("succeeded" if success else "failed", call_id),
                )
                db.execute(
                    "UPDATE call_evidence SET elapsed_ms=? WHERE id=?",
                    (elapsed_ms, call_id),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise

    def _record_refusal(self, tenant, actor, op, outcome, task=None, budget=0.5):
        """Best effort and at most once per REFUSAL_EVENT_SECONDS; never raises."""
        slot = (tenant, actor, outcome)
        now = time.monotonic()
        with self._refusal_lock:
            if now < self._refusal_next.get(slot, now):
                return
            self._refusal_next[slot] = now + REFUSAL_EVENT_SECONDS
        try:
            db = self._connect_write(deadline=now + budget)
            with closing(db):
                self._insert_event(
                    db, tenant, actor, op, task, None, 0, outcome, None, int(time.time())
                )
                db.commit()
        except Exception:
            with self._refusal_lock:
                self._refusal_next[slot] = (
                    time.monotonic() + REFUSAL_EVENT_RETRY_SECONDS
                )

    def _record_disabled_credential(self, key, deadline=None):
        """Leave a trace when a refused token belongs to a disabled identity."""
        budget = 0.5
        if deadline is not None:
            budget = min(budget, deadline - time.monotonic())
        try:
            with closing(self._connect_read(timeout=max(0.01, budget))) as db:
                row = db.execute(
                    "SELECT tenant,id FROM principals WHERE token=? AND disabled=1",
                    (key,),
                ).fetchone()
        except sqlite3.Error:
            return
        if row:
            self._record_refusal(
                row["tenant"],
                row["id"],
                "authenticate",
                "disabled_credential",
                budget=budget,
            )

    def _identify_token(self, db, key, now):
        if secrets.compare_digest(key, self.admin):
            return {"id": "admin", "tenant": None, "role": "admin"}, True
        row = db.execute(
            "SELECT * FROM principals WHERE token=? AND expires>? AND disabled=0",
            (key, now),
        ).fetchone()
        return (dict(row) if row else None), False

    @staticmethod
    def _resolve_admin_tenant(db, op, args):
        if op in ("revoke", "subdelegate"):
            task = args.get("task")
            if task is not None:
                row = db.execute(
                    "SELECT tenant FROM tasks WHERE id=?", (task,)
                ).fetchone()
                if row:
                    return row["tenant"]
        elif op == "review":
            action = args.get("action")
            if action is not None:
                row = db.execute(
                    """SELECT t.tenant FROM actions a JOIN tasks t ON a.task=t.id
                    WHERE a.id=?""",
                    (action,),
                ).fetchone()
                if row:
                    return row["tenant"]
        elif op == "delegate":
            ticket = args.get("ticket")
            if ticket is not None:
                rows = db.execute(
                    "SELECT DISTINCT tenant FROM tickets WHERE id=?", (ticket,)
                ).fetchall()
                if len(rows) == 1:
                    return rows[0]["tenant"]
            agent = args.get("agent")
            if agent is not None:
                row = db.execute(
                    "SELECT tenant FROM principals WHERE id=?", (agent,)
                ).fetchone()
                if row:
                    return row["tenant"]
        return None

    def credential_valid(self, token, deadline=None):
        key = digest(token)
        while True:
            now = int(time.time())
            timeout = READ_TIMEOUT_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise sqlite3.OperationalError("database is locked")
                timeout = min(timeout, max(0.05, remaining))
            try:
                with closing(self._connect_read(timeout=timeout)) as db:
                    actor, _ = self._identify_token(db, key, now)
                if actor is None:
                    self._record_disabled_credential(key, deadline)
                return actor is not None
            except sqlite3.OperationalError as error:
                if deadline is None or not _is_locked_error(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.02, remaining))

    def _actor_for(self, db, key, op, args, now):
        actor, is_admin = self._identify_token(db, key, now)
        if not actor:
            return None
        if is_admin:
            tenant = args.get("tenant")
            if tenant is None:
                tenant = self._resolve_admin_tenant(db, op, args)
            actor["tenant"] = tenant
        return actor

    def _write_audit(self, db, ctx, actor, op, args, result, now):
        if op in ("audit", "queue", "authenticate") and not result.get("reason"):
            return
        outcome = result.get("reason", result["outcome"])
        target = ctx.resource or args.get("id") or args.get("ticket")
        tenants = [ctx.tenant]
        if ctx.tenant is None and actor["role"] == "admin":
            tenants = self._known_tenants(db)
            if not tenants:
                return
        for tenant in tenants:
            self._insert_event(
                db,
                tenant,
                actor["id"],
                op,
                ctx.task_id,
                ctx.action_id,
                ctx.revision,
                outcome,
                target,
                now,
            )

    def _record_failure(self, token, op, args):
        try:
            key = digest(token)
            now = int(time.time())
            with closing(self._connect_read()) as db:
                actor = self._actor_for(db, key, op, args, now)
                if not actor:
                    return
                tenant = actor["tenant"]
                tenants = [tenant] if tenant is not None else self._known_tenants(db)
                target = args.get("id") or args.get("ticket")
            if not tenants:
                return
            task_id = args.get("task")
            action_id = args.get("action")
            db = self._connect_write(budget=0.5)
            with closing(db):
                try:
                    for tenant in tenants:
                        self._insert_event(
                            db,
                            tenant,
                            actor["id"],
                            op,
                            task_id,
                            action_id,
                            0,
                            "internal_error",
                            target,
                            now,
                        )
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
        except Exception:
            pass

    def _preflight(self, op, args, key):
        now = int(time.time())
        with closing(self._connect_read()) as raw:
            raw.execute("PRAGMA query_only=ON")
            actor = self._actor_for(raw, key, op, args, now)
            if not actor:
                return []
            ctx = Request(
                _CollectDB(raw),
                actor,
                now,
                args,
                self.registry,
                collecting=True,
            )
            try:
                ctx.dispatch(op)
            except Denied:
                pass
            return ctx.collected_lookups

    def _probe_control(self, key, deadline):
        while True:
            now = int(time.time())
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise sqlite3.OperationalError("database is locked")
            timeout = min(READ_TIMEOUT_SECONDS, max(0.05, remaining))
            try:
                with closing(self._connect_read(timeout=timeout)) as probe:
                    return self._identify_token(probe, key, now)
            except sqlite3.OperationalError as error:
                if not _is_locked_error(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.02, remaining))

    def run(self, token, op, _deadline=None, **args):
        key = digest(token)
        control = op in CONTROL_OPS
        if control:
            deadline = time.monotonic() + CONTROL_OPERATION_BUDGET_SECONDS
            if _deadline is not None:
                deadline = min(deadline, _deadline)
            probe_actor, is_admin = self._probe_control(key, deadline)
        else:
            deadline = None
            now = int(time.time())
            with closing(self._connect_read()) as probe:
                probe_actor, is_admin = self._identify_token(probe, key, now)
        if not probe_actor:
            self._record_disabled_credential(key, deadline)
            return {"outcome": "denied", "reason": "unauthenticated"}
        slot_key = None
        if not is_admin:
            kind = "revoke" if op == "revoke" else "normal"
            limit = (
                self.max_revoke_concurrency
                if kind == "revoke"
                else self.max_agent_concurrency
            )
            slot_key = (
                os.path.realpath(self.path),
                kind,
                probe_actor["tenant"],
                probe_actor["id"],
            )
            if not _AGENT_SLOTS.acquire(slot_key, limit):
                if kind == "revoke":
                    self._record_refusal(
                        probe_actor["tenant"],
                        probe_actor["id"],
                        op,
                        "agent_busy",
                        task=args.get("task"),
                        budget=min(0.5, deadline - time.monotonic()),
                    )
                return {"outcome": "denied", "reason": "agent_busy"}
        try:
            try:
                if op in ("preview", "console", "queue"):
                    result = self._run_read_only(token, op, args, key)
                elif control:
                    result = self._run_control(token, op, args, key, deadline)
                else:
                    result = self._run_write(token, op, args, key)
                # Disabled while the request was waiting.
                if result.get("reason") == "unauthenticated":
                    self._record_disabled_credential(key, deadline)
                return result
            except Exception:
                self._record_failure(token, op, args)
                raise
        finally:
            if slot_key is not None:
                _AGENT_SLOTS.release(slot_key)

    def _run_control(self, token, op, args, key, deadline):
        attempt = 0
        while True:
            try:
                return self._run_write(token, op, args, key, deadline=deadline)
            except sqlite3.OperationalError as error:
                if not _is_locked_error(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                attempt += 1
                time.sleep(min(0.02 * attempt, 0.1, remaining))

    def _run_read_only(self, token, op, args, key):
        now = int(time.time())
        db = self._connect_read()
        audit_tenants = []
        ctx = None
        with closing(db):
            db.execute("BEGIN")
            actor = self._actor_for(db, key, op, args, now)
            if not actor:
                db.rollback()
                return {"outcome": "denied", "reason": "unauthenticated"}
            ctx = Request(db, actor, now, args, self.registry)
            db.execute("SAVEPOINT operation")
            try:
                result = ctx.dispatch(op)
            except Denied as error:
                db.execute("ROLLBACK TO operation")
                result = {"outcome": "denied", "reason": str(error)}
            db.rollback()
            if op in ("console", "queue") and result.get("outcome") == "denied":
                if actor["role"] == "admin":
                    tenant = args.get("tenant") or actor.get("tenant")
                    if tenant is None:
                        audit_tenants = self._known_tenants(db)
                    else:
                        audit_tenants = [tenant]
                else:
                    tenant = actor.get("tenant")
                if tenant is not None:
                    audit_tenants = [tenant]
        for tenant in audit_tenants:
            self.record_event(
                        tenant=tenant,
                        actor=actor["id"],
                        op=op,
                        outcome=result.get("reason"),
                        revision=ctx.revision,
                        now=now,
                    )
        return result

    def _run_write(self, token, op, args, key, deadline=None):
        lookups = []
        if self.registry is not None and op in REGISTRY_OPS:
            lookups = self._preflight(op, args, key)
        cache = {}
        for agent, alias in lookups:
            pair = (agent, alias)
            if pair in cache:
                continue
            try:
                cache[pair] = self.registry.lookup(agent, alias)
            except RegistryUnavailable:
                cache[pair] = _REGISTRY_FAILED
            except Exception:
                cache[pair] = _REGISTRY_FAILED
        if deadline is None:
            db = self._connect_write()
        else:
            db = self._connect_write(deadline=deadline)
        now = int(time.time())
        with closing(db):
            try:
                actor = self._actor_for(db, key, op, args, now)
                if not actor:
                    db.rollback()
                    return {"outcome": "denied", "reason": "unauthenticated"}
                ctx = Request(db, actor, now, args, self.registry, cache=cache)
                db.execute("SAVEPOINT operation")
                try:
                    result = ctx.dispatch(op)
                except Denied as error:
                    db.execute("ROLLBACK TO operation")
                    result = {"outcome": "denied", "reason": str(error)}
                self._write_audit(db, ctx, actor, op, args, result, now)
                db.commit()
                return result
            except Exception:
                db.rollback()
                raise


class Request:
    def __init__(
        self, db, actor, now, args, registry, cache=None, collecting=False
    ):
        self.registry = registry
        self.cache = {} if cache is None else cache
        self.collecting = collecting
        self.collected_lookups = []
        self.linked = bool(
            db.execute(
                "SELECT 1 FROM settings WHERE name='registry_required'"
            ).fetchone()
        )
        self.db, self.actor, self.now, self.args = db, actor, now, args
        self.tenant = actor["tenant"]
        self.task_id = self.action_id = self.resource = None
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

    def lookup(self, agent, alias):
        if not self.registry:
            raise Denied("registry_unavailable")
        if self.collecting:
            self.collected_lookups.append((agent, alias))
            return "pending"
        key = (agent, alias)
        if key not in self.cache:
            if any(cached[0] == agent for cached in self.cache):
                raise Denied("binding_changed")
            raise Denied("registry_unavailable")
        fingerprint = self.cache[key]
        if fingerprint is _REGISTRY_FAILED:
            raise Denied("registry_unavailable")
        if not fingerprint:
            raise Denied("inactive_binding")
        return fingerprint

    def check_binding(self, agent):
        row = self.one("SELECT * FROM bindings WHERE agent=?", agent)
        if row:
            if self.collecting:
                if not self.registry:
                    raise Denied("registry_unavailable")
                self.collected_lookups.append((agent, row["alias"]))
                return
            if self.lookup(agent, row["alias"]) != row["fingerprint"]:
                raise Denied("binding_changed")
        elif self.linked:
            raise Denied("missing_binding")

    def dispatch(self, op):
        a, db, t = self.args, self.db, self.tenant
        uid = self.actor["id"]
        ok = {"outcome": "allowed"}
        if op == "console":
            if a["tenant"] != t or self.actor["role"] not in (
                "admin",
                "user",
                "reviewer",
            ):
                raise Denied("wrong_scope")
            limit = a.get("limit", DEFAULT_TASK_LIMIT)
            action_limit = a.get("action_limit", DEFAULT_ACTION_LIMIT)
            action_offset = a.get("action_offset", 0)
            if (
                not _valid_limit(limit, MAX_TASK_LIMIT)
                or not _valid_limit(action_limit, MAX_ACTION_LIMIT)
                or not _valid_offset(action_offset)
            ):
                raise Denied("invalid_arguments")
            return snapshot(self, limit, action_limit, action_offset)
        if op in (
            "issue",
            "rotate",
            "rebind",
            "disable",
            "publish",
            "preview",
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
                alias = a.get("key_alias")
                if a["role"] == "agent" and (self.linked or alias):
                    if not alias:
                        raise Denied("missing_binding")
                    fingerprint = self.lookup(a["id"], alias)
                    db.execute(
                        "INSERT INTO bindings VALUES(?,?,?)",
                        (a["id"], alias, fingerprint),
                    )
                elif alias:
                    raise Denied("wrong_role")
                token = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO principals(id,tenant,role,token,expires) VALUES(?,?,?,?,?)",
                    (a["id"], t, a["role"], digest(token), self.now + a["ttl"]),
                )
                return dict(ok, token=token)
            if op == "rebind":
                principal = self.one(
                    "SELECT * FROM principals WHERE tenant=? AND id=? AND disabled=0 AND role='agent'",
                    t,
                    a["id"],
                )
                if not principal:
                    raise Denied("unknown_identity")
                fingerprint = self.lookup(a["id"], a["key_alias"])
                db.execute(
                    "INSERT OR REPLACE INTO bindings VALUES(?,?,?)",
                    (a["id"], a["key_alias"], fingerprint),
                )
                self.revoke_branch("agent", a["id"], "rebind")
            if op in ("rotate", "rebind"):
                if op == "rotate" and self.one(
                    "SELECT 1 FROM principals WHERE tenant=? AND id=? AND role='agent'",
                    t,
                    a["id"],
                ):
                    self.check_binding(a["id"])
                token = secrets.token_urlsafe(32)
                if not db.execute(
                    "UPDATE principals SET token=?,expires=? WHERE tenant=? AND id=? AND disabled=0",
                    (digest(token), self.now + a["ttl"], t, a["id"]),
                ).rowcount:
                    raise Denied("unknown_identity")
                return dict(ok, token=token)
            if op == "policies":
                versions = {
                    r["revision"]: dict(r, resources=[], delegates=[])
                    for r in db.execute(
                        "SELECT revision,ceiling,enabled FROM policies WHERE tenant=? ORDER BY revision DESC",
                        (t,),
                    )
                }
                for row in db.execute(
                    "SELECT revision,name,owner,agent,server_id,tool,arguments FROM resources WHERE tenant=? ORDER BY name",
                    (t,),
                ):
                    rule = dict(row)
                    rule["arguments"] = json.loads(rule["arguments"])
                    version = versions[rule.pop("revision")]
                    version["resources"].append(rule)
                for rev, agent in db.execute(
                    "SELECT revision,agent FROM delegation_policy WHERE tenant=? ORDER BY agent",
                    (t,),
                ):
                    versions[rev]["delegates"].append(agent)
                return dict(ok, policies=list(versions.values()))
            if op == "disable":
                if not db.execute(
                    "UPDATE principals SET disabled=1 WHERE tenant=? AND id=?",
                    (t, a["id"]),
                ).rowcount:
                    raise Denied("unknown_identity")
                self.revoke_branch("agent", a["id"], "disable")
                return ok
            if op in ("publish", "preview"):
                if a.get("expected_revision") not in (None, self.revision):
                    raise Denied("revision_conflict")
                rules = a.get("resources", [])
                if len({r["name"] for r in rules}) != len(rules):
                    raise Denied("duplicate_resource")
                if op == "preview":
                    try:
                        return preview(db, self.policy, a, self.now)
                    except (ValueError, TypeError, RecursionError):
                        raise Denied("invalid_arguments") from None
                self.revision += 1
                db.executemany(
                    "INSERT INTO delegation_policy VALUES(?,?,?)",
                    [(t, self.revision, x) for x in set(a.get("delegates", []))],
                )
                for r in rules:
                    try:
                        args = canonical_arguments(r["arguments"])
                    except (ValueError, TypeError, RecursionError):
                        raise Denied("invalid_arguments") from None
                    db.execute(
                        "INSERT INTO resources VALUES(?,?,?,?,?,?,?,?)",
                        (
                            t,
                            self.revision,
                            r["name"],
                            r["owner"],
                            r["agent"],
                            r["server_id"],
                            r["tool"],
                            args,
                        ),
                    )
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
                        """SELECT e.*,l.parent parent_task,COALESCE(l.root,t.id) root_task,t.owner,t.agent,t.ticket,t.revision task_revision,a.amount,i.status tool_status,r.server_id,r.tool
                        FROM events e LEFT JOIN tasks t ON e.task=t.id AND e.tenant=t.tenant
                        LEFT JOIN lineage l ON l.child=t.id
                        LEFT JOIN actions a ON a.id=e.action AND a.task=t.id
                        LEFT JOIN invocations i ON i.id=e.action AND i.task=t.id
                        LEFT JOIN resources r ON r.tenant=t.tenant AND r.revision=t.revision AND r.name=i.resource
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
            limit = a.get("limit", DEFAULT_QUEUE_LIMIT)
            offset = a.get("offset", 0)
            if not _valid_limit(limit, MAX_QUEUE_LIMIT) or not _valid_offset(offset):
                raise Denied("invalid_arguments")
            pending, truncated = queue_page(self, limit, offset)
            return dict(
                ok,
                pending=pending,
                pending_limit=limit,
                pending_offset=offset,
                pending_truncated=truncated,
                pending_next_offset=(
                    offset + limit if truncated else None
                ),
            )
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
            allowed = {
                r[0]
                for r in db.execute(
                    "SELECT agent FROM delegation_policy WHERE tenant=? AND revision=?",
                    (t, self.revision),
                )
            }
            reason = grant_policy_reason(
                self.policy, a["ceiling"], a.get("delegates", []), allowed
            )
            if reason:
                raise Denied(reason)
            return self.grant(agent, ticket, [])

        action = None
        if op in ("review", "execute"):
            self.action_id = a["action"]
            action = self.one(
                """SELECT a.* FROM actions a JOIN tasks t ON a.task=t.id WHERE t.tenant=? AND a.id=?""",
                t,
                a["action"],
            )
            if not action:
                raise Denied("unknown_action")
            self.action_id = action["id"]
        requested_task = action["task"] if action else a.get("task")
        if requested_task is not None:
            self.task_id = requested_task
        task = self.one(
            "SELECT * FROM tasks WHERE tenant=? AND id=?",
            t,
            requested_task,
        )
        if not task:
            raise Denied("unknown_task")
        self.task_id = task["id"]
        if op == "revoke":
            if uid != task["owner"] and not self.one(
                "SELECT 1 FROM lineage l JOIN tasks p ON p.id=l.parent WHERE l.child=? AND p.tenant=? AND p.agent=?",
                self.task_id,
                t,
                uid,
            ):
                raise Denied("wrong_owner")
            self.revoke_branch("id", self.task_id)
            return ok

        self.require("reviewer" if op == "review" else "agent")
        if op != "review" and task["agent"] != uid:
            raise Denied("wrong_agent")
        ticket = self.one(
            "SELECT * FROM tickets WHERE tenant=? AND id=?", t, task["ticket"]
        )
        amount = action["amount"] if action else a.get("amount")
        chain = self.validate_chain(task, ticket, amount)
        if op == "subdelegate":
            child = self.principal(a["agent"])
            if not child or child["role"] != "agent":
                raise Denied("out_of_scope")
            return self.grant(child, ticket, chain)
        if op == "invoke":
            rule = self.one(
                """SELECT r.* FROM resources r JOIN grants g ON g.resource=r.name
                 WHERE g.task=? AND r.tenant=? AND r.revision=? AND r.name=?""",
                self.task_id,
                t,
                self.revision,
                a["resource"],
            )
            if rule:
                self.resource = rule["name"]
            reason = authorize_resource(rule, task["owner"], uid, a["arguments"])
            if reason:
                raise Denied(reason)
            self.action_id = new_id()
            db.execute(
                "INSERT INTO invocations VALUES(?,?,?,'authorized')",
                (self.action_id, self.task_id, self.resource),
            )
            if a.get("fingerprint"):
                db.execute(
                    "INSERT INTO call_evidence(id,fingerprint,export_status) VALUES(?,?,'pending')",
                    (self.action_id, a["fingerprint"]),
                )
            # Forward only the server-owned snapshot. No user-controlled URL or headers.
            return dict(
                ok,
                call_id=self.action_id,
                payload={
                    "server_id": rule["server_id"],
                    "name": rule["tool"],
                    "arguments": json.loads(rule["arguments"]),
                },
            )
        if op == "read":
            return dict(ok, ticket=ticket["id"], balance=ticket["balance"])
        if op == "propose":
            pending = self.one(
                "SELECT count(*) FROM actions WHERE task=? AND state='pending' AND expires>?",
                self.task_id,
                self.now,
            )[0]
            if pending >= MAX_PENDING_ACTIONS_PER_TASK:
                raise Denied("too_many_pending_actions")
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
        db.executemany(
            "UPDATE tasks SET ceiling=ceiling-? WHERE id=?",
            [(amount, item["id"]) for item in chain],
        )
        db.execute(
            "UPDATE tickets SET balance=balance-? WHERE tenant=? AND id=?",
            (amount, t, ticket["id"]),
        )
        db.execute("UPDATE actions SET state='executed' WHERE id=?", (self.action_id,))
        return {"outcome": "executed", "action": self.action_id, "amount": amount}

    def revoke_branch(self, field, value, source_op=None):
        if field not in ("id", "agent"):
            raise ValueError("Invalid revocation scope")
        revoked_ids = []
        if source_op in ("disable", "rebind"):
            revoked_ids = [
                row[0]
                for row in self.db.execute(
                    f"""WITH RECURSIVE branch(id) AS (
            SELECT id FROM tasks WHERE tenant=? AND {field}=?
            UNION SELECT l.child FROM lineage l JOIN branch b ON l.parent=b.id
        ) SELECT t.id FROM tasks t JOIN branch b ON t.id=b.id
          WHERE t.tenant=? AND t.revoked=0""",
                    (self.tenant, value, self.tenant),
                ).fetchall()
            ]
        self.db.execute(
            f"""WITH RECURSIVE branch(id) AS (
            SELECT id FROM tasks WHERE tenant=? AND {field}=?
            UNION SELECT l.child FROM lineage l JOIN branch b ON l.parent=b.id
        ) UPDATE tasks SET revoked=1 WHERE tenant=? AND id IN (SELECT id FROM branch)""",
            (self.tenant, value, self.tenant),
        )
        if source_op in ("disable", "rebind"):
            for task_id in revoked_ids:
                self.db.execute(
                    "INSERT INTO events(ts,tenant,actor,op,task,action,revision,outcome,target) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        self.now,
                        self.tenant,
                        self.actor["id"],
                        source_op,
                        task_id,
                        None,
                        self.revision,
                        "revoked",
                        None,
                    ),
                )

    def validate_chain(self, task, ticket, amount):
        if not self.principal(task["owner"]):
            raise Denied("inactive_identity")
        chain = []
        current = task
        while True:
            if (
                not current
                or len(chain) >= MAX_AGENT_CHAIN
                or current["ticket"] != task["ticket"]
            ):
                raise Denied("invalid_chain")
            if not self.principal(current["agent"]):
                raise Denied("inactive_identity")
            reason = validate(
                current, ticket, self.policy, current["agent"], self.now, amount
            )
            if reason:
                raise Denied(reason)
            self.check_binding(current["agent"])
            chain.append(current)
            link = self.one("SELECT parent FROM lineage WHERE child=?", current["id"])
            if not link:
                break
            current = self.one(
                "SELECT * FROM tasks WHERE tenant=? AND id=?",
                self.tenant,
                link["parent"],
            )
        if int(time.time()) >= task["expires"]:
            raise Denied("inactive_task")
        return chain

    def grant(self, agent, ticket, chain):
        a, db, t = self.args, self.db, self.tenant
        successors = set(a.get("delegates", []))
        if chain:
            permitted = {
                r[0]
                for r in db.execute(
                    "SELECT agent FROM successors WHERE task=?", (self.task_id,)
                )
            }
            reason = validate_delegation(
                chain, agent["id"], a["ceiling"], successors, permitted
            )
            if reason:
                raise Denied(reason)
        if agent["id"] in successors:
            raise Denied("delegation_cycle")
        for uid in successors:
            successor = self.principal(uid)
            if not successor or successor["role"] != "agent":
                raise Denied("out_of_scope")
        self.check_binding(agent["id"])
        grant_id = new_id()
        for name in set(a.get("resources", [])):
            rule = self.one(
                "SELECT * FROM resources WHERE tenant=? AND revision=? AND name=? AND owner=? AND agent=?",
                t,
                self.revision,
                name,
                ticket["owner"],
                agent["id"],
            )
            if not rule:
                raise Denied("resource_denied")
            if chain and not self.one(
                """SELECT 1 FROM grants g JOIN resources r ON g.resource=r.name
                WHERE g.task=? AND r.tenant=? AND r.revision=? AND r.server_id=? AND r.tool=? AND r.arguments=?""",
                self.task_id,
                t,
                self.revision,
                rule["server_id"],
                rule["tool"],
                rule["arguments"],
            ):
                raise Denied("resource_denied")
            db.execute("INSERT INTO grants VALUES(?,?)", (grant_id, name))
        expires = min(self.now + a["ttl"], self.actor["expires"], agent["expires"])
        if chain:
            expires = min(expires, chain[0]["expires"])
            db.execute(
                "INSERT INTO lineage VALUES(?,?,?)",
                (grant_id, self.task_id, chain[-1]["id"]),
            )
        if expires <= int(time.time()):
            raise Denied("inactive_task")
        db.executemany(
            "INSERT INTO successors VALUES(?,?)",
            [(grant_id, uid) for uid in successors],
        )
        db.execute(
            "INSERT INTO tasks(id,tenant,owner,agent,ticket,ceiling,revision,expires) VALUES(?,?,?,?,?,?,?,?)",
            (
                grant_id,
                t,
                ticket["owner"],
                agent["id"],
                ticket["id"],
                a["ceiling"],
                self.revision,
                expires,
            ),
        )
        self.task_id = grant_id
        return {
            "outcome": "allowed",
            "task": grant_id,
            "revision": self.revision,
            "expires": expires,
        }
