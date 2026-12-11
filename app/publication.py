"""Local administration only. No write operations are registered as assistant tools."""
import json,uuid
from datetime import datetime,timezone
from neo4j import unit_of_work
from app import graph
from app.read_context import resolve


def switch(context,*,reason):
    @unit_of_work(timeout=10)
    def run(tx):
        pinned,_=resolve(tx,context,require_evidence=True)
        if not pinned.identity_release_id:raise ValueError('Identity release required')
        indexes=[r.data() for r in tx.run('SHOW INDEXES YIELD name,state RETURN name,state')]
        if not graph.index_readiness(indexes)[0]:raise ValueError('Indexes are not ready')
        old=tx.run("MATCH (s:GraphState {id:'current'}) RETURN s.release_id AS id").single()
        tx.run("MERGE (s:GraphState {id:'current'}) SET s.release_id=$core",core=pinned.core_release_id).consume()
        tx.run('MERGE (s:EvidenceState {id:$core}) SET s.release_id=$id',core=pinned.core_release_id,id=pinned.evidence_release_id).consume()
        tx.run('MERGE (s:IdentityState {id:$core}) SET s.release_id=$id',core=pinned.core_release_id,id=pinned.identity_release_id).consume()
        event=dict(id=uuid.uuid4().hex,at=datetime.now(timezone.utc).isoformat(),reason=reason,
            previous_core=old['id'] if old else None,context_json=json.dumps(pinned.dict()))
        tx.run('CREATE (e:PublicationEvent) SET e=$event',event={k:v for k,v in event.items() if v is not None}).consume()
        return event
    with graph.session() as handle:return handle.execute_write(run)
