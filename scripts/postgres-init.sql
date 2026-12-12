-- The application audit schema is created by app.audit.AuditStore.
-- Langfuse uses a separate database in the same local PostgreSQL instance.
SELECT 'CREATE DATABASE langfuse OWNER ethnomed'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'langfuse')\gexec
