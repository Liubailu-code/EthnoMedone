"""Frozen, validated release tuple shared by every read in a request/run."""
from dataclasses import asdict, dataclass


class InvalidContext(ValueError):
    pass


@dataclass(frozen=True)
class ReadContext:
    core_release_id: str
    evidence_release_id: str | None = None
    identity_release_id: str | None = None

    def dict(self):
        return asdict(self)


def resolve(tx, requested=None, *, require_evidence=False):
    from app.graph import GraphUnavailable
    requested = requested or {}
    core_id = requested.get('core_release_id')
    core = tx.run("""OPTIONAL MATCH (g:GraphState {id:'current'})
        WITH g MATCH (s:Snapshot {status:'published',scope:'core-projection'})
        WHERE s.id=coalesce($id,g.release_id)
        RETURN properties(s) AS item""", id=core_id).single()
    if not core:
        if core_id:
            raise InvalidContext('指定核心图不存在或尚未发布。')
        raise GraphUnavailable('核心图尚未发布；请启动服务并导入数据。')
    core_id = core['item']['id']
    def extension(scope, state, field):
        explicit = requested.get(field)
        row = tx.run(f"""OPTIONAL MATCH (s:{state} {{id:$core}})
            WITH s MATCH (v:Snapshot {{status:'published',scope:$scope,core_release_id:$core}})
            WHERE v.id=coalesce($id,s.release_id)
            RETURN v.id AS id""", scope=scope, core=core_id, id=explicit).single()
        if explicit and not row:
            raise InvalidContext('指定扩展版本未发布或与核心版本不兼容。')
        return row['id'] if row else None
    evidence_id = extension('source-evidence', 'EvidenceState', 'evidence_release_id')
    identity_id = extension('entity-resolution', 'IdentityState', 'identity_release_id')
    if require_evidence and not evidence_id:
        raise GraphUnavailable('核心图可用，但兼容的来源证据尚未发布。')
    return ReadContext(core_id, evidence_id, identity_id), core['item']
