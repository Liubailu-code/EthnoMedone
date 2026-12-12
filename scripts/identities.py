"""Export/import source-preserving identities; local credentials never enter reports."""
import argparse,json,os,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.logging_setup import configure_logging
from app.identity_bundle import build,import_bundle
from app.graph_bundle import DEFAULT_SOURCE


def local_environment():
    root=Path(__file__).resolve().parents[1]
    auth=json.loads((root/'runtime/neo4j-server/local-auth.json').read_text(encoding='utf-8'))
    os.environ['NEO4J_PASSWORD']=auth['password']
    os.environ.setdefault('NEO4J_URI','bolt://127.0.0.1:17687')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['build','import']);p.add_argument('bundle',type=Path)
    p.add_argument('--source',type=Path,default=DEFAULT_SOURCE);p.add_argument('--synthetic',action='store_true');p.add_argument('--local',action='store_true');p.add_argument('--report',type=Path)
    a=p.parse_args()
    if a.local:local_environment()
    result=build(a.source,a.bundle,synthetic=a.synthetic) if a.action=='build' else import_bundle(a.bundle)
    if a.report:a.report.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
