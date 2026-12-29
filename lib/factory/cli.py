"""CLI parser and entrypoint for `factory`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .bench import BENCH_VERDICTS, VARIANT_SUBJECTS, cmd_bench
from .common import FactoryError, USAGE, resolve_config
from .constraints import cmd_constraints
from .derive import cmd_derive
from .garden import cmd_garden
from .guard_cmd import cmd_guard
from .migrate import cmd_migrate
from .next_cmd import (EVIDENCE_MAX, EXTERNAL_STATUSES, FAILURE_SCOPE_MAX, GATE_ANSWERS, NEXT_USAGE, REASON_MAX,
                       STAGE_RESULTS, cmd_next)
from .plan import cmd_plan
from .preflight import cmd_preflight
from .render import cmd_check_doc, cmd_render
from .scorecard import (
    CAUSES,
    POSTMERGE_OUTCOMES,
    SEVERITIES,
    STATUSES,
    cmd_scorecard,
    int_arg,
    number_arg,
    positive_int_arg,
)
from .telemetry import cmd_telemetry
from .tools_cmd import cmd_doctor, cmd_sync_tools
from .trace import cmd_trace
from .validate import validate_file

# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


class Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse exits 2 already; keep the message shape
        self.print_usage(sys.stderr)
        sys.stderr.write(f"factory: {message}\n")
        raise SystemExit(USAGE)


def build_parser() -> argparse.ArgumentParser:
    p = Parser(prog="factory", description="Check and use a project's factory.yml.")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=Parser)

    v = sub.add_parser("validate", help="check a factory.yml against the schema and the semantic rules")
    v.add_argument("path", nargs="?", help="a factory.yml, or a directory holding one (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    v.add_argument("--root", help="repo root; checks that hotspot vector files exist under it and that each path glob matches a file")
    v.add_argument("--strict", action="store_true", help="treat warnings as findings")

    r = sub.add_parser("render", help="rewrite or check the blocks between <!-- factory:ID --> markers")
    r.add_argument("doc", nargs="?", help="the markdown doc holding the markers (default: render.doc, relative to the current directory)")
    r.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    mode = r.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="rewrite blocks that differ")
    mode.add_argument("--check", action="store_true", help="print a diff and exit 1 when a block differs")

    c = sub.add_parser("check-doc", help="check a doc against factory.yml")
    c.add_argument("doc", nargs="?", help="the markdown doc (default: render.doc, relative to the current directory)")
    c.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    c.add_argument("--unmarked", action="store_true", help="compare a doc that has no markers yet: stage, ask, trigger and skip names, gate count, hotspot names")

    m = sub.add_parser(
        "migrate",
        help="convert a version 1 factory.yml to version 2, keeping comments and layout",
        description="Convert a version 1 factory.yml to version 2 by editing its text: each gate moves under its stage, "
        "and the version line, stage: keys, approver: human and names equal to the id go. Comments and layout stay, "
        "except a trailing comment on a dropped line, which goes with it; CRLF line endings come out as LF. "
        "A layout the editor does not handle (a flow-style gates list or gate, a gate whose dash sits on its own line "
        "or whose first two keys are both dropped, a key from a merge key) is refused with a message naming it, "
        "and the file is left alone.",
    )
    m.add_argument("path", nargs="?", help="a factory.yml, or a directory holding one (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    mmode = m.add_mutually_exclusive_group()
    mmode.add_argument("--write", action="store_true", help="replace the file")
    mmode.add_argument("--check", action="store_true", help="print nothing on stdout; exit 1 when the file would change or does not validate")

    pl = sub.add_parser("plan", help="print the stage lines a task would take, without writing to a board")
    pl.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    pl.add_argument("--ask", required=True, help="an ask id from factory.yml")
    pl.add_argument("--fact", action="append", default=[], metavar="NAME=true|false", help="decide a fact; repeatable")
    pl.add_argument("--platforms", help="comma-separated platforms the task touches")
    pl.add_argument("--board-file", metavar="OUT.json", help="write a `vercel board tasks create --file` payload")
    pl.add_argument("--constraints", metavar="FILE", help="the constraints file (default: constraints.jsonl beside factory.yml)")
    pl.add_argument("--touch", nargs="+", metavar="PATH", help="paths or globs the task will change; only constraints that "
                    "overlap them are attached")
    sc = sub.add_parser("scorecard", help="keep an append-only ramp log and derive streaks from it")
    sc.add_argument("--policy", help="a ramp policy file (schema/ramp-policy.v1.schema.json); without one only counters are shown")
    sc.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    ssub = sc.add_subparsers(dest="sc_cmd", required=True, parser_class=Parser)
    si = ssub.add_parser("init", help="start the log (or a candidate model/role ramp) at a step")
    si.add_argument("--step", type=int_arg, default=None, help="default: the policy's start_step, else min_step, else 0")
    si.add_argument("--model", metavar="MODEL", help="candidate model (with --role) to initialise a per-model ramp")
    si.add_argument("--role", metavar="ROLE", help="role id (with --model) to initialise a per-model ramp")
    si.add_argument("--require-bench", action="store_true", help="require a passing `bench` verdict for (model, role) before init")
    sr = ssub.add_parser("record", help="append one finished task, or one finished run (--stages or --stage-lines)")
    sr.add_argument("--task", required=True, help="task id, or the run's own id for a run record")
    sr.add_argument("--config", help="factory.yml the record is stamped from (default: discovered from the working directory)")
    sr.add_argument("--status", choices=STATUSES, default="completed")
    sr.add_argument("--first-run", choices=["pass", "fail"], help="task record: did the task's checks pass on the first run")
    sr.add_argument("--fix-rounds", type=int_arg, help="task record: fix rounds")
    sr.add_argument("--findings", type=int_arg, default=None, help="review findings (default: derived from --review-finding, else 0)")
    sr.add_argument("--worst", choices=SEVERITIES, default=None, help="worst review finding (default: derived from --review-finding, else none)")
    sr.add_argument("--overridden", action="store_true", help="the human overrode the result")
    sr.add_argument("--role", help="task record: the role that did the task")
    sr.add_argument("--model", help="task record: the model that did the task")
    sr.add_argument("--stages", metavar="A,B,C", help="run record: the stages that ran, in order")
    sr.add_argument("--stage-lines", metavar="FILE", help="run record: read the stages and skips from `stage:` lines in FILE")
    sr.add_argument("--skipped", metavar="A,B", help="run record: stages a skip rule removed")
    sr.add_argument("--spec-changed", action="store_true", help="run record: the spec was edited after implementation started")
    sr.add_argument("--gate", action="append", metavar="ID=OUTCOME[,OUTCOME]", help="run record: gate outcomes, in order")
    sr.add_argument("--loop", action="append", metavar="STAGE=N", help="run record: times a stage was re-run by on_fail")
    sr.add_argument("--strike", action="append", metavar="STAGE=N", help="run record: strikes in a stage")
    sr.add_argument("--wake", action="append", metavar="STAGE=N", help="run record: wake-ups of the main session in a stage")
    sr.add_argument("--wall", action="append", metavar="N",
                    help="run record: seconds from the run log's first event to its last (once)")
    sr.add_argument("--stage-duration", action="append", metavar="STAGE=N", help="run record: seconds a stage was running")
    sr.add_argument("--stage-retry", action="append", metavar="STAGE=N", help="run record: of those, seconds on a retry")
    sr.add_argument("--stage-queue", action="append", metavar="STAGE=N",
                    help="run record: seconds the run waited to start a stage, with nothing running and no gate open")
    sr.add_argument("--gate-wait", action="append", metavar="GATE=N", help="run record: seconds a gate waited for its answer")
    sr.add_argument("--human-wait", action="append", metavar="STAGE=N", help="run record: seconds a stage waited on a person's gate")
    sr.add_argument("--role-wait", action="append", metavar="STAGE=N", help="run record: seconds a stage waited on a role's gate")
    sr.add_argument("--role-model", action="append", metavar="ROLE=MODEL", help="run record: the model that filled a role")
    sr.add_argument("--review-finding", action="append", metavar="PASS:CATEGORY:SEVERITY:COUNT",
                    help="run record: review findings of one category and severity in a review pass (nit, minor, major or blocker)")
    sr.add_argument("--stamp-file", action="append", metavar="PATH",
                    help="also stamp this file: stores its basename and sha256 (repeatable)")
    sr.add_argument("--note")
    sr.add_argument("--merged", action="store_true",
                    help="run record: the run's change merged before the run ended; also appends its merged event")
    sr.add_argument("--merge-ref", metavar="TEXT", help="with --merged: a commit, pull request number or deploy id")
    spm = ssub.add_parser("postmerge", help="record that a completed run's change merged, was rolled back or was reverted")
    which = spm.add_mutually_exclusive_group(required=True)
    which.add_argument("seq", nargs="?", type=int_arg, help="the seq of the run record")
    which.add_argument("--task", metavar="ID", help="the newest run record with this task id")
    what = spm.add_mutually_exclusive_group(required=True)
    what.add_argument("--outcome", choices=POSTMERGE_OUTCOMES)
    what.add_argument("--void", type=int_arg, metavar="EVENT_SEQ", help="cancel this postmerge event of the run")
    spm.add_argument("--by", required=True, metavar="NAME", help="who reports it")
    spm.add_argument("--cause", choices=CAUSES, help="a backout: defect (the change was wrong) or deliberate")
    spm.add_argument("--reason", metavar="TEXT", help="a backout or a void: one line, at most 200 characters")
    spm.add_argument("--ref", metavar="TEXT", help="a commit, pull request number or deploy id, at most 200 characters")
    spm.add_argument("--at", metavar="TIME", help="when it happened, ISO 8601 (default: now); a time without a zone is UTC")
    sa = ssub.add_parser("amend", help="correct a record by appending an amendment")
    sa.add_argument("seq", type=int_arg)
    sa.add_argument("--set", action="append", required=True, metavar="FIELD=VALUE")
    sa.add_argument("--reason", required=True)
    for name in ("promote", "demote"):
        sp = ssub.add_parser(name, help=f"{name} one step when the policy says the record allows it")
        sp.add_argument("--approved-by", metavar="NAME", help="who approved; required when the policy sets needs_human")
        sp.add_argument("--model", metavar="MODEL", help="candidate model (with --role) for a per-model ramp")
        sp.add_argument("--role", metavar="ROLE", help="role id (with --model) for a per-model ramp")
    st = ssub.add_parser("status", help="show the step, streaks and eligibility")
    st.add_argument("--model", metavar="MODEL", help="candidate model (with --role) for a per-model ramp")
    st.add_argument("--role", metavar="ROLE", help="role id (with --model) for a per-model ramp")
    st.add_argument("--all", action="store_true", help="show the global ramp and every initialised candidate ramp")
    st.add_argument("--json", action="store_true")
    ga = sub.add_parser("garden", help="print findings from run records, keyed to factory.yml ids; propose, mark and "
                        "verify an edit to factory.yml against them. Only propose and mark write, and only to the ramp log")
    ga.add_argument("--policy", help="a garden policy file (schema/garden-policy.v1.schema.json); without one only counts are shown")
    ga.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    ga.add_argument("--config", help="factory.yml the rows are keyed to (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    ga.add_argument("--json", action="store_true")
    ga.add_argument("--html", metavar="PATH", help="write a self-contained HTML Run Matrix & Replay report to PATH (or - for stdout)")
    ga.add_argument("--model", metavar="MODEL", help="filter run records to runs where MODEL participated")
    ga.add_argument("--role", metavar="ROLE", help="with --model, restrict match to runs where MODEL filled ROLE")
    ga.add_argument("--timing", action="store_true",
                    help="where measured runs spent their time, per stage and per gate, in minutes")
    ga.add_argument("--run-logs", metavar="DIR",
                    help="with --timing and --link, --phase or --pre-start: the directory holding each run's log, as "
                         "DIR/<task>/run.jsonl or DIR/<task>.jsonl")
    ga.add_argument("--link", action="append", metavar="TASK,TASK[,...]",
                    help="with --timing: count these runs' wall once, as the union of their run logs' spans "
                         "(repeatable, one group each; runs are never grouped without it)")
    ga.add_argument("--phase", action="append", metavar="LABEL=STAGE[,...]|LABEL=external:TOPIC..external:TOPIC",
                    help="with --timing: seconds per label, from the stages' running time as stage_duration_s "
                         "counts it, or between two external topics with the same key; repeatable, the first label given wins a "
                         "shared second")
    ga.add_argument("--event-time", metavar="FIELD",
                    help="with --phase external pairs: time each end by this payload field (ISO 8601) instead "
                         "of the line ts; a pair without one is counted as untimed")
    ga.add_argument("--pre-start", action="store_true",
                    help="with --timing and --run-logs: seconds before each run log's start line, from its "
                         "request.received, orchestrator.dispatched and run.blocked/run.unblocked stamps "
                         "(external lines with the real time in payload.at)")
    # --phase, --pre-start and --run-logs made the abbreviations --p and --r ambiguous; keep them as before
    ga.add_argument("--p", dest="policy", help=argparse.SUPPRESS)
    ga.add_argument("--r", dest="role", help=argparse.SUPPRESS)
    gsub = ga.add_subparsers(dest="garden_cmd", parser_class=Parser)
    gmod = gsub.add_parser("models", help="slice and compare live-run metrics by model (optionally scoped to a role)")
    gmod.add_argument("--role", dest="models_role", metavar="ROLE", help="compare models that filled this role")
    gmod.add_argument("--model", dest="models_list", action="append", metavar="MODEL",
                      help="model to compare; repeatable (pass two for incumbent vs candidate delta)")
    gp = gsub.add_parser("propose", help="register an edit to factory.yml and the metric it should move; changes no file but the log")
    gp.add_argument("--stage", required=True, help="the stage the edit changes")
    gp.add_argument("--finding", required=True, metavar="KEY:KIND", help="the garden row that prompted it, e.g. stage/verify:fail_rate")
    gp.add_argument("--edit-file", required=True, help="the edit as text, at most 16 KB; it is stored and printed, never applied")
    gp.add_argument("--metric", required=True, metavar="KEY:NAME", help="the metric the edit should move, e.g. stage/verify:fail_rate or run:fix_rounds")
    gp.add_argument("--direction", required=True, choices=["up", "down"])
    gp.add_argument("--target", required=True, type=number_arg, help="a rate between 0 and 1, or a mean of 0 or more")
    gp.add_argument("--min-runs", required=True, type=positive_int_arg, help="runs after the edit before verify decides")
    gp.add_argument("--by", required=True, metavar="NAME")
    gp.add_argument("--note")
    gm = gsub.add_parser("mark", help="record that an entry was applied, kept, reverted or withdrawn")
    gm.add_argument("id", type=int_arg, metavar="ID", help="the seq of the improvement event")
    gm.add_argument("state", choices=["applied", "kept", "reverted", "withdrawn"])
    gm.add_argument("--by", required=True, metavar="NAME")
    gm.add_argument("--note")
    gv = gsub.add_parser("verify", help="compare the runs before and after an entry's edit; writes nothing")
    gv.add_argument("id", type=int_arg, metavar="ID", help="the seq of the improvement event")
    co = sub.add_parser("constraints", help="keep rules about paths, learned from past runs, that plan attaches to "
                        "the briefs of marked stages")
    cosub = co.add_subparsers(dest="constraints_cmd", required=True, parser_class=Parser)
    cfile = Parser(add_help=False)
    cfile.add_argument("--constraints", metavar="FILE", help="the constraints file (default: constraints.jsonl beside factory.yml)")
    cfile.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    cev = Parser(add_help=False)
    cev.add_argument("--by", required=True, metavar="NAME")
    cev.add_argument("--state-dir", help="where the ramp log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    cev.add_argument("--policy", help="the garden policy --from-review is judged under (schema/garden-policy.v1.schema.json)")
    cevsrc = cev.add_mutually_exclusive_group(required=True)
    cevsrc.add_argument("--from-run", type=positive_int_arg, metavar="SEQ", help="a completed run record of this project")
    cevsrc.add_argument("--from-review", metavar="CATEGORY", help="a review category the garden reports as a finding")
    ca = cosub.add_parser("add", parents=[cfile, cev], help="append a constraint, citing the evidence for it")
    ca.add_argument("--id", required=True, help="lowercase letters, digits and '-', at most 40 characters")
    ca.add_argument("--text", required=True, help="one line of at most 300 characters, an instruction a worker can follow")
    ca.add_argument("--paths", required=True, nargs="+", metavar="GLOB", help="1 to 8 globs the constraint applies to")
    cr = cosub.add_parser("renew", parents=[cfile, cev], help="restart a constraint's age with fresh evidence")
    cr.add_argument("id", metavar="ID")
    ct = cosub.add_parser("retire", parents=[cfile], help="end a constraint")
    ct.add_argument("id", metavar="ID")
    ct.add_argument("--by", required=True, metavar="NAME")
    ct.add_argument("--reason", required=True, help="one line of at most 200 characters")
    cl = cosub.add_parser("list", parents=[cfile], help="print the active constraints, or the ones named")
    cl.add_argument("ids", nargs="*", metavar="ID")
    cl.add_argument("--all", action="store_true", help="include retired constraints")
    cl.add_argument("--json", action="store_true")
    cm = cosub.add_parser("match", parents=[cfile], help="print the active constraints whose globs overlap the inputs")
    cm.add_argument("--paths", required=True, nargs="+", metavar="P", help="paths or globs")
    cm.add_argument("--json", action="store_true")
    cc = cosub.add_parser("check", parents=[cfile], help="report broad, stale and, with --root, dead constraint globs")
    cc.add_argument("--root", metavar="DIR", help="the checkout the globs are relative to; checks that each matches a file")
    pf = sub.add_parser(
        "preflight",
        help="check that a spec opens with GOAL, DONE MEANS, NEVER and OWNER, and that each check of a gate has its input",
        description="Lint the four header sections of SPEC, then, unless --header-only, report for each check of the "
        "stage whether the input its decided_by names exists. It decides no check and writes no file.",
    )
    pf.add_argument("spec", metavar="SPEC", help="the spec, one markdown file")
    pf.add_argument("--header-only", action="store_true", help="run the header lint and stop; reads no config")
    pf.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    pf.add_argument("--stage", metavar="ID", help="the stage whose checks form the gate (default: review)")
    pf.add_argument("--fact", action="append", default=[], metavar="NAME=true|false", help="decide a fact; repeatable")
    pf.add_argument("--input", action="append", default=[], metavar="CHECK=PATH",
                    help="the file a check decided by evidence is judged from; it must be larger than 0 bytes; repeatable")
    pf.add_argument("--files", metavar="FILE", help="the list of changed files, for checks decided by diff; it must exist and is not read")
    pf.add_argument("--strict", action="store_true", help="treat warnings (a check with no decided_by) as findings")
    pf.add_argument("--json", action="store_true")
    nx = sub.add_parser("next", help="replay a run log against the pinned factory.yml and print the one next step",
                        description=NEXT_USAGE, formatter_class=argparse.RawDescriptionHelpFormatter)
    nx.add_argument("--run", required=True, metavar="FILE", help="the run log, one JSON event per line")
    nx.add_argument("--config", help="the pinned factory.yml the run started with (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    nx.add_argument("--json", action="store_true", help="print the step as one JSON object")
    nx.add_argument("--since", type=int_arg, metavar="SEQ",
                    help="with --json: replay once and print {tip, entries} for every seq > SEQ")
    nx.add_argument("--unit", dest="next_unit", metavar="ID", help="print one unit's step instead of the run's")
    nx.add_argument("--graph", dest="next_graph", action="store_true",
                    help="print the units as JSON: stage, needs, scope, status; reads only")
    nx.add_argument("--at", dest="next_at", type=int_arg, metavar="SEQ", help="with --graph: replay seq 1 to SEQ only")
    nx.add_argument("--path", dest="next_paths", action="append", metavar="PATH",
                    help="with --graph: which units own PATH by scope; repeatable; exit 1 when one is unowned or shared")
    nsub = nx.add_subparsers(dest="next_cmd", parser_class=Parser)
    ns = nsub.add_parser("start", help="write line 1 of a new run log, pinning the config's SHA-256")
    ns.add_argument("--ask", required=True, help="an ask id from factory.yml")
    ns.add_argument("--fact", action="append", default=[], metavar="NAME=true|false", help="decide a fact; repeatable")
    ns.add_argument("--platforms", metavar="A,B", help="comma-separated platforms the task touches")
    nr = nsub.add_parser("record", help="append one event when the transition rules allow it; refuse it otherwise")
    nr.add_argument("--stage", metavar="ID", help="with --result: a stage started, passed or failed")
    nr.add_argument("--result", choices=STAGE_RESULTS)
    nr.add_argument("--gate", metavar="ID=OUTCOME", help=f"a gate answer: {', '.join(GATE_ANSWERS)}")
    nr.add_argument("--rescope", metavar="STAGE", help="the target's task was re-scoped; its fails start again")
    nr.add_argument("--unit", metavar="ID", help="with --stage, --gate ID=rejected or --rescope: the one unit it is for")
    nr.add_argument("--verdict", metavar="WORD", help="with --unit ID --result failed: what the worker or reviewer concluded")
    nr.add_argument("--reason", metavar="TEXT", help=f"with --verdict or --expand: one line, at most {REASON_MAX} characters")
    nr.add_argument("--evidence", metavar="REF", help=f"with --verdict: a path or sha256:<64 hex>, at most {EVIDENCE_MAX} characters; never opened")
    nr.add_argument("--scope", nargs="+", action="extend", metavar="PATH", help=f"with --verdict: up to {FAILURE_SCOPE_MAX} paths the failure names")
    nr.add_argument("--units", nargs="?", const=True, metavar="FILE", help="declare units: a JSON array of {id, stage, needs, scope}")
    nr.add_argument("--from-plan", metavar="FILE", help="with --units: one unit per entry of each step with more than one entry in a plan --board-file file")
    nr.add_argument("--expand", metavar="UNIT", help="with --units: add globs to the scope of one running declared unit")
    nr.add_argument("--add", nargs="+", action="extend", metavar="GLOB", help="with --expand: the globs the unit's scope gains")
    nr.add_argument("--fact", action="append", default=[], metavar="NAME=true|false", help="a fact decided mid-run; repeatable")
    nr.add_argument("--external", metavar="TOPIC", help="an async external signal (e.g. slice.done, ci.check, pr.review)")
    nr.add_argument("--key", metavar="KEY", help="with --external: item key within the topic (e.g. slice-1)")
    nr.add_argument("--status", choices=EXTERNAL_STATUSES, help="with --external: ok, passed, failed, or info (default: info)")
    nr.add_argument("--data", metavar="JSON", help="with --external: JSON object payload (default: {})")
    nc = nsub.add_parser("scorecard-args", help="print the flags `factory scorecard record` takes for this run")
    nc.add_argument("--aborted", action="store_true", help="the run is open and was abandoned")

    gd = sub.add_parser("guard", help="print the rules the guard hook enforces from a factory.yml",
                        description="Load and validate the config as validate does, then print one line per rule the "
                        "guard hook enforces: never-edit, never-read, checkout. Resolves no path and runs no git.")
    gd.add_argument("--config", help="factory.yml, or a directory holding one (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    gd.add_argument("--json", action="store_true", help="print the object the hook caches: format, and per repo id, path, kind, never, allow, allow_env")
    tm = sub.add_parser("telemetry", help="print a digest of one frozen atel scope, or the sessions a run overlaps",
                        description="Read atel through its CLI (scope show, sessions, actions) and print fixed labels, "
                        "counts, exit codes, seconds and atel ids; never command text, arguments, paths or output. "
                        "Leaves out repos factory.yml marks never: read or kind: secret. Prints one 'telemetry: not "
                        "available (...)' line and exits 0 when atel cannot be read.")
    tm.add_argument("--scope", metavar="NAME", help="the atel scope to digest")
    tm.add_argument("--run", metavar="FILE", help="a run log: with --scope, digest only actions inside the run's "
                    "window and label gaps by stage; alone, list the sessions that overlap the run")
    tm.add_argument("--project", metavar="DIR", help="the folder that holds .atel (default: the current directory)")
    tm.add_argument("--config", help="factory.yml, or a directory holding one (default: ./factory.yml, ./docs/factory.yml, ./factory/factory.yml)")
    tm.add_argument("--min-repeats", type=int, metavar="N", help="with --scope: runs or failures a candidate needs (default: 3)")
    tm.add_argument("--gap-seconds", type=int, metavar="N", help="with --scope: the shortest pause reported as a gap (default: 300)")
    tm.add_argument("--json", action="store_true", help="print one JSON object")
    dv = sub.add_parser(
        "derive",
        help="print the --fact arguments that the changed files' paths raise",
        description="Read the changed files, match them against the derive rules under facts, and print one "
        "--fact line per fact in the order facts declares them. A glob hit only raises a fact to true; no hit "
        "prints nothing. Explicit --fact values pass through, and an explicit false that a hit raises is marked "
        "raised. Stderr says why. It writes no file.",
    )
    src = dv.add_mutually_exclusive_group(required=True)
    src.add_argument("--base", metavar="REF", help="the files committed since the merge base of REF and HEAD in --root (git diff REF...HEAD)")
    src.add_argument("--repo", action="append", metavar="ID=REF",
                     help="the same in the repo's directory under --root, each path prefixed with the repo's path; repeatable")
    src.add_argument("--files", metavar="FILE", help="one root-relative path per line, or NUL-separated; - reads stdin")
    dv.add_argument("--root", metavar="DIR", help="where the git modes run (default: the current directory)")
    dv.add_argument("--config", help="factory.yml (default: ./factory.yml, ./docs/factory.yml)")
    dv.add_argument("--fact", action="append", default=[], metavar="NAME=true|false", help="a fact the caller decided; repeatable, the last one wins")
    dv.add_argument("--json", action="store_true")

    doc = sub.add_parser(
        "doctor",
        help="audit repo skills and declared MCPs across Claude, Codex, and Cursor",
        description="Read a portable mcps manifest (factory/mcps.yml or factory/mcps.json) and report skill "
        "symlinks, binary availability, and MCP configuration per harness. Exits 1 if a required MCP or "
        "declared skill symlink is missing.",
    )
    doc.add_argument("--manifest", metavar="PATH", help="MCP manifest path (default: factory/mcps.{yml,json}, mcps.{yml,json})")
    doc.add_argument("--root", metavar="DIR", help="project root directory (default: current directory)")
    doc.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)
    doc.add_argument("--platform", metavar="NAME", help="override platform filter (default: sys.platform)")
    doc.add_argument("--json", action="store_true")

    st = sub.add_parser(
        "sync-tools",
        help="generate or merge portable MCP configs for claude, codex, cursor, or t3",
        description="Non-destructively merge declared MCPs from factory/mcps.{yml,json} into project-local "
        "(default) or --scope user harness configs, or print t3_mcp_server_update payloads. Dry-run unless --write.",
    )
    st.add_argument("--target", required=True, metavar="TARGETS", help="comma-separated: claude,codex,cursor,t3")
    st.add_argument("--manifest", metavar="PATH", help="MCP manifest path (default: factory/mcps.{yml,json}, mcps.{yml,json})")
    st.add_argument("--root", metavar="DIR", help="project root directory (default: current directory)")
    st.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)
    st.add_argument("--scope", choices=("project", "user"), default="project")
    st.add_argument("--platform", metavar="NAME", help="override platform filter (default: sys.platform)")
    st.add_argument("--write", action="store_true", help="write merged config files to disk")

    bn = sub.add_parser("bench", help="manifest-driven historical replay bake-offs for pre-integration model evaluation")
    bsub = bn.add_subparsers(dest="bench_cmd", required=True, parser_class=Parser)

    bv = bsub.add_parser("validate", help="validate a bench task manifest against the schema and semantic rules")
    bv.add_argument("manifest", metavar="MANIFEST", help="bench manifest YAML/JSON file")
    bv.add_argument("--root", metavar="DIR", help="workspace root; checks that task repos and parent_sha commits exist")
    bv.add_argument("--strict", action="store_true", help="treat warnings as findings")
    bv.add_argument("--json", action="store_true")

    bp = bsub.add_parser("prepare", help="materialize a clean isolated checkout at parent_sha via git archive")
    bp.add_argument("manifest", metavar="MANIFEST")
    bp.add_argument("--task", required=True, metavar="ID", help="task id from the manifest")
    bp.add_argument("--out", required=True, metavar="DIR", help="empty or new directory for the isolated checkout")
    bp.add_argument("--root", metavar="DIR", help="workspace root for resolving relative repo paths")
    bp.add_argument("--repo", action="append", metavar="ID=PATH", help="override a repo path; repeatable")
    bp.add_argument("--json", action="store_true")

    ba = bsub.add_parser("audit", help="audit an isolated checkout for git isolation, contamination, limits and scope")
    ba.add_argument("workdir", metavar="DIR", help="isolated checkout directory to audit")
    ba.add_argument("--manifest", metavar="MANIFEST", help="bench manifest (with --task) to check limits, scope and leaks")
    ba.add_argument("--task", metavar="ID", help="task id in --manifest")
    ba.add_argument("--out-diff", metavar="FILE", help="write the unified diff against bench-base to FILE")
    ba.add_argument("--json", action="store_true")

    bpr = bsub.add_parser("probe", help="run a task's deterministic probe_cmd inside an isolated checkout")
    bpr.add_argument("manifest", metavar="MANIFEST")
    bpr.add_argument("--task", required=True, metavar="ID")
    bpr.add_argument("--workdir", required=True, metavar="DIR")
    bpr.add_argument("--timeout", type=positive_int_arg, help="override probe timeout in seconds")
    bpr.add_argument("--repeat", type=positive_int_arg, default=1, metavar="N",
                     help="run the probe N times (default 1); passed only when every run passes, flaky when runs disagree")
    bpr.add_argument("--out", metavar="FILE", help="write structured probe result JSON to FILE")
    bpr.add_argument("--json", action="store_true")

    bpk = bsub.add_parser("package", help="create a blinded cross-lab judge packet from two or more arm checkouts")
    bpk.add_argument("manifest", metavar="MANIFEST")
    bpk.add_argument("--task", required=True, metavar="ID")
    bpk.add_argument("--arm", action="append", required=True, metavar="NAME=DIR", help="named arm checkout; pass at least two")
    bpk.add_argument("--out", required=True, metavar="DIR", help="output directory for judge-packet.{md,json} and blinding-key.json")
    bpk.add_argument("--probe-file", action="append", metavar="NAME=PATH", help="probe JSON output for an arm; repeatable")
    bpk.add_argument("--seed", type=int, help="optional RNG seed for deterministic blinding permutation")
    bpk.add_argument("--variants", metavar="DIR",
                     help="variant mode: arms are baseline and a variant id (or control) stored under DIR; "
                          "needs --model and a --probe-file for each arm")
    bpk.add_argument("--model", metavar="MODEL", help="variant mode: the model every arm declares it ran")
    bpk.add_argument("--variant", metavar="ID",
                     help="variant mode: for a baseline/control pair, the variant whose baseline files the control ran")
    bpk.add_argument("--json", action="store_true")

    bsc = bsub.add_parser("score", help="unblind a judge verdict JSON against a package's blinding-key.json")
    bsc.add_argument("--package", required=True, metavar="DIR", help="package directory created by `factory bench package`")
    bsc.add_argument("--verdict", required=True, metavar="FILE", help="judge verdict JSON/YAML file")
    bsc.add_argument("--out", metavar="FILE", help="write unblinded score JSON to FILE")
    bsc.add_argument("--json", action="store_true")

    brec = bsub.add_parser("record", help="record a benchmark verdict into the append-only state log")
    brec.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    brec.add_argument("--project", required=True)
    brec.add_argument("--suite", required=True)
    brec.add_argument("--candidate", required=True, metavar="MODEL")
    brec.add_argument("--incumbent", required=True, metavar="MODEL")
    brec.add_argument("--role", required=True)
    brec.add_argument("--verdict", required=True, choices=BENCH_VERDICTS)
    brec.add_argument("--wins", required=True, type=int_arg)
    brec.add_argument("--losses", required=True, type=int_arg)
    brec.add_argument("--ties", required=True, type=int_arg)
    brec.add_argument("--tasks", type=positive_int_arg, help="total tasks (default: wins + losses + ties)")
    brec.add_argument("--probe-pass-candidate", type=int_arg)
    brec.add_argument("--probe-pass-incumbent", type=int_arg)
    brec.add_argument("--judge-model", metavar="MODEL")
    brec.add_argument("--manifest", metavar="FILE", help="manifest file to hash into manifest_sha256")
    brec.add_argument("--manifest-sha256", metavar="HEX")
    brec.add_argument("--package-sha256", metavar="HEX")
    brec.add_argument("--note")
    brec.add_argument("--json", action="store_true")

    bvr = bsub.add_parser("variant", help="instruction-file variants replayed against their baseline on one declared model")
    vsub = bvr.add_subparsers(dest="variant_cmd", required=True, parser_class=Parser)
    vpr = vsub.add_parser("propose", help="store an edit of one target file, with its hypothesis, outside the tracked tree")
    vpr.add_argument("--variants", required=True, metavar="DIR", help="variant store; refused inside a git work tree")
    vpr.add_argument("--id", required=True, metavar="ID")
    vpr.add_argument("--subject", required=True, choices=VARIANT_SUBJECTS)
    vpr.add_argument("--target", required=True, metavar="PATH", help="the file the edit is for, relative to its repository root")
    vpr.add_argument("--root", metavar="DIR", help="repository root --target is read from (default: current directory)")
    vpr.add_argument("--file", required=True, metavar="FILE", help="the edited text")
    vpr.add_argument("--hypothesis", required=True, metavar="TEXT")
    vpr.add_argument("--json", action="store_true")
    vrec = vsub.add_parser("record", help="count scored variant packages and append one bench-variant event")
    vrec.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    vrec.add_argument("--variants", required=True, metavar="DIR")
    vrec.add_argument("--variant", required=True, metavar="ID")
    vrec.add_argument("--project", required=True)
    vrec.add_argument("--package", action="append", required=True, metavar="DIR", help="scored package directory; repeatable")
    vrec.add_argument("--verdict", required=True, choices=BENCH_VERDICTS)
    vrec.add_argument("--note")
    vrec.add_argument("--json", action="store_true")
    vco = vsub.add_parser("compose", help="combine variants that each passed and change different files into a new, unprobed variant")
    vco.add_argument("--variants", required=True, metavar="DIR")
    vco.add_argument("--id", required=True, metavar="ID")
    vco.add_argument("--parent", action="append", required=True, metavar="ID", help="a variant to combine; pass two to 16")
    vco.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    vco.add_argument("--project", required=True)
    vco.add_argument("--suite", required=True)
    vco.add_argument("--model", required=True, metavar="MODEL")
    vco.add_argument("--hypothesis", metavar="TEXT")
    vco.add_argument("--json", action="store_true")
    vst = vsub.add_parser("status", help="list variants with their latest verdict, or unprobed")
    vst.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    vst.add_argument("--variants", metavar="DIR", help="also list stored variants that have no verdict")
    vst.add_argument("--project")
    vst.add_argument("--variant", metavar="ID")
    vst.add_argument("--json", action="store_true")

    bst = bsub.add_parser("status", help="show recorded benchmark verdicts from the state log")
    bst.add_argument("--state-dir", help="where the log lives (default: $FACTORY_STATE_DIR, else ~/.claude/state/factory)")
    bst.add_argument("--project")
    bst.add_argument("--candidate", metavar="MODEL")
    bst.add_argument("--role")
    bst.add_argument("--json", action="store_true")

    tr = sub.add_parser("trace", help="build a multi-lane timeline trace and interactive HTML debugger for one run log")
    tr.add_argument("--run", required=True, metavar="FILE", help="the run log (JSONL) written by `factory next`")
    tr.add_argument("--config", metavar="PATH", help="the pinned factory.yml that started the run (auto-discovered if beside --run)")
    tr.add_argument("--telemetry", metavar="FILE", help="optional JSON tool-telemetry digest to attach per-worker stats")
    tr.add_argument("--links", metavar="FILE", help="optional JSON map of worker/unit ids to model, effort, parent and thread_url")
    tr.add_argument("--html", metavar="PATH", help="write a self-contained HTML Run Debugger to PATH (or - for stdout)")
    tr.add_argument("--json", action="store_true", help="print the structured trace payload as JSON")
    return p


INSPECT_USAGE = "usage: factory inspect garden [ARGS ...]\n"


def inspect_argv(argv: list[str]) -> tuple[int, str, str]:
    """Parse `factory garden ARGV...` without running it: (exit code, stdout, stderr).

    Nothing is resolved or opened, so a wrapper can read what Core will read before it lets the
    command run. A help request answers {"help": true} instead of printing the help."""
    import contextlib
    import io
    import json

    if not argv or argv[0] != "garden":
        return USAGE, "", INSPECT_USAGE + "factory: inspect reads only a garden command line\n"
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = build_parser().parse_args(list(argv))
    except SystemExit as exc:
        if exc.code == 0:  # argparse printed help
            return 0, json.dumps({"command": None, "help": True, "values": None}) + "\n", ""
        return USAGE, "", err.getvalue()
    values = {k: v for k, v in vars(args).items() if k not in ("cmd", "garden_cmd")}
    doc = {"command": ["garden", args.garden_cmd], "help": False, "values": values}
    return 0, json.dumps(doc, default=str) + "\n", ""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["inspect"]:
        code, out, err = inspect_argv(argv[1:])
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "validate":
            return validate_file(
                resolve_config(args.path),
                Path(args.root) if args.root else None,
                args.strict,
            )
        if args.cmd == "render":
            return cmd_render(args)
        if args.cmd == "check-doc":
            return cmd_check_doc(args)
        if args.cmd == "plan":
            return cmd_plan(args)
        if args.cmd == "scorecard":
            return cmd_scorecard(args)
        if args.cmd == "garden":
            return cmd_garden(args)
        if args.cmd == "constraints":
            return cmd_constraints(args)
        if args.cmd == "migrate":
            return cmd_migrate(args)
        if args.cmd == "preflight":
            return cmd_preflight(args)
        if args.cmd == "next":
            return cmd_next(args)
        if args.cmd == "guard":
            return cmd_guard(args)
        if args.cmd == "telemetry":
            return cmd_telemetry(args)
        if args.cmd == "derive":
            return cmd_derive(args)
        if args.cmd == "doctor":
            return cmd_doctor(args)
        if args.cmd == "sync-tools":
            return cmd_sync_tools(args)
        if args.cmd == "bench":
            return cmd_bench(args)
        if args.cmd == "trace":
            return cmd_trace(args)
    except FactoryError as exc:
        sys.stderr.write(f"factory: {exc}\n")
        return exc.code
    return USAGE  # pragma: no cover


