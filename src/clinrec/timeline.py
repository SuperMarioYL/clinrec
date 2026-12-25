"""Timeline assembly + event de-duplication (m2).

Turns coded ``Entity`` objects (from NER + on-prem linker) into dated,
de-duplicated ``TimelineEvent`` objects: spans that normalize to the same
code on the same onset date collapse into one event whose
``evidence_spans`` is the union of supporting spans (with negation flags
preserved). The audit chain records every assembly step so a regulator
can replay how a final event was built from raw faxes.

This is the composite primitive's outer surface: the on-prem clinical
timeline with a no-PHI-egress audit chain.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date
from typing import Iterable, Optional

from .audit import AuditChain, OP_ASSEMBLE, sha256_text
from .llm import LinkResult, Linker
from .models import (
    ClinicalTimeline,
    CodeSystem,
    Entity,
    EntityType,
    EventStatus,
    EvidenceSpan,
    RawEntity,
    Record,
    TimelineEvent,
)
from .resolve import EntityExtractor

log = logging.getLogger("clinrec.timeline")

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

# v0.5.0 — fix-parse-date-2digit-year-pivot: a 2-digit year yy is mapped to
# 20yy when yy < pivot (so 00-29 -> 2000-2029) and 19xx otherwise (30-99 ->
# 1930-1999), mirroring standard medical-record pivot behavior. Without the
# pivot every 2-digit year landed in 2000-2099, so a faxed DOB of "06/15/42"
# parsed to 2042 (~18 years in the future) and sorted to the end of the
# timeline, corrupting the regulator-facing chronology. Pivot 30 keeps the
# existing "1/15/24" -> 2024 fixture green and fixes the 19xx DOB/encounter
# cases common on faxed records.
_TWO_DIGIT_YEAR_PIVOT = 30


def _pivot_2digit_year(yr: int) -> int:
    """Map a 2-digit year to a 4-digit year via the sliding pivot (20xx/19xx)."""
    if yr < _TWO_DIGIT_YEAR_PIVOT:
        return yr + 2000
    return yr + 1900


def parse_date(span: str) -> Optional[date]:
    """Parse the date formats used in faxed records → ``date`` or ``None``."""
    s = span.strip().rstrip(".,;:")
    # MM/DD/YYYY or MM-DD-YYYY (also 2-digit year)
    m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})$", s)
    if m:
        mo, da, yr = int(m[1]), int(m[2]), int(m[3])
        if yr < 100:
            yr = _pivot_2digit_year(yr)
        try:
            return date(yr, mo, da)
        except ValueError:
            return None
    # YYYY-MM-DD
    m = re.match(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})$", s)
    if m:
        yr, mo, da = int(m[1]), int(m[2]), int(m[3])
        try:
            return date(yr, mo, da)
        except ValueError:
            return None
    # Month DD, YYYY  /  Mon DD YYYY
    m = re.match(r"^([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})$", s)
    if m:
        mo = _MONTHS.get(m[1].lower())
        if mo:
            try:
                return date(int(m[3]), mo, int(m[2]))
            except ValueError:
                return None
    # DD Month YYYY
    m = re.match(r"^(\d{1,2})\s+([A-Za-z]+)\.?\s+(\d{4})$", s)
    if m:
        mo = _MONTHS.get(m[2].lower())
        if mo:
            try:
                return date(int(m[3]), mo, int(m[1]))
            except ValueError:
                return None
    return None


def _nearest_date(
    raw_entities: list[RawEntity], target: RawEntity
) -> Optional[date]:
    """Closest DATE entity to ``target`` in the same record (prefers preceding)."""
    best: Optional[date] = None
    best_dist = 1 << 30
    for r in raw_entities:
        if r.entity_type != EntityType.DATE:
            continue
        if r.source_record_id != target.source_record_id:
            continue
        d = parse_date(r.text_span)
        if d is None:
            continue
        dist = abs(r.start - target.start)
        # prefer preceding dates (onset usually precedes the mention)
        if r.start <= target.start:
            dist = max(0, dist - 1)
        if dist < best_dist:
            best_dist = dist
            best = d
    return best


def _event_status(spans: list[EvidenceSpan], historical_flags: list[bool]) -> EventStatus:
    """Resolve a merged event's status from its evidence spans.

    v0.5.0 — fix-event-status-historical-negated: the all-negated check
    preempts the historical check, so an event whose every evidence span is
    negated is NEGATED even when the window contains a historical cue.
    Previously "No history of diabetes" returned RESOLVED (the historical
    branch fired first for an all-negated span), medically asserting a
    condition the record denies. Now an all-negated event is NEGATED first;
    the historical -> RESOLVED logic only applies when at least one span is
    not negated.

    v0.11.0 — m2_fix_event_status_per_span_historical: ``historical_flags`` is
    one flag per evidence span (aligned with ``spans``), not a single
    group-level boolean. A merged event is RESOLVED only when every
    non-negated span is historical; if any non-negated span is current the
    event is ACTIVE, so a current mention is not masked by a historical span
    of the same code/onset. All-negated precedence is unchanged.
    """
    if not spans:
        return EventStatus.UNKNOWN
    if all(s.is_negated for s in spans):
        return EventStatus.NEGATED
    non_negated_flags = [
        flag
        for span, flag in zip(spans, historical_flags, strict=True)
        if not span.is_negated
    ]
    if all(non_negated_flags):
        return EventStatus.RESOLVED
    return EventStatus.ACTIVE


class TimelineAssembler:
    """Run NER + link + date-attach + de-duplicate → ``ClinicalTimeline``."""

    def __init__(
        self,
        extractor: Optional[EntityExtractor] = None,
        linker: Optional[Linker] = None,
        audit: Optional[AuditChain] = None,
    ) -> None:
        self.extractor = extractor or EntityExtractor()
        self.linker = linker or Linker()
        # AuditChain defines __len__, so an empty chain is falsy; an explicit
        # caller-owned chain must still be the one that records the assembly.
        self.audit = audit if audit is not None else AuditChain()

    # -- per-record NER + link ------------------------------------------------

    def resolve_record(self, record: Record) -> list[Entity]:
        """Run NER + on-prem linker on one record → coded ``Entity`` list."""
        raw = self.extractor.extract(record.ocr_text, record.record_id)
        # v0.7.0 — fix-ner-audit-input-hash-uses-dedup-key: bind the actual
        # NER input (record.ocr_text, hashed as record.raw_text_sha256), not
        # the lossy normalized dedup key (record.content_sha256). Mirrors the
        # assemble path; see the comment there for the chain-link rationale.
        self.audit.record(
            op="ner",
            input_sha256=record.raw_text_sha256,
            llm_model_id="medspacy" if self.extractor.uses_medspacy else "regex",
            output_sha256=sha256_text("|".join(r.text_span for r in raw)),
        )
        out: list[Entity] = []
        for r in raw:
            lr: LinkResult = self.linker.link(r.text_span, r.entity_type)
            self.audit.record(
                op="link",
                input_sha256=sha256_text(r.text_span),
                llm_model_id=lr.llm_model_id,
                prompt_sha256=lr.prompt_sha256,
                output_sha256=lr.output_sha256,
                # v0.11.0 — m1_fix_phi_egress_attestation: carry the linker's
                # egress flag (a chat call attempted against a non-loopback
                # host) onto the link audit entry. getattr keeps the timeline
                # compatible until LinkResult exposes the field.
                phi_egress=bool(getattr(lr, "phi_egress", False)),
            )
            out.append(
                Entity(
                    entity_type=r.entity_type,
                    text_span=r.text_span,
                    code_sys=lr.code_sys,
                    normalized_code=lr.normalized_code,
                    source_record_id=record.record_id,
                    confidence=lr.confidence,
                    llm_model_id=lr.llm_model_id,
                    start=r.start,
                    end=r.end,
                    is_negated=r.is_negated,
                )
            )
        return out

    # -- full assemble ---------------------------------------------------------

    def assemble(
        self,
        records: Iterable[Record],
        patient_pseudonym: str = "patient-local",
    ) -> ClinicalTimeline:
        records = list(records)
        all_entities: list[Entity] = []
        # raw entities per record kept for date attachment
        per_record_raw: dict[str, list[RawEntity]] = {}

        for rec in records:
            raw = self.extractor.extract(rec.ocr_text, rec.record_id)
            # Record the NER op so a regulator can replay which engine
            # (medspacy vs regex) produced each record's spans + their
            # input/output hashes — mirrors resolve_record's ner call.
            #
            # v0.7.0 — fix-ner-audit-input-hash-uses-dedup-key: bind the
            # actual NER input (rec.ocr_text, hashed as rec.raw_text_sha256)
            # as the ner op's input, not rec.content_sha256 (the lossy
            # whitespace-collapsed/lowercased dedup key from dedup.py). The
            # NER engine consumes rec.ocr_text (the extract call above), so
            # the recorded input must be its hash; this also keeps the
            # ingest->ner chain link intact (ingest.output_sha256 ==
            # ner.input_sha256 == raw_text_sha256), matching the v0.5.0
            # ingest fix's chain-binding contract.
            self.audit.record(
                op="ner",
                input_sha256=rec.raw_text_sha256,
                llm_model_id="medspacy" if self.extractor.uses_medspacy else "regex",
                output_sha256=sha256_text("|".join(r.text_span for r in raw)),
            )
            per_record_raw[rec.record_id] = raw
            for r in raw:
                lr = self.linker.link(r.text_span, r.entity_type)
                self.audit.record(
                    op="link",
                    input_sha256=sha256_text(r.text_span),
                    llm_model_id=lr.llm_model_id,
                    prompt_sha256=lr.prompt_sha256,
                    output_sha256=lr.output_sha256,
                    # v0.11.0 — m1_fix_phi_egress_attestation: propagate the
                    # linker's egress flag (see resolve_record).
                    phi_egress=bool(getattr(lr, "phi_egress", False)),
                )
                all_entities.append(
                    Entity(
                        entity_type=r.entity_type,
                        text_span=r.text_span,
                        code_sys=lr.code_sys,
                        normalized_code=lr.normalized_code,
                        source_record_id=rec.record_id,
                        confidence=lr.confidence,
                        llm_model_id=lr.llm_model_id,
                        start=r.start,
                        end=r.end,
                        is_negated=r.is_negated,
                    )
                )

        events = self._build_events(all_entities, per_record_raw, records)
        self.audit.record(
            op=OP_ASSEMBLE,
            input_sha256=sha256_text("|".join(e.normalized_code for e in all_entities)),
            output_sha256=sha256_text("|".join(ev.event_id for ev in events)),
        )

        return ClinicalTimeline(
            patient_pseudonym=patient_pseudonym,
            records=records,
            entities=all_entities,
            events=events,
            audit_chain=self.audit.entries,
        )

    def _build_events(
        self,
        entities: list[Entity],
        per_record_raw: dict[str, list[RawEntity]],
        records: list[Record],
    ) -> list[TimelineEvent]:
        """Group coded entities by (code, onset_date) → de-duplicated events."""
        record_text_map = {r.record_id: r.ocr_text for r in records}
        # bucket key: (entity_type, code_sys, normalized_code, onset_iso|'')
        buckets: dict[tuple, list[Entity]] = defaultdict(list)
        onset_map: dict[str, Optional[date]] = {}

        for ent in entities:
            if ent.entity_type in (EntityType.DATE, EntityType.PROVIDER):
                continue  # dates are attached, providers are not events
            if not ent.normalized_code:
                # un-coded span → still an event keyed on the raw text span
                key_code = ent.text_span.strip()
                sys_ = CodeSystem.UNKNOWN
            else:
                key_code = ent.normalized_code
                sys_ = ent.code_sys
            raw_list = per_record_raw.get(ent.source_record_id, [])
            # find the raw entity matching this Entity (by span offset)
            matching_raw = next(
                (r for r in raw_list if r.start == ent.start and r.end == ent.end),
                None,
            )
            onset = None
            if matching_raw is not None:
                onset = _nearest_date(raw_list, matching_raw)
            onset_iso = onset.isoformat() if onset else ""
            onset_map[ent.entity_id] = onset
            buckets[(ent.entity_type, sys_, key_code, onset_iso)].append(ent)

        events: list[TimelineEvent] = []
        for (etype, sys_, code, onset_iso), group in buckets.items():
            onset = date.fromisoformat(onset_iso) if onset_iso else None
            spans = [
                EvidenceSpan(
                    source_record_id=e.source_record_id,
                    text_span=e.text_span,
                    start=e.start,
                    end=e.end,
                    is_negated=e.is_negated,
                )
                for e in group
            ]
            historical_flags = self._historical_flags(group, record_text_map)
            status = _event_status(spans, historical_flags)
            audit_id = self.audit.record(
                op=OP_ASSEMBLE,
                input_sha256=sha256_text("|".join(e.entity_id for e in group)),
                llm_model_id="timeline-assembler",
                output_sha256=sha256_text(f"{code}|{onset_iso}|{status.value}"),
            ).audit_id
            events.append(
                TimelineEvent(
                    entity_ids=[e.entity_id for e in group],
                    entity_type=etype,
                    code_sys=sys_,
                    normalized_code=code,
                    onset_date=onset,
                    status=status,
                    evidence_spans=spans,
                    audit_id=audit_id,
                )
            )
        events.sort(key=lambda ev: (ev.onset_date or date.min, ev.normalized_code))
        return events

    def _historical_flags(
        self,
        group: list[Entity],
        record_text_map: dict[str, str],
    ) -> list[bool]:
        """Per-span historical heuristic, aligned with ``group``.

        v0.11.0 — m2_fix_event_status_per_span_historical: return one flag per
        evidence span instead of a single group-level boolean so a current
        mention is not overridden by a historical span in the same merged
        event (see ``_event_status``).
        """
        from .resolve import _span_historical  # local import to avoid cycle

        return [
            _span_historical(record_text_map.get(e.source_record_id, ""), e.start, e.end)
            for e in group
        ]


__all__ = [
    "TimelineAssembler",
    "parse_date",
]
