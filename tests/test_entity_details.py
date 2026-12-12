"""Structured detail export: provenance, missing fields and bounded source selection."""
import json,sqlite3
import pytest
from app.profile_bundle import build,install
from app.graph_bundle import file_hash


def test_profile_export_preserves_source_and_omits_unimported_text(tmp_path):
    from scripts.synthetic_demo import generate
    root=tmp_path/'fixtures';generate(root);source=root/'v1/source.sqlite'
    with sqlite3.connect(source) as db:
        db.execute('ALTER TABLE herbs ADD COLUMN habitat TEXT')
        db.execute('ALTER TABLE herbs ADD COLUMN dosage TEXT')
        db.execute('ALTER TABLE herbs ADD COLUMN literature TEXT')
        db.execute("UPDATE herbs SET habitat='合成生境',dosage='EXCLUDED DOSAGE',literature='EXCLUDED LONG TEXT' WHERE herb_id='H0000001'")
        db.execute('ALTER TABLE compounds ADD COLUMN pubchem_cid TEXT')
        db.execute("UPDATE compounds SET pubchem_cid='synthetic-cid' WHERE compound_id='C0000001'")
    digest=file_hash(source)
    manifest=build(source,tmp_path/'profiles',synthetic=True)
    rows=[json.loads(s) for s in (tmp_path/'profiles/profiles.jsonl').read_text(encoding='utf-8').splitlines()]
    assert file_hash(source)==digest==manifest['source_sha256']
    assert manifest['file']['count']==5 and manifest['core_release_id']=='core-'+digest[:24]
    herb=json.loads(rows[0]['fields_json'])
    assert herb['habitat']=='合成生境' and 'dosage' not in herb and 'literature' not in herb
    assert 'pinyin' not in herb
    compound=next(json.loads(r['fields_json']) for r in rows if r['id']=='C0000001')
    assert compound['pubchem_cid']=='synthetic-cid'
    assert all(r['source_sha256']==digest for r in rows)
    with pytest.raises(ValueError,match='configured source'):build(source,tmp_path/'not-private')
    (tmp_path/'profiles/profiles.jsonl').write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='Invalid profile bundle'):install(tmp_path/'profiles')
