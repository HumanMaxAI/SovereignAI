"""Read the narrow LiteLLM registration view without sharing gateway credentials."""


class RegistryUnavailable(Exception):
    pass


class Registry:
    def __init__(self, dsn):
        self.dsn = dsn

    def lookup(self, agent, alias):
        import psycopg

        try:
            with psycopg.connect(
                self.dsn,
                connect_timeout=2,
                options="-c statement_timeout=1500 -c default_transaction_read_only=on",
            ) as conn:
                rows = conn.execute(
                    "SELECT fingerprint FROM sovereign_l3.active_keys WHERE agent_id=%s AND key_alias=%s LIMIT 2",
                    (agent, alias),
                ).fetchall()
        except (psycopg.Error, ValueError):
            raise RegistryUnavailable from None
        return rows[0][0] if len(rows) == 1 else None

    def evidence(self, ids):
        import psycopg

        try:
            with psycopg.connect(
                self.dsn,
                connect_timeout=2,
                options="-c statement_timeout=2000 -c default_transaction_read_only=on",
            ) as conn:
                return dict(
                    conn.execute(
                        """SELECT e.trace_id, CASE WHEN count(*)=1 THEN min(e.status) ELSE 'ambiguous' END
                    FROM sovereign_l3.mcp_evidence e JOIN unnest(%s::text[],%s::text[]) AS wanted(id,fp)
                    ON e.trace_id=wanted.id AND e.fingerprint=wanted.fp
                    GROUP BY e.trace_id""",
                        (list(ids), list(ids.values())),
                    ).fetchall()
                )
        except (psycopg.Error, ValueError):
            raise RegistryUnavailable from None
