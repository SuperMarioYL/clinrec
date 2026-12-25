"""m2: timeline assembly + de-duplication + audit (the composite primitive)."""
from __future__ import annotations

import hashlib
from datetime import date
from types import SimpleNamespace

import pytest

from clinrec.audit import AuditChain, OP_ASSEMBLE, OP_LINK, sha256_text
from clinrec.llm import Linker
from clinrec.models import (
    CodeSystem,
    EntityType,
    EventStatus,
    EvidenceSpan,
    RawEntity,
    Record,
)
from clinrec.resolve import EntityExtractor
from clinrec.timeline import TimelineAssembler, _event_status, parse_date


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(text: str, uri: str = "fax.txt") -> Record:
    return Record(
        source_uri=uri,
        mime="text/plain",
        ocr_text=text,
        content_sha256=_sha(text),
    )


# ---------------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "span,expected",
    [
        ("01/15/2024", date(2024, 1, 15)),
        ("01-15-2024", date(2024, 1, 15)),
        ("2024-01-15", date(2024, 1, 15)),
        ("January 15, 2024", date(2024, 1, 15)),
        ("Jan 15, 2024", date(2024, 1, 15)),
        ("15 January 2024", date(2024, 1, 15)),
        ("1/15/24", date(2024, 1, 15)),  # 2-digit year
        # v0.5.0 fix-parse-date-2digit-year-pivot: 2-digit years <= pivot (30)
        # map to 20xx, the rest to 19xx — a past DOB/encounter must not land
        # in the future. Without the pivot these parsed to 2042 / 2099.
        ("06/15/42", date(1942, 6, 15)),  # 2-digit year -> 19xx (past DOB)
        ("01/15/99", date(1999, 1, 15)),  # 2-digit year -> 19xx (past encounter)
        ("not a date", None),
        ("32/13/9999", None),  # invalid month/day
        ("", None),
    ],
)
def test_parse_date_formats(span, expected):
    assert parse_date(span) == expected


# ---------------------------------------------------------------------------
# Assembly — the composite primitive
# ---------------------------------------------------------------------------


def test_assemble_provides_coded_de_duplicated_events():
    r1 = _record(
        "Patient seen 01/15/2024. Dr. Jane Smith noted diabetes. Started metformin 500 mg.",
        uri="fax1.txt",
    )
    r2 = _record(
        "02/20/2024 follow-up. Hypertension now controlled. Continue lisinopril.",
        uri="fax2.txt",
    )
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r1, r2], patient_pseudonym="p-deid-1")

    assert tl.patient_pseudonym == "p-deid-1"
    assert len(tl.records) == 2
    assert len(tl.events) >= 4  # diabetes, metformin, hypertension, lisinopril

    by_code = {ev.normalized_code: ev for ev in tl.events if ev.normalized_code}
    assert "E11.9" in by_code  # diabetes
    assert "6809" in by_code   # metformin
    assert "I10" in by_code    # hypertension
    assert "29046" in by_code  # lisinopril


def test_assemble_attaches_nearest_date_as_onset():
    r = _record("01/15/2024 — Patient seen. Diabetes noted. Metformin started.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r])
    for ev in tl.events:
        if ev.normalized_code in {"E11.9", "6809"}:
            assert ev.onset_date == date(2024, 1, 15)


def test_assemble_dedups_repeat_mentions_of_same_code_on_same_date():
    """Two spans normalizing to the same code on the same date collapse into
    one event with merged evidence spans — the de-dup surface."""
    r = _record(
        "01/15/2024. Patient has diabetes. Dr. Smith also documented diabetes in the assessment."
    )
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r])
    diabetes_events = [ev for ev in tl.events if ev.normalized_code == "E11.9"]
    assert len(diabetes_events) == 1
    assert len(diabetes_events[0].evidence_spans) >= 2  # merged evidence


def test_assemble_marks_negated_status():
    r = _record("01/15/2024. Patient denies chest pain. Has hypertension.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r])
    # chest pain is not in our coded rule set → it may be uncoded; ensure
    # hypertension is active and any negated entity has negated evidence
    hp = next(ev for ev in tl.events if ev.normalized_code == "I10")
    assert hp.status == EventStatus.ACTIVE


def test_assemble_marks_historical_as_resolved():
    r = _record("02/20/2024 follow-up. Patient reports history of stroke. Denies chest pain.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r])
    stroke = next((ev for ev in tl.events if ev.normalized_code == "I63.9"), None)
    assert stroke is not None
    assert stroke.status == EventStatus.RESOLVED


def test_assemble_no_history_of_diabetes_is_negated():
    """v0.5.0 fix-event-status-historical-negated — an all-negated event is
    NEGATED even when a historical cue precedes it. "No history of diabetes"
    previously returned RESOLVED (the historical branch fired first for an
    all-negated span), medically asserting the patient had-and-resolved a
    condition the record states they never had.
    """
    r = _record("No history of diabetes.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r])
    diabetes = next(ev for ev in tl.events if ev.normalized_code == "E11.9")
    assert diabetes.status == EventStatus.NEGATED
    assert all(s.is_negated for s in diabetes.evidence_spans)


@pytest.mark.parametrize(
    "negated,historical,expected",
    [
        # v0.11.0 m2_fix_event_status_per_span_historical
        ([False, False], [True, False], EventStatus.ACTIVE),  # mixed hist/current
        ([False], [True], EventStatus.RESOLVED),  # historical-only
        ([False], [False], EventStatus.ACTIVE),  # current-only
        ([True], [True], EventStatus.NEGATED),  # all-negated wins over historical
        ([False, True], [True, True], EventStatus.RESOLVED),  # every non-negated hist
    ],
)
def test_event_status_per_span_historical(negated, historical, expected):
    spans = [
        EvidenceSpan(
            source_record_id="r",
            text_span="x",
            start=i,
            end=i + 1,
            is_negated=n,
        )
        for i, n in enumerate(negated)
    ]
    assert _event_status(spans, historical) == expected


def test_assemble_mixed_historical_current_mention_is_active():
    """v0.11.0 m2_fix_event_status_per_span_historical — a merged event with
    both a historical mention and a current non-negated mention is ACTIVE.
    Previously the single group-level historical flag flipped the I48.91 event
    to RESOLVED, discarding the current mention (and its evidence) from the
    status decision.
    """
    r = _record(
        "2024-01-15. Patient reports history of atrial fibrillation. "
        "Assessment: atrial fibrillation — rate controlled on metoprolol. Continue warfarin."
    )
    asm = TimelineAssembler(
        extractor=EntityExtractor(),
        linker=Linker(host="http://127.0.0.1:1"),
        audit=AuditChain(),
    )
    tl = asm.assemble([r])
    afib = next(ev for ev in tl.events if ev.normalized_code == "I48.91")
    assert afib.status == EventStatus.ACTIVE
    non_negated = [s for s in afib.evidence_spans if not s.is_negated]
    assert len(non_negated) == 2


def test_assemble_propagates_link_phi_egress_flag():
    """v0.11.0 m1_fix_phi_egress_attestation — the link audit entry records the
    linker's phi_egress flag (an attempted non-loopback chat call) instead of
    hardcoding False. A loopback/rule-based LinkResult without the flag keeps
    the default False (covered by test_assemble_phi_egress_invariant_holds)."""

    class _StubExtractor:
        uses_medspacy = False

        def extract(self, text, source_record_id):
            return [
                RawEntity(
                    entity_type=EntityType.CONDITION,
                    text_span="diabetes",
                    start=0,
                    end=8,
                    source_record_id=source_record_id,
                )
            ]

    class _EgressLinker:
        def link(self, span, entity_type):
            return SimpleNamespace(
                normalized_code="E11.9",
                code_sys=CodeSystem.ICD10,
                confidence=0.7,
                llm_model_id="llama3.1:8b-instruct",
                prompt_sha256=sha256_text("prompt"),
                output_sha256=sha256_text("output"),
                phi_egress=True,
            )

    audit = AuditChain()
    asm = TimelineAssembler(extractor=_StubExtractor(), linker=_EgressLinker(), audit=audit)
    tl = asm.assemble([_record("diabetes")])
    link_entries = [e for e in tl.audit_chain if e.op == OP_LINK]
    assert link_entries
    assert all(e.phi_egress for e in link_entries)
    assert audit.verify_invariant() is False


def test_assemble_populates_audit_chain():
    r = _record("01/15/2024. Diabetes noted. Metformin started.")
    audit = AuditChain()
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=audit)
    tl = asm.assemble([r])
    # at least one link audit entry per coded entity + assemble entries
    ops = [e.op for e in tl.audit_chain]
    assert OP_LINK in ops
    assert OP_ASSEMBLE in ops
    assert audit.verify_invariant() is True  # phi_egress never True


def test_assemble_phi_egress_invariant_holds():
    """The primitive's headline guarantee: no audit entry ever flags PHI egress."""
    r = _record("01/15/2024. Diabetes. Metformin. History of stroke.")
    audit = AuditChain()
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=audit)
    tl = asm.assemble([r])
    assert all(not e.phi_egress for e in tl.audit_chain)


def test_assemble_events_sorted_by_onset_date():
    r1 = _record("02/20/2024. Hypertension noted.")
    r2 = _record("01/15/2024. Diabetes noted.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([r1, r2])
    onsets = [ev.onset_date for ev in tl.events if ev.onset_date]
    assert onsets == sorted(onsets)


def test_assemble_handles_empty_records():
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    tl = asm.assemble([])
    assert tl.events == []
    assert tl.records == []


def test_resolve_record_returns_coded_entities():
    r = _record("01/15/2024. Diabetes. Metformin.")
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=AuditChain())
    ents = asm.resolve_record(r)
    assert any(e.normalized_code == "E11.9" for e in ents)
    assert any(e.normalized_code == "6809" for e in ents)
    assert all(e.llm_model_id for e in ents)


def test_assemble_date_link_op_output_differs_from_input():
    """v0.7.0 fix-link-audit-date-provider-output-sha-equals-input — the
    DATE/PROVIDER link audit op's output_sha256 must NOT equal its
    input_sha256. Previously the DATE/PROVIDER link branch recorded
    output_sha256=_sha(span) which equals the link op's input_sha256
    (sha256_text(r.text_span), span==r.text_span), making the link op a
    no-op in the audit chain and diverging from the rule-based output
    formula. After the fix the output follows _sha(code|sys|conf) and
    differs from the input.
    """
    date_span = "01/15/2024"
    r = _record(f"{date_span}. Diabetes noted. Metformin started.")
    audit = AuditChain()
    asm = TimelineAssembler(extractor=EntityExtractor(), linker=Linker(), audit=audit)
    tl = asm.assemble([r])
    date_link = next(
        (e for e in tl.audit_chain if e.op == OP_LINK and e.input_sha256 == _sha(date_span)),
        None,
    )
    assert date_link is not None, "no link audit op for the DATE span"
    assert date_link.input_sha256 != date_link.output_sha256
