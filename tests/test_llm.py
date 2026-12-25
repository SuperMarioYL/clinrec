"""m1: on-prem LLM linker (rule-based fallback + ollama path)."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

from clinrec.llm import DEFAULT_MODEL, Linker, rule_based_code
from clinrec.models import CodeSystem, EntityType


def test_rule_based_coder_known_condition():
    code, sys_, conf = rule_based_code("diabetes", EntityType.CONDITION)
    assert code == "E11.9"
    assert sys_ == CodeSystem.ICD10
    assert conf == 0.95


def test_rule_based_coder_strips_dosage():
    code, sys_, conf = rule_based_code("metformin 500 mg", EntityType.MEDICATION)
    assert code == "6809"  # RxNorm CUI for metformin
    assert sys_ == CodeSystem.RXNORM
    assert conf == 0.95


def test_rule_based_coder_procedure_cpt():
    code, sys_, _ = rule_based_code("colonoscopy", EntityType.PROCEDURE)
    assert code == "45378"
    assert sys_ == CodeSystem.CPT


def test_rule_based_coder_unknown_returns_empty():
    code, sys_, conf = rule_based_code("zzz unknown term", EntityType.CONDITION)
    assert code == ""
    assert sys_ == CodeSystem.UNKNOWN
    assert conf == 0.0


def test_rule_based_coder_substring_match_lower_confidence():
    # "type 2 diabetes" is an exact key; verify exact path beats substring
    code, _, conf = rule_based_code("type 2 diabetes", EntityType.CONDITION)
    assert code == "E11.9" and conf == 0.95


def test_rule_based_coder_dates_and_providers_uncoded():
    code, sys_, _ = rule_based_code("01/15/2024", EntityType.DATE)
    assert code == ""
    assert sys_ == CodeSystem.UNKNOWN
    code, sys_, _ = rule_based_code("Dr. Jane Smith", EntityType.PROVIDER)
    assert code == ""
    assert sys_ == CodeSystem.UNKNOWN


def test_linker_falls_back_when_ollama_down():
    """Without a running Ollama daemon, the linker must produce a usable,
    fully-audited rule-based result (the primitive's graceful degradation)."""
    lk = Linker()
    assert lk.is_available() is False  # daemon not running in CI
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.normalized_code == "E11.9"
    assert res.code_sys == CodeSystem.ICD10
    assert res.llm_model_id == "rule-based"
    assert res.prompt_sha256 == ""  # no prompt when rule-based
    assert res.output_sha256  # audit hash always populated


def test_linker_records_prompt_and_output_sha_when_llm_used():
    """When Ollama IS reachable, the audit chain must record the prompt + output
    sha-256 so a regulator can replay the normalization."""
    fake_resp = {
        "message": {
            "content": '{"code": "E11.9", "system": "ICD-10", "confidence": 0.9}'
        }
    }
    lk = Linker()
    # force the availability probe to True without a daemon
    lk._available = True

    def fake_chat(*a, **k):
        return fake_resp

    fake_client = type("C", (), {"chat": fake_chat, "list": lambda self: {}})()
    lk._client = fake_client

    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.normalized_code == "E11.9"
    assert res.llm_model_id == DEFAULT_MODEL
    assert res.prompt_sha256  # populated from the LLM prompt
    assert res.output_sha256  # populated from the LLM raw reply


def test_linker_handles_malformed_llm_json_gracefully():
    lk = Linker()
    lk._available = True
    fake_resp = {"message": {"content": "not json at all"}}
    fake_client = type("C", (), {"chat": lambda *a, **k: fake_resp, "list": lambda self: {}})()
    lk._client = fake_client
    res = lk.link("diabetes", EntityType.CONDITION)
    # falls back to rule-based code but still tagged with the LLM model id
    assert res.normalized_code == "E11.9"
    assert res.llm_model_id == DEFAULT_MODEL
    assert res.output_sha256


def test_linker_handles_daemon_connection_error():
    lk = Linker()
    # Force availability True, but chat() raises ConnectionError mid-call
    lk._available = True

    def boom(*a, **k):
        raise ConnectionError("daemon died")

    lk._client = type("C", (), {"chat": boom})()
    res = lk.link("diabetes", EntityType.CONDITION)
    # degrades to rule-based, audit still records the attempt
    assert res.normalized_code == "E11.9"
    assert res.llm_model_id == "rule-based"


def test_linker_error_records_replayable_rule_based_sha():
    """v0.6.0 fix-llm-link-error-output-sha-non-replayable — when chat()
    fails mid-batch (cached _available=True keeps every subsequent link on
    the failing LLM path), the recorded output_sha256 must match a
    regulator replay that re-derives the rule-based output via the
    never-available path formula (sha of "{rb_code}|{rb_sys.value}|{rb_conf}"),
    not _sha(f"err:{exc}"). Previously the link op recorded the non-replayable
    err:{exc} digest while returning normalized_code=rb_code, so a regulator
    replaying the chain could not reproduce the recorded digest — a
    non-replayable link breaking the "regulator can replay every step"
    guarantee.
    """
    lk = Linker()
    lk._available = True

    def boom(*a, **k):
        raise ConnectionError("daemon died")

    lk._client = type("C", (), {"chat": boom})()
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.normalized_code == "E11.9"
    assert res.llm_model_id == "rule-based"
    assert res.prompt_sha256  # an LLM attempt was made (prompt hashed)

    # the recorded digest reproduces from the actual returned rule-based output
    rb_code, rb_sys, rb_conf = rule_based_code("diabetes", EntityType.CONDITION)
    expected = hashlib.sha256(
        f"{rb_code}|{rb_sys.value}|{rb_conf}".encode("utf-8")
    ).hexdigest()
    assert res.output_sha256 == expected
    # and must NOT be the old non-replayable err:{exc} digest
    assert res.output_sha256 != hashlib.sha256(b"err:daemon died").hexdigest()


def test_linker_date_provider_output_sha_matches_rule_based_formula():
    """v0.7.0 fix-link-audit-date-provider-output-sha-equals-input — for a
    DATE/PROVIDER entity the link op's output_sha256 must follow the SAME
    rule-based output formula (_sha(f"{code}|{sys}|{conf}")) as the
    never-available path and the v0.6.0 except path, so a regulator replaying
    via that formula reproduces the recorded digest. Previously the
    DATE/PROVIDER branch recorded _sha(span), which (a) equals the link op's
    input_sha256 (sha256_text(r.text_span) in timeline.py, span==r.text_span),
    making the link op indistinguishable from a no-op, and (b) diverged from
    the rule-based formula, so a regulator replaying via that formula got a
    non-matching digest — the same non-replayable-link defect class as the
    v0.6.0 fix-llm-link-error-output-sha-non-replayable.
    """
    lk = Linker()
    span = "01/15/2024"
    res = lk.link(span, EntityType.DATE)
    assert res.normalized_code == span.strip()
    assert res.code_sys == CodeSystem.UNKNOWN
    assert res.confidence == 0.0

    expected = hashlib.sha256(
        f"{res.normalized_code}|{res.code_sys.value}|{res.confidence}".encode("utf-8")
    ).hexdigest()
    assert res.output_sha256 == expected
    # the link op's output must NOT equal the input span hash (no-op)
    assert res.output_sha256 != hashlib.sha256(span.encode("utf-8")).hexdigest()


def test_rule_based_coder_prefers_leading_diagnosis():
    """v0.10.0 fix-rule-based-code-first-substring-wins — a span that leads with
    a specific diagnosis must not fall back to a generic key that happens to
    appear earlier in the lookup table. "type 1 diabetes mellitus" previously
    returned E11.9 (type 2 diabetes) with confidence 0.70."""
    code, sys_, conf = rule_based_code("type 1 diabetes mellitus", EntityType.CONDITION)
    assert code == "E10.9"
    assert sys_ == CodeSystem.ICD10
    assert conf == 0.70


def test_rule_based_coder_prefers_longest_drug_name():
    """v0.10.0 fix-rule-based-code-first-substring-wins — a span naming a
    specific formulation must code to that formulation, not the first generic
    drug key contained in it ("insulin lispro 100 units" previously -> 253182,
    plain insulin, instead of 253145)."""
    code, sys_, conf = rule_based_code("insulin lispro 100 units", EntityType.MEDICATION)
    assert code == "253145"
    assert sys_ == CodeSystem.RXNORM
    assert conf == 0.70


# ---------------------------------------------------------------------------
# v0.11.0 — phi_egress attestation + malformed LLM reply field fallback
# ---------------------------------------------------------------------------


def _linker_with_chat(content, host="http://127.0.0.1:11434"):
    lk = Linker(host=host)
    lk._available = True
    fake_client = type(
        "C",
        (),
        {
            "chat": lambda self, *a, **k: {"message": {"content": content}},
            "list": lambda self: {},
        },
    )()
    lk._client = fake_client
    return lk


def test_linker_marks_non_loopback_chat_attempt_phi_egress():
    """v0.11.0 m1_fix_phi_egress_attestation — a chat call attempted against a
    non-loopback configured host records phi_egress=True on the LinkResult."""
    lk = _linker_with_chat(
        '{"code": "E11.9", "system": "ICD-10", "confidence": 0.9}',
        host="http://10.0.0.5:11434",
    )
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.llm_model_id == DEFAULT_MODEL
    assert res.phi_egress is True


@pytest.mark.parametrize(
    "host",
    [
        "http://127.0.0.1:11434",
        "http://localhost:11434",
        "http://[::1]:11434",
        "http://127.0.0.2:11434",
    ],
)
def test_linker_loopback_chat_keeps_phi_egress_false(host):
    """v0.11.0 m1 — loopback hosts (127.0.0.0/8, localhost, ::1) keep the flag
    False."""
    lk = _linker_with_chat(
        '{"code": "E11.9", "system": "ICD-10", "confidence": 0.9}', host=host
    )
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.llm_model_id == DEFAULT_MODEL
    assert res.phi_egress is False


def test_linker_rule_based_fallback_keeps_phi_egress_false():
    """v0.11.0 m1 — when no chat call is attempted (Ollama unavailable), a
    non-loopback configured host still records phi_egress=False."""
    lk = Linker(host="http://10.0.0.5:11434")
    lk._available = False
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.llm_model_id == "rule-based"
    assert res.phi_egress is False


@pytest.mark.parametrize(
    "content",
    [
        '{"code": "E11.9", "system": "ICD-10", "confidence": "high"}',
        '{"code": "E11.9", "system": "ICD-10", "confidence": ["high"]}',
    ],
)
def test_linker_malformed_confidence_falls_back_to_rule_based(content):
    """v0.11.0 m7_fix_llm_confidence_malformed_fallback — a JSON reply whose
    confidence field is a string/list must degrade to the replayable
    rule-based result instead of raising ValueError out of ingest/eval."""
    lk = _linker_with_chat(content)
    res = lk.link("diabetes", EntityType.CONDITION)
    rb_code, rb_sys, rb_conf = rule_based_code("diabetes", EntityType.CONDITION)
    assert res.normalized_code == rb_code
    assert res.code_sys == rb_sys
    assert res.confidence == rb_conf
    assert res.llm_model_id == "rule-based"
    assert res.prompt_sha256  # the LLM attempt is still auditable
    expected = hashlib.sha256(
        f"{rb_code}|{rb_sys.value}|{rb_conf}".encode("utf-8")
    ).hexdigest()
    assert res.output_sha256 == expected


def test_linker_valid_numeric_confidence_keeps_llm_result():
    """v0.11.0 m7 control — a valid numeric confidence still returns the LLM
    result unchanged."""
    lk = _linker_with_chat('{"code": "E11.9", "system": "ICD-10", "confidence": 0.9}')
    res = lk.link("diabetes", EntityType.CONDITION)
    assert res.llm_model_id == DEFAULT_MODEL
    assert res.normalized_code == "E11.9"
    assert res.confidence == 0.9
