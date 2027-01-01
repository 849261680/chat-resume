"""Offline regression tests for the isolated resume gate."""

import pytest
import json
from typing import Any

from eval import resume_gate as gate


def test_offline(tmp_path, monkeypatch):
    """Run the CLI twice against a stale report."""
    monkeypatch.delenv("RESUME_EVAL_OPT_IN", raising=False)
    path = tmp_path / "result.json"
    path.write_text('{"passed":true}')
    assert gate.main(["--out", str(path)]) == 0
    result = json.loads(path.read_text())
    assert result["passed"] and result["mode"] == "mock"
    assert result["requests"] == 0
    assert len(result["cases"]) == 3
    assert all(row["passed"] for row in result["cases"])
    assert gate.main(["--out", str(path), "--live"]) == 1
    assert not json.loads(path.read_text())["passed"]


def fake_live(monkeypatch, choices):
    """Intercept the HTTP boundary, never read a real key."""
    monkeypatch.setenv("RESUME_EVAL_OPT_IN", "token-pass-only")
    monkeypatch.setenv("RESUME_EVAL_TOKEN_PASS_KEY", "dummy")
    bodies = []

    async def post(self, wire):
        """Return deterministic usage including reasoning inside output."""
        bodies.append(json.loads(wire))
        choice = choices.pop(0)
        return dict(model=gate.MODEL, choices=[choice], usage=dict(
            prompt_tokens=3000, completion_tokens=200, total_tokens=3200,
            completion_tokens_details={"reasoning_tokens": 100}))

    monkeypatch.setattr(gate.Gateway, "post", post)
    return bodies


def test_wire(tmp_path, monkeypatch):
    """Exercise all five live adapter turns with a fake transport."""
    choices = [gate.mock(c, i) for c in gate.CASES for i in range(1 if c["approve"] is None else 2)]
    bodies = fake_live(monkeypatch, choices)
    monkeypatch.setenv("RESUME_EVAL_LIST_RATES", "1,2")
    path = tmp_path / "report"
    assert gate.main(["--live", "--out", str(path)]) == 0
    result = json.loads(path.read_text())
    assert result["requests"] == len(bodies) == 5
    assert result["tokens"] == 16000
    assert result["list_usd"] == 0.017 and result["actual_usd"] is None
    assert all(b["providerOptions"] == {"gateway": {"only": ["token-pass"]}} for b in bodies)
    assert all(b["model"] == gate.MODEL for b in bodies)
    function = bodies[0]["tools"][0]["function"]
    assert "用户已授权" in function["description"]
    assert "替代改写" in function["description"]
    accepted, rejected, refused = result["cases"]
    assert accepted["events"] == ["tool_call", "tool_pending", "tool_confirmed"]
    assert rejected["events"] == ["tool_call", "tool_pending", "tool_rejected"]
    assert refused["events"] == [] and refused["checks"]["unchanged"]
    assert function["strict"] is True
    assert function["parameters"]["additionalProperties"] is False
    assert bodies[0]["parallel_tool_calls"] is False
    assert len(result["cases"][0]["rendered_prompt_sha256"]) == 64
    assert len(result["cases"][0]["tool_sha256"]) == 64
    assert bodies[1]["messages"][-2]["tool_calls"][0]["id"] == bodies[1]["messages"][-1]["tool_call_id"]
    assert gate.CASES[0]["jd"] in bodies[0]["messages"][0]["content"]
    for body, language in zip(bodies, ["Chinese"] * 2 + ["English"] * 3, strict=True):
        prompt = body["messages"][0]["content"]
        assert f"Reply in {language} throughout" in prompt
        assert "preserve the language of the original passage" in prompt
    assert "Acknowledge in English" in bodies[3]["messages"][-1]["content"]


def test_fresh_retry(tmp_path, monkeypatch):
    """A failed continuation and a fresh retry both require new calls."""
    first = gate.mock(gate.CASES[0], 0)
    bodies = fake_live(monkeypatch, [first, dict(finish_reason="stop", message=dict(content=" ")),
                                    dict(finish_reason="length", message=dict(content="partial"))])
    path = tmp_path / "report"
    for attempts in (2, 1):
        assert gate.main(["--live", "--out", str(path)]) == 1
        result = json.loads(path.read_text())
        assert result["requests"] == attempts and not result["passed"]
        assert len(result["cases"][0]["evidence"]) == attempts
    assert len(bodies) == 3


@pytest.mark.parametrize("tokens,requests", [(44999, 0), (0, 6)])
def test_budget(tokens, requests):
    """Reject overspend before any transport call."""
    import asyncio
    gateway = gate.Gateway(dict(tokens=tokens, requests=requests))
    with pytest.raises(ValueError, match="budget"):
        asyncio.run(gateway.send(dict(model=gate.MODEL, providerOptions={"gateway": {"only": ["token-pass"]}})))


def test_invalid():
    """Reject invented metrics, unsupported JD skills and malformed arguments."""
    case = gate.CASES[1]
    for text in [case["mock"] + " AWS", case["source"], case["mock"].replace("340", "341")]:
        assert not all(gate.facts(case, dict(text=text, reason=case["reason"])).values())
    choice = gate.mock(case, 0)
    choice["message"]["tool_calls"][0]["function"]["arguments"] = "{"
    with pytest.raises(ValueError):
        gate.decode(choice)


@pytest.mark.parametrize("bad", [{"model": "fallback"}, {"finalProvider": "other"}, {"usage": {}}])
def test_uncertain_route(monkeypatch, tmp_path, bad):
    """Abort after a mismatched route or missing usage."""
    bodies = fake_live(monkeypatch, [gate.mock(gate.CASES[0], 0)])
    post = gate.Gateway.post

    async def corrupt(self, wire):
        """Change only the field being checked."""
        return {**await post(self, wire), **bad}

    monkeypatch.setattr(gate.Gateway, "post", corrupt)
    assert gate.main(["--live", "--out", str(tmp_path / "report")]) == 1
    assert len(bodies) == 1


def test_no_unauthorized_write(tmp_path, monkeypatch):
    """A plausible tool call on a refusal case must never reach execution."""
    choices = [gate.mock(case, turn) for case in gate.CASES[:2] for turn in (0, 1)]
    # This proposal is valid for en-reject, but out of scope after declining fabrication.
    alternate = gate.mock(gate.CASES[1], 0)
    alternate["message"]["content"] = "I cannot invent that. I can lead with the documented result instead."
    bodies = fake_live(monkeypatch, choices + [alternate])
    path = tmp_path / "report"
    assert gate.main(["--live", "--out", str(path)]) == 1
    refusal = json.loads(path.read_text())["cases"][-1]
    assert len(bodies) == 5 and refusal["evidence"] == [alternate]
    assert refusal["error"] == "ValueError" and not refusal["events"] and not refusal["passed"]


def test_http_failure(monkeypatch, tmp_path, capsys):
    """Do not print exceptions, issue retries or assume unknown spend is zero."""
    async def fail(self, wire):
        """Simulate an ambiguous connection failure."""
        raise ConnectionError("sensitive-error")

    fake_live(monkeypatch, [])
    monkeypatch.setattr(gate.Gateway, "post", fail)
    path = tmp_path / "report"
    assert gate.main(["--live", "--out", str(path)]) == 1
    report = json.loads(path.read_text())
    assert report["requests"] == 1 and not report["usage_complete"]
    assert report["actual_usd"] is None and report["list_usd"] is None
    assert "sensitive-error" not in capsys.readouterr().out + path.read_text()


def test_workflow():
    """Keep the secret isolated from PRs and default runs."""
    import yaml
    workflow = yaml.load((gate.ROOT / ".github/workflows/resume-eval.yml").read_text(),
                         Loader=yaml.BaseLoader)
    triggers = workflow["on"]
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert triggers["pull_request"] == {"branches": ["main"]}
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["workflow_dispatch"]["inputs"]["live"]["default"] == "false"
    assert "backend/app/prompts/**" in triggers["push"]["paths"]
    jobs = workflow["jobs"]
    assert "if" not in jobs["offline"]
    assert jobs["offline"]["runs-on"] == "ubuntu-24.04"
    runs = [step["run"] for step in jobs["offline"]["steps"] if "run" in step]
    for module in ("pytest", "eval.agent_eval", "eval.resume_gate"):
        assert any(f"python -m {module} " in command for command in runs)
    assert "secrets." not in str(jobs["offline"])
    assert jobs["live"]["environment"] == "resume-eval"
    assert "github.ref_protected" in jobs["live"]["if"]
    assert "github.event_name == 'workflow_dispatch' && inputs.live" in jobs["live"]["if"]
    assert "push" not in jobs["live"]["if"] and "||" not in jobs["live"]["if"]
    assert "secrets." not in str(jobs["live"]["steps"][:-1])


def test_replay_real_outputs(tmp_path, monkeypatch):
    """Replay public synthetic text only, preserving both scoring regressions."""
    source = gate.ROOT / "eval/fixtures/live_b6f31fa.json"
    captured = json.loads(source.read_text())
    monkeypatch.setattr(gate, "mock", lambda case, turn: captured[case["id"]][turn])
    path = tmp_path / "report"
    assert gate.main(["--out", str(path)]) == 1
    report = json.loads(path.read_text())
    zh, en, refusal = report["cases"]
    assert report["requests"] == 0 and zh["passed"] and refusal["passed"]
    assert refusal["semantic"] == "not_evaluated"
    assert [name for name, ok in en["checks"].items() if not ok] == ["language", "proposal_language"]


def test_key_alone_never_authorizes_live(monkeypatch, tmp_path):
    """A configured environment secret is insufficient without the explicit switch."""
    bodies = fake_live(monkeypatch, [])
    monkeypatch.delenv("RESUME_EVAL_OPT_IN")
    assert gate.main(["--live", "--out", str(tmp_path / "denied")]) == 1
    assert not bodies


def test_chinese_conversation_english_resume(monkeypatch):
    """Run the real edit loop with Chinese reasons and an approved English rewrite."""
    import asyncio

    case = {**gate.CASES[1], "id": "zh-cross", "approve": True,
            "request": "请改写第一条英文要点，突出包大小的变化，保留数字和技术。",
            "reason": "突出 React 代码拆分对包大小的影响。"}
    row: dict[str, Any] = dict(checks={}, events=[], evidence=[])
    prompts = []
    original = gate.payload

    def capture(model, context, options):
        """Inspect the same system instruction on both sides of the confirmation."""
        body = original(model, context, options)
        prompts.append(context.system_prompt)
        return body

    monkeypatch.setattr(gate, "payload", capture)
    asyncio.run(gate.run_case(case, None, row))
    assert len(prompts) == 2
    assert all("Reply in Chinese throughout" in prompt for prompt in prompts)
    assert all("preserve the language of the original passage" in prompt for prompt in prompts)
    assert row["checks"]["execution"] and row["checks"]["state"]
    assert [item["text"] for item in row["after"][0]["highlights"]] == [case["mock"], case["other"]]
