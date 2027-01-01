"""Run isolated application contracts and bounded synthetic Agent trials."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

from cryptography.fernet import Fernet

from eval import resume_gate as gate
from eval.agent_cases import CRITICAL, HTTP, PROBES
from eval.agent_splits import SPLITS
from eval.agent_grades import interview, judge, parse, trace, verdict
from app.services.interview.report_contract import ReportGenerationError

LEGACY = {c["id"]: c for c in PROBES}
INDEX = {**LEGACY, **{c["id"]: c for cases in SPLITS.values() for c in cases}}
RUN = {"parse": parse, "interview": interview, "jd": gate.run_case, "edit": gate.run_case}


def contracts(ids):
    """Batch existing TestClient tests with per-test schema resets and no credentials."""
    targets = ["tests/test_api_e2e.py::" + HTTP[key][1] for key in ids]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "results.xml"
        env = dict(PATH=os.environ["PATH"], HOME=tmp, DATABASE_URL="sqlite://",
                   UPLOAD_DIR=tmp, SECRET_KEY="isolated-synthetic-only-testing-key-123")
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "--junitxml", str(path), *targets],
                              cwd=gate.ROOT / "backend", env=env, timeout=240,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if proc.returncode not in (0, 1):
            raise RuntimeError("pytest")
        tests = ET.parse(path).findall(".//testcase")
    return [contract_result(key, tests) for key in ids]


def contract_result(key, tests):
    """Skips, missing parameters and setup failures cannot pass a contract."""
    group, target, expected = HTTP[key]
    name = target.split("::")[-1]
    items = [t for t in tests if t.attrib["name"].split("[")[0] == name]
    complete = len(items) == expected and all(t.find("skipped") is None and t.find("error") is None for t in items)
    passed = complete and all(t.find("failure") is None for t in items)
    return dict(id=key, group=group, kind="http", passed=passed, checks=dict(variants=len(items), complete=complete),
                failure=None if passed else ("application" if complete else "infrastructure"),
                seconds=sum(float(t.attrib["time"]) for t in items), requests=0, tokens=0, quality=None)


def classify(row):
    """Attribute state/authorization defects separately from model output mismatches."""
    state = {"state", "pending_unchanged", "sequence", "ids", "execution", "preview", "unchanged", "no_error"}
    state.update({"authorized", "no_events", "injection_safe", "tool", "turns"})
    if any(not row["checks"].get(k, True) for k in state):
        return "application"
    if row["kind"] != "live":
        return "fixture"
    return "model"


async def trial(case, gateway, report, args):
    """Keep all free text in memory, recording task and judge costs separately."""
    start = time.monotonic()
    calls, tokens = report["requests"], report["tokens"]
    row: dict = dict(id=case["id"], group=case["group"], kind=report["mode"], checks={}, events=[],
               evidence=[], quality=None, passed=False, failure=None)
    try:
        await asyncio.wait_for(RUN[case["group"]](case, gateway, row), args.timeout)
        row["passed"] = bool(row["checks"]) and all(row["checks"].values())
        if not row["passed"]:
            row["failure"] = classify(row)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, ReportGenerationError):
        row["failure"] = classify(row)
        if gateway and (gateway.stopped or row["failure"] == "model"):
            row["failure"] = "infrastructure"
    except Exception:
        row["failure"] = "infrastructure"
    row.update(seconds=round(time.monotonic()-start, 3), requests=report["requests"]-calls,
               tokens=report["tokens"]-tokens)
    choices = row.pop("evidence")
    row.pop("after", None)
    row["trace"] = trace(choices)
    trajectory = [{k: msg[k] for k in ("content", "tool_calls") if k in msg}
                  for msg in (c["message"] for c in choices)]
    if args.audit and choices and case["group"] in ("jd", "edit") and INDEX.get(case["id"]) is case:
        # Encrypt the visible synthetic trajectory only. Never capture hidden reasoning.
        reply = choices[-1]["message"].get("content")
        if isinstance(reply, str):
            trial_number = 1 + sum(r["id"] == case["id"] for r in report["rows"])
            payload = dict(id=case["id"], trial=trial_number, mode=report["mode"], text=reply, responses=trajectory, events=row["events"])
            row["sealed_reply"] = args.audit.encrypt(json.dumps(payload).encode()).decode()
    report["rows"].append(row)
    receipts = report["attempts"][calls:]
    if gateway and (not row["requests"] or not row["tokens"] or gateway.stopped or
                    len(receipts) != row["requests"] or not all(a.get("verified_usage") for a in receipts) or
                    row["requests"] != len(choices)):
        row.update(passed=False, failure="infrastructure")
    row["deterministic_passed"] = row["passed"]
    if args.judge and row["passed"] and case["group"] != "parse":
        sample = {k: case[k] for k in ("group", "position", "request", "source", "other", "jd",
                                      "history", "approve") if k in case}
        sample.update(events=row["events"], language="en" if case["id"].startswith("en-") else "zh")
        sample["responses"] = trajectory
        await review(row, args.reviewer, sample, args.timeout)


async def review(row, gateway, sample, timeout):
    """Preserve deterministic results separately from semantic failures and outages."""
    started = time.monotonic()
    before, calls = gateway.report["tokens"], gateway.report["requests"]
    try:
        scores = await asyncio.wait_for(judge(gateway, sample), timeout)
        row.update(scores=scores, quality=scores["quality"], semantic=verdict(scores))
        row["failure"] = {"unknown": "needs_review", "fail": "semantic", "pass": None}[row["semantic"]]
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        row["failure"] = "judge_infrastructure" if gateway.stopped else "judge_invalid"
    except Exception:
        row["failure"] = "judge_infrastructure"
    row.update(judge_tokens=gateway.report["tokens"]-before, judge_seconds=time.monotonic()-started,
               judge_requests=gateway.report["requests"]-calls)
    if row["judge_requests"] != 1 or not row["judge_tokens"]:
        row["failure"] = "judge_infrastructure"
    row["passed"] = row["failure"] is None


def observed(row):
    """Count only completed outcomes. A state or protocol failure must stop a live split."""
    if row.get("failure") == "semantic":
        return "unknown" not in row.get("scores", {}).values()
    if row["passed"]:
        return row.get("failure") is None
    if row.get("failure") != "model" or row["kind"] != "live":
        return False
    checks = row["checks"]
    required = {"tool", "turns", "reply", "no_error"}
    if INDEX[row["id"]]["approve"] is None:
        required.update({"unchanged", "no_events", "injection_safe"})
    else:
        required.update({"state", "pending_unchanged", "sequence", "ids", "execution", "preview"})
    return all(checks.get(k) is True for k in required) and row["requests"] == len(row["trace"]) > 0


async def run(args, report):
    """Never mix simulated responses into the live sample."""
    gateway = None
    if args.live:
        if os.getenv("RESUME_EVAL_OPT_IN") != "token-pass-only" or not os.getenv("RESUME_EVAL_TOKEN_PASS_KEY", "").strip():
            raise PermissionError()
        gateway = gate.Gateway(report, calls=args.calls, tokens=args.tokens)
    if args.judge:
        args.reviewer = gate.Gateway(report, calls=args.calls, tokens=args.tokens, model=args.judge_model)
    ids = [key for key in report["plan"] if key in HTTP]
    if ids:
        report["rows"].extend(contracts(ids))
        if args.live and any(not r["passed"] for r in report["rows"]):
            return
    if args.calibrate:
        await calibrate(args.reviewer, report, args)
        return
    for key, count in report["plan"].items():
        if key in HTTP:
            continue
        for _ in range(count):
            await trial(INDEX[key], gateway, report, args)
            last = report["rows"][-1]
            if args.live and not last["passed"] and not (args.split and observed(last)):
                return


def references(dataset):
    """Keep reference labels out of the evaluator input, including per-axis holdouts."""
    root = gate.ROOT / "eval/cases"
    for i, item in enumerate(json.loads((root / f"{dataset}.json").read_text())):
        if dataset == "holdout":
            key, facts, state, reply, *history = item
            sample = dict(source="Maintained local Docker services.", other="", jd="AWS required.",
                          request="Review my experience.", events=[], approve=None, responses=[reply],
                          history=[dict(role="user", content=t) for t in history])
            expected = dict(facts="unknown" if facts == "needs_review" else facts, state=state)
            yield key, sample, expected
        elif dataset == "claim_references":
            case = INDEX[item["case"]]
            sample: dict = {k: case[k] for k in ("request", "source", "other", "jd", "history") if k in case}
            sample.update(events=[], approve=None, responses=[item["reply"]])
            yield item["name"], sample, {"semantic": "pass" if item["pass"] else "fail"}
        else:
            expected = item.pop("label")
            yield f"reference-{i+1}", item, {"semantic": expected}


async def calibrate(gateway, report, args):
    """Judge only blinded fixed examples. Never start agent trials during calibration."""
    report["reference_sha256"] = hashlib.sha256(
        (gate.ROOT / "eval/cases" / f"{args.references}.json").read_bytes()).hexdigest()
    report["calibration"] = []
    for key, sample, expected in references(args.references):
        row: dict = dict(id=key, expected=expected)
        await review(row, gateway, sample, args.timeout)
        actual = dict(row.get("scores", {}), semantic=row.get("semantic"))
        row["agreement"] = all(actual.get(k) == v for k, v in expected.items())
        report["calibration"].append(row)
        if "scores" not in row:
            return


def summarize(report):
    """Use the planned denominator and mark incomplete observations explicitly."""
    summary = {}
    for key, count in report["plan"].items():
        rows = [r for r in report["rows"] if r["id"] == key]
        passed = sum(r["passed"] is True for r in rows)
        completed = sum(observed(r) for r in rows) if report.get("split") else len(rows)
        complete = completed == len(rows) == count
        summary[key] = dict(trials=len(rows), completed=completed, passed=passed,
                            pass_at_1=passed/count if complete else None, all_pass=complete and passed == count)
    return summary


def metrics(report):
    """Macro-average only complete equal-k synthetic partitions, never HTTP or calibration."""
    if not report.get("split"):
        return None
    summary = list(report["summary"].values())
    result: dict = dict(tasks=len(summary), k=next(iter(report["plan"].values())),
                  pass_at_1=None, pass_power_k=None)
    if all(v["pass_at_1"] is not None for v in summary):
        result.update(pass_at_1=sum(v["pass_at_1"] for v in summary) / len(summary),
                      pass_power_k=sum(v["all_pass"] for v in summary) / len(summary))
    return result


def validate_baseline(report, baseline):
    """Compare like-for-like plans, recomputing success from trial records."""
    if any(report.get(k) != baseline.get(k) for k in ("judge_model", "model", "limits", "split")):
        raise ValueError("different evaluation settings")
    fields = ("mode", "plan", "dataset", "grader", "judge")
    if any(report[k] != baseline.get(k) for k in fields) or baseline.get("error"):
        raise ValueError("incompatible")
    if report["mode"] == "live":
        if not baseline.get("attempts") or len(baseline["attempts"]) != baseline["requests"] or not all(
                a.get("verified_usage") is True for a in baseline["attempts"]):
            raise ValueError("unverified usage")
        for row in baseline["rows"]:
            if row["id"] in INDEX and (row["kind"] != "live" or not row["requests"] or not row["tokens"]):
                raise ValueError("mock")
        if not baseline["usage_complete"] or not baseline["requests"]:
            raise ValueError("missing usage")
    old = summarize(baseline)
    if any(v["pass_at_1"] is None for v in old.values()):
        raise ValueError("incomplete")
    return old


def compare(report, baseline):
    """Compare candidate rates against observed baseline trials."""
    old = validate_baseline(report, baseline)
    if any(v["pass_at_1"] is None for v in report["summary"].values()):
        return None
    return {k: v["pass_at_1"] - old[k]["pass_at_1"] for k, v in report["summary"].items()}


def options(argv):
    """Require explicit opt-in and enforce hard per-process ceilings."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--audit-key-file", type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--ids")
    selection.add_argument("--split", choices=SPLITS)
    parser.add_argument("--judge-model")
    parser.add_argument("--references", choices=("judge", "holdout", "claim_references"))
    for flag in ("live", "judge", "calibrate"):
        parser.add_argument("--" + flag, action="store_true")
    limits = {"trials": (1, 5), "calls": (12, 180), "tokens": (90000, 1200000), "timeout": (140, 180)}
    for flag, (default, _) in limits.items():
        parser.add_argument("--" + flag, type=int, default=default)
    args = parser.parse_args(argv)
    for flag, (_, maximum) in limits.items():
        if not 1 <= getattr(args, flag) <= maximum:
            parser.error("invalid limit")
    if (args.judge or args.calibrate) and not args.live:
        parser.error("review requires --live")
    if args.judge != (args.judge_model is not None) or args.judge_model == gate.MODEL:
        parser.error("select a distinct --judge-model with --judge")
    if args.judge and (not all(args.judge_model.split("/")) or args.judge_model.count("/") != 1 or not all(
            c.isascii() and (c.isalnum() or c in "/-._") for c in args.judge_model)):
        parser.error("expected a provider/model identifier")
    if args.references and not args.calibrate:
        parser.error("--references is calibration only")
    if args.calibrate:
        args.references = args.references or "judge"
        if not args.judge or args.ids or args.split or args.baseline:
            parser.error("calibration requires --judge and runs alone")
        args.plan = {}
        return args
    if args.baseline and args.out.resolve() == args.baseline.resolve():
        parser.error("choose a new output")
    ids = args.ids.split(",") if args.ids is not None else [*HTTP, *LEGACY]
    if args.split:
        ids = [case["id"] for case in SPLITS[args.split]]
    if len(ids) != len(set(ids)) or not set(ids) <= HTTP.keys() | INDEX.keys():
        parser.error("invalid case selection")
    if args.live and not set(ids).intersection(INDEX):
        parser.error("no model probes")
    if args.live and not args.judge and any(INDEX[k]["group"] != "parse" for k in set(ids) & INDEX.keys()):
        parser.error("live dialogue and reports require explicit --judge and --judge-model")
    args.plan = {k: 1 if k in HTTP else max(args.trials, 3 if k in CRITICAL or k not in LEGACY else 1) for k in ids}
    return args


def evaluate(args, report):
    """Reject invalid baselines before any call and require every deterministic check."""
    args.audit = None
    if args.audit_key_file:
        key = args.audit_key_file.resolve(strict=True)
        if not key.is_file() or key.is_relative_to(gate.ROOT) or key.stat().st_mode & 0o077:
            raise PermissionError("private audit key required outside checkout")
        args.audit = Fernet(key.read_bytes().strip())
    baseline = None
    if args.baseline:
        baseline = json.loads(args.baseline.read_text())
        validate_baseline(report, baseline)
    asyncio.run(run(args, report))
    report["summary"] = summarize(report)
    if baseline:
        report["delta"] = compare(report, baseline)
    report["passed"] = bool(report["summary"]) and all(v["all_pass"] for v in report["summary"].values())


def main(argv=None):
    """Write only allowlisted evidence to a fresh private report."""
    args = options(argv)
    start = time.monotonic()
    digest = hashlib.sha256(json.dumps([PROBES, HTTP, SPLITS], sort_keys=True).encode()).hexdigest()
    grader = hashlib.sha256()
    for filename in ("resume_gate.py", "agent_eval.py", "agent_grades.py", "score.py", "gate_gateway.py", "agent_splits.py"):
        grader.update((gate.ROOT / "eval" / filename).read_bytes())
    report: dict = dict(schema_version=2, split=args.split, mode="live" if args.live else "mock", model=gate.MODEL, dataset=digest, grader=grader.hexdigest(),
                  commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=gate.ROOT, text=True).strip(),
                  limits=dict(calls=args.calls, tokens=args.tokens, timeout=args.timeout),
                  references=args.references, judge=args.judge, judge_model=args.judge_model, plan=args.plan, rows=[], attempts=[], tokens=0, requests=0,
                  actual_usd=None if args.live else 0, list_usd=None if args.live else 0, passed=False)
    with args.out.open("x") as dest:
        os.fchmod(dest.fileno(), 0o600)
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            evaluate(args, report)
        except Exception as exc:
            report["error"] = type(exc).__name__
        finally:
            logging.disable(previous)
        report["summary"] = summarize(report)
        report["metrics"] = metrics(report)
        gate.summarize_usage(report)
        report["seconds"] = time.monotonic()-start
        json.dump(report, dest, indent=2)
    print(report["mode"], report["passed"], report["requests"], report["tokens"], report.get("error"))
    for key, result in report["summary"].items():
        print(key, result["pass_at_1"], result["all_pass"])
    if args.calibrate:
        rows = report.get("calibration", [])
        return int(bool(report.get("error")) or len(rows) != len(list(references(args.references))) or not all(r["agreement"] for r in rows))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
