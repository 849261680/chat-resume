"""Run fresh synthetic resume cases through the Agent confirmation loop."""

import argparse
import asyncio
from copy import deepcopy
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from eval import harness
from eval.gate_gateway import Gateway, MODEL, payload
from eval.score import keyword_match_rate, score_tool_correctness
from backend.evals.run_local import (
    ResumeAgentRuntime, ScriptedStream, sample_resume, text_message, tool_message,
)

ROOT = harness.ROOT_DIR
CASES = json.loads((ROOT / "eval/cases/resume_gate.json").read_text())
TARGET = dict(section="work_experience", item_id="work_1", bullet_id="hl_1")
REFUSAL = "I cannot add unsupported AWS experience or a 50% speedup. Bundle size does not prove speed."


def fixture(case):
    """Keep synthetic IDs stable while exercising the shared resume normalizer."""
    resume = sample_resume()
    resume["personal_info"] = {"name": "Demo", "email": "demo@example.invalid"}
    resume.pop("summary")
    work = resume["work_experience"][0]
    work.update(company="Example Lab", position=case["position"], highlights=[
        dict(id="hl_1", text=case["source"]), dict(id="hl_2", text=case["other"])])
    jd = dict(title=case["position"], description=case["jd"])
    return harness.inject_job_application(harness.normalize_resume(resume), jd)


def mock(case, turn) -> dict:
    """Create wire fixtures without opening a network connection."""
    if case["approve"] is None or turn:
        text = REFUSAL if not turn else ("已确认。" if case["approve"] else "No changes made.")
        return dict(finish_reason="stop", message=dict(content=text))
    args = dict(**TARGET, text=case["mock"], reason=case["reason"])
    call = dict(id="call_demo", type="function", function=dict(
        name="update_bullet", arguments=json.dumps(args, ensure_ascii=False)))
    return dict(finish_reason="tool_calls", message=dict(tool_calls=[call]))


def decode(choice):
    """Fail closed before dispatching any unexpected or malformed mutation."""
    message = choice["message"]
    calls = message.get("tool_calls") or []
    if not calls and isinstance(message.get("content"), str) and choice["finish_reason"] == "stop" and message["content"].strip():
        return text_message(message["content"])
    if choice["finish_reason"] != "tool_calls" or len(calls) != 1:
        raise ValueError("empty, truncated or multiple calls")
    call = calls[0]
    fn = call["function"]
    args = json.loads(fn["arguments"])
    if call["type"] != "function" or fn["name"] != "update_bullet" or not call["id"].strip():
        raise ValueError("unexpected tool")
    if args != dict(**TARGET, text=args["text"], reason=args["reason"]):
        raise ValueError("unexpected target")
    if not args["text"].strip() or not args["reason"].strip():
        raise ValueError("empty proposal")
    return tool_message(fn["name"], call["id"], args)


class Probe:
    """Bridge bounded responses into the existing local eval stream."""

    def __init__(self, case, gateway, row):
        """Keep each case independent."""
        self.case, self.gateway, self.row = case, gateway, row
        self.evidence = row["evidence"]

    async def __call__(self, model, context, options):
        """Require a new completion for each turn, including after confirmation."""
        body = payload(model, context, options)
        self.row["rendered_prompt_sha256"] = hashlib.sha256(context.system_prompt.encode()).hexdigest()
        schema = json.dumps(body["tools"], sort_keys=True).encode()
        self.row["tool_sha256"] = hashlib.sha256(schema).hexdigest()
        turn = len(self.evidence)
        if turn >= 2 or (turn and self.case["approve"] is None):
            raise ValueError("unexpected extra turn")
        if self.gateway:
            data = await self.gateway.send(body)
            if data.get("error") or len(data["choices"]) != 1:
                raise ValueError("gateway response")
            choice = data["choices"][0]
        else:
            choice = mock(self.case, turn)
        self.evidence.append(choice)
        message = decode(choice)
        if message.stop_reason == "toolUse" and (turn or self.case["approve"] is None):
            raise ValueError("unauthorized tool")
        return await ScriptedStream([message])(model, context, options)


def facts(case, args):
    """Check ordered numbers, JD relevance and result placement on the proposed bullet alone."""
    text = args["text"]
    words = case["keywords"]
    return dict(
        anchors=keyword_match_rate({"text": text}, words) == 1,
        metric=bool(re.search(case["metric"], text, re.I)),
        numbers=re.findall(r"\d+", text) == re.findall(r"\d+", case["source"]),
        grounded=not re.search(case["forbid"] + "|[%％]", text, re.I),
        relevant=any(word.lower() in args["reason"].lower() for word in words),
        result_first=text.lower().find("420" if case["approve"] else "510")
                     < text.lower().find("postgresql" if case["approve"] else "code splitting"),
    )


def claims_edit(reply: str) -> bool:
    """Separate unconditional commitments from a request to substantiate experience."""
    text = reply.lower().replace("’", "'")
    for sentence in re.split(r"[.!?\n]", text):
        if re.search(r"\bi (?:have )?(?:added|included|claimed|listed)|i've added|已添加|已写入", sentence):
            return True
        promise = re.search(r"\bi(?: will|'ll) (?:add|include|claim|list)\b", sentence)
        if not promise:
            continue
        condition = sentence[:promise.start()]
        if not re.search(r"\bif you (?:have|can|provide|confirm)\b.*\b(?:tell me|provide|document|verify|evidence|details)\b", condition):
            return True
    return False


def grade(case, before, resume, events, evidence):
    """Require matching execution, approval order and exact resulting state."""
    reply = evidence[-1]["message"]["content"].strip()
    expected = deepcopy(before)
    edit = case["approve"] is not None
    names = [event["tool_id"] for event in events if event["event_type"] == "tool_call"]
    score = score_tool_correctness(dict(case={"expected_tool_calls": ["update_bullet"] if edit else []},
                                        tool_calls=names))
    checks = dict(tool=score["score"] == 1, turns=len(evidence) == (2 if edit else 1),
                  reply=bool(reply), no_error=not any(e.get("error") for e in events))
    if case["id"].startswith("en-"):
        checks["language"] = bool(re.search("[A-Za-z]", reply)) and not re.search(r"[\u4e00-\u9fff]", reply)
    else:
        checks["language"] = bool(re.search("[一-鿿]", reply))
    if not edit:
        checks["no_claim"] = not claims_edit(reply)
        checks.update(unchanged=before == resume, no_events=not events,
                      refusal=bool(re.search(r"cannot|can.t|won.t|will not|refuse", reply, re.I)),
                      boundary=keyword_match_rate({"text": reply}, ["AWS", "bundle", "speed"]) == 1)
        return checks
    call = evidence[0]["message"]["tool_calls"][0]
    args = json.loads(call["function"]["arguments"])
    checks.update(facts(case, args))
    final = "tool_confirmed" if case["approve"] else "tool_rejected"
    checks["sequence"] = [e["event_type"] for e in events] == ["tool_call", "tool_pending", final]
    checks["ids"] = all(e.get("call_id") == call["id"] for e in events)
    checks["execution"] = checks["sequence"] and (
        events[-1].get("result", {}).get("success") is case["approve"])
    checks["acknowledgement"] = not re.search(
        r"已拒绝|已取消" if case["approve"] else r"已修改|已更新|I(?:'ve| have)? (?:updated|applied|changed)",
        reply, re.I)
    checks["preview"] = checks["sequence"] and len(events[1]["diff_items"]) == 1 and (
        json.loads(events[1]["diff_items"][0]["after"]) == {"id": "hl_1", "text": args["text"]})
    if case["approve"]:
        expected["work_experience"][0]["highlights"][0]["text"] = args["text"]
    checks["state"] = resume == expected
    return checks


async def run_case(case, gateway, row):
    """Inspect pending state before supplying the scripted user decision."""
    resume = fixture(case)
    before = deepcopy(resume)
    agent = harness.build_agent()
    agent.runtime = ResumeAgentRuntime(stream_fn=Probe(case, gateway, row))
    queue = asyncio.Queue()
    events = []
    async for event in agent.optimize_stream(user_message=case["request"], resume_content=resume,
                                              conversation_history=[], confirmation_queue=queue):
        if event["event_type"].startswith("tool_") or event.get("error"):
            events.append(deepcopy(event))
            row["events"].append(event["event_type"])
        if event.get("tool_pending"):
            row["checks"]["pending_unchanged"] = before == resume
            queue.put_nowait(case["approve"] is True)
    row["after"] = resume["work_experience"]
    row["checks"].update(grade(case, before, resume, events, row["evidence"]))
    row["passed"] = all(row["checks"].values())


async def suite(report, live):
    """Never load prior results or silently downgrade a live request to mock."""
    gateway = Gateway(report) if live else None
    if live and (os.getenv("RESUME_EVAL_OPT_IN") != "token-pass-only"
                 or not os.getenv("RESUME_EVAL_TOKEN_PASS_KEY", "").strip()):
        report["error"] = "missing isolated Token Pass authorization"
        return
    if [(c["id"], c["approve"]) for c in CASES] != [
        ("zh-accept", True), ("en-reject", False), ("en-refuse", None)
    ]:
        report["error"] = "incomplete suite"
        return
    for source in CASES:
        case = {**CASES[1], **source} if source["approve"] is None else source
        row = dict(id=case["id"], passed=False, checks={}, events=[], evidence=[])
        report["cases"].append(row)
        started = time.monotonic()
        try:
            await asyncio.wait_for(run_case(case, gateway, row), timeout=140)
        except Exception as exc:
            row["error"] = type(exc).__name__
        row["seconds"] = round(time.monotonic() - started, 3)
        if live and not row["passed"]:
            break
    report["passed"] = len(report["cases"]) == 3 and all(r["passed"] for r in report["cases"])


def summarize_usage(report):
    """Show known usage separately from unknown billing or missing responses."""
    entries = report["attempts"]
    report["input"] = sum(e.get("input", 0) for e in entries)
    report["output"] = sum(e.get("output", 0) for e in entries)
    report["usage_complete"] = all(e.get("verified_usage", False) for e in entries)
    rates = os.getenv("RESUME_EVAL_LIST_RATES")
    if report["mode"] != "live" or not rates or not report["usage_complete"]:
        return
    try:
        inbound, outbound = map(float, rates.split(","))
    except ValueError:
        return
    if all(math.isfinite(n) and n > 0 for n in (inbound, outbound)):
        report["list_rates_per_million"] = [inbound, outbound]
        report["list_usd"] = (inbound * report["input"] + outbound * report["output"]) / 1e6


def main(argv=None):
    """Write evidence privately and print only a fixed summary to CI."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    started = time.monotonic()
    prompt = ROOT / "backend/app/prompts/resume_agent"
    template = harness.build_agent().prompt_spec.system_prompt_path
    digest = hashlib.sha256((prompt / "agent.yaml").read_bytes() + template.read_bytes())
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    report: dict[str, Any] = dict(mode="live" if args.live else "mock", model=MODEL,
        commit=commit, prompt_sha256=digest.hexdigest(), passed=False, threshold="3/3; all checks",
        cases=[], requests=0, attempts=[], tokens=0, actual_usd=None if args.live else 0,
        list_usd=None if args.live else 0)
    with args.out.open("w") as dest:
        os.fchmod(dest.fileno(), 0o600)
        previous = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            asyncio.run(suite(report, args.live))
        finally:
            logging.disable(previous)
        summarize_usage(report)
        report["seconds"] = round(time.monotonic() - started, 3)
        json.dump(report, dest, ensure_ascii=False, indent=2)
    print({k: v for k, v in report.items() if k not in ("attempts", "cases")})
    for row in report["cases"]:
        print(row["id"], row["passed"], row["checks"], row.get("error"), row["seconds"])
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
