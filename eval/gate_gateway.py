"""Bound the isolated Chat Completions probe independently of SDK defaults."""

import hashlib
import json
import os
import time

import httpx
from agents.models.chatcmpl_converter import Converter
from app.runtime.openai_agents_adapter import OpenAIAgentsStreamAdapter
from app.services.llm.gateway import BASE_URL

MODEL = "deepseek/deepseek-v4.1-flash-1214"
URL = BASE_URL + "/chat/completions"
LIMIT = 45000
OUTPUT = 1200


def payload(model, context, options):
    """Use production SDK conversions, narrowing only the exposed tool set."""
    if URL != "https://ai-gateway.vercel.sh/v1/chat/completions":
        raise ValueError("unexpected Gateway origin")
    adapter = OpenAIAgentsStreamAdapter()
    agent = adapter.build_sdk_agent(model, context, options)
    messages = Converter.items_to_messages(
        adapter.input_items(context.messages), model=MODEL, base_url=BASE_URL + "/")
    tool = next(t for t in agent.tools if t.name == "update_bullet")
    return dict(model=MODEL, max_tokens=OUTPUT, temperature=agent.model_settings.temperature,
                messages=[dict(role="system", content=agent.instructions), *messages],
                parallel_tool_calls=agent.model_settings.parallel_tool_calls,
                tools=[Converter.tool_to_openai(tool)],
                providerOptions={"gateway": {"only": ["token-pass"]}})


class Gateway:
    """Account for every attempt, including failed and truncated calls."""

    def __init__(self, report, *, calls=6, tokens=LIMIT, model=MODEL):
        """Start with a fresh in-memory ledger."""
        self.model = model
        self.report = report
        self.calls, self.tokens = calls, tokens
        self.stopped = False

    async def send(self, body):
        """Reserve a conservative UTF-8 input bound plus framing and output."""
        report = self.report
        if URL != "https://ai-gateway.vercel.sh/v1/chat/completions":
            raise ValueError("unexpected Gateway origin")
        if body.get("model") != self.model or body.get("providerOptions") != {"gateway": {"only": ["token-pass"]}}:
            raise ValueError("route")
        wire = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        reserve = len(wire) + OUTPUT + 1024
        if self.stopped or report["requests"] >= self.calls or report["tokens"] + reserve > self.tokens:
            self.stopped = True
            raise ValueError("budget")
        self.stopped = True
        entry: dict = dict(role="agent" if self.model == MODEL else "judge", sha256=hashlib.sha256(wire).hexdigest(), reserve=reserve)
        report["attempts"].append(entry)
        report["requests"] += 1
        started = time.monotonic()
        try:
            data = await self.post(wire)
            self.account(data, entry)
            entry["verified_usage"] = True
        except httpx.HTTPStatusError as exc:
            entry["status"] = exc.response.status_code
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - started, 3)
        self.stopped = False
        return data

    async def post(self, wire):
        """Use one fixed HTTPS origin, no redirects, ambient proxies or retries."""
        headers = {"Authorization": "Bearer " + os.environ["RESUME_EVAL_TOKEN_PASS_KEY"],
                   "Content-Type": "application/json"}
        cloud_proxy = os.getenv("RESUME_EVAL_CLOUD_PROXY") == "1"
        async with httpx.AsyncClient(trust_env=cloud_proxy, timeout=60, follow_redirects=False) as client:
            response = await client.post(URL, content=wire, headers=headers)
            response.raise_for_status()
            return response.json()

    def account(self, data, entry):
        """Count reasoning inside completion tokens and stop on ambiguous usage."""
        usage = data["usage"]
        prompt, output, total = (usage[k] for k in (
            "prompt_tokens", "completion_tokens", "total_tokens"))
        if any(type(n) is not int or n < 0 for n in (prompt, output, total)):
            raise ValueError("usage")
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= output):
            raise ValueError("reasoning")
        entry.update(input=prompt, output=output, total=total, reasoning=reasoning)
        self.report["tokens"] += total
        if not prompt or not output or total != prompt + output or total > entry["reserve"] or output > OUTPUT:
            raise ValueError("usage")
        if data.get("model") != self.model or data.get("finalProvider", "token-pass") != "token-pass":
            raise ValueError("route")
