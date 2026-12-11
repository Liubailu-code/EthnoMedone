"""Export the actual schema/physical metadata and directory capacity scope."""
import json,sys,os,platform
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import graph
from scripts.identities import local_environment
if __name__=='__main__':
    local_environment();state=graph.status()
    with graph.session() as h:
        indexes=h.execute_read(lambda tx:[r.data() for r in tx.run('SHOW INDEXES YIELD name,type,state,labelsOrTypes,properties RETURN name,type,state,labelsOrTypes,properties')])
        constraints=h.execute_read(lambda tx:[r.data() for r in tx.run('SHOW CONSTRAINTS YIELD name,type,labelsOrTypes,properties RETURN name,type,labelsOrTypes,properties')])
    storage=Path('runtime/neo4j-server/neo4j-community-5.26.34/data')
    capacity=dict(bytes=sum(p.stat().st_size for p in storage.rglob('*') if p.is_file()),scope='entire local research instance data directory including system, indexes, retained synthetic test versions and transaction logs; not single-release net size')
    report=dict(read_context=state['read_context'],indexes=indexes,constraints=constraints,capacity=capacity,platform=platform.platform(),cpu_count=os.cpu_count())
    Path('reports/physical-design.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    lines=['# 实际图模型与字段字典','', '日期：2026-11-29。以代码导出字段和真实 SHOW INDEXES / SHOW CONSTRAINTS 为准。','', '| 标签或关系 | 关键字段 | 语义 |','|---|---|---|',
        '|Herb|release_id,id,name,latin_name,pinyin,family|药材业务身份；不补零拼接|',
        '|Compound|release_id,id,name,inchikey,identity_level,sources|身份等级不代表药效|',
        '|Target|release_id,id,name,gene_symbol,uniprot_id,organism,identity_level|仅核心被引用靶点|',
        '|CONTAINS|release_id,id,herb_id,compound_id,sources,n_sources,matched_latin,via_synonym|HC直接投影；sources以竖线分隔，筛选须精确成员匹配|',
        '|HAS_TARGET_ASSOCIATION|release_id,id,compound_id,target_id,source,activity_type,activity_relation,activity_value,activity_unit,reference|CT聚合来源记录，不能按记录数当靶点数|',
        '|Assertion|release_id,id,subject_id,object_id,predicate,review_status,scientific_review_status|SUBJECT、OBJECT、FROM_RECORD、IN_SNAPSHOT连接|',
        '|SourceRecord|release_id,id,assertion_id,source_release_id,record_kind,source_path,source_sha256,csv_record,source_record_count,primary_key_json|CSV代表记录或源表聚合定位|',
        '|SourceRelease|release_id,id,namespace,version,name,url,license|IN_RELEASE来源目录；许可缺失不补造|',
        '|ActivityObservation|release_id,id,assertion_id,record_id,activity_type,activity_relation,activity_value,activity_unit,measurement_granularity|FOR_ASSERTION、FROM_RECORD；保留比较符号|',
        '|Alias|release_id,id,entity_type,entity_id,raw,normalized,namespace,kind,source_table,source_key,source_sha256|主名、拉丁名与别名记录；RESOLVES_TO|',
        '|Identifier|release_id,id,entity_type,entity_id,raw,normalized,namespace,lookup,source_table,source_key,source_sha256|来源加字段命名空间；RESOLVES_TO|',
        '|Snapshot|id,status,scope,core_release_id,counts_json,writer_token|building/ready/published；中断writer不能自动清锁|',
        '|GraphState/EvidenceState/IdentityState|id,release_id|已发布核心及兼容扩展指针|',
        '|PublicationEvent|id,at,reason,previous_core,context_json|本地管理脚本切换事件|','', '## 真实索引清单','','|索引|类型|标签或关系|属性|状态|','|---|---|---|---|---|']
    lines += ['|'+ '|'.join(str(r.get(k,'')) for k in ['name','type','labelsOrTypes','properties','state'])+'|' for r in indexes]
    lines += ['', '## 隔离与容量','', 'Community单机，无物理分片、无自动故障转移。release是应用逻辑隔离；保留版本共享同一用户数据库，不构成权限隔离。', '', f'本次整个实例data目录 {capacity["bytes"]:,} bytes。包含system、索引、保留测试版本和事务日志，不应称为研究图单版净占用。', '', '本阶段尚未实测新研究完整版本复制的磁盘差额，年容量预算与清理策略仍按计划作为设计约束。']
    Path('docs/图模型与字段字典.md').write_text('\n'.join(lines),encoding='utf-8')
    print(json.dumps({'indexes':len(indexes),'constraints':len(constraints),'capacity':capacity},ensure_ascii=False))
