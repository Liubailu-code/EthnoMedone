"""Build a compact independent snapshot. Source databases are opened read-only."""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = Path(os.environ.get("ETHNOMED_SOURCE", "data/source/tcmdb.sqlite"))
HERBS = ["黄芩", "黄连", "甘草", "金银花", "连翘", "丹参", "苦参", "鱼腥草", "马齿苋", "蒲公英"]
SCHEMA = """
CREATE TABLE herbs(id TEXT PRIMARY KEY,name TEXT,latin_name TEXT,description TEXT,compound_count INTEGER);
CREATE TABLE compounds(id TEXT PRIMARY KEY,name TEXT,inchikey TEXT,sources TEXT,identity_level TEXT);
CREATE TABLE herb_compound(herb_id TEXT REFERENCES herbs(id),compound_id TEXT REFERENCES compounds(id),
    sources TEXT,matched_latin TEXT,via_synonym INTEGER,PRIMARY KEY(herb_id,compound_id));
CREATE TABLE targets(id TEXT PRIMARY KEY,name TEXT,gene_symbol TEXT,uniprot_id TEXT,identity_level TEXT);
CREATE TABLE compound_target(compound_id TEXT REFERENCES compounds(id),target_id TEXT REFERENCES targets(id),
    source TEXT,activity_type TEXT,activity_relation TEXT,activity_value REAL,activity_unit TEXT,reference TEXT);
CREATE INDEX ct_compound ON compound_target(compound_id);
CREATE TABLE provenance(id TEXT PRIMARY KEY,herb_id TEXT,compound_id TEXT,source TEXT,source_comp_id TEXT,
    source_path TEXT,source_sha256 TEXT,csv_record INTEGER,query_name TEXT,matched_name TEXT,matching TEXT,reference TEXT);
CREATE INDEX provenance_pair ON provenance(herb_id,compound_id);
CREATE TABLE documents(id TEXT PRIMARY KEY,title TEXT,text TEXT,source TEXT,entity_id TEXT,source_locator TEXT,identity_level TEXT);
CREATE INDEX documents_entity ON documents(entity_id);
CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
"""
METHODS = [
    ("method:identity", "InChIKey 与身份匹配等级", "InChIKey 用于化学实体对齐。A/B/C 表示实体匹配主键强弱：A 通常来自 InChIKey 或 UniProt，B 来自 PubChem CID、CAS 或基因名，C 为名称等兜底。当前保留的药材—成分关系来自完整 InChIKey 精确唯一匹配。实体匹配等级不是实验、药效或临床证据等级，不能据此推断安全性或疗效。", "project-method", "", "README.md", "not_applicable"),
    ("method:scope", "数据范围与来源", "当前快照保留药材身份、成分、成分靶点和查询来源定位。未命中不代表不存在；多个数据库可能引用同一原始文献，不能当成独立实验。来源定位是查询记录，不是原版书页认证。未复制书籍全文和个人诊疗资料。", "project-method", "", "README.md", "not_applicable"),
]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build(source: Path, output: Path) -> dict:
    source = source.resolve(strict=True)
    ledger = source.with_name("relation_sources.sqlite")
    if not ledger.exists():
        raise ValueError("The configured source relation_sources.sqlite is required")
    if output.exists():
        raise FileExistsError(f"Refusing to overwrite {output}; choose a new --output")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".building.sqlite")
    if temporary.exists():
        raise FileExistsError(f"Unfinished build {temporary}; inspect it or choose a new output")
    db = sqlite3.connect(temporary, uri=True)
    try:
        db.executescript(SCHEMA)
        db.execute("ATTACH DATABASE ? AS src", (source.as_uri() + "?mode=ro",))
        placeholders = ",".join("?" for _ in HERBS)
        rows = db.execute(f"SELECT herb_id,cn_name,latin_name FROM src.herbs WHERE cn_name IN ({placeholders}) ORDER BY herb_id", HERBS).fetchall()
        found_names = [r[1] for r in rows]
        missing = sorted(set(HERBS) - set(found_names))
        if missing or len(found_names) != len(set(found_names)):
            raise ValueError(f"Resolve seed identity explicitly before export; missing={missing}; candidates={rows}")
        for herb_id, name, latin in rows:
            count = db.execute("SELECT count(*) FROM src.herb_compound WHERE herb_id=?", (herb_id,)).fetchone()[0]
            db.execute("INSERT INTO herbs VALUES (?,?,?,?,?)", (herb_id, name, latin, f"当前修复快照收录 {count} 条药材—成分来源关系。", count))
        db.execute("""INSERT INTO compounds SELECT compound_id,
            CASE WHEN preferred_name IS NULL OR preferred_name IN ('','n.a.','NA') THEN compound_id ELSE preferred_name END,
            inchikey,source_dbs,evidence_level FROM src.compounds WHERE compound_id IN
            (SELECT compound_id FROM src.herb_compound WHERE herb_id IN (SELECT id FROM herbs))""")
        db.execute("INSERT INTO herb_compound SELECT herb_id,compound_id,source_dbs,matched_latin,via_synonym FROM src.herb_compound WHERE herb_id IN (SELECT id FROM herbs)")
        db.execute("""INSERT INTO compound_target SELECT compound_id,target_id,source_db,activity_type,
            activity_relation,activity_value,activity_unit,reference FROM src.compound_target
            WHERE compound_id IN (SELECT id FROM compounds)""")
        db.execute("""INSERT INTO targets SELECT target_id,preferred_name,gene_symbol,uniprot_id,evidence_level
            FROM src.targets WHERE target_id IN (SELECT target_id FROM compound_target)""")
        source_catalog = [dict(zip([d[0] for d in cursor.description], row)) for cursor in [db.execute("SELECT * FROM src.sources")] for row in cursor.fetchall()]
        pairs = set(db.execute("SELECT herb_id,compound_id FROM herb_compound"))
        source_db = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)
        source_db.row_factory = sqlite3.Row
        seen = set()
        source_counts = {}
        try:
            # One sequential ledger scan avoids per-pair queries into the 1.55 GB ledger.
            for row in source_db.execute("""SELECT r.*,f.path,f.sha256 FROM records r
                JOIN files f ON f.id=r.file_id WHERE r.status='accepted' ORDER BY r.file_id,r.csv_record"""):
                if (row["herb_id"], row["compound_id"]) not in pairs:
                    continue
                key = (row["herb_id"], row["compound_id"], row["source"])
                if key in seen:
                    continue
                seen.add(key)
                identifier = f"p:{row['file_id']}:{row['csv_record']}"
                db.execute("INSERT INTO provenance VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (identifier, *key[:2], row["source"], row["source_comp_id"], row["path"], row["sha256"], row["csv_record"], row["query_name"], row["matched_name"], row["matching"], row["reference"]))
                source_counts[row["source"]] = source_counts.get(row["source"], 0) + 1
        finally:
            source_db.close()
        for herb_id, name, latin in rows:
            count = db.execute("SELECT compound_count FROM herbs WHERE id=?", (herb_id,)).fetchone()[0]
            db.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", ("herb:" + herb_id, f"{name}的快照概览", f"{name}（{latin}），ID {herb_id}，在当前快照有 {count} 条药材—成分关系。该数量描述收录范围，不是药效结论。", "configured-source", herb_id, "snapshot:herbs;id=" + herb_id, "not_applicable"))
        relation_rows = db.execute("""SELECT h.id,h.name,c.id,c.name,c.identity_level,hc.sources,hc.matched_latin
            FROM herb_compound hc JOIN herbs h ON h.id=hc.herb_id JOIN compounds c ON c.id=hc.compound_id ORDER BY h.id,c.id""").fetchall()
        for hid, hname, cid, cname, identity, sources, matched in relation_rows:
            p = db.execute("SELECT source_path,source_sha256,csv_record FROM provenance WHERE herb_id=? AND compound_id=? ORDER BY source,id LIMIT 1", (hid, cid)).fetchone()
            if p is None:
                raise ValueError("Missing provenance: " + hid + ":" + cid)
            locator = f"{p[0]}#csv_record={p[2]};sha256={p[1]}"
            text = f"{hname}（{hid}）与成分 {cname}（{cid}）的来源关系；来源：{sources}；匹配拉丁名：{matched}；成分实体匹配等级：{identity}。关系来自当前药材ID空间的完整InChIKey唯一匹配，不代表临床验证。"
            db.execute("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", (f"hc:{hid}:{cid}", f"{hname} — {cname}", text, sources, hid, locator, identity))
        db.executemany("INSERT INTO documents VALUES (?,?,?,?,?,?,?)", METHODS)
        metadata = {"version": "ethnomedone-subset-v1", "source_version": "configured-source-v1", "seed_herbs": HERBS,
            "built_at": datetime.now(timezone.utc).isoformat(), "data_kind": "private-research-subset",
            "source_sha256": sha256(source), "ledger_sha256": sha256(ledger),
            "provenance_policy": "first accepted query record per herb-compound-source; original ledger retained outside project"}
        db.executemany("INSERT INTO metadata VALUES (?,?)", [(k, json.dumps(v, ensure_ascii=False)) for k, v in metadata.items()])
        db.commit()
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_errors = db.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign_errors:
            raise ValueError(f"Integrity failed: {integrity}; foreign_keys={foreign_errors[:5]}")
        counts = {t: db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("herbs", "compounds", "targets", "herb_compound", "compound_target", "provenance", "documents")}
        intersection = db.execute("""SELECT count(*) FROM herb_compound a JOIN herb_compound b USING(compound_id)
            WHERE a.herb_id=(SELECT id FROM herbs WHERE name='黄芩') AND b.herb_id=(SELECT id FROM herbs WHERE name='黄连')""").fetchone()[0]
        if intersection != 17:
            raise ValueError(f"Unexpected configured-source intersection {intersection}")
        db.execute("DETACH DATABASE src")
    finally:
        db.close()
    temporary.replace(output)
    manifest = {**metadata, "database": output.name, "bytes": output.stat().st_size, "sha256": sha256(output), "source_bytes": source.stat().st_size,
        "counts": counts, "provenance_source_counts": source_counts, "checks": {"integrity": integrity, "foreign_key_errors": len(foreign_errors), "huangqin_huanglian_common": intersection},
        "omitted": ["book full text", "clinical herb fields", "raw databases", "training models", "derived herb_target", "historical backups"],
        "limitations": ["local research subset; no blanket redistribution permission", "query CSV provenance is not original experimental certification", "identity confidence is not efficacy evidence"]}
    (output.parent / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (output.parent / "sources.json").write_text(json.dumps(source_catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--output", type=Path, default=ROOT / "data/ethnomedone.sqlite")
    args = parser.parse_args()
    print(json.dumps(build(args.source, args.output), ensure_ascii=False, indent=2))
