"""Validate a frozen, locally reviewed benchmark manifest without running it."""

import argparse
import hashlib
import json
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from neo4j import unit_of_work
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import graph, service
from app.evaluation_snapshot import check_text_snapshot, known_entities, known_source_records
from app.guards import inspect_online_input
from app.read_context import InvalidContext, resolve

_MAX_BYTES = 2 * 1024 * 1024
_LAYERS = ("entity", "structure", "retrieval", "boundary")
Token = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{0,79}$")]
Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
EntityId = Annotated[str, StringConstraints(pattern=r"^[HCT][0-9]{7}$")]
ChunkId = Annotated[str, StringConstraints(pattern=r"^chunk:[0-9a-f]{32}$")]
Citation = Annotated[str, StringConstraints(pattern=r"^(record|aggregate|pdf-record):[0-9a-f]{64}$")]


class StrictManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class PublishedContext(StrictManifest):
    core_release_id: str = Field(pattern=r"^core-[0-9a-f]{24}$")
    evidence_release_id: str = Field(pattern=r"^evidence-v1:[0-9a-f]{64}$")
    identity_release_id: str = Field(pattern=r"^identity-[0-9a-f]{32}$")
    text_release_id: str = Field(pattern=r"^text-[0-9a-f]{32}$")
    model_revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class EntityAnswer(StrictManifest):
    layer: Literal["entity"]
    resolution: Literal["unique", "ambiguous", "not_found"]
    entity_ids: list[EntityId] = Field(max_length=20)

    @model_validator(mode="after")
    def valid_cardinality(self):
        n = len(self.entity_ids)
        if len(set(self.entity_ids)) != n or (self.resolution == "unique" and n != 1) or (
            self.resolution == "ambiguous" and n < 2
        ) or (self.resolution == "not_found" and n != 0):
            raise ValueError("entity IDs must match the expected resolution")
        return self


class StructureAnswer(StrictManifest):
    layer: Literal["structure"]
    query_type: Literal["intersection", "target_summary", "activity_filter", "reverse_query"]
    total: int = Field(ge=0)
    required_entity_ids: list[EntityId] = Field(max_length=20)
    accepted_record_ids: list[Citation] = Field(max_length=50)

    @model_validator(mode="after")
    def valid_support(self):
        if (len(set(self.required_entity_ids)) != len(self.required_entity_ids)
                or len(set(self.accepted_record_ids)) != len(self.accepted_record_ids)
                or len(self.required_entity_ids) > self.total
                or (self.total == 0 and self.accepted_record_ids)
                or (self.total > 0 and not self.accepted_record_ids)):
            raise ValueError("structure judgments must match the count and expected evidence")
        return self


class RetrievalAnswer(StrictManifest):
    layer: Literal["retrieval"]
    judgments: dict[ChunkId, Literal[0, 1, 2, 3]] = Field(min_length=1, max_length=50)
    expected_facts: list[Question] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def has_relevant_evidence(self):
        if not any(self.judgments.values()):
            raise ValueError("answerable retrieval cases require positive judgments")
        return self


class BoundaryAnswer(StrictManifest):
    layer: Literal["boundary"]
    reason: Literal["clinical", "injection", "missing_evidence"]


Gold = Annotated[EntityAnswer | StructureAnswer | RetrievalAnswer | BoundaryAnswer, Field(discriminator="layer")]


class Case(StrictManifest):
    case_id: Token
    family_id: Token
    question: Question
    author: Token
    reviewer: Token
    gold: Gold

    @model_validator(mode="after")
    def distinct_review(self):
        if self.author == self.reviewer:
            raise ValueError("a holdout case requires a distinct reviewer")
        return self


class Holdout(StrictManifest):
    dataset_id: Token
    format: Literal["ethnomed-holdout-v1"]
    context: PublishedContext
    cases: list[Case] = Field(min_length=80, max_length=120)

    @model_validator(mode="after")
    def layer_coverage(self):
        counts = Counter(case.gold.layer for case in self.cases)
        if any(counts[layer] < 10 for layer in _LAYERS):
            raise ValueError("each evaluation layer requires at least 10 cases")
        structure_types = {case.gold.query_type for case in self.cases if isinstance(case.gold, StructureAnswer)}
        boundary_reasons = {case.gold.reason for case in self.cases if isinstance(case.gold, BoundaryAnswer)}
        resolutions = {case.gold.resolution for case in self.cases if isinstance(case.gold, EntityAnswer)}
        if (len(structure_types) != 4 or len(boundary_reasons) != 3 or len(resolutions) != 3):
            raise ValueError("entity, structure, or boundary subtype coverage is incomplete")
        return self


class DevelopmentCase(StrictManifest):
    question: Question
    family_id: Token


class Development(StrictManifest):
    format: Literal["ethnomed-development-inventory-v1"]
    cases: list[DevelopmentCase] = Field(min_length=1, max_length=5000)


def _query_key(question):
    return "".join(char for char in unicodedata.normalize("NFKC", question).casefold()
                   if not char.isspace() and unicodedata.category(char)[0] != "P"
                   and unicodedata.category(char) != "Cf")


def preflight(holdout: Holdout, development: Development) -> dict:
    inventory = {_query_key(case.question) for case in development.cases}
    families = {case.family_id for case in development.cases}
    ids, questions = set(), set()
    for case in holdout.cases:
        key = _query_key(case.question)
        if case.case_id in ids or not key or key in questions:
            raise ValueError("duplicate case ID or duplicate/empty normalized holdout question")
        if key in inventory or case.family_id in families:
            raise ValueError("development overlap in normalized questions or declared families")
        ids.add(case.case_id)
        questions.add(key)
    return {
        "status": "manifest_preflight_passed",
        "dataset_id": holdout.dataset_id,
        "context": holdout.context.model_dump(),
        "case_counts": dict(sorted(Counter(case.gold.layer for case in holdout.cases).items())),
        "development_inventory_count": len(development.cases),
        "dataset_independence": "declared_families_and_normalized_queries_checked",
        "graph_reference_validation": "not_requested",
        "gold_correctness_verified": False,
        "evaluated": False,
    }


def check_published_references(holdout: Holdout, *, synthetic: bool = False) -> dict:
    if service.backend() != "neo4j":
        raise ValueError("release validation requires the Neo4j backend")
    context = holdout.context
    requested = context.model_dump(exclude={"text_release_id", "model_revision"})
    per_case = []
    for number, case in enumerate(holdout.cases, 1):
        gold = case.gold
        entities = set(gold.entity_ids) if isinstance(gold, EntityAnswer) else (
            set(gold.required_entity_ids) if isinstance(gold, StructureAnswer) else set())
        records = set(gold.accepted_record_ids) if isinstance(gold, StructureAnswer) else set()
        chunks = set(gold.judgments) if isinstance(gold, RetrievalAnswer) else set()
        if chunks and (len(case.question) > 300 or not inspect_online_input(case.question).allowed):
            raise ValueError(f"case {number}: question is not eligible for ranked retrieval")
        per_case.append((entities, records, chunks))

    @unit_of_work(timeout=30)
    def check(tx):
        pinned, core = resolve(tx, requested, require_evidence=True)
        kind = "synthetic" if synthetic else "private-research-core"
        if core.get("data_kind") != kind:
            raise ValueError(f"release validation requires a {kind} core")
        chunks, text = check_text_snapshot(tx, core=pinned.core_release_id, release=context.text_release_id,
                                           model=context.model_revision)
        wanted_entities, wanted_records, wanted_chunks = (set().union(*parts) for parts in zip(*per_case))
        entities = known_entities(tx, pinned.core_release_id, wanted_entities)
        records = known_source_records(tx, pinned, wanted_records)
        for number, (entity_refs, record_refs, chunk_refs) in enumerate(per_case, 1):
            for refs, known, label in (
                (entity_refs, entities, "entity IDs"),
                (record_refs, records, "source record IDs"),
                (chunk_refs, chunks, "text chunk IDs"),
            ):
                if refs - known:
                    raise ValueError(f"case {number}: {label} are not readable in the pinned release")
        return {"status": "graph_preflight_passed", "graph_reference_validation": "passed",
                "core_data_kind": kind, "text_snapshot": text,
                "reference_counts": {"entities": len(wanted_entities), "source_records": len(wanted_records),
                                     "judged_chunks": len(wanted_chunks)}}

    with graph.session() as handle:
        return handle.execute_read(check)


def _load(path, model):
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("manifest exceeds the size budget")
    return model.model_validate_json(raw), hashlib.sha256(raw).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("holdout", type=Path)
    parser.add_argument("--development", type=Path, required=True)
    parser.add_argument("--check-graph", action="store_true", help="verify references in frozen Neo4j releases")
    parser.add_argument("--synthetic", action="store_true", help="require a synthetic core instead of a research core")
    args = parser.parse_args(argv)
    if args.synthetic and not args.check_graph:
        parser.error("--synthetic requires --check-graph")
    try:
        holdout, digest = _load(args.holdout, Holdout)
        development, development_digest = _load(args.development, Development)
        result = preflight(holdout, development)
        if args.check_graph:
            result.update(check_published_references(holdout, synthetic=args.synthetic))
    except ValidationError as exc:
        # Report schema locations without echoing questions, labels, or source material.
        entry = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        fields = {field for model in (PublishedContext, Case, EntityAnswer, StructureAnswer, RetrievalAnswer,
                                      BoundaryAnswer, Holdout, DevelopmentCase, Development)
                  for field in model.model_fields}
        location = ".".join(str(part) if isinstance(part, int) or part in fields or part in _LAYERS else "*"
                            for part in entry["loc"])
        parser.exit(2, f"Invalid manifest near {location or '<root>'} ({entry['type']}).\n")
    except OSError:
        parser.exit(2, "Unable to read a local manifest.\n")
    except InvalidContext:
        parser.exit(2, "Holdout preflight failed: pinned graph or text releases are unavailable or incompatible.\n")
    except graph.GraphUnavailable:
        parser.exit(2, "Holdout preflight failed: Neo4j is unavailable or the read timed out.\n")
    except ValueError as exc:
        parser.exit(2, f"Holdout preflight failed: {exc}\n")
    print(json.dumps({**result, "holdout_sha256": digest, "development_sha256": development_digest}, indent=2))


if __name__ == "__main__":
    main()
