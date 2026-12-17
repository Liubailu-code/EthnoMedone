"""Fixed, parameterized queries; no model supplied SQL or file paths."""
import json
import sqlite3
from contextlib import contextmanager

from app.config import database_path


@contextmanager
def connect():
    path = database_path()
    if not path.exists():
        raise FileNotFoundError("请先运行 scripts/extract_snapshot.py 生成独立快照。")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    try:
        yield db
    finally:
        db.close()


def records(sql: str, parameters=()) -> list[dict]:
    with connect() as db:
        return [dict(row) for row in db.execute(sql, parameters)]


def _metadata(db) -> dict:
    metadata = {}
    for row in db.execute("SELECT key,value FROM metadata"):
        try:
            metadata[row["key"]] = json.loads(row["value"])
        except (ValueError, TypeError):
            metadata[row["key"]] = row["value"]
    # Existing demos embedded the disclosure in the enum. Normalize on read
    # without rewriting a user's historical snapshot.
    kind = metadata.setdefault("data_kind", "historical-subset")
    if isinstance(kind, str) and kind.partition(":")[0].strip().casefold() == "synthetic":
        metadata["data_kind"] = "synthetic"
        if ":" in kind:
            metadata.setdefault("data_notice", kind.partition(":")[2].strip())
    return metadata


def snapshot_kind() -> str | None:
    if not database_path().exists():
        return None
    with connect() as db:
        return _metadata(db)["data_kind"]


def stats() -> dict:
    tables = ("herbs", "compounds", "targets", "herb_compound", "compound_target", "documents")
    with connect() as db:
        counts = {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in tables}
        metadata = _metadata(db)
    return {"version": "ethnomedone-0.1.0", "counts": counts, "snapshot": metadata}


def search(query: str, limit: int = 8) -> dict:
    # Escape LIKE wildcards; SQL operators in names have no special meaning.
    pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    where = "name LIKE ? ESCAPE '\\' OR latin_name LIKE ? ESCAPE '\\' OR id = ?"
    params = (pattern, pattern, query)
    rows = records("SELECT *, 'herb' AS kind FROM herbs WHERE " + where + " ORDER BY name LIMIT ?", (*params, limit))
    total = records("SELECT count(*) AS n FROM herbs WHERE " + where, params)[0]["n"]
    return {"items": rows, "total": total}


def all_herbs() -> list[dict]:
    return records("SELECT * FROM herbs ORDER BY length(name) DESC,id")


def herb(herb_id: str, limit: int = 100) -> dict | None:
    rows = records("SELECT * FROM herbs WHERE id=?", (herb_id,))
    if not rows:
        return None
    rows[0]["compounds"] = records("""SELECT c.*, hc.sources AS relation_sources FROM herb_compound hc
        JOIN compounds c ON c.id=hc.compound_id WHERE hc.herb_id=? ORDER BY c.id LIMIT ?""", (herb_id, limit))
    return rows[0]


def evidence(evidence_id: str) -> dict | None:
    if evidence_id.startswith("ct:"):
        parts = evidence_id.split(":")
        if len(parts) != 2 or not parts[1].isdigit():
            return None
        rows = records("SELECT rowid AS record_id,* FROM compound_target WHERE rowid=?", (int(parts[1]),))
        return target_document(rows[0]) if rows else None
    rows = records("SELECT * FROM documents WHERE id=?", (evidence_id,))
    return rows[0] if rows else None


def compound_evidence(herb_id: str, limit: int = 6) -> list[dict]:
    return records("SELECT * FROM documents WHERE entity_id=? AND id LIKE 'hc:%' ORDER BY id LIMIT ?", (herb_id, limit))


def compare(first: str, second: str, limit: int = 20) -> dict:
    base = """FROM herb_compound a JOIN herb_compound b ON a.compound_id=b.compound_id
              JOIN compounds c ON c.id=a.compound_id WHERE a.herb_id=? AND b.herb_id=?"""
    params = (first, second)
    return {"total": records("SELECT count(*) AS n " + base, params)[0]["n"],
            "items": records("SELECT c.* " + base + " ORDER BY c.id LIMIT ?", (*params, limit))}


def targets_for(herb_id: str, limit: int = 8) -> list[dict]:
    return records("""SELECT ct.rowid AS record_id,t.id,t.name,t.gene_symbol,t.uniprot_id,ct.compound_id,ct.target_id,ct.source,
        ct.activity_type,ct.activity_relation,ct.activity_value,ct.activity_unit,ct.reference
        FROM herb_compound hc JOIN compound_target ct ON hc.compound_id=ct.compound_id
        JOIN targets t ON t.id=ct.target_id WHERE hc.herb_id=?
        ORDER BY ct.compound_id,t.id LIMIT ?""", (herb_id, limit))


def target_document(row: dict) -> dict:
    return {"id": f"ct:{row['record_id']}", "title": f"{row['compound_id']} → {row['target_id']}",
            "text": f"成分 {row['compound_id']} 与靶点 {row['target_id']} 的来源关联：{row['source']}；"
                    f"活性字段 {row['activity_type']} {row['activity_relation']} {row['activity_value']} {row['activity_unit']}；引用 {row['reference']}。",
            "source": row["source"], "entity_id": row["compound_id"],
            "source_locator": f"snapshot:compound_target;rowid={row['record_id']}", "identity_level": "not_assigned"}
