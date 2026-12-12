"""Deterministic two-version synthetic graph fixtures. No upstream disk or API key required."""
import argparse,json,sqlite3,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.graph_bundle import build_bundle
from app.evidence_bundle import build as build_evidence
from app.identity_bundle import build as build_identity


def generate(output, *, fixture_tag=None):
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    versions=[]
    for version in (1,2):
        folder=output/f'v{version}';folder.mkdir();source=folder/'source.sqlite';ledger=folder/'ledger.sqlite'
        with sqlite3.connect(source) as db:
            db.executescript('''
            CREATE TABLE herbs(herb_id TEXT PRIMARY KEY,cn_name,latin_name,pinyin,family,family_cn,herb_key);
            CREATE TABLE compounds(compound_id TEXT PRIMARY KEY,preferred_name,inchikey,evidence_level,source_dbs,canonical_smiles,molecular_formula,molecular_weight);
            CREATE TABLE targets(target_id TEXT PRIMARY KEY,preferred_name,gene_symbol,uniprot_id,organism,evidence_level);
            CREATE TABLE herb_compound(herb_id,compound_id,source_dbs,matched_latin,via_synonym,n_sources);
            CREATE TABLE compound_target(compound_id,target_id,source_db,activity_type,activity_relation,activity_value,activity_unit,reference,standard_value_nM,pchembl_value);
            CREATE TABLE sources(source_code,source_name,version,url,license);
            CREATE TABLE herb_synonyms(herb_id,synonym,synonym_type);
            CREATE TABLE compound_identifiers(compound_id,source_db,source_comp_id,inchikey,pubchem_cid,cas_no,name);
            CREATE TABLE target_identifiers(target_id,source_db,source_target_id,uniprot_id,gene_symbol);
            INSERT INTO herbs VALUES('H0000001','合成甲药','Synthetic alpha',NULL,NULL,NULL,'synthetic-alpha');
            INSERT INTO herbs VALUES('H0000002','合成乙药','Synthetic beta',NULL,NULL,NULL,'synthetic-beta');
            INSERT INTO herbs VALUES('H0000003','合成丙药','Synthetic gamma',NULL,NULL,NULL,'synthetic-gamma');
            INSERT INTO compounds VALUES('C0000001','合成成分甲','SYNTHETIC','A','TEST',NULL,NULL,NULL);
            INSERT INTO compounds VALUES('C0000002','合成成分乙','SYNTHETIC2','B','TEST',NULL,NULL,NULL);
            INSERT INTO targets VALUES('T0000001','合成靶点','SYNTHETIC',NULL,'synthetic','C');
            INSERT INTO sources VALUES('TEST','合成来源','fixture',NULL,'Synthetic fixture CC0');
            INSERT INTO herb_compound VALUES('H0000001','C0000001','TEST','Synthetic alpha',0,1);
            INSERT INTO herb_compound VALUES('H0000001','C0000002','TEST','Synthetic alpha',0,1);
            INSERT INTO herb_compound VALUES('H0000002','C0000001','TEST','Synthetic beta',0,1);
            INSERT INTO compound_target VALUES('C0000001','T0000001','TEST','IC50','<',20.0,'nM','synthetic only',20.0,NULL);
            INSERT INTO herb_synonyms VALUES('H0000001','甲药别名','cn_alias');
            INSERT INTO herb_synonyms VALUES('H0000001','同名药','cn_alias');
            INSERT INTO herb_synonyms VALUES('H0000002','同名药','cn_alias');
            INSERT INTO compound_identifiers VALUES('C0000001','TEST_A','X1',NULL,NULL,NULL,'synthetic');
            INSERT INTO compound_identifiers VALUES('C0000002','TEST_B','X1',NULL,NULL,NULL,'synthetic');
            INSERT INTO target_identifiers VALUES('T0000001','TEST','T1',NULL,'SYNTHETIC');
            ''')
            if fixture_tag is not None:
                db.execute("CREATE TABLE synthetic_fixture_metadata(tag TEXT)")
                db.execute("INSERT INTO synthetic_fixture_metadata VALUES (?)", (fixture_tag,))
            if version==2:db.execute("INSERT INTO herb_compound VALUES('H0000002','C0000002','TEST','Synthetic beta',0,1)")
            hc=db.execute('SELECT herb_id,compound_id,matched_latin FROM herb_compound').fetchall()
        with sqlite3.connect(ledger) as db:
            db.executescript('''CREATE TABLE metadata(key,value);INSERT INTO metadata VALUES('version','synthetic-fixture');
                CREATE TABLE files(id,path,sha256);INSERT INTO files VALUES(1,'synthetic-demo.csv','synthetic-file-hash');
                CREATE TABLE records(file_id,csv_record,end_line,herb_id,compound_id,source,source_comp_id,query_name,matched_name,matching,reference,evidence,status);''')
            db.executemany('INSERT INTO records VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',[(1,i,i+1,h,c,'TEST','X'+str(i),name,name,'synthetic-rule','synthetic only','synthetic','accepted') for i,(h,c,name) in enumerate(hc,1)])
        core=build_bundle(source,folder/'core',synthetic=True)
        ev=build_evidence(folder/'core',source,ledger,folder/'evidence',synthetic=True)
        ident=build_identity(source,folder/'identity',synthetic=True)
        versions.append(dict(core_release_id=core['release_id'],evidence_release_id=ev['release_id'],identity_release_id=ident['release_id']))
    (output/'versions.json').write_text(json.dumps(versions,indent=2),encoding='utf-8')
    return versions


def install(output,activate=False):
    from app.graph_import import import_bundle as core
    from app.evidence_import import import_bundle as evidence
    from app.identity_bundle import import_bundle as identity
    versions=json.loads((Path(output)/'versions.json').read_text())
    for v in (1,2):
        folder=Path(output)/f'v{v}'
        assert core(folder/'core',publish=True,activate=False)['passed']
        assert evidence(folder/'evidence',publish=True)['passed']
        assert identity(folder/'identity')['passed']
        from app.profile_bundle import build as build_profile,install as install_profile
        if not (folder/'profiles/manifest.json').exists():build_profile(folder/'source.sqlite',folder/'profiles',synthetic=True)
        assert install_profile(folder/'profiles')['passed']
    if activate:
        from app.publication import switch
        switch(versions[0],reason='activate synthetic demo v1')
    return versions


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['generate','install']);p.add_argument('directory',type=Path);p.add_argument('--activate',action='store_true');p.add_argument('--local',action='store_true');a=p.parse_args()
    if a.local:
        from identities import local_environment
        local_environment()
    print(json.dumps(generate(a.directory) if a.action=='generate' else install(a.directory,a.activate),ensure_ascii=False,indent=2))
