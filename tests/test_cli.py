"""m2: CLI commands (init / ingest / timeline / audit / eval / version)."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from clinrec.cli import app

runner = CliRunner()


def _install_fake_ollama(monkeypatch, *, list_ok=True, chat=None):
    """Replace the ollama module used by Linker._get_client with a stub.

    ``chat(prompt)`` returns the response dict or raises; ``list_ok=False``
    makes the availability probe fail. Returns a record of hosts/models/prompts.
    """
    calls = {"hosts": [], "models": [], "prompts": []}

    class _Client:
        def __init__(self, host):
            calls["hosts"].append(host)

        def list(self):
            if not list_ok:
                raise ConnectionError("ollama down")
            return {}

        def chat(self, model, messages, options=None):
            prompt = messages[-1]["content"] if messages else ""
            calls["models"].append(model)
            calls["prompts"].append(prompt)
            return chat(prompt)

    fake = types.SimpleNamespace(Client=_Client)
    monkeypatch.setitem(sys.modules, "ollama", fake)
    return calls


def _ok_chat(_prompt):
    return {"message": {"content": '{"code": "E11.9", "system": "ICD-10", "confidence": 0.9}'}}


def _write_sample(folder: Path) -> None:
    (folder / "fax1.txt").write_text(
        "Patient seen 01/15/2024. Dr. Jane Smith noted diabetes. Started metformin 500 mg. denies chest pain.",
        encoding="utf-8",
    )
    (folder / "fax2.txt").write_text(
        "02/20/2024 follow-up. Hypertension now controlled. Continue lisinopril. history of stroke.",
        encoding="utf-8",
    )
    # a re-fax (duplicate content, different filename) to exercise dedup
    (folder / "fax1_refax.txt").write_text(
        "  patient seen 01/15/2024. dr. jane smith noted diabetes.   started metformin 500 mg. denies chest pain.\n",
        encoding="utf-8",
    )


def test_cli_version():
    res = runner.invoke(app, ["version"])
    assert res.exit_code == 0
    assert "0.11.0" in res.stdout


def test_cli_version_flag():
    """v0.10.0 — the conventional --version flag exists alongside the version
    subcommand and reports the same number."""
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert "0.11.0" in res.stdout


def test_cli_init_writes_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["init"])
    assert res.exit_code == 0
    cfg = tmp_path / "clinrec.toml"
    assert cfg.exists()
    body = cfg.read_text()
    assert "ollama_host" in body
    assert "llama3.1:8b-instruct" in body
    # v0.9.0 fix-init-clobbers-state-dir: a fresh init still writes the default
    assert 'state_dir = ".clinrec"' in body


def test_cli_init_preserves_custom_state_dir(tmp_path, monkeypatch):
    """v0.9.0 fix-init-clobbers-state-dir — state_dir has no CLI flag (hand-
    editing clinrec.toml is the only way to set it) and v0.8.0 made it the
    honored round-trip location for every command; re-running init to change
    the Ollama endpoint must keep it instead of silently resetting it to
    '.clinrec' and orphaning the operator's state directory."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://10.0.0.5:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = "custom-state"\n',
        encoding="utf-8",
    )
    res = runner.invoke(app, ["init", "--host", "http://127.0.0.1:1"])
    assert res.exit_code == 0, res.stdout
    body = (tmp_path / "clinrec.toml").read_text()
    assert 'state_dir = "custom-state"' in body
    # init's managed keys still update from the CLI options
    assert 'ollama_host = "http://127.0.0.1:1"' in body


def test_cli_ingest_creates_state_and_summary(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)

    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.stdout
    assert "Ingest summary" in res.stdout
    assert "records" in res.stdout
    # state file written
    state = tmp_path / ".clinrec" / "state.json"
    assert state.exists()
    payload = json.loads(state.read_text())
    assert payload["records"]
    assert payload["events"]
    assert payload["audit_chain"]


def test_cli_ingest_reports_duplicate_count(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    res = runner.invoke(app, ["ingest", str(sample)])
    assert "1" in res.stdout  # 1 duplicate skipped


def test_cli_audit_export_jsonl(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    out_path = tmp_path / "audit.jsonl"
    res = runner.invoke(app, ["audit", "--export", str(out_path)])
    assert res.exit_code == 0, res.stdout
    assert out_path.exists()
    lines = out_path.read_text().strip().splitlines()
    assert len(lines) > 0
    for line in lines:
        row = json.loads(line)
        assert row["phi_egress"] is False
    assert "phi_egress flags recorded: none" in res.stdout
    assert "PASS" in res.stdout


def test_cli_timeline_runs_tui(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    # drive the TUI by piping 'q' to quit immediately
    res = runner.invoke(app, ["timeline"], input="q\n")
    assert res.exit_code == 0
    assert "Clinical Timeline" in res.stdout or "No timeline events" in res.stdout


def test_cli_timeline_json(tmp_path, monkeypatch):
    # v0.4.0 feat-timeline-json-export: --json emits the de-duplicated
    # timeline events as a JSON array that round-trips into a list.
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    res = runner.invoke(app, ["timeline", "--json"])
    assert res.exit_code == 0, res.stdout
    events = json.loads(res.stdout)
    assert isinstance(events, list)
    assert len(events) >= 1
    # each event carries the regulator-reviewable fields
    for ev in events:
        assert "event_id" in ev
        assert "entity_type" in ev
        assert "normalized_code" in ev
        assert "status" in ev


def test_cli_eval_runs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["eval"])
    assert res.exit_code == 0, res.stdout
    assert "Eval" in res.stdout
    assert "PASS" in res.stdout


def test_cli_timeline_without_state_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["timeline"])
    assert res.exit_code == 1
    assert "No state" in res.stdout or "ingest" in res.stdout


def test_cli_audit_without_state_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["audit"])
    assert res.exit_code == 1


def test_cli_help():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "ingest" in res.stdout
    assert "timeline" in res.stdout
    assert "audit" in res.stdout


def test_cli_ingest_audit_binds_file_bytes_and_raw_text(tmp_path, monkeypatch):
    """v0.5.0 fix-ingest-audit-output-hash-mismatch — the ingest audit op's
    output_sha256 must equal sha256(rec.ocr_text) (the raw NER input) and its
    input_sha256 must equal the byte-level file hash, not the lossy normalized
    dedup hash. Previously both were rec.content_sha256, which NER never
    consumed, so a regulator replaying the chain could not match the ingest
    output to the NER input.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    fax = sample / "fax1.txt"
    fax.write_text(
        "Patient seen 01/15/2024. Dr. Jane Smith noted diabetes.", encoding="utf-8"
    )
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.stdout

    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    ingest_entries = [e for e in payload["audit_chain"] if e["op"] == "ingest"]
    assert ingest_entries, "no ingest audit entry"
    rec = payload["records"][0]

    from clinrec.audit import sha256_text
    from clinrec.ingest import file_sha256

    # output is the raw extracted text (the actual NER input), not the dedup hash
    assert ingest_entries[0]["output_sha256"] == sha256_text(rec["ocr_text"])
    assert ingest_entries[0]["output_sha256"] != rec["content_sha256"]
    # input is the byte-level file fingerprint, binding the original fax bytes
    assert ingest_entries[0]["input_sha256"] == file_sha256(fax)


def test_cli_ingest_ner_audit_binds_raw_text_input(tmp_path, monkeypatch):
    """v0.7.0 fix-ner-audit-input-hash-uses-dedup-key — the ner audit op's
    input_sha256 must equal sha256(rec.ocr_text) (the actual NER input, exposed
    on the Record as raw_text_sha256), NOT rec.content_sha256 (the lossy
    whitespace-collapsed/lowercased dedup key). The v0.5.0 ingest fix made the
    ingest op's output_sha256 bind the raw text; the ner op (which actually
    consumes rec.ocr_text) must bind the SAME raw-text hash as its input, so
    the ingest->ner chain link is verifiably intact (ingest.output ==
    ner.input == raw_text_sha256). Previously the ner op recorded the dedup
    key, so a regulator replaying the ner op hashed the actual NER input and
    got a non-matching digest.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    fax = sample / "fax1.txt"
    # uppercase + double-space so the normalized dedup key differs from the raw
    # text hash (exposes the bug; a pure-lowercase single-space record would mask it)
    fax.write_text(
        "Patient seen 01/15/2024.  Dr. Jane Smith noted Diabetes.  Started metformin 500 mg.",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.stdout

    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    ner_entries = [e for e in payload["audit_chain"] if e["op"] == "ner"]
    assert ner_entries, "no ner audit entry"
    ingest_entries = [e for e in payload["audit_chain"] if e["op"] == "ingest"]
    assert ingest_entries, "no ingest audit entry"
    rec = payload["records"][0]

    from clinrec.audit import sha256_text

    # the ner op binds the actual NER input (raw extracted text), not the dedup key
    assert ner_entries[0]["input_sha256"] == sha256_text(rec["ocr_text"])
    assert ner_entries[0]["input_sha256"] == rec["raw_text_sha256"]
    assert ner_entries[0]["input_sha256"] != rec["content_sha256"]
    # the ingest->ner chain link is intact: ingest output == ner input (raw text)
    assert ingest_entries[0]["output_sha256"] == ner_entries[0]["input_sha256"]


def test_cli_audit_verify_pass_on_clean_chain(tmp_path, monkeypatch):
    """v0.5.0 feature-audit-verify-cli — a clean saved chain verifies PASS (exit 0)
    from the CLI, so a regulator can independently attest the chain without Python.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    state = tmp_path / ".clinrec" / "state.json"
    res = runner.invoke(app, ["audit", "--verify", str(state)])
    assert res.exit_code == 0, res.stdout
    assert "PASS" in res.stdout
    assert "audit chain integrity" in res.stdout


def test_cli_audit_verify_fails_on_tampered_chain(tmp_path, monkeypatch):
    """v0.5.0 feature-audit-verify-cli (golden test) — a tampered state.json
    exits non-zero with a diagnostic naming the first broken link's index +
    op. Tampering a link op's prompt_sha256 also exercises
    fix-chain-hash-omits-prompt-sha at the CLI level.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    state = tmp_path / ".clinrec" / "state.json"
    payload = json.loads(state.read_text())
    # tamper the first link op's prompt_sha256 in the saved chain
    link_idx = next(
        i for i, e in enumerate(payload["audit_chain"]) if e["op"] == "link"
    )
    payload["audit_chain"][link_idx]["prompt_sha256"] = "x" * 64
    state.write_text(json.dumps(payload), encoding="utf-8")

    res = runner.invoke(app, ["audit", "--verify", str(state)])
    assert res.exit_code == 1, res.stdout
    assert "FAIL" in res.stdout
    assert "broken at index" in res.stdout
    assert "link" in res.stdout  # the tampered op


def test_cli_audit_verify_missing_file_errors(tmp_path, monkeypatch):
    """v0.5.0 feature-audit-verify-cli — a missing state path exits non-zero."""
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["audit", "--verify", str(tmp_path / "nope.json")])
    assert res.exit_code == 1
    assert "not found" in res.stdout


def test_cli_ingest_rtf_records_striprtf_extractor_and_replayable_sha(tmp_path, monkeypatch):
    """v0.6.0 fix-rtf-ingest-audit-wrong-extractor-id — ingesting a .rtf
    records the striprtf extractor id (not the catch-all 'text'), and the
    ingest output_sha256 matches a regulator replay that re-runs striprtf on
    the raw RTF markup — NOT a path.read_text replay of the raw markup. The
    v0.3.0 RTF fix added _read_rtf without updating the mime->extractor
    mapping, so a regulator replaying with path.read_text could not match the
    recorded output_sha256.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    rtf_path = sample / "note.rtf"
    rtf_body = r"{\rtf1\ansi\deff0 {\fonttbl {\f0 Helvetica;}} \f0 Patient has diabetes. Started metformin 500 mg.}"
    rtf_path.write_text(rtf_body, encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.stdout

    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    ingest_entries = [e for e in payload["audit_chain"] if e["op"] == "ingest"]
    assert ingest_entries, "no ingest audit entry"

    # the audit records the extractor that actually produced the text
    assert ingest_entries[0]["llm_model_id"] == "striprtf"

    from clinrec.audit import sha256_text
    from striprtf.striprtf import rtf_to_text

    cleaned = rtf_to_text(rtf_body)
    rec = payload["records"][0]
    # the recorded output is the striprtf-cleaned text (the actual NER input)
    assert rec["ocr_text"] == cleaned
    # a regulator replaying via striprtf reproduces the recorded digest
    assert ingest_entries[0]["output_sha256"] == sha256_text(cleaned)
    # a path.read_text replay (raw RTF markup) does NOT match
    assert ingest_entries[0]["output_sha256"] != sha256_text(rtf_body)


def test_cli_audit_verify_fails_on_phi_egress_tampered(tmp_path, monkeypatch):
    """v0.6.0 fix-audit-verify-omits-phi-egress-invariant — the linked
    chain hash deliberately excludes phi_egress, so first_broken_link()
    alone could not detect a flipped phi_egress=True and --verify printed
    PASS / exit 0 for a chain recording a PHI-egress event, hiding the
    primitive's headline compliance guarantee. --verify now also calls
    verify_invariant(), so a tampered state.json with phi_egress flipped
    True FAILS (non-zero) with the invariant diagnostic.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "sample-records"
    sample.mkdir()
    _write_sample(sample)
    runner.invoke(app, ["ingest", str(sample)])
    state = tmp_path / ".clinrec" / "state.json"
    payload = json.loads(state.read_text())
    # flip one entry's phi_egress to True (the chain hash does NOT cover this
    # field, so first_broken_link() alone still returns None / PASS)
    link_idx = next(
        i for i, e in enumerate(payload["audit_chain"]) if e["op"] == "link"
    )
    payload["audit_chain"][link_idx]["phi_egress"] = True
    state.write_text(json.dumps(payload), encoding="utf-8")

    res = runner.invoke(app, ["audit", "--verify", str(state)])
    assert res.exit_code == 1, res.stdout
    assert "FAIL" in res.stdout
    assert "phi_egress" in res.stdout
    assert "invariant" in res.stdout


def test_cli_ingest_missing_folder_clean_error(tmp_path, monkeypatch):
    """v0.8.0 fix-ingest-bad-folder-traceback — a missing/invalid folder is
    the most common first-run error (the README quickstart's first argument);
    it must exit 1 with a clean message, not a raw NotADirectoryError
    traceback, mirroring every other user-input failure in this CLI."""
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["ingest", str(tmp_path / "nope")])
    assert res.exit_code == 1
    assert "not a directory" in res.stdout
    # a clean typer.Exit (SystemExit), not the unhandled NotADirectoryError
    # that previously propagated out of ingest_folder
    assert not isinstance(res.exception, NotADirectoryError)


def test_cli_state_dir_config_roundtrip(tmp_path, monkeypatch):
    """v0.8.0 fix-state-dir-config-ignored-on-read — ingest honors the
    clinrec.toml state_dir; timeline and audit must read the state from the
    SAME configured directory instead of the hardcoded ./.clinrec default
    (previously both readers exited 1 with a false 'No state found')."""
    monkeypatch.chdir(tmp_path)
    # a dead loopback port keeps the linker deterministically rule-based
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:1"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = "custom-state"\n',
        encoding="utf-8",
    )
    sample = tmp_path / "records"
    sample.mkdir()
    _write_sample(sample)

    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.stdout
    assert (tmp_path / "custom-state" / "state.json").exists()
    assert not (tmp_path / ".clinrec").exists()  # state went to the config dir

    res = runner.invoke(app, ["timeline", "--json"])
    assert res.exit_code == 0, res.output
    events = json.loads(res.stdout)
    assert len(events) > 0
    assert not (tmp_path / ".clinrec").exists()  # reader did not fall back

    res = runner.invoke(app, ["audit", "--export", str(tmp_path / "audit.jsonl")])
    assert res.exit_code == 0, res.output
    lines = (tmp_path / "audit.jsonl").read_text().strip().splitlines()
    assert len(lines) > 0


def test_cli_audit_verify_malformed_state_clean_error(tmp_path, monkeypatch):
    """v0.9.0 fix-audit-verify-malformed-state-traceback — a structurally
    corrupt (yet valid-JSON) state file must exit 1 with a clean FAIL naming
    the path, not leak the raw KeyError/TypeError/ValidationError traceback
    that AuditChain.from_state raises for malformed rows. --verify is the
    regulator's attestation surface; a corrupt chain is exactly what it must
    report cleanly, mirroring every other user-input failure in this CLI."""
    monkeypatch.chdir(tmp_path)
    malformed_files = [
        # a row missing audit_id (the reproduced KeyError)
        '{"audit_chain": [{"op": "ingest", "input_sha256": "abc"}]}',
        # audit_chain not a list
        '{"audit_chain": "not-a-list"}',
        # wrong-typed field (pydantic ValidationError)
        '{"audit_chain": [{"audit_id": "a1", "op": "ingest", "input_sha256": 123}]}',
    ]
    for i, payload in enumerate(malformed_files):
        bad = tmp_path / f"bad{i}.json"
        bad.write_text(payload, encoding="utf-8")
        res = runner.invoke(app, ["audit", "--verify", str(bad)])
        assert res.exit_code == 1, res.stdout
        assert "could not parse state file" in res.stdout
        assert "Traceback" not in res.output


def test_cli_eval_missing_gold_clean_error(tmp_path, monkeypatch):
    """v0.9.0 fix-eval-gold-path-silent-fallback — an explicitly requested
    gold file that does not exist is a clean CLI error (exit 1), not a silent
    exit-0 report scoring the embedded gold set with no indication that the
    requested file was never read."""
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["eval", "--gold", "missing-gold.jsonl"])
    assert res.exit_code == 1
    assert "gold file not found" in res.stdout
    # no eval report is printed over the wrong (embedded) set
    assert "ClinRec Eval" not in res.stdout
    assert "Traceback" not in res.output


def test_cli_eval_empty_gold_errors(tmp_path, monkeypatch):
    """v0.10.0 fix-eval-empty-gold-set-passes — an empty (or wholly
    unparsable) gold set is a clean error, never an exit-0 PASS over 0 items."""
    monkeypatch.chdir(tmp_path)
    gold = tmp_path / "empty.jsonl"
    gold.write_text("", encoding="utf-8")
    res = runner.invoke(app, ["eval", "--gold", str(gold)])
    assert res.exit_code == 1, res.stdout
    assert "no scorable gold items" in res.stdout
    assert "PASS" not in res.stdout


def test_cli_audit_verify_rejects_empty_chain(tmp_path, monkeypatch):
    """v0.10.0 fix-audit-verify-empty-chain-pass — --verify is an attestation
    surface; a readable JSON file with no audit entries must FAIL, not print
    PASS over zero evidence."""
    monkeypatch.chdir(tmp_path)
    payloads = ["{}", '{"audit_chain": []}', '{"config": {"ollama_host": "x"}}']
    for i, payload in enumerate(payloads):
        p = tmp_path / f"empty{i}.json"
        p.write_text(payload, encoding="utf-8")
        res = runner.invoke(app, ["audit", "--verify", str(p)])
        assert res.exit_code == 1, res.stdout
        assert "no audit entries" in res.stdout
        assert "PASS" not in res.stdout


def test_cli_timeline_corrupt_state_clean_error(tmp_path, monkeypatch):
    """v0.10.0 fix-state-load-corrupt-traceback — a truncated state.json is the
    same failure class v0.9.0 fixed for --verify; the default read path must
    also report it cleanly instead of leaking a JSONDecodeError traceback."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".clinrec").mkdir()
    (tmp_path / ".clinrec" / "state.json").write_text('{"records": [', encoding="utf-8")
    res = runner.invoke(app, ["timeline"])
    assert res.exit_code == 1, res.output
    assert "could not read state" in res.stdout
    assert "Traceback" not in res.output


def test_cli_audit_corrupt_state_clean_error(tmp_path, monkeypatch):
    """v0.10.0 fix-state-load-corrupt-traceback — same clean error on the
    audit read path, including a valid-JSON document of the wrong shape."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".clinrec").mkdir()
    (tmp_path / ".clinrec" / "state.json").write_text("[]", encoding="utf-8")
    res = runner.invoke(app, ["audit"])
    assert res.exit_code == 1, res.output
    assert "could not read state" in res.stdout
    assert "Traceback" not in res.output


def test_cli_timeline_json_mixed_historical_current_is_active(tmp_path, monkeypatch):
    """v0.11.0 m2_fix_event_status_per_span_historical — a merged event whose
    evidence holds both a historical mention and a current non-negated mention
    must be ACTIVE, not RESOLVED. Previously one historical span in the group
    flipped the whole I48.91 event to "resolved" and discarded the current
    mention in the status decision.
    """
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "encounter.txt").write_text(
        "2024-01-15. Patient reports history of atrial fibrillation. "
        "Assessment: atrial fibrillation — rate controlled on metoprolol. Continue warfarin.",
        encoding="utf-8",
    )
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    res = runner.invoke(app, ["timeline", "--json"])
    assert res.exit_code == 0, res.output
    events = json.loads(res.stdout)
    afib = [ev for ev in events if ev["normalized_code"] == "I48.91"]
    assert afib, f"no I48.91 event in {events}"
    assert afib[0]["status"] == "active"
    # both non-negated mentions remain attached as evidence spans
    non_negated = [s for s in afib[0]["evidence_spans"] if not s["is_negated"]]
    assert len(non_negated) == 2


# ---------------------------------------------------------------------------
# v0.11.0 — phi_egress attestation, state merging, atomic save, config TOML,
# observed linker engine, eval config wiring
# ---------------------------------------------------------------------------


def test_cli_ingest_non_loopback_host_records_phi_egress(tmp_path, monkeypatch):
    """v0.11.0 m1_fix_phi_egress_attestation — a chat call attempted against a
    non-loopback configured host sets phi_egress=True on the link audit entry
    (persisted in state.json); audit --export reports the flagged entry and
    never prints the old "no PHI ever left the host" claim."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://10.0.0.5:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    calls = _install_fake_ollama(monkeypatch, chat=_ok_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text(
        "Patient seen 01/15/2024. Dr. Jane Smith noted diabetes.", encoding="utf-8"
    )
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert calls["hosts"] == ["http://10.0.0.5:11434"]
    assert any("diabetes" in p for p in calls["prompts"])

    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    link_entries = [e for e in payload["audit_chain"] if e["op"] == "link"]
    flagged = [e for e in link_entries if e["phi_egress"]]
    assert flagged, "non-loopback chat attempt must set phi_egress=True"

    out = tmp_path / "audit.jsonl"
    exp = runner.invoke(app, ["audit", "--export", str(out)])
    assert exp.exit_code == 0, exp.output
    assert "phi_egress flags recorded: 1" in exp.stdout
    assert "no PHI ever left the host" not in exp.stdout
    assert "no PHI egress" not in exp.stdout


def test_cli_ingest_loopback_chat_keeps_phi_egress_false_and_truthful_text(
    tmp_path, monkeypatch
):
    """v0.11.0 m1_fix_phi_egress_attestation — a loopback chat call keeps every
    link audit entry phi_egress=False, and the ingest summary, TUI header and
    audit --export message state only that no phi_egress flags were recorded
    (referencing the README boundary), never the old no-egress PASS claim."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    _install_fake_ollama(monkeypatch, chat=_ok_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text(
        "Patient seen 01/15/2024. Dr. Jane Smith noted diabetes.", encoding="utf-8"
    )
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert "phi_egress flags recorded: none" in res.stdout
    assert "no PHI ever left the host" not in res.stdout
    assert "no PHI egress" not in res.stdout

    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    link_entries = [e for e in payload["audit_chain"] if e["op"] == "link"]
    assert link_entries
    assert all(e["phi_egress"] is False for e in link_entries)

    exp = runner.invoke(app, ["audit", "--export", str(tmp_path / "audit.jsonl")])
    assert exp.exit_code == 0, exp.output
    assert "phi_egress flags recorded: none" in exp.stdout
    assert "no PHI ever left the host" not in exp.stdout
    assert "no PHI egress" not in exp.stdout

    tui = runner.invoke(app, ["timeline"], input="q\n")
    assert tui.exit_code == 0, tui.output
    assert "phi_egress flags recorded: none" in tui.stdout
    assert "no PHI egress" not in tui.stdout


def test_cli_ingest_merges_persisted_state_and_dedups_refax(tmp_path, monkeypatch):
    """v0.11.0 m3_fix_ingest_merges_persisted_state — a later ingest merges the
    persisted timeline and dedup set instead of overwriting them; a re-fax of
    an earlier record reports duplicates skipped and leaves the state intact."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:1"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    folder_a = tmp_path / "folder_a"
    folder_a.mkdir()
    (folder_a / "fax_a.txt").write_text(
        "01/15/2024. Diabetes. Metformin.", encoding="utf-8"
    )
    folder_b = tmp_path / "folder_b"
    folder_b.mkdir()
    (folder_b / "fax_b.txt").write_text(
        "02/20/2024. Hypertension. Lisinopril.", encoding="utf-8"
    )

    res1 = runner.invoke(app, ["ingest", str(folder_a)])
    assert res1.exit_code == 0, res1.output
    res2 = runner.invoke(app, ["ingest", str(folder_b)])
    assert res2.exit_code == 0, res2.output

    state_path = tmp_path / ".clinrec" / "state.json"
    payload = json.loads(state_path.read_text())
    assert len(payload["records"]) == 2
    assert len(payload["events"]) == 4
    assert len([e for e in payload["audit_chain"] if e["op"] == "ingest"]) == 2
    verify = runner.invoke(app, ["audit", "--verify", str(state_path)])
    assert verify.exit_code == 0, verify.output

    # third ingest: whitespace/case re-fax of folder_a -> duplicate, state unchanged
    folder_c = tmp_path / "folder_c"
    folder_c.mkdir()
    (folder_c / "fax_a_refax.txt").write_text(
        "  01/15/2024.  DIABETES.  METFORMIN. \n", encoding="utf-8"
    )
    res3 = runner.invoke(app, ["ingest", str(folder_c)])
    assert res3.exit_code == 0, res3.output
    assert "duplicates skipped" in res3.stdout
    after = json.loads(state_path.read_text())
    assert len(after["records"]) == 2
    assert len(after["events"]) == 4
    assert after["dedup"]["duplicates_seen"] == 1
    from clinrec.dedup import content_sha256

    seen = set(after["dedup"]["seen"])
    assert content_sha256("01/15/2024. Diabetes. Metformin.") in seen
    assert content_sha256("02/20/2024. Hypertension. Lisinopril.") in seen
    assert after["audit_chain"] == payload["audit_chain"]


def test_cli_ingest_malformed_llm_confidence_falls_back(tmp_path, monkeypatch):
    """v0.11.0 m7_fix_llm_confidence_malformed_fallback — a JSON reply with a
    string confidence degrades to the rule-based LinkResult and ingest/eval
    complete cleanly instead of aborting on ValueError."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )

    def bad_chat(_prompt):
        return {
            "message": {
                "content": '{"code": "E11.9", "system": "ICD-10", "confidence": "high"}'
            }
        }

    _install_fake_ollama(monkeypatch, chat=bad_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("01/15/2024. Diabetes.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert "Traceback" not in res.output
    state_path = tmp_path / ".clinrec" / "state.json"
    assert state_path.exists()
    payload = json.loads(state_path.read_text())
    link_entries = [e for e in payload["audit_chain"] if e["op"] == "link"]
    assert link_entries and all(e["llm_model_id"] == "rule-based" for e in link_entries)

    ev = runner.invoke(app, ["eval"])
    assert ev.exit_code == 0, ev.output
    assert "Traceback" not in ev.output


def test_cli_ingest_summary_reports_rule_based_fallback_after_probe(
    tmp_path, monkeypatch
):
    """v0.11.0 m8_fix_ingest_summary_observed_engine — list() succeeds but every
    chat() fails: all links are rule-based and the summary says
    'rule-based (ollama fallback)', not 'ollama'."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )

    def fail_chat(_prompt):
        raise RuntimeError("model not found")

    calls = _install_fake_ollama(monkeypatch, list_ok=True, chat=fail_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes. Metformin.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert calls["models"]  # the cached probe let chat() be attempted
    assert "rule-based (ollama fallback)" in res.stdout
    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    link_entries = [e for e in payload["audit_chain"] if e["op"] == "link"]
    assert link_entries and all(e["llm_model_id"] == "rule-based" for e in link_entries)


def test_cli_ingest_summary_reports_mixed_engines(tmp_path, monkeypatch):
    """v0.11.0 m8 — a mix of LLM and rule-based link results reports
    'ollama + rule-based fallback'."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )

    def mixed_chat(prompt):
        if "metformin" in prompt.lower():
            raise RuntimeError("model not found")
        return _ok_chat(prompt)

    _install_fake_ollama(monkeypatch, list_ok=True, chat=mixed_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes. Metformin.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert "ollama + rule-based fallback" in res.stdout


def test_cli_ingest_summary_reports_all_llm_engines(tmp_path, monkeypatch):
    """v0.11.0 m8 — when every coded link came from the LLM, the summary keeps
    the plain 'ollama' label (DATE/PROVIDER rule-based links do not count)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    _install_fake_ollama(monkeypatch, list_ok=True, chat=_ok_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes. Metformin.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert "linker engine" in res.stdout
    assert "ollama" in res.stdout
    assert "rule-based (ollama" not in res.stdout
    assert "ollama + rule-based" not in res.stdout


def test_cli_ingest_summary_reports_probe_failure(tmp_path, monkeypatch):
    """v0.11.0 m8 control — when the list() probe fails, the row stays
    'rule-based (ollama down)' and no chat call is attempted; the rule-based
    fallback keeps every link phi_egress=False."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://10.0.0.5:11434"\n'
        'ollama_model = "llama3.1:8b-instruct"\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    calls = _install_fake_ollama(monkeypatch, list_ok=False, chat=_ok_chat)
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes. Metformin.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert calls["models"] == []  # no chat attempted
    assert "rule-based (ollama down)" in res.stdout
    payload = json.loads((tmp_path / ".clinrec" / "state.json").read_text())
    link_entries = [e for e in payload["audit_chain"] if e["op"] == "link"]
    assert link_entries
    assert all(e["phi_egress"] is False for e in link_entries)


def test_cli_eval_uses_configured_ollama_host_and_model(tmp_path, monkeypatch):
    """v0.11.0 m9_fix_eval_uses_ollama_config — eval resolves ollama_host and
    ollama_model from clinrec.toml like ingest and never contacts the default
    host/model when configured otherwise."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:1"  # dead on purpose\n'
        'ollama_model = "custom-model"  # configured\n'
        'state_dir = ".clinrec"\n',
        encoding="utf-8",
    )
    calls = _install_fake_ollama(monkeypatch, chat=_ok_chat)
    res = runner.invoke(app, ["eval"])
    assert res.exit_code == 0, res.output
    assert calls["hosts"] == ["http://127.0.0.1:1"]
    assert set(calls["models"]) == {"custom-model"}
    assert "llama3.1:8b-instruct" not in calls["models"]


def test_cli_config_inline_comments_parse_correctly(tmp_path, monkeypatch):
    """v0.11.0 m10_fix_config_inline_toml_comments — TOML inline comments and a
    hand-edited state_dir parse with TOML rules; the state goes to the real
    directory name, not a comment-polluted one."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:1"  # on-prem box\n'
        'ollama_model = "custom-model"  # local model\n'
        'state_dir = "custom-state"  # local\n',
        encoding="utf-8",
    )
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 0, res.output
    assert (tmp_path / "custom-state" / "state.json").exists()
    assert not (tmp_path / ".clinrec").exists()


def test_cli_config_malformed_toml_clean_error(tmp_path, monkeypatch):
    """v0.11.0 m10 — malformed TOML is a clean error naming clinrec.toml."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text(
        'ollama_host = "http://127.0.0.1:1\n', encoding="utf-8"
    )
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 1, res.output
    assert "clinrec.toml" in res.stdout
    assert "Traceback" not in res.output


def test_cli_config_non_string_value_clean_error(tmp_path, monkeypatch):
    """v0.11.0 m10 — a non-string known config value is a clean error naming
    clinrec.toml rather than a silently corrupted value."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clinrec.toml").write_text("ollama_model = 123\n", encoding="utf-8")
    sample = tmp_path / "records"
    sample.mkdir()
    (sample / "fax.txt").write_text("Diabetes.", encoding="utf-8")
    res = runner.invoke(app, ["ingest", str(sample)])
    assert res.exit_code == 1, res.output
    assert "clinrec.toml" in res.stdout
    assert "Traceback" not in res.output
