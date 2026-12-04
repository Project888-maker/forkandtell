"""The Postgres side of storage: where the database is, its schema as numbered migrations, and what is kept in it.

A project is one row (its small, whole-document parts as JSON) plus one row per step of its conversation, so
a long build adds rows instead of rewriting everything it ever said. Connected services have a table of their
own, with their secrets already encrypted by the time they get here.

Every table has an `owner`. There are no accounts yet, so it is always "workspace"; it is there so that
accounts can be added later without rewriting what is stored.
"""
from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger("forkandtell")
OWNER = "workspace"

# Where the database's address may be found, best first. A host's database integration sets several: the plain
# names are the pooled address (many short connections, which is what a serverless function makes); the ones
# marked UNPOOLED or NON_POOLING are for long-lived servers and are never used here.
SOURCES = ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_PRISMA_URL")


class StorageError(Exception):
    """Nothing can be kept or read right now. The message is plain enough to show."""


def source() -> str:
    """The name of the environment variable the database's address comes from, or ""."""
    return next((name for name in SOURCES if os.getenv(name, "").strip()), "")


def url() -> str:
    return os.getenv(source(), "").strip() if source() else ""


# The schema, as steps that are applied once each, in order, and never edited afterwards: a change is a new step.
MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "projects and settings", """
        CREATE TABLE IF NOT EXISTS ft_projects (id text PRIMARY KEY, updated bigint NOT NULL DEFAULT 0, doc jsonb NOT NULL);
        CREATE TABLE IF NOT EXISTS ft_settings (name text PRIMARY KEY, doc jsonb NOT NULL);
    """),
    (2, "a conversation is kept step by step", """
        CREATE TABLE ft_steps (
            project_id text NOT NULL REFERENCES ft_projects(id) ON DELETE CASCADE,
            n integer NOT NULL,                 -- its place in the conversation, from 0
            at bigint NOT NULL DEFAULT 0,
            role text NOT NULL,                 -- user, assistant (with its tool calls) or tool (a result)
            body jsonb NOT NULL,                -- the message as the model is sent it
            PRIMARY KEY (project_id, n));
        INSERT INTO ft_steps (project_id, n, at, role, body)
            SELECT p.id, e.ord - 1, p.updated, COALESCE(e.val->>'role', 'user'), e.val
            FROM ft_projects p, jsonb_array_elements(p.doc->'chat') WITH ORDINALITY AS e(val, ord)
            WHERE jsonb_typeof(p.doc->'chat') = 'array';
        UPDATE ft_projects SET doc = doc - 'chat' WHERE doc ? 'chat';
    """),
    (3, "what the lists need, beside the document", """
        ALTER TABLE ft_projects
            ADD COLUMN owner text NOT NULL DEFAULT 'workspace',
            ADD COLUMN kind text NOT NULL DEFAULT 'page',
            ADD COLUMN published boolean NOT NULL DEFAULT false,
            ADD COLUMN fork_of text,
            ADD COLUMN summary jsonb;
        UPDATE ft_projects SET kind = COALESCE(doc->>'kind', 'page'),
                               published = COALESCE((doc->>'published')::boolean, false),
                               fork_of = NULLIF(doc->>'fork_of', '');
        CREATE INDEX ft_projects_recent ON ft_projects (owner, updated DESC);
        CREATE INDEX ft_projects_published ON ft_projects (updated DESC) WHERE published;
        CREATE INDEX ft_projects_forks ON ft_projects (fork_of) WHERE fork_of IS NOT NULL;
    """),
    (4, "connected services", """
        CREATE TABLE ft_connectors (
            owner text NOT NULL DEFAULT 'workspace',
            key text NOT NULL,
            sealed jsonb NOT NULL,              -- {variable: its value, encrypted}
            label text NOT NULL DEFAULT '',
            at bigint NOT NULL DEFAULT 0,
            PRIMARY KEY (owner, key));
        INSERT INTO ft_connectors (owner, key, sealed, label, at)
            SELECT 'workspace', c.key, COALESCE(c.value->'values', '{}'::jsonb), COALESCE(c.value->>'label', ''),
                   COALESCE((c.value->>'at')::bigint, 0)
            FROM ft_settings s, jsonb_each(s.doc->'connectors') AS c
            WHERE s.name = 'workspace' AND jsonb_typeof(s.doc->'connectors') = 'object';
        UPDATE ft_settings SET doc = doc - 'connectors' WHERE doc ? 'connectors';
    """),
]

_migrated: set[str] = set()


def reset() -> None:
    """Forget that the schema was checked (for tests that start from an empty database)."""
    _migrated.clear()


def migrate(conn) -> list[int]:
    """Apply the migrations this database has not had yet. Returns their numbers."""
    conn.execute("CREATE TABLE IF NOT EXISTS ft_migrations "
                 "(version integer PRIMARY KEY, name text NOT NULL, applied timestamptz NOT NULL DEFAULT now())")
    applied = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(815001)")   # two servers starting together take turns
        done = {row[0] for row in conn.execute("SELECT version FROM ft_migrations").fetchall()}
        waiting = [version for version, _, _ in MIGRATIONS if version not in done]
        if waiting and os.getenv("VERCEL_ENV", "production") != "production" and not os.getenv("MIGRATE_ANYWHERE"):
            # A preview deployment usually shares the live site's database. It must not change that database's
            # shape under the live site: the change is made when the code that expects it goes live.
            raise StorageError(f"This preview needs a newer database (migration {waiting[0]}) than the one it shares with the "
                               "live site, and will not change it. It is applied when this version goes live.")
        for version, name, sql in MIGRATIONS:
            if version not in done:
                conn.execute(sql)
                conn.execute("INSERT INTO ft_migrations (version, name) VALUES (%s, %s)", (version, name))
                applied.append(version)
    if applied:
        logger.info("database schema brought to version %s (applied %s)", MIGRATIONS[-1][0], applied)
    return applied


def connect():
    """A connection to the database, with its schema up to date. Raises StorageError when there is none to be had."""
    import psycopg

    where = url()
    if not where:
        raise StorageError("No database is connected, so nothing can be kept. Connect a Postgres database to the "
                           "project (it sets DATABASE_URL) and redeploy.")
    try:
        # prepare_threshold=None: a pooled address hands each statement to whichever server connection is free,
        # so nothing may be prepared on one and expected on another.
        conn = psycopg.connect(where, autocommit=True, connect_timeout=10, prepare_threshold=None)
        if where not in _migrated:
            migrate(conn)
            _migrated.add(where)
        return conn
    except StorageError:
        conn.close()
        raise
    except psycopg.Error as exc:
        logger.error("the database (%s) could not be used: %s", source(), str(exc)[:300])
        raise StorageError("The database cannot be reached right now, so nothing can be kept or opened. "
                           "Try again in a moment.") from exc


def health() -> dict:
    """Whether the database answers, and its schema version: nothing secret."""
    if not url():
        return {"db": "none"}
    try:
        with connect() as conn:
            version = conn.execute("SELECT COALESCE(max(version), 0) FROM ft_migrations").fetchone()[0]
        return {"db": "up", "schema": version, "source": source()}
    except StorageError:
        return {"db": "down", "source": source()}


# ---------------------------------------------------------------- projects

def _jsonb(value):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def load(project_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT doc, kind FROM ft_projects WHERE id = %s", (project_id,)).fetchone()
        if not row:
            return None
        project = row[0]
        if row[1] == "app":
            project["chat"] = [r[0] for r in conn.execute(
                "SELECT body FROM ft_steps WHERE project_id = %s ORDER BY n", (project_id,)).fetchall()]
    return project


def save(project: dict, summary: dict) -> None:
    """Keep a project: its document, what the lists show of it, and any steps of its conversation not yet kept."""
    chat = project.get("chat") if project.get("kind") == "app" else None
    doc = {k: v for k, v in project.items() if k != "chat" and not k.startswith("_")}
    now = int(project.get("updated") or time.time())
    with connect() as conn, conn.transaction():
        conn.execute(
            "INSERT INTO ft_projects (id, updated, doc, owner, kind, published, fork_of, summary) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET updated = EXCLUDED.updated, doc = EXCLUDED.doc, kind = EXCLUDED.kind, "
            "published = EXCLUDED.published, fork_of = EXCLUDED.fork_of, summary = EXCLUDED.summary",
            (project["id"], now, _jsonb(doc), OWNER, project.get("kind") or "page", bool(project.get("published")),
             project.get("fork_of") or None, _jsonb(summary)))
        if chat:
            kept = conn.execute("SELECT count(*) FROM ft_steps WHERE project_id = %s", (project["id"],)).fetchone()[0]
            for n in range(kept, len(chat)):   # a conversation only grows: what is already kept is never rewritten
                conn.execute("INSERT INTO ft_steps (project_id, n, at, role, body) VALUES (%s, %s, %s, %s, %s) "
                             "ON CONFLICT (project_id, n) DO NOTHING",
                             (project["id"], n, now, str(chat[n].get("role") or "user"), _jsonb(chat[n])))


def delete(project_id: str) -> bool:
    with connect() as conn:
        return conn.execute("DELETE FROM ft_projects WHERE id = %s RETURNING id", (project_id,)).fetchone() is not None


def summaries(summarise, published_only: bool = False) -> list[dict]:
    """What the lists show, newest first, without opening every project. A project kept before summaries
    were (its summary is empty) is opened once, summarised with `summarise`, and remembered."""
    out = []
    with connect() as conn:
        rows = conn.execute("SELECT id, summary FROM ft_projects WHERE owner = %s" + (" AND published" if published_only else "")
                            + " ORDER BY updated DESC", (OWNER,)).fetchall()
    for project_id, summary in rows:
        if summary is None:
            project = load(project_id)
            if not project:
                continue
            summary = summarise(project)
            with connect() as conn:
                conn.execute("UPDATE ft_projects SET summary = %s WHERE id = %s", (_jsonb(summary), project_id))
        out.append(summary)
    return out


# ---------------------------------------------------------------- connected services

def connectors() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT key, sealed, label, at FROM ft_connectors WHERE owner = %s", (OWNER,)).fetchall()
    return {key: {"values": sealed, "label": label, "at": at} for key, sealed, label, at in rows}


def set_connector(key: str, entry: dict | None) -> None:
    with connect() as conn:
        if entry is None:
            conn.execute("DELETE FROM ft_connectors WHERE owner = %s AND key = %s", (OWNER, key))
        else:
            conn.execute("INSERT INTO ft_connectors (owner, key, sealed, label, at) VALUES (%s, %s, %s, %s, %s) "
                         "ON CONFLICT (owner, key) DO UPDATE SET sealed = EXCLUDED.sealed, label = EXCLUDED.label, at = EXCLUDED.at",
                         (OWNER, key, _jsonb(entry.get("values") or {}), entry.get("label") or "", int(entry.get("at") or time.time())))
