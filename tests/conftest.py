import os
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

import pytest

from app.audit import AuditStore


@pytest.fixture(params=["sqlite", "postgresql"])
def store_factory(request, tmp_path, monkeypatch):
    db_path = tmp_path / "audit.sqlite"
    if request.param == "sqlite":
        monkeypatch.delenv("ETHNOMED_AUDIT_DATABASE_URL", raising=False)
        monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(db_path))
        yield AuditStore.from_env
        return

    url = os.getenv("ETHNOMED_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires an isolated PostgreSQL test database")
    import psycopg
    from psycopg import sql

    schema = f"audit_test_{uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            parsed = urlsplit(url)
            options = dict(parse_qsl(parsed.query, keep_blank_values=True))
            options["options"] = f"{options.get('options', '')} -c search_path={schema}".strip()
            scoped_dsn = parsed._replace(query=urlencode(options, quote_via=quote)).geturl()
            monkeypatch.setenv("ETHNOMED_AUDIT_DB", str(db_path))
            yield lambda: AuditStore(database_url=scoped_dsn)
            assert not db_path.exists()
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
