"""Switch to an already published compatible release tuple; record an administrative event."""
import argparse,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.publication import switch
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('manifest',type=Path);p.add_argument('--version',type=int,default=0);p.add_argument('--reason',required=True);p.add_argument('--local',action='store_true');a=p.parse_args()
    if a.local:
        from identities import local_environment
        local_environment()
    contexts=json.loads(a.manifest.read_text());ctx=contexts[a.version] if isinstance(contexts,list) else contexts
    print(json.dumps(switch(ctx,reason=a.reason),ensure_ascii=False,indent=2))
