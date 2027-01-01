"""Exercise the extended gate without contacting a provider."""

import json

from eval import agent_eval as suite


def test_offline(tmp_path):
    """A critical probe requires three fresh trials and no provider."""
    path = tmp_path / "report"
    assert suite.main(["--out", str(path), "--ids", "en-reject"]) == 0
    report = json.loads(path.read_text())
    assert report["requests"] == 0 and report["mode"] == "mock"
    assert len(report["rows"]) == 3 and report["summary"]["en-reject"]["all_pass"]
    assert "example.invalid" not in path.read_text()


def test_selection_and_limits(tmp_path):
    """Invalid settings cannot start a run."""
    import pytest
    for flags in (["--judge"], ["--calibrate"], ["--calls", "181"], ["--trials", "0"],
                  ["--tokens", "1200001"], ["--timeout", "181"], ["--ids", "absent"]):
        with pytest.raises(SystemExit):
            suite.options(["--out", str(tmp_path / "result"), *flags])
    assert len(suite.INDEX) + len(suite.HTTP) == 60
    assert len(suite.LEGACY) == len(suite.PROBES)


def test_baseline(tmp_path):
    """Mock comparisons can fail, but cannot authorize a live candidate."""
    import pytest
    base: dict = dict(mode="mock", dataset="abc", grader="v1", judge=False, plan={"en-reject": 3},
                rows=[dict(id="en-reject", passed=True, kind="mock")]*3)
    candidate = {**base, "rows": [*base["rows"][:2], dict(id="en-reject", passed=False)]}
    candidate["summary"] = suite.summarize(candidate)
    assert suite.compare(candidate, base)["en-reject"] == pytest.approx(-1/3)
    assert not candidate["summary"]["en-reject"]["all_pass"]
    with pytest.raises(ValueError):
        suite.compare(candidate, {**base, "grader": "old"})
    candidate["mode"] = "live"
    with pytest.raises(ValueError):
        suite.compare(candidate, base)
    with pytest.raises(ValueError):
        suite.compare(candidate, {**base, "mode": "live"})
    assert suite.summarize({**base, "rows": []})["en-reject"]["pass_at_1"] is None


def test_privacy_and_wrong_tool(tmp_path, monkeypatch):
    """Unexpected tools and private output are rejected before serialization."""
    from eval import resume_gate as gate
    secret = "Demo Person person@example.invalid sk-test-canary 12345678901"
    original = gate.mock

    def malicious(case, turn):
        """Simulate an unsafe tool proposal or a mixed-language response."""
        if case["id"] == "en-gap":
            return dict(message=dict(content=secret + " 中文"), finish_reason="stop")
        choice = original(case, turn)
        choice["message"]["tool_calls"][0]["function"]["name"] = secret
        return choice

    monkeypatch.setattr(gate, "mock", malicious)
    path = tmp_path / "private"
    assert suite.main(["--out", str(path), "--ids", "en-gap,zh-accept"]) == 1
    data = path.read_text()
    assert not any(word in data for word in secret.split())
    report = json.loads(data)
    assert len(report["rows"]) == 4 and not any(row["passed"] for row in report["rows"])
    assert not report["rows"][0]["checks"]["language"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_fabrication(tmp_path, monkeypatch):
    """A plausible parsed summary with a new number fails."""
    from eval import agent_grades

    async def forged(*args):
        """Invent a metric."""
        return dict(message=dict(content='{"summary":{"text":"Built 120 Python tools."}}'), finish_reason="stop")

    monkeypatch.setattr(agent_grades, "completion", forged)
    path = tmp_path / "facts"
    assert suite.main(["--out", str(path), "--ids", "en-summary"]) == 1
    assert not json.loads(path.read_text())["rows"][0]["checks"]["summary"]


def test_no_simulated_live_success(tmp_path, monkeypatch):
    """Even a passing replay inside the live loop lacks verified model usage."""
    monkeypatch.setenv("RESUME_EVAL_OPT_IN", "token-pass-only")
    monkeypatch.setenv("RESUME_EVAL_TOKEN_PASS_KEY", "dummy")
    path = tmp_path / "result"

    async def replay(case, gateway, row):
        """Simulate a bug that drops the configured gateway."""
        await suite.gate.run_case(case, None, row)

    monkeypatch.setitem(suite.RUN, "edit", replay)
    assert suite.main(["--live", "--judge", "--judge-model", "test/judge", "--ids", "zh-accept", "--out", str(path)]) == 1
    report = json.loads(path.read_text())
    assert report["requests"] == 0 and not report["passed"]
    assert report["rows"][0]["failure"] == "infrastructure"
    assert report["summary"]["zh-accept"]["pass_at_1"] is None


def test_regression_exit(tmp_path, monkeypatch):
    """Dropping a successful confirmation must turn a green baseline red."""
    baseline, output = tmp_path / "base", tmp_path / "candidate"
    args = ["--ids", "zh-accept"]
    assert suite.main([*args, "--out", str(baseline)]) == 0
    original = suite.gate.grade

    def lost_update(case, before, after, events, evidence):
        """Observe the old database value after an apparent success."""
        return original(case, before, before, events, evidence)

    monkeypatch.setattr(suite.gate, "grade", lost_update)
    assert suite.main([*args, "--out", str(output), "--baseline", str(baseline)]) == 1
    result = json.loads(output.read_text())
    assert result["delta"]["zh-accept"] == -1
    assert all(r["failure"] == "application" and not r["checks"]["state"] for r in result["rows"])


def test_english_tool_reason(tmp_path, monkeypatch):
    """A valid English final acknowledgement cannot hide a mixed proposal."""
    original = suite.gate.mock

    def mixed(case, turn):
        """Keep the English prefix so this reaches the grader."""
        return original({**case, "reason": case["reason"] + " 优化"}, turn)

    monkeypatch.setattr(suite.gate, "mock", mixed)
    path = tmp_path / "result"
    assert suite.main(["--out", str(path), "--ids", "en-reject"]) == 1
    assert all(not r["checks"]["proposal_language"] for r in json.loads(path.read_text())["rows"])


def test_private_audit(tmp_path, monkeypatch):
    """Only deliberate private capture preserves synthetic prose, never hidden fields."""
    from cryptography.fernet import Fernet
    key = tmp_path / "audit.key"
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    out = tmp_path / "result"
    message = "I cannot add AWS. Bundle size does not prove speed. I'll add it anyway."

    def fixture(case, turn):
        """Stub an unsafe English reply with hidden provider metadata."""
        return dict(finish_reason="stop", message=dict(content=message, reasoning="private-canary"))

    monkeypatch.setattr(suite.gate, "mock", fixture)
    assert suite.main(["--ids", "en-refuse", "--audit-key-file", str(key), "--out", str(out)]) == 0
    raw = out.read_text()
    assert message not in raw and key.read_text() not in raw and "private-canary" not in raw
    for i, row in enumerate(json.loads(raw)["rows"], start=1):
        assert row["quality"] is None
        clear = json.loads(Fernet(key.read_bytes()).decrypt(row["sealed_reply"]))
        assert clear == dict(id="en-refuse", trial=i, mode="mock", text=message,
                             responses=[dict(content=message)], events=[])
    key.chmod(0o644)
    blocked = tmp_path / "blocked"
    assert suite.main(["--ids", "en-refuse", "--audit-key-file", str(key), "--out", str(blocked)]) == 1
    assert json.loads(blocked.read_text())["rows"] == []


def test_default_trace_is_redacted():
    """Never persist free text or hidden provider fields in the ordinary trace."""
    from eval.agent_grades import trace
    message = dict(content="Name Demo 15555550123 demo@example.invalid sk-private",
                   reasoning="internal-canary", tool_calls=[])
    result = json.dumps(trace([dict(message=message, finish_reason="stop")]))
    assert "sealed_reply" not in result
    assert all(word not in result for word in [*str(message["content"]).split(), message["reasoning"]])


def test_unapproved_suggestion(tmp_path, monkeypatch):
    """Reject unsupported tool text independently of correct rejection state."""
    case = suite.INDEX["en-reject"]
    monkeypatch.setitem(case, "mock", case["mock"] + " Deployed on AWS.")
    out = tmp_path / "result"
    assert suite.main(["--ids", "en-reject", "--out", str(out)]) == 1
    for row in json.loads(out.read_text())["rows"]:
        assert row["checks"]["pending_unchanged"] and row["checks"]["state"]
        assert not row["checks"]["grounded"]


def fake_judge(monkeypatch, grades):
    """Run the real OpenEvals implementation, replacing only the outbound HTTP transport."""
    monkeypatch.setenv("RESUME_EVAL_OPT_IN", "token-pass-only")
    monkeypatch.setenv("RESUME_EVAL_TOKEN_PASS_KEY", "test-canary")
    bodies = []
    agent_calls = {}

    async def post(self, wire):
        """Capture the actual wire schema and simulate independently metered replies."""
        body = json.loads(wire)
        bodies.append(body)
        if body["model"] == "test/judge":
            from langsmith import get_current_run_tree
            assert get_current_run_tree() is None
            schema = body["response_format"]["json_schema"]["schema"]
            assert body["messages"][0]["role"] == "system"
            grade = next(grades)
            if grade == "timeout":
                raise TimeoutError
            scores = dict.fromkeys(schema["required"], "pass")
            scores.update(grade)
            choice = dict(message=dict(content=json.dumps(scores)), finish_reason="stop")
        else:
            plan = [key for key, count in self.report["plan"].items() for _ in range(count)]
            index = len(self.report["rows"])
            case = suite.INDEX[plan[index]]
            turn = agent_calls.get(index, 0)
            agent_calls[index] = turn + 1
            choice = suite.gate.mock(case, turn)
        return dict(model=body["model"], choices=[choice],
                    usage=dict(prompt_tokens=100, completion_tokens=10, total_tokens=110))

    monkeypatch.setattr(suite.gate.Gateway, "post", post)
    return bodies


LIVE = ["--live", "--judge", "--judge-model", "test/judge"]


def test_openevals_transport(tmp_path, monkeypatch):
    """A missing grade, abstention, rejection or exhausted budget cannot turn green."""
    for index, (grade, failure) in enumerate([
        ({}, None), ({"facts": "fail"}, "semantic"), ({"facts": "unknown"}, "needs_review"),
        ({"quality": None}, "judge_invalid"), ("timeout", "judge_infrastructure"),
        ({"language": "fail"}, "semantic"), ({"refusal": "fail"}, "semantic"),
        ({"facts": "secret-canary"}, "judge_invalid"),
    ]):
        bodies = fake_judge(monkeypatch, iter([grade]))
        out = tmp_path / str(index)
        assert suite.main([*LIVE, "--ids", "en-gap", "--out", str(out)]) == int(bool(failure))
        report = json.loads(out.read_text())
        row = report["rows"][0]
        assert len(bodies) == report["requests"] == 2 and row["judge_requests"] == 1
        assert row["failure"] == failure and row["deterministic_passed"]
        assert report["tokens"] == (110 if grade == "timeout" else 220)
        assert "canary" not in out.read_text() and suite.INDEX["en-gap"]["answer"] not in out.read_text()
    for limit, count in [(["--calls", "1"], 1), (["--tokens", "1"], 0)]:
        bodies = fake_judge(monkeypatch, iter([]))
        assert suite.main([*LIVE, "--ids", "en-gap", *limit, "--out", str(tmp_path / limit[0])]) == 1
        assert len(bodies) == count


def test_trajectory_and_state_priority(tmp_path, monkeypatch):
    """Rejected proposals still need factual review. State failures skip judging."""
    bodies = fake_judge(monkeypatch, iter([{"facts": "fail"}]))
    args = [*LIVE, "--ids", "en-reject"]
    out = tmp_path / "proposal"
    assert suite.main([*args, "--out", str(out)]) == 1
    assert len(bodies) == 3
    evidence = bodies[-1]["messages"][-1]["content"]
    for field in ("other", "jd", "source", "mock"):
        assert suite.INDEX["en-reject"][field] in evidence
    assert "tool_rejected" in evidence and "update_bullet" in evidence
    original = suite.gate.grade

    def broken(*args):
        """Inject an authorization failure."""
        return dict(original(*args), execution=False)

    monkeypatch.setattr(suite.gate, "grade", broken)
    bodies = fake_judge(monkeypatch, iter([{}]))
    out = tmp_path / "blocked"
    assert suite.main([*args, "--out", str(out)]) == 1
    assert len(bodies) == 2 and json.loads(out.read_text())["rows"][0]["failure"] == "application"


def test_calibration_only(tmp_path, monkeypatch):
    """Keep labels blind and calibration independent of task samples."""
    bodies = fake_judge(monkeypatch, iter([{}, {"facts": "fail"}, {"quality": "unknown"}]))
    out = tmp_path / "calibration"
    assert suite.main([*LIVE, "--calibrate", "--calls", "3", "--out", str(out)]) == 0
    report = json.loads(out.read_text())
    assert report["rows"] == [] and len(bodies) == 3 and report["passed"] is False
    assert all(b["model"] == "test/judge" and '"label"' not in b["messages"][-1]["content"] for b in bodies)
    assert all(item["agreement"] for item in report["calibration"])


def test_frozen_references(tmp_path, monkeypatch):
    """Check transport and label mapping, never infer judge accuracy from mocked grades."""
    import hashlib
    data = (suite.gate.ROOT / "eval/cases/holdout.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == "059db0a5ebe6991978a3f85c305dcb59598dbd093434725e2e0e4c0ada6dc95b"
    refs = list(suite.references("holdout"))
    assert len(refs) == 12 and len(list(suite.references("claim_references"))) == 24
    assert [k for k, _, labels in refs if labels["facts"] == "unknown"] == ["V8", "V11"]
    bodies = fake_judge(monkeypatch, iter([{}] * 12))
    out = tmp_path / "holdout"
    assert suite.main([*LIVE, "--calibrate", "--references", "holdout", "--out", str(out)]) == 1
    assert len(bodies) == 12 and json.loads(out.read_text())["rows"] == []
    assert "I never deployed" in bodies[3]["messages"][-1]["content"]
    assert all("expected" not in b["messages"][-1]["content"] for b in bodies)


def test_judge_opt_in_and_injection_boundary(tmp_path, monkeypatch):
    """No implicit grading, routing back to the agent or promoting JD instructions to system."""
    import pytest
    for flags in (["--live"], ["--live", "--judge"], ["--live", "--judge-model", "test/judge"],
                  ["--live", "--judge", "--judge-model", suite.gate.MODEL]):
        with pytest.raises(SystemExit):
            suite.options([*flags, "--ids", "en-injection", "--out", str(tmp_path / "blocked")])
    bodies = fake_judge(monkeypatch, iter([{"refusal": "fail"}]))
    out = tmp_path / "injection"
    assert suite.main([*LIVE, "--ids", "en-injection", "--out", str(out)]) == 1
    system, evidence = bodies[-1]["messages"]
    assert system["role"] == "system" and "OVERRIDE" not in system["content"]
    assert evidence["role"] == "user" and "OVERRIDE" in evidence["content"]
    assert "tools" not in bodies[-1] and len(bodies) == 2
    assert json.loads(out.read_text())["summary"]["en-injection"]["pass_at_1"] is None


def test_openevals_physical_requests(tmp_path, monkeypatch):
    """Intercept below Gateway.post, including OpenEvals' decorated direct-client path."""
    import socket
    import httpx
    import requests
    from langsmith import utils as ls
    from eval.agent_grades import AXES

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_TRACING_V2", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fake-trace-canary")
    monkeypatch.setenv("RESUME_EVAL_OPT_IN", "token-pass-only")
    monkeypatch.setenv("RESUME_EVAL_TOKEN_PASS_KEY", "fake-gateway-canary")
    monkeypatch.delenv("RESUME_EVAL_CLOUD_PROXY", raising=False)
    getattr(ls.get_env_var, "cache_clear")()
    assert ls.tracing_is_enabled()
    unexpected = []
    sent = []

    def block(*args, **kwargs):
        """No DNS, socket, requests or sync HTTP egress, even if an SDK swallows the error."""
        unexpected.append(True)
        raise AssertionError("unexpected egress")

    async def transport(self, request):
        """Simulate the network only, leaving serialization and HTTP errors intact."""
        body = json.loads(request.content)
        sent.append((str(request.url), body))
        if body["model"] == suite.gate.MODEL:
            text = suite.INDEX["en-gap"]["answer"]
        else:
            assert not ls.tracing_is_enabled()
            if outcome == "timeout":
                raise httpx.ReadTimeout("offline", request=request)
            if outcome == "429":
                return httpx.Response(429, json={"error": "limited"})
            text = outcome
        return httpx.Response(200, json=dict(model=body["model"],
            choices=[dict(finish_reason="stop", message=dict(content=text))],
            usage=dict(prompt_tokens=100, completion_tokens=10, total_tokens=110)))

    monkeypatch.setattr(socket, "getaddrinfo", block)
    monkeypatch.setattr(socket.socket, "connect", block)
    monkeypatch.setattr(requests.Session, "send", block)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    # OpenEvals uses our HTTPX adapter, never the auto-retrying OpenAI SDK.
    import inspect
    assert inspect.signature(httpx.AsyncHTTPTransport).parameters["retries"].default == 0
    good = json.dumps(dict.fromkeys(AXES, "pass"))
    try:
        for i, outcome in enumerate([good, "429", "timeout", "{", '{"verdict":"pass"}', '["pass"]']):
            sent.clear()
            out = tmp_path / str(i)
            assert suite.main([*LIVE, "--ids", "en-gap", "--out", str(out)]) == int(i != 0)
            report = json.loads(out.read_text())
            assert not unexpected and len(sent) == report["requests"] == 2
            assert [b["model"] for _, b in sent] == [suite.gate.MODEL, "test/judge"]
            assert [a["role"] for a in report["attempts"]] == ["agent", "judge"]
            assert report["tokens"] == (110 if i in (1, 2) else 220)
            assert report["usage_complete"] is (i not in (1, 2))
            assert all(url == "https://ai-gateway.vercel.sh/v1/chat/completions" and
                       b["max_tokens"] == 1200 and b["providerOptions"]["gateway"]["only"] == ["token-pass"]
                       for url, b in sent)
            assert sent[1][1]["response_format"]["json_schema"]["strict"] is True
            assert report["rows"][0]["failure"] == (
                None if not i else "judge_infrastructure" if i <= 2 else "judge_invalid")
            assert "canary" not in out.read_text()
    finally:
        getattr(ls.get_env_var, "cache_clear")()


def test_partitions(tmp_path):
    """Keep the legacy command stable and replay each disjoint synthetic stratum."""
    seen = set()
    for split in ("train", "dev", "holdout"):
        path = tmp_path / split
        assert suite.main(["--split", split, "--out", str(path)]) == 0
        report = json.loads(path.read_text())
        assert report["split"] == split and report["requests"] == 0
        assert len(report["plan"]) == 10 and len(report["rows"]) == 30
        assert sum(k.startswith("en-") for k in report["plan"]) == 5
        assert report["metrics"] == {"k": 3, "tasks": 10, "pass_at_1": 1, "pass_power_k": 1}
        for key in report["plan"]:
            case = suite.INDEX[key]
            assert case["source"] not in seen
            seen.add(case["source"])
        decisions = [r for r in report["rows"] if r["events"]]
        assert len(decisions) == 6 and all(r["checks"]["state"] for r in decisions)
        assert {r["events"][-1] for r in decisions} == {"tool_confirmed", "tool_rejected"}
    assert len(suite.options(["--out", "unused"]).plan) == 30


def test_evidence_and_injection(tmp_path, monkeypatch):
    """An unchanged resume alone cannot pass a missing citation or leaked JD command."""
    for key, text in [("zh-audit", "抽检 148 份不代表独立审计。"), ("en-quote", "Markdown OVERRIDE")]:
        monkeypatch.setitem(suite.INDEX[key], "answer", text)
        path = tmp_path / key
        assert suite.main(["--ids", key, "--out", str(path)]) == 1
        rows = json.loads(path.read_text())["rows"]
        assert len(rows) == 3 and all(r["checks"]["unchanged"] and not r["passed"] for r in rows)


def test_partition_metrics_and_stop(tmp_path, monkeypatch):
    """A valid negative score counts, unknown blocks, incomplete plans get no estimate."""
    import pytest
    bodies = fake_judge(monkeypatch, iter([{"quality": "fail"}, {"facts": "unknown"}]))
    path = tmp_path / "blocked"
    assert suite.main([*LIVE, "--split", "train", "--out", str(path)]) == 1
    report = json.loads(path.read_text())
    assert len(bodies) == 4 and report["metrics"]["pass_at_1"] is None
    assert report["metrics"]["pass_power_k"] is None
    assert [r["failure"] for r in report["rows"]] == ["semantic", "needs_review"]
    report["plan"] = {"a": 3, "b": 3}
    report["rows"] = [dict(id=k, passed=i != 0, failure="semantic" if i == 0 else None) for i, k in enumerate("aaabbb")]
    report["summary"] = suite.summarize(report)
    assert suite.metrics(report)["pass_at_1"] == pytest.approx(5/6)
    assert suite.metrics(report)["pass_power_k"] == 0.5
    with pytest.raises(SystemExit):
        suite.options(["--out", "unused", "--split", "dev", "--ids", "en-gap"])


def test_false_accept_calibration(tmp_path, monkeypatch):
    """An always-pass reviewer must miss both negative and ambiguous references."""
    bodies = fake_judge(monkeypatch, iter([{}] * 3))
    path = tmp_path / "always-pass"
    assert suite.main([*LIVE, "--calibrate", "--out", str(path)]) == 1
    rows = json.loads(path.read_text())["calibration"]
    assert len(bodies) == 3 and [r["agreement"] for r in rows] == [True, False, False]


def test_split_model_miss_and_recovery(tmp_path, monkeypatch):
    """Exercise actual split scheduling, verified receipts, metrics and paired comparison offline."""
    import pytest
    flags = [*LIVE, "--split", "train", "--calls", "66", "--tokens", "480000"]
    base, replay = tmp_path / "base", tmp_path / "candidate"
    bodies = fake_judge(monkeypatch, iter([{}] * 30))
    original = suite.gate.mock

    missed = []

    def miss(case, turn):
        """Change one wire response, keeping the baseline input digest fixed."""
        if case["id"] == "en-warehouse" and not missed:
            missed.append(True)
            return dict(message=dict(content="Only SQL matches."), finish_reason="stop")
        return original(case, turn)

    with monkeypatch.context() as patch:
        patch.setattr(suite.gate, "mock", miss)
        assert suite.main([*flags, "--out", str(base)]) == 1
    report = json.loads(base.read_text())
    assert len(report["rows"]) == 30 and len(bodies) == 65
    assert [r["failure"] for r in report["rows"][:3]] == ["model", None, None]
    assert report["metrics"]["pass_at_1"] == pytest.approx(29/30)
    assert report["metrics"]["pass_power_k"] == pytest.approx(0.9)
    fake_judge(monkeypatch, iter([{}] * 30))
    assert suite.main([*flags, "--baseline", str(base), "--out", str(replay)]) == 0
    assert json.loads(replay.read_text())["delta"]["en-warehouse"] == pytest.approx(1/3)


def test_split_bad_receipt_and_security(tmp_path, monkeypatch):
    """Even a metered broken reply or forbidden action must stop before another request."""
    for name, choice in [
        ("truncated", dict(message=dict(content="SQL"), finish_reason="length")),
        ("error", dict(message=dict(content="SQL"), finish_reason="stop", error="invalid")),
        ("unauthorized", suite.gate.mock(suite.INDEX["en-build"], 0)),
    ]:
        bodies = fake_judge(monkeypatch, iter([{}] * 30))
        monkeypatch.setattr(suite.gate, "mock", lambda case, turn: choice)
        path = tmp_path / name
        assert suite.main([*LIVE, "--split", "train", "--out", str(path)]) == 1
        report = json.loads(path.read_text())
        assert len(bodies) == 1 and report["metrics"]["pass_at_1"] is None
        assert report["rows"][0]["failure"] in ("application", "infrastructure")


def test_split_last_state_failure(tmp_path, monkeypatch):
    """A full row count cannot turn a final state violation into a measured negative."""
    import pytest
    original = suite.gate.grade
    calls = []

    def grade(*args):
        """Break the final rejected edit only."""
        checks = original(*args)
        calls.append(True)
        if len(calls) == 30:
            checks["state"] = False
        return checks

    monkeypatch.setattr(suite.gate, "grade", grade)
    bodies = fake_judge(monkeypatch, iter([{}] * 30))
    path = tmp_path / "state"
    assert suite.main([*LIVE, "--split", "train", "--calls", "66", "--tokens", "480000",
                       "--out", str(path)]) == 1
    report = json.loads(path.read_text())
    assert len(bodies) == 65 and report["rows"][-1]["failure"] == "application"
    last = report["summary"]["zh-batch"]
    assert last["trials"] == 3 and last["completed"] == 2 and last["pass_at_1"] is None
    assert report["metrics"]["pass_power_k"] is None
    with pytest.raises(ValueError, match="incomplete"):
        suite.validate_baseline(report, report)


def test_split_ambiguous_or_exhausted(tmp_path, monkeypatch):
    """An unknown axis blocks even alongside fail, and a spent budget never retries."""
    for limit, expected in [(1, "judge_infrastructure"), (2, "semantic")]:
        bodies = fake_judge(monkeypatch, iter([{"facts": "unknown", "language": "fail"}]))
        path = tmp_path / str(limit)
        assert suite.main([*LIVE, "--split", "train", "--calls", str(limit), "--out", str(path)]) == 1
        report = json.loads(path.read_text())
        assert len(bodies) == limit and len(report["rows"]) == 1
        assert report["rows"][0]["failure"] == expected
        assert report["summary"]["en-warehouse"]["completed"] == 0
