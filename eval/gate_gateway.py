"""Bound the isolated Chat Completions probe independently of SDK defaults."""

import hashlib
import json
import os
import time

import httpx

MODEL = "deepseek/deepseek-v4.1-flash-1214"
URL = "https://ai-gateway.vercel.sh/v1/chat/completions"
LIMIT = 45000
OUTPUT = 1200


def payload(context):
    """Expose only the production edit schema relevant to these bounded cases."""
    tool = next(t for t in context.tools if t.name == "update_bullet")
    messages = [{"role": "system", "content": context.system_prompt}]
    for message in context.messages:
        text = "".join(getattr(block, "text", "") for block in message.content)
        item = {"role": message.role, "content": text}
        if message.role == "assistant":
            item["tool_calls"] = [as_call(b) for b in message.content if b.type == "toolCall"]
        if message.role == "toolResult":
            item.update(role="tool", tool_call_id=message.tool_call_id)
        messages.append(item)
    function = dict(name=tool.name, description=tool.description,
                    parameters=tool.parameters.model_dump())
    return dict(model=MODEL, messages=messages, max_tokens=OUTPUT, temperature=0.4,
                tools=[dict(type="function", function=function)],
                providerOptions={"gateway": {"only": ["token-pass"]}})


def as_call(block):
    """Preserve call IDs when returning the actual execution result."""
    return dict(id=block.id, type="function", function=dict(
        name=block.name, arguments=json.dumps(block.arguments, ensure_ascii=False)))


class Gateway:
    """Account for every attempt, including failed and truncated calls."""

    def __init__(self, report):
        """Start with a fresh in-memory ledger."""
        self.report = report
        self.stopped = False

    async def send(self, body):
        """Reserve a conservative UTF-8 input bound plus framing and output."""
        report = self.report
        if body.get("model") != MODEL or body.get("providerOptions") != {"gateway": {"only": ["token-pass"]}}:
            raise ValueError("route")
        wire = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        reserve = len(wire) + OUTPUT + 1024
        if self.stopped or report["requests"] >= 6 or report["tokens"] + reserve > LIMIT:
            raise ValueError("budget")
        self.stopped = True
        entry: dict = dict(sha256=hashlib.sha256(wire).hexdigest(), reserve=reserve)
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
        async with httpx.AsyncClient(trust_env=False, timeout=60) as client:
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
        entry.update(input=prompt, output=output, total=total,
                     reasoning=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))
        reasoning = entry["reasoning"]
        if reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= output):
            raise ValueError("reasoning")
        self.report["tokens"] += total
        if not prompt or not output or total != prompt + output or total > entry["reserve"] or output > OUTPUT:
            raise ValueError("usage")
        if data.get("model") != MODEL or data.get("finalProvider", "token-pass") != "token-pass":
            raise ValueError("route")
