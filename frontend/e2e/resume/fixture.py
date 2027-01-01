"""在隔离数据库上启动真实 API，模拟模型、邮件和确认卡传输延迟。"""
import asyncio
from functools import wraps
import json
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pdfplumber
import uvicorn
from reportlab.pdfgen.canvas import Canvas

GATEWAY = os.environ.get("RESUME_E2E_GATEWAY") == "1"
ROOT = Path(os.environ["RESUME_E2E_DIR"])
SAMPLE = json.loads(Path(__file__).with_name("sample.json").read_text())
LINES = [
    "Alex Example   alex@example.org",
    "Education: Sample University   Computing",
    "Open Source Contributions",
    "OrbitKit   Contributor   2025/03 - 2025/06",
    "Merged 16 patches",
    "Fixed 7 retries",
    "Work: Example Labs   Engineer",
    "Projects: DeltaBoard   Metrics dashboard",
    "Languages: Python   TypeScript",
]


PLAIN = {
    "personal_info": {"name": "林小禾", "email": "lin@example.org", "phone": None},
    "projects": [{"name": "月桥报表", "description": "自动生成运营报表"}],
}
PLAIN_TEXT = "林小禾 lin@example.org\n项目经历\n月桥报表 自动生成运营报表"


USAGE = {"prompt_tokens": 100, "completion_tokens": 30, "prompt_cache_hit_tokens": 20, "total_tokens": 130}


def inject_edit_tool(chunks, prompt, retry):
    """先询问具体技术，再根据回答生成一条可审核的工作经历。"""
    if "Continue the analysis" in prompt:
        return
    if "Built Python APIs" in prompt:
        name = "add_bullet"
        args = {"section": "work_experience", "item_id": "work_qa",
                "text": "Built Python APIs at Example Labs.", "reason": "Clarify the role."}
    elif "QA work edit" in prompt:
        name = "ask_user"
        args = {"question": "What did you build?", "options": ["Built Python APIs", "Built Go APIs"]}
    else:
        return
    # 第一次故意返回中文，只有收到重写指令后才给英文版本。
    if not retry and name == "ask_user":
        args = {"question": "你开发了什么？", "options": ["开发接口", "其他"]}
    if not retry and name == "add_bullet":
        args["reason"] = "明确工作职责"
    function = {"name": name, "arguments": json.dumps(args)}
    call = {"index": 0, "id": f"call_{name}_{retry}", "type": "function", "function": function}
    chunks[0]["choices"][0]["delta"] = {"role": "assistant", "tool_calls": [call]}
    chunks[1]["choices"][0]["finish_reason"] = "tool_calls"


class Model(BaseHTTPRequestHandler):
    """仅接受带有完整样本和开源字段定义的解析请求。"""

    def stream_chat(self, request):
        """模拟 DeepSeek 在最后一帧上报缓存与总用量。"""
        if not request.get("stream_options", {}).get("include_usage"):
            self.send_error(400, "Missing usage option")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        base = {"id": "chatcmpl-test", "object": "chat.completion.chunk",
                "created": 1700000000, "model": request["model"]}
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "OrbitKit"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": USAGE},
        ]
        messages = request["messages"]
        prompt = str(messages)
        retry = "Retry this tool in English" in str(messages[-1])
        if "Reply in English throughout" in prompt and (retry or not any(m["role"] == "tool" for m in messages)):
            inject_edit_tool(chunks, prompt, retry)
        if "Reply in English throughout" in messages[0]["content"]:
            if "The user rejected this edit" in str(messages[-1]):
                chunks[0]["choices"][0]["delta"] = {"role": "assistant", "content": "The original is intact."}
            elif messages[-1]["role"] == "user" and "OK" in str(messages[-1]["content"]):
                chunks[0]["choices"][0]["delta"] = {"role": "assistant", "content": "Still in English."}
                chunks[1]["choices"][0]["finish_reason"] = "stop"
        for chunk in chunks:
            self.wfile.write(("data: " + json.dumps({**base, **chunk}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self):
        """先检查 PDF 提取结果，再返回固定的模型输出。"""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if GATEWAY:
            assert self.path == "/v1/chat/completions"
            assert self.headers.get("Authorization") == "Bearer fixture-only"
            assert request["model"] == "fixture/chat"
            if request.get("stream"):
                assert request["tools"] and "thinking" not in request
            else:
                assert request["response_format"] == {"type": "json_object"}
        if request.get("stream"):
            return self.stream_chat(request)
        prompt = request["messages"][-1]["content"]
        plain = "lin@example.org" in prompt
        lines = PLAIN_TEXT.splitlines() if plain else LINES
        normalized = " ".join(prompt.split())
        missing = [s for s in lines if " ".join(s.split()) not in normalized]
        if missing or '"open_source"' not in prompt or self.path != ("/v1/chat/completions" if GATEWAY else "/chat/completions"):
            self.send_error(400, f"Invalid parser request, missing lines: {missing}")
            return
        SAMPLE["work_experience"][0]["id"] = "work_qa"
        message = {"content": json.dumps(PLAIN if plain else SAMPLE)}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": message}], "usage": USAGE}).encode())


def delay_terminal_frames():
    """在 SSE 结束后等浏览器读到空回放，再由独立连接写入真实终帧。"""
    from app.infra.database import SessionLocal
    from app.types.stream import ResumeStreamEvent
    from app.services.agent.resume_agent_run import ResumeAgentRunOrchestrator
    from app.state.store import AgentSessionStore

    record = ResumeAgentRunOrchestrator._record_stream_event
    writers = set()

    async def release(session_id, event):
        """仅在合成用例显式放行后写入，读接口本身不产生任何写入。"""
        for _ in range(500):
            if (ROOT / session_id).exists():
                break
            await asyncio.sleep(0.02)
        else:
            return
        with SessionLocal() as db:
            record(AgentSessionStore(db), session_id=session_id, event=event)

    def intercept(store, *, session_id, event) -> ResumeStreamEvent:
        """模拟响应提前 EOF，其他会话仍走正常落库路径。"""
        if event.get("done") and not event.get("error"):
            first = store.get_latest_event(session_id, event_type="user_message")
            if first and first.payload.get("content") == "QA delayed replay":
                writer = asyncio.create_task(release(session_id, event))
                writers.add(writer)
                writer.add_done_callback(writers.discard)
                return {}
        return record(store, session_id=session_id, event=event)

    ResumeAgentRunOrchestrator._record_stream_event = staticmethod(intercept)


def serve():
    """生成独立的输入 PDF，并仅在本机启动测试服务。"""
    (ROOT / "plain.txt").write_text(PLAIN_TEXT, encoding="utf-8")
    pdf = Canvas(str(ROOT / "sample.pdf"))
    for i, line in enumerate(LINES):
        pdf.drawString(60, 780 - i * 26, line)
    pdf.save()
    os.environ["AI_PRICING_JSON"] = json.dumps({
        ("gateway/fixture/chat" if GATEWAY else "deepseek/deepseek-flash"): {"version": "test", "input": 2, "cached": 0.5, "output": 3}
    })
    os.environ["DEEPSEEK_RESUME_PARSER_MODEL"] = "deepseek-flash"
    with HTTPServer(("127.0.0.1", 0), Model) as server:
        os.environ["DEEPSEEK_API_BASE"] = f"http://127.0.0.1:{server.server_port}"
        if GATEWAY:
            os.environ.update(OPENAI_AGENTS_PROVIDER="gateway", AI_GATEWAY_API_KEY="fixture-only",
                              AI_GATEWAY_MODEL="fixture/chat", AI_GATEWAY_RESUME_PARSER_MODEL="")
            from app.services.llm import gateway
            gateway.BASE_URL = f"http://127.0.0.1:{server.server_port}/v1"
        Thread(target=server.serve_forever, daemon=True).start()
        from app.entrypoints.http import resume_agent
        from app.entrypoints.http.auth import password_reset_mailer

        from app.agents.resume.agent import ResumeAgent

        original = ResumeAgent.optimize_stream

        @wraps(original)
        async def continuation(self, *args, **kwargs):
            """保留真实工具执行和落库，仅控制确认后续写的延迟与失败。"""
            jd = kwargs["resume_content"].get("job_application", {}).get("jd_text", "")
            async for event in original(self, *args, **kwargs):
                yield event
                if event.get("tool_confirmed") and "QA continuation" in jd:
                    await asyncio.sleep(10 if "stop early" in jd else 3)
                    if "interrupt" in jd:
                        raise RuntimeError("QA continuation interrupted")

        ResumeAgent.optimize_stream = continuation
        delay_terminal_frames()
        format_event = resume_agent.format_sse_event

        drop_terminal = set()

        def buffer_preview(payload, *, event_id=None):
            """模拟代理未及时转发确认卡，保留服务端事件供客户端补读。"""
            session = (event_id or "").split(":")[0]
            jd = (payload.get("resume_content") or {}).get("job_application", {}).get("jd_text", "")
            if payload.get("tool_confirmed") and "drop terminal" in jd:
                drop_terminal.add(session)
            if payload.get("error") and session in drop_terminal:
                drop_terminal.remove(session)
                return ": dropped terminal\n\n"
            if not payload:
                return ": disconnected\n\n"
            if payload.get("tool_pending"):
                return ": buffered\n\n"
            return format_event(payload, event_id=event_id)

        resume_agent.format_sse_event = buffer_preview

        def capture(*, email, subject, text):
            """Capture codes only in the disposable test directory."""
            import hashlib
            (ROOT / hashlib.sha256(email.encode()).hexdigest()).write_text(text.splitlines()[0])

        password_reset_mailer.send_text = capture
        uvicorn.run("app.main:app", host="127.0.0.1", port=18080)


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve()
    elif sys.argv[1] == "read":
        with sqlite3.connect(f"file:{ROOT}/test.db?mode=ro", uri=True) as db:
            print(db.execute("SELECT content FROM resumes WHERE id=?", (sys.argv[2],)).fetchone()[0])
    elif sys.argv[1] == "quota":
        with sqlite3.connect(f"file:{ROOT}/test.db?mode=ro", uri=True) as db:
            print(db.execute(
                "SELECT count(*) FROM billing_usage WHERE feature='monthly_ai' "
                "AND user_id=(SELECT owner_id FROM resumes WHERE id=?)", (sys.argv[2],)
            ).fetchone()[0])
    elif sys.argv[1] == "usage":
        with sqlite3.connect(f"file:{ROOT}/test.db?mode=ro", uri=True) as db:
            rows = db.execute(
                "SELECT feature, status, cached_tokens, estimated_cost_usd FROM ai_usage "
                "WHERE user_id=(SELECT owner_id FROM resumes WHERE id=?) ORDER BY id", (sys.argv[2],)
            ).fetchall()
            print(json.dumps(rows))
    elif sys.argv[1] == "pdf":
        with pdfplumber.open(sys.argv[2]) as pdf:
            print("\n".join(page.extract_text() for page in pdf.pages))
