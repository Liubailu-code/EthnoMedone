"""Container entry: synthetic graph only, no source disk dependency."""
from pathlib import Path
from synthetic_demo import generate,install
if __name__=='__main__':
    folder=Path('runtime/synthetic-demo')
    if not (folder/'versions.json').exists():generate(folder)
    install(folder,activate=True)
    from app.graph import status
    if not status()['ready']:raise RuntimeError('Synthetic graph is not ready')
    import uvicorn
    uvicorn.run('app.main:app',host='0.0.0.0',port=8000)
