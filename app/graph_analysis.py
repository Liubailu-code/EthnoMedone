"""Bounded, version-pinned reads over the published core projection."""
from typing import Annotated

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app import graph
from app.read_context import resolve

HerbId = Annotated[str, StringConstraints(pattern=r"^H[0-9]{7}$")]


class CompareManyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    herb_ids: list[HerbId] = Field(min_length=2, max_length=5)
    source: str = Field(default="", max_length=100)
    limit: int = Field(default=6, ge=1, le=20)

    @model_validator(mode="after")
    def distinct_herbs(self):
        if len(set(self.herb_ids)) != len(self.herb_ids):
            raise ValueError("herb_ids must be distinct")
        return self


class TargetSummaryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    herb_id: HerbId
    source: str = Field(default="", max_length=100)
    activity_type: str = Field(default="", max_length=100)
    max_exact_value_nm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    limit: int = Field(default=6, ge=1, le=20)

    @model_validator(mode="after")
    def comparable_values(self):
        if self.max_exact_value_nm is not None and not self.activity_type.strip():
            raise ValueError("a numeric threshold requires activity_type")
        return self


_HERBS = """MATCH (h:Herb {release_id:$core})
    WHERE h.id IN $herb_ids RETURN h.id AS id ORDER BY id"""

_INTERSECTION = """UNWIND $herb_ids AS herb_id
    MATCH (h:Herb {release_id:$core,id:herb_id})-[r:CONTAINS {release_id:$core}]->
        (c:Compound {release_id:$core})
    WHERE $source='' OR $source IN split(coalesce(r.sources,''),'|')
    WITH c, count(DISTINCT h.id) AS support WHERE support=size($herb_ids)
"""

_TARGET_PATHS = """MATCH (:Herb {release_id:$core,id:$herb_id})-[:CONTAINS {release_id:$core}]->
        (c:Compound {release_id:$core})-[r:HAS_TARGET_ASSOCIATION {release_id:$core}]->
        (t:Target {release_id:$core})
    WHERE ($source='' OR r.source=$source) AND ($activity_type='' OR r.activity_type=$activity_type)
        AND ($max_exact_value_nm IS NULL OR
            (r.activity_relation='=' AND r.standard_value_nM > 0 AND r.standard_value_nM <= $max_exact_value_nm))
"""


def compare_many(args: CompareManyArgs, *, context=None) -> dict:
    @unit_of_work(timeout=10)
    def run(tx):
        pinned, _ = resolve(tx, context.dict() if hasattr(context, "dict") else context)
        params = {**args.model_dump(), "core": pinned.core_release_id}
        known = {row["id"] for row in tx.run(_HERBS, params)}
        missing = sorted(set(args.herb_ids) - known)
        if missing:
            return {"error": "unknown_herb", "missing_herb_ids": missing, "read_context": pinned.dict()}
        count = tx.run(_INTERSECTION + "RETURN count(c) AS total", params).single()["total"]
        items = [row.data() for row in tx.run(
            _INTERSECTION + "RETURN c.id AS id,c.name AS name ORDER BY id LIMIT $limit", params)]
        return {"items": items, "total": count, "truncated": count > len(items),
                "total_definition": "distinct_common_compounds", "read_context": pinned.dict()}

    with graph.session() as handle:
        return handle.execute_read(run)


def summarize_targets(args: TargetSummaryArgs, *, context=None) -> dict:
    @unit_of_work(timeout=10)
    def run(tx):
        pinned, _ = resolve(tx, context.dict() if hasattr(context, "dict") else context)
        params = {**args.model_dump(), "core": pinned.core_release_id}
        known = tx.run(_HERBS, {**params, "herb_ids": [args.herb_id]}).single()
        if not known:
            return {"error": "unknown_herb", "read_context": pinned.dict()}
        counts = tx.run(_TARGET_PATHS + """
            RETURN count(DISTINCT r) AS total,count(DISTINCT t) AS distinct_targets,
                count(DISTINCT r.source) AS distinct_sources
        """, params).single().data()
        targets = [row.data() for row in tx.run(_TARGET_PATHS + """
            RETURN t.id AS id,t.name AS name,count(DISTINCT r) AS associations,
                count(DISTINCT c) AS distinct_compounds
            ORDER BY associations DESC,id LIMIT $limit
        """, params)]
        sources = [row.data() for row in tx.run(_TARGET_PATHS + """
            WITH r.source AS source,count(DISTINCT r) AS associations WHERE source IS NOT NULL
            RETURN source,associations ORDER BY associations DESC,source LIMIT $limit
        """, params)]
        return {**counts, "items": targets, "sources": sources,
                "truncated": counts["distinct_targets"] > len(targets),
                "sources_truncated": counts["distinct_sources"] > len(sources),
                "total_definition": "distinct_compound_target_associations", "read_context": pinned.dict()}

    with graph.session() as handle:
        return handle.execute_read(run)
