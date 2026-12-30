-- Install in the LiteLLM database as the owner of the two source tables.
CREATE SCHEMA IF NOT EXISTS sovereign_l3;
REVOKE ALL ON SCHEMA sovereign_l3 FROM PUBLIC;
CREATE OR REPLACE VIEW sovereign_l3.active_keys WITH (security_barrier=true) AS
 SELECT a.agent_id, k.key_alias,
        encode(sha256(convert_to(k.token, 'UTF8')), 'hex') AS fingerprint
 FROM public."LiteLLM_VerificationToken" k
 JOIN public."LiteLLM_AgentsTable" a ON k.agent_id = a.agent_id
 WHERE a.enabled IS TRUE AND k.blocked IS NOT TRUE
   AND k.expires > (statement_timestamp() AT TIME ZONE 'UTC')
   AND k.key_alias IS NOT NULL;
REVOKE ALL ON sovereign_l3.active_keys FROM PUBLIC;
GRANT USAGE ON SCHEMA sovereign_l3 TO l3_reader;
GRANT SELECT ON sovereign_l3.active_keys TO l3_reader;

-- Caller-controlled session IDs alone cannot prove the source of a call.
CREATE OR REPLACE VIEW sovereign_l3.mcp_evidence WITH (security_barrier=true) AS
 SELECT session_id AS trace_id,
        encode(sha256(convert_to(api_key, 'UTF8')), 'hex') AS fingerprint,
        CASE WHEN status IN ('success','failure') THEN status ELSE 'unknown' END AS status
 FROM public."LiteLLM_SpendLogs"
 WHERE call_type='call_mcp_tool' AND session_id ~ '^[0-9a-f]{32}$';
REVOKE ALL ON sovereign_l3.mcp_evidence FROM PUBLIC;
GRANT SELECT ON sovereign_l3.mcp_evidence TO l3_reader;
