import argparse,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--port',type=int,default=8001);a=p.parse_args()
    from identities import local_environment
    local_environment()
    import uvicorn
    uvicorn.run('app.main:app',host='127.0.0.1',port=a.port,log_level='warning')
