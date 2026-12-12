"""Build/import structured entity details from a matching read-only snapshot."""
import argparse,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.profile_bundle import build,install
from app.graph_bundle import DEFAULT_SOURCE
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['build','import']);p.add_argument('bundle',type=Path)
    p.add_argument('--source',type=Path,default=DEFAULT_SOURCE);p.add_argument('--synthetic',action='store_true');p.add_argument('--local',action='store_true');p.add_argument('--report',type=Path);a=p.parse_args()
    if a.local:
        from identities import local_environment
        local_environment()
    result=build(a.source,a.bundle,synthetic=a.synthetic) if a.action=='build' else install(a.bundle)
    if a.report:a.report.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
