-- Run through the local PostgreSQL operator socket, never the model-facing gateway.
SELECT pg_advisory_lock(731905);
SELECT 'CREATE DATABASE sovereign_eval' WHERE NOT EXISTS (
    SELECT FROM pg_database WHERE datname = 'sovereign_eval'
)
\gexec
REVOKE ALL ON DATABASE sovereign_eval FROM PUBLIC;
\connect sovereign_eval
CREATE TABLE IF NOT EXISTS public.runs (
    id text PRIMARY KEY,
    profile text NOT NULL,
    project text NOT NULL,
    finished_at timestamptz NOT NULL,
    report jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS runs_history ON public.runs (project, profile, finished_at DESC);
