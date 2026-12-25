"""``clinrec`` — the on-prem clinical-timeline CLI.

Commands:
  clinrec init                    detect Ollama, write ./clinrec.toml
  clinrec ingest <folder>         OCR + NER + link + dedup + assemble
  clinrec timeline                Rich TUI: browse events + audit chain
  clinrec audit --export <path>  emit regulator-reviewable audit.jsonl
  clinrec eval                    killer-falsifier quality harness
"""
from __future__ import annotations

import json
import logging
import tomllib
from datetime import date
from pathlib import Path
from typing import Optional

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .audit import AuditChain
from .dedup import Deduplicator
from .ingest import ingest_folder
from .llm import DEFAULT_HOST, DEFAULT_MODEL, Linker
from .models import ClinicalTimeline, EntityType
from .resolve import EntityExtractor
from .store import State, StateError
from .timeline import TimelineAssembler
from .tui import run_timeline_tui
from .eval import EmptyGoldSetError, GoldFileError, run_eval

app = typer.Typer(
    name="clinrec",
    help="On-prem primitive turning faxed/scanned PHI into a regulator-reviewable clinical timeline.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)
console = Console()
log = logging.getLogger("clinrec")

CONFIG_DEFAULTS = {
    "ollama_host": DEFAULT_HOST,
    "ollama_model": DEFAULT_MODEL,
    "state_dir": ".clinrec",
}


def _write_config(path: Path, host: str, model: str, state_dir: str = ".clinrec") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "# clinrec local config — operator-managed, never shipped.\n"
        "# Configure your local Ollama endpoint; egress is not enforced or monitored.\n"
        f'ollama_host = "{host}"\n'
        f'ollama_model = "{model}"\n'
        f'state_dir = "{state_dir}"\n'
    )
    path.write_text(body, encoding="utf-8")
    return path


def _read_config(path: Path) -> dict:
    """Parse clinrec.toml with TOML rules (inline comments, validation).

    v0.11.0 — m10_fix_config_inline_toml_comments: the previous line parser
    kept the closing quote and trailing ``# comment`` in the value, so a
    hand-edited ``ollama_host = "http://10.0.0.5:11434"  # on-prem box`` was
    passed to the Linker verbatim and ``state_dir`` created a literal
    directory named after the comment. Parse with the standard-library
    ``tomllib``, require the known keys to be strings, and report malformed
    TOML or wrong-typed values as a clean CLI error naming clinrec.toml.
    """
    if not path.exists():
        return dict(CONFIG_DEFAULTS)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        detail = " ".join(str(exc).split())
        console.print(f"[red]could not read clinrec.toml:[/red] {path} ({detail})")
        raise typer.Exit(code=1)
    cfg = dict(CONFIG_DEFAULTS)
    for key in CONFIG_DEFAULTS:
        if key in raw:
            if not isinstance(raw[key], str):
                console.print(
                    f"[red]invalid clinrec.toml:[/red] {path} ({key} must be a string)"
                )
                raise typer.Exit(code=1)
            cfg[key] = raw[key]
    return cfg


def _linker_from_config(cfg: dict) -> Linker:
    """Build the on-prem Linker from clinrec.toml (shared by ingest and eval).

    v0.11.0 — m9_fix_eval_uses_ollama_config: eval previously built a default
    Linker() and ignored clinrec.toml, while ingest honored the configured
    host/model. Both commands now resolve the same endpoint/model.
    """
    return Linker(
        model=cfg.get("ollama_model", DEFAULT_MODEL),
        host=cfg.get("ollama_host", DEFAULT_HOST),
    )


def _phi_egress_summary(entries) -> str:
    """Describe recorded phi_egress flags without claiming egress was blocked.

    v0.11.0 — m1_fix_phi_egress_attestation: a stored False is an audit field
    default, not evidence that no data left the host; report only what flags
    were recorded and point at the README boundary.
    """
    flagged = [e for e in entries if e.phi_egress]
    if not flagged:
        return (
            "phi_egress flags recorded: none "
            "(audit field only; egress is not enforced or monitored — see README)"
        )
    names = ", ".join(f"{e.op}:{e.audit_id}" for e in flagged[:3])
    more = f", +{len(flagged) - 3} more" if len(flagged) > 3 else ""
    return (
        f"phi_egress flags recorded: {len(flagged)} ({names}{more}) "
        "— see README: egress is not enforced or monitored"
    )


def _linker_engine_label(observed: set[str], linker: Linker) -> str:
    """Derive the ingest summary linker row from engines that actually linked.

    v0.11.0 — m8_fix_ingest_summary_observed_engine: the row previously said
    "ollama" whenever the cached list() probe succeeded, even if every chat()
    fell back to rule-based. Report the observed engines instead; with no
    observed links fall back to the availability label.
    """
    if not observed:
        return "ollama" if linker.is_available() else "rule-based (ollama down)"
    if observed == {"rule-based"}:
        if linker.is_available():
            return "rule-based (ollama fallback)"
        return "rule-based (ollama down)"
    if "rule-based" in observed:
        return "ollama + rule-based fallback"
    return "ollama"


def _state_from_config() -> State:
    """State read from the clinrec.toml ``state_dir`` — the same key ingest honors.

    v0.8.0 — fix-state-dir-config-ignored-on-read: the timeline and audit
    commands previously constructed ``State()`` bare, hardcoding the default
    ".clinrec", while ingest honored the configured ``state_dir``. An operator
    with a customized state_dir got a working ``clinrec ingest`` followed by
    "No state found" from every reader command.
    """
    cfg = _read_config(Path("clinrec.toml"))
    return State(cfg.get("state_dir", ".clinrec"))


def _load_state(state: State) -> tuple:
    """Load the persisted state or exit 1 with a clean message.

    v0.10.0 — fix-state-load-corrupt-traceback: a truncated or wrong-shaped
    state.json is operator-local working state, not a programming error. Both
    default read commands share this handler so the file format's failure mode
    is reported once, the same way ``audit --verify`` already reports a bad
    explicit path.
    """
    try:
        return state.load()
    except StateError as exc:
        console.print(f"[red]could not read state:[/red] {exc}")
        raise typer.Exit(code=1)


def _ingest_extractor_id(mime: str) -> str:
    """Map a record mime to the on-prem extractor that produced its text.

    Mirrors ingest.extract_text: pdfplumber for PDF, tesseract OCR for
    images, striprtf for .rtf, and path.read_text for everything else
    (.txt/.md). The audit docstring records the model id that produced the
    record, so a false id (e.g. 'text' for an .rtf whose output_sha256 is the
    sha of the striprtf-cleaned text) would mislead a regulator replaying it.

    v0.6.0 — fix-rtf-ingest-audit-wrong-extractor-id: the v0.3.0 RTF fix
    added _read_rtf (striprtf) but left .rtf falling through to 'text', so
    the audit recorded the wrong extractor and a regulator replaying with
    path.read_text on raw RTF markup could not match the recorded
    output_sha256. .rtf now maps to 'striprtf' to match ingest.extract_text.
    """
    if mime.startswith("image"):
        return "ocr+tesseract"
    if mime == "application/pdf":
        return "pdfplumber"
    if mime == "application/rtf":
        return "striprtf"
    return "text"


@app.command()
def init(
    host: str = typer.Option(DEFAULT_HOST, "--host", help="Ollama daemon URL."),
    model: str = typer.Option(DEFAULT_MODEL, "--model", help="Ollama model tag."),
) -> None:
    """Detect Ollama, validate the clinical NER engine, write ./clinrec.toml."""
    cfg_path = Path("clinrec.toml")
    # v0.9.0 — fix-init-clobbers-state-dir: state_dir has no CLI flag (hand-
    # editing clinrec.toml is the only way to set it) and v0.8.0 made it the
    # honored round-trip location for ingest/timeline/audit, so re-running
    # init to change the Ollama endpoint must not silently reset it.
    # _read_config merges the existing file over the defaults, preserving a
    # customized value while a fresh init still writes ".clinrec".
    _write_config(
        cfg_path, host, model, state_dir=_read_config(cfg_path).get("state_dir", ".clinrec")
    )
    console.print(f"[green]wrote[/green] {cfg_path}")

    # Probe Ollama (graceful — the linker falls back to rule-based if down).
    linker = Linker(model=model, host=host)
    if linker.is_available():
        console.print(f"[green]Ollama reachable[/green] at {host} (model tag: {model})")
        console.print(
            "  pull the model if not present: [cyan]ollama pull {0}[/cyan]".format(model)
        )
    else:
        console.print(
            f"[yellow]Ollama not reachable[/yellow] at {host} — "
            "clinrec will use the rule-based coder (degraded but functional)."
        )
        console.print("  start it with [cyan]ollama serve[/cyan] then [cyan]ollama pull {0}[/cyan]".format(model))

    # Validate the clinical NER engine (medspaCy vs fallback).
    extr = EntityExtractor()
    if extr.uses_medspacy:
        console.print("[green]medspaCy[/green] clinical NER pipeline loaded.")
    else:
        console.print(
            "[yellow]medspaCy not available[/yellow] — using the regex NER fallback. "
            "Install medspacy for production clinical NER."
        )
    console.print(
        Panel.fit(
            "[dim]Next: [cyan]clinrec ingest ./sample-records[/cyan] "
            "to OCR + NER + link + assemble a timeline.[/dim]",
            border_style="dim",
        )
    )


@app.command()
def ingest(
    folder: Path = typer.Argument(..., help="Folder of faxed/scanned records to ingest."),
    patient: str = typer.Option("patient-local", "--patient", help="Local patient pseudonym."),
) -> None:
    """OCR + content-hash dedup + medspaCy NER + on-prem link + timeline assemble."""
    cfg = _read_config(Path("clinrec.toml"))
    linker = _linker_from_config(cfg)
    extractor = EntityExtractor()
    state = State(cfg.get("state_dir", ".clinrec"))

    prior_timeline = None
    if state.exists():
        # v0.11.0 — m3_fix_ingest_merges_persisted_state: a later ingest in the
        # same state_dir merges into the persisted timeline and dedup set
        # instead of overwriting the previous records, entities, events and
        # audit history. Seed the deduper from the persisted seen hashes and
        # rebuild the audit chain from the prior entries so new entries chain
        # onto the existing tail.
        prior_timeline, dedup, _prior_cfg = _load_state(state)
        audit = AuditChain.from_state(
            [e.model_dump(mode="json") for e in prior_timeline.audit_chain]
        )
    else:
        dedup = Deduplicator()
        audit = AuditChain()

    console.rule(f"[bold]Ingesting[/bold] {folder}")
    # v0.8.0 — fix-ingest-bad-folder-traceback: a typo'd or missing folder is
    # the most common first-run error; print a clean message and exit 1 like
    # every other user-input failure in this CLI instead of leaking the raw
    # NotADirectoryError traceback from ingest_folder.
    try:
        records, dedup = ingest_folder(folder, dedup=dedup)
    except NotADirectoryError:
        console.print(f"[red]folder not found or not a directory:[/red] {folder}")
        raise typer.Exit(code=1)
    if not records and prior_timeline is None:
        console.print("[yellow]No records ingested (folder empty or all duplicates).[/yellow]")
        raise typer.Exit(code=1)

    for rec in records:
        # v0.5.0 — fix-ingest-audit-output-hash-mismatch: bind the byte-level
        # file fingerprint as input and the raw extracted-text hash (the actual
        # NER input, rec.ocr_text) as output, so a regulator replaying the chain
        # matches the ingest output to the NER input. Previously both were the
        # lossy normalized dedup hash (content_sha256), which NER never consumed.
        audit.record(
            op="ingest",
            input_sha256=rec.file_sha256,
            llm_model_id=_ingest_extractor_id(rec.mime),
            output_sha256=rec.raw_text_sha256,
        )

    new_entities = []
    timeline = prior_timeline
    if records:
        assembler = TimelineAssembler(extractor=extractor, linker=linker, audit=audit)
        assembled = assembler.assemble(records, patient_pseudonym=patient)
        new_entities = assembled.entities
        if prior_timeline is not None:
            # Merge the newly assembled records/entities/events into the
            # persisted timeline; assembled.audit_chain already carries the
            # prior entries plus this run's entries chained onto them.
            merged_events = sorted(
                list(prior_timeline.events) + list(assembled.events),
                key=lambda ev: (ev.onset_date or date.min, ev.normalized_code),
            )
            timeline = ClinicalTimeline(
                patient_pseudonym=assembled.patient_pseudonym,
                records=list(prior_timeline.records) + list(assembled.records),
                entities=list(prior_timeline.entities) + list(assembled.entities),
                events=merged_events,
                audit_chain=assembled.audit_chain,
                created_at=prior_timeline.created_at,
            )
        else:
            timeline = assembled

    state_path = state.save(timeline, dedup, config=cfg)

    observed_engines = {
        e.llm_model_id
        for e in new_entities
        if e.entity_type not in (EntityType.DATE, EntityType.PROVIDER)
    }

    summary = Table(title="Ingest summary", show_header=False)
    summary.add_column("k", style="cyan")
    summary.add_column("v", overflow="fold")
    summary.add_row("records", str(len(timeline.records)))
    summary.add_row("duplicates skipped", str(dedup.duplicates_seen))
    summary.add_row("entities (coded)", str(len(timeline.entities)))
    summary.add_row("timeline events (de-dup)", str(len(timeline.events)))
    summary.add_row("audit entries", str(len(timeline.audit_chain)))
    summary.add_row("phi_egress flags", _phi_egress_summary(timeline.audit_chain))
    summary.add_row("NER engine", "medspaCy" if extractor.uses_medspacy else "regex fallback")
    summary.add_row("linker engine", _linker_engine_label(observed_engines, linker))
    summary.add_row("state", str(state_path))
    console.print(summary)
    console.print(
        f"[dim]Browse: [cyan]clinrec timeline[/cyan]  ·  Export audit: "
        f"[cyan]clinrec audit --export audit.jsonl[/cyan][/dim]"
    )


@app.command()
def timeline(
    json_out: bool = typer.Option(
        False, "--json", help="Emit the de-duplicated timeline events as a JSON array on stdout instead of the TUI."
    ),
) -> None:
    """Browse the de-duplicated timeline (Rich TUI), or emit events as JSON."""
    # v0.8.0 — fix-state-dir-config-ignored-on-read: read the state from the
    # configured state_dir (same key ingest honors), not the hardcoded default.
    state = _state_from_config()
    if not state.exists():
        console.print("[yellow]No state found. Run [cyan]clinrec ingest <folder>[/cyan] first.[/yellow]")
        raise typer.Exit(code=1)
    tl, _dedup, _cfg = _load_state(state)
    if json_out:
        # v0.4.0 feat-timeline-json-export: machine-readable resolved timeline
        # for a regulator/CI/agent consumer (the TUI is human-only; audit
        # --export covers the audit chain, not the events themselves).
        typer.echo(json.dumps([e.model_dump(mode="json") for e in tl.events], indent=2, default=str))
        return
    run_timeline_tui(tl, console=console)


@app.command()
def audit(
    export: Optional[Path] = typer.Option(
        None, "--export", help="Write the regulator-reviewable audit log to this path (JSONL)."
    ),
    show: bool = typer.Option(False, "--show", help="Print the audit chain to stdout."),
    verify: Optional[Path] = typer.Option(
        None,
        "--verify",
        help="Independently verify a saved audit chain (state.json path); exit 0 (PASS) / 1 (FAIL + diagnostic).",
    ),
) -> None:
    """Inspect, export, or independently verify the regulator-reviewable audit chain."""
    # v0.5.0 — feature-audit-verify-cli: a regulator or CI workflow can
    # independently attest a saved chain's integrity from the CLI without
    # writing Python. Pairs with the chain-hash fix (the digest now covers
    # prompt_sha256 + ts); delegates to AuditChain.first_broken_link so the
    # digest formula lives in audit.py and the command stays thin.
    #
    # v0.6.0 — fix-audit-verify-omits-phi-egress-invariant: the linked chain
    # hash deliberately excludes phi_egress, so first_broken_link() alone
    # could not detect a flipped phi_egress=True and --verify printed PASS
    # exit 0 for a chain that records a PHI-egress event — hiding the
    # primitive's headline compliance guarantee. The --verify path now also
    # calls verify_invariant(), mirroring the --export path's dual
    # (chain + invariant) attestation.
    if verify is not None:
        if not verify.exists():
            console.print(f"[red]state file not found:[/red] {verify}")
            raise typer.Exit(code=1)
        try:
            data = json.loads(verify.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            console.print(f"[red]could not read state:[/red] {verify} ({exc})")
            raise typer.Exit(code=1)
        # v0.9.0 — fix-audit-verify-malformed-state-traceback: a structurally
        # corrupt (yet valid-JSON) state file — rows missing audit_id/op/
        # input_sha256, wrong-typed fields, or audit_chain not a list — must
        # print a clean FAIL like every other user-input failure, not leak the
        # raw KeyError/TypeError/AttributeError/ValidationError traceback that
        # AuditChain.from_state raises for malformed rows.
        rows = data.get("audit_chain", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            console.print(
                f"[red]FAIL[/red] — could not parse state file: {verify} "
                "(audit_chain must be a list)"
            )
            raise typer.Exit(code=1)
        # v0.10.0 — fix-audit-verify-empty-chain-pass: a readable JSON file with
        # no entries (a config, a truncated export, `{}`) previously produced
        # "PASS (0 entries)" because both chain checks are vacuously true on an
        # empty chain. Attesting zero entries is not an attestation.
        if not rows:
            console.print(
                f"[red]FAIL[/red] — no audit entries in state file: {verify}"
            )
            raise typer.Exit(code=1)
        try:
            chain = AuditChain.from_state(rows)
        except (KeyError, TypeError, AttributeError, ValidationError) as exc:
            detail = " ".join(str(exc).split())
            console.print(f"[red]FAIL[/red] — could not parse state file: {verify} ({detail})")
            raise typer.Exit(code=1)
        broken = chain.first_broken_link()
        if broken is not None:
            idx, entry = broken
            console.print(
                f"[red]FAIL[/red] — chain broken at index {idx} "
                f"(op={entry.op}, audit_id={entry.audit_id})."
            )
            raise typer.Exit(code=1)
        if not chain.verify_invariant():
            egress = next(e for e in chain if e.phi_egress)
            console.print(
                f"[red]FAIL[/red] — phi_egress invariant violated at "
                f"op={egress.op}, audit_id={egress.audit_id} "
                f"(phi_egress=True). PHI-egress event recorded in the chain."
            )
            raise typer.Exit(code=1)
        console.print(
            f"[green]PASS[/green] — audit chain integrity verified "
            f"({len(chain)} entries); phi_egress invariant holds."
        )
        raise typer.Exit(code=0)

    # v0.8.0 — fix-state-dir-config-ignored-on-read: read the state from the
    # configured state_dir (same key ingest honors), not the hardcoded default.
    # (--verify takes an explicit state.json path and is unaffected.)
    state = _state_from_config()
    if not state.exists():
        console.print("[yellow]No state found. Run [cyan]clinrec ingest <folder>[/cyan] first.[/yellow]")
        raise typer.Exit(code=1)
    tl, _dedup, _cfg = _load_state(state)
    chain = AuditChain.from_state([e.model_dump(mode="json") for e in tl.audit_chain])

    if show or export is None:
        from .tui import _audit_table

        console.print(_audit_table(tl))
    if export is not None:
        out = chain.export(export)
        console.print(f"[green]exported[/green] {len(chain)} audit entries → {out}")
        # v0.11.0 — m1_fix_phi_egress_attestation: report the flags that were
        # recorded (and the README boundary) rather than claiming "no PHI ever
        # left the host" from a default-False audit field.
        if chain.verify_invariant():
            console.print(
                "[green]phi_egress flags recorded: none[/green] "
                "(audit field only; egress is not enforced or monitored — see README)"
            )
        else:
            console.print(f"[red]FAIL[/red] — {_phi_egress_summary(chain.entries)}")
        chain_ok = chain.verify_chain_integrity()
        console.print(
            f"[green]audit chain integrity[/green]: "
            f"{'PASS — linked hash chain unbroken' if chain_ok else '[red]FAIL — chain tampered[/red]'}"
        )


@app.command()
def eval(
    gold: Optional[Path] = typer.Option(
        None, "--gold", help="Path to a gold JSONL file (defaults to the embedded set)."
    ),
) -> None:
    """Run the killer-falsifier: on-prem NER+linker vs medspaCy-only baseline."""
    from .eval import load_gold

    gold_set = None
    if gold is not None:
        # v0.9.0 — fix-eval-gold-path-silent-fallback: an explicitly requested
        # gold file that does not exist is a clean CLI error (like every other
        # user-input failure), not a silent substitution of the embedded set —
        # the report must reflect the set the operator asked to score.
        #
        # v0.10.0 — fix-eval-gold-input-verdict: an unreadable file or a
        # malformed JSON line is reported with its path/line, not as a raw
        # traceback out of load_gold.
        try:
            gold_set = load_gold(gold)
        except FileNotFoundError:
            console.print(f"[red]gold file not found:[/red] {gold}")
            raise typer.Exit(code=1)
        except GoldFileError as exc:
            console.print(f"[red]could not read gold file:[/red] {exc}")
            raise typer.Exit(code=1)
    # v0.10.0 — fix-eval-empty-gold-set-passes: a zero-item set is not a
    # measurement, so it must not print a PASS verdict.
    #
    # v0.11.0 — m9_fix_eval_uses_ollama_config: eval resolves ollama_host and
    # ollama_model from clinrec.toml like ingest instead of using Linker()
    # defaults.
    cfg = _read_config(Path("clinrec.toml"))
    try:
        report = run_eval(gold=gold_set, linker=_linker_from_config(cfg))
    except EmptyGoldSetError as exc:
        console.print(f"[red]eval cannot produce a verdict:[/red] {exc}")
        raise typer.Exit(code=1)
    console.print(Panel.fit(report.to_markdown(), title="ClinRec Eval", border_style="cyan"))
    if report.linker_metrics.f1 >= report.baseline_metrics.f1:
        console.print("[green]PASS[/green] — on-prem linker clears the medspaCy-only baseline.")
    else:
        console.print("[red]FAIL[/red] — on-prem linker does NOT clear the baseline bar.")


def _print_version(value: bool) -> None:
    """Eager ``--version`` handler (v0.10.0: only `clinrec version` existed)."""
    if value:
        console.print(f"clinrec {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable debug logging."),
    show_version: bool = typer.Option(
        False,
        "--version",
        callback=_print_version,
        is_eager=True,
        help="Print the clinrec version and exit.",
    ),
) -> None:
    """On-prem clinical-timeline primitive."""
    level = logging.DEBUG if verbose else logging.WARNING
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")


@app.command()
def version() -> None:
    """Print the clinrec version."""
    console.print(f"clinrec {__version__}")


if __name__ == "__main__":
    app()
