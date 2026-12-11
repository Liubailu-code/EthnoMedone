"""Local PostgreSQL review of PDF-backed relation candidates. No graph writes."""

from __future__ import annotations

from app.settings import env_text
import re
import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.audit import AuditConflict, AuditStore, AuditUnavailable
from app.corpus import CLINICAL_TEXT, encode, sha256, stable_id
from app.corpus_bundle import select_bundle_rows, verify_bundle
from app.guards import inspect_online_input

_SLUG = r"[a-z0-9][a-z0-9_-]{0,79}"
_CANDIDATE = r"relation-candidate:[0-9a-f]{32}"
_SHA256 = r"[0-9a-f]{64}"
Hash = Annotated[str, StringConstraints(pattern=f"^{_SHA256}$")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Decision = Literal["accept", "reject", "withdraw"]
QUEUE_STATUSES = ("all", "pending", "accepted", "rejected", "withdrawn")
_TRANSITIONS = {
    "accept": ("pending", "accepted"),
    "reject": ("pending", "rejected"),
    "withdraw": ("accepted", "withdrawn"),
}


class ProposedRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str = Field(pattern=r"^chunk:[0-9a-f]{32}$")
    content_hash: Hash
    subject_id: str = Field(pattern=r"^H[0-9]{7}$")
    predicate: Literal["CONTAINS"]
    object_id: str = Field(pattern=r"^C[0-9]{7}$")
    quote: str = Field(min_length=8, max_length=500)


class CandidateBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle_id: str = Field(pattern=r"^corpus:[0-9a-f]{32}$")
    core_release_id: str = Field(pattern=r"^core-[0-9a-f]{24}$")
    candidates: list[ProposedRelation] = Field(min_length=1, max_length=100)


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Decision
    candidate_sha256: Hash
    revision: int = Field(strict=True, ge=0, le=2)
    reviewer: Note
    reason: Note

    @model_validator(mode="after")
    def notes_are_safe(self):
        if any(not value.isprintable() or CLINICAL_TEXT.search(value)
               or inspect_online_input(value).category in {"clinical", "injection"}
               for value in (self.reviewer, self.reason)):
            raise ValueError("review metadata must be printable and research-only")
        return self


def prepare_candidates(folder: Path, batch: CandidateBatch) -> tuple[str, dict]:
    manifest = verify_bundle(folder)
    if batch.bundle_id != manifest["bundle_id"]:
        raise ValueError("candidate batch does not match this staging bundle")
    source = manifest.get("pdf_source")
    match = re.fullmatch(rf"({_SLUG})/({_SLUG})\.pdf", str(source.get("name", ""))) if isinstance(source, dict) else None
    if (not match or manifest["source_files"] != 1 or source.get("pipeline") != "docling-pdf-v1"
            or source.get("mode") not in ("native", "layout")
            or not re.fullmatch(_SHA256, str(source.get("sha256", "")))):
        raise ValueError("only a verified single-source Docling PDF bundle is eligible")
    chunks = select_bundle_rows(folder, manifest, "chunks", {item.chunk_id for item in batch.candidates})
    documents = select_bundle_rows(folder, manifest, "documents", {row["document_id"] for row in chunks.values()})
    prepared = {}
    for item in batch.candidates:
        row = chunks.get(item.chunk_id)
        if row is None:
            raise ValueError("candidate chunk must exist in the research partition")
        doc = documents[row["document_id"]]
        if (doc["doc_kind"] != "pdf_article" or doc["source_name"] != source["name"]
                or doc["source_sha256"] != source["sha256"] or item.content_hash != row["content_hash"]):
            raise ValueError("candidate source or content hash does not match staged evidence")
        start = row["text"].find(item.quote)
        if start < 0 or len(item.quote.strip()) < 8:
            raise ValueError("candidate quote must occur verbatim in the staged research chunk")
        identifier = stable_id("relation-candidate", batch.bundle_id, batch.core_release_id, item.chunk_id,
                               item.subject_id, item.predicate, item.object_id)
        if identifier in prepared:
            raise ValueError("duplicate relation candidate for the same chunk")
        evidence = {
            **item.model_dump(exclude={"quote"}),
            "bundle_id": batch.bundle_id,
            "source_name": source["name"],
            "source_sha256": source["sha256"],
            "source_locator": row["locator"],
            "document_id": doc["id"],
            "quote_start": start,
            "quote_end": start + len(item.quote),
            "quote_sha256": sha256(item.quote.encode("utf-8")),
        }
        prepared[identifier] = evidence
    return match[1], prepared


def _check_key(namespace: str, candidate_id: str | None = None) -> None:
    if not re.fullmatch(_SLUG, namespace):
        raise ValueError("source namespace must be a lowercase slug")
    if candidate_id is not None and not re.fullmatch(_CANDIDATE, candidate_id):
        raise ValueError("invalid relation candidate ID")


class RelationReviewStore:
    def __init__(self, audit: AuditStore):
        if audit.backend != "postgresql":
            raise AuditUnavailable("relation review requires PostgreSQL audit storage")
        self._audit = audit

    @classmethod
    def from_env(cls) -> RelationReviewStore:
        if not env_text("ETHNOMED_AUDIT_DATABASE_URL", "").strip():
            raise AuditUnavailable("relation review requires ETHNOMED_AUDIT_DATABASE_URL")
        return cls(AuditStore.from_env())

    def submit(self, folder: Path, batch: CandidateBatch) -> dict:
        namespace, prepared = prepare_candidates(folder, batch)
        items = []
        with self._audit._transaction(write=True) as db:
            for identifier, evidence in sorted(prepared.items()):
                encoded = encode(evidence)
                digest = sha256(encode([batch.core_release_id, evidence]))
                row = self._audit._execute(db, """
                    INSERT INTO relation_candidates
                        (source_namespace,candidate_id,candidate_sha256,core_release_id,evidence,created_at)
                    VALUES (?,?,?,?,CAST(? AS jsonb),?)
                    ON CONFLICT (source_namespace,candidate_id) DO NOTHING
                    RETURNING *
                """, (namespace, identifier, digest, batch.core_release_id, encoded.decode("utf-8"), time.time())).fetchone()
                reused = row is None
                if reused:
                    row = self._audit._execute(db, """
                        SELECT * FROM relation_candidates WHERE source_namespace=? AND candidate_id=?
                    """, (namespace, identifier)).fetchone()
                    if row["candidate_sha256"] != digest:
                        raise AuditConflict("an immutable candidate already exists with different evidence")
                items.append({**row, "reused": reused})
        return {"source_namespace": namespace, "items": items}

    def list(self, namespace: str, *, status: str = "pending", after: str | None = None,
             limit: int = 25) -> dict:
        _check_key(namespace, after)
        if status not in QUEUE_STATUSES or not 1 <= limit <= 100:
            raise ValueError("invalid queue status or limit (1-100)")
        with self._audit._transaction() as db:
            items = self._audit._execute(db, """
                SELECT * FROM relation_candidates
                WHERE source_namespace=? AND (?='all' OR status=?) AND candidate_id>?
                ORDER BY candidate_id LIMIT ?
            """, (namespace, status, status, after or "", limit + 1)).fetchall()
        return {"items": items[:limit], "next_after": items[limit - 1]["candidate_id"] if len(items) > limit else None}

    def inspect(self, namespace: str, candidate_id: str) -> dict:
        _check_key(namespace, candidate_id)
        with self._audit._transaction() as db:
            # Keep the candidate revision and event list consistent with concurrent decisions.
            candidate = self._audit._execute(db, """
                SELECT * FROM relation_candidates WHERE source_namespace=? AND candidate_id=? FOR SHARE
            """, (namespace, candidate_id)).fetchone()
            if candidate is None:
                raise AuditConflict("candidate not found in the requested source namespace")
            events = self._audit._execute(db, """
                SELECT * FROM review_events WHERE source_namespace=? AND candidate_id=? ORDER BY revision
            """, (namespace, candidate_id)).fetchall()
        return {"candidate": candidate, "events": events}

    def accepted_snapshot(self, core_release_id: str, namespaces: list[str]) -> list[dict]:
        if (not re.fullmatch(r"core-[0-9a-f]{24}", core_release_id) or not 1 <= len(namespaces) <= 20
                or len(set(namespaces)) != len(namespaces)):
            raise ValueError("a pinned core and 1-20 distinct source namespaces are required")
        for namespace in namespaces:
            _check_key(namespace)
        # A single statement reads one committed state of the candidates and acceptance events.
        with self._audit._transaction() as db:
            rows = self._audit._execute(db, """
                SELECT c.source_namespace,c.candidate_id,c.candidate_sha256,c.core_release_id,c.evidence,
                       e.candidate_id IS NOT NULL AS has_accept_event
                FROM relation_candidates c LEFT JOIN review_events e
                  ON e.source_namespace=c.source_namespace AND e.candidate_id=c.candidate_id
                 AND e.revision=c.revision AND e.decision='accept' AND e.candidate_sha256=c.candidate_sha256
                 AND e.core_release_id=c.core_release_id AND e.content_hash=c.evidence->>'content_hash'
                WHERE c.core_release_id=? AND c.source_namespace=ANY(?) AND c.status='accepted'
                ORDER BY c.source_namespace,c.candidate_id LIMIT 1001
            """, (core_release_id, namespaces)).fetchall()
        if len(rows) > 1000:
            raise ValueError("accepted candidate snapshot exceeds the release budget")
        if any(not row.pop("has_accept_event") for row in rows):
            raise AuditConflict("an accepted candidate has no matching audit event")
        return rows

    def decide(self, namespace: str, candidate_id: str, review: ReviewDecision) -> dict:
        _check_key(namespace, candidate_id)
        previous, next_status = _TRANSITIONS[review.decision]
        with self._audit._transaction(write=True) as db:
            candidate = self._audit._execute(db, """
                UPDATE relation_candidates SET status=?, revision=revision+1
                WHERE source_namespace=? AND candidate_id=? AND candidate_sha256=? AND revision=? AND status=?
                RETURNING *
            """, (next_status, namespace, candidate_id, review.candidate_sha256, review.revision, previous)).fetchone()
            if candidate is None:
                raise AuditConflict("candidate is missing, stale, or not eligible for this decision")
            event = self._audit._execute(db, """
                INSERT INTO review_events
                    (source_namespace,candidate_id,revision,candidate_sha256,core_release_id,
                     content_hash,decision,reviewer,reason,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING *
            """, (namespace, candidate_id, candidate["revision"], candidate["candidate_sha256"],
                  candidate["core_release_id"], candidate["evidence"]["content_hash"],
                  review.decision, review.reviewer, review.reason, time.time())).fetchone()
        return {"candidate": candidate, "event": event}
