"""在隔离数据库上启动真实 API，只替换模型 HTTP 服务。"""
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
    "personal_info": {"name": "林小禾", "email": "lin@example.org"},
    "projects": [{"name": "月桥报表", "description": "自动生成运营报表"}],
}
PLAIN_TEXT = "林小禾 lin@example.org\n项目经历\n月桥报表 自动生成运营报表"


USAGE = {"prompt_tokens": 100, "completion_tokens": 30, "prompt_cache_hit_tokens": 20, "total_tokens": 130}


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
        for chunk in chunks:
            self.wfile.write(("data: " + json.dumps({**base, **chunk}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def do_POST(self):
        """先检查 PDF 提取结果，再返回固定的模型输出。"""
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if request.get("stream"):
            return self.stream_chat(request)
        prompt = request["messages"][-1]["content"]
        plain = "lin@example.org" in prompt
        lines = PLAIN_TEXT.splitlines() if plain else LINES
        normalized = " ".join(prompt.split())
        missing = [s for s in lines if " ".join(s.split()) not in normalized]
        if missing or '"open_source"' not in prompt or self.path != "/chat/completions":
            self.send_error(400, f"Invalid parser request, missing lines: {missing}")
            return
        message = {"content": json.dumps(PLAIN if plain else SAMPLE)}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"choices": [{"message": message}], "usage": USAGE}).encode())


def serve():
    """生成独立的输入 PDF，并仅在本机启动测试服务。"""
    (ROOT / "plain.txt").write_text(PLAIN_TEXT, encoding="utf-8")
    pdf = Canvas(str(ROOT / "sample.pdf"))
    for i, line in enumerate(LINES):
        pdf.drawString(60, 780 - i * 26, line)
    pdf.save()
    os.environ["AI_PRICING_JSON"] = json.dumps({
        "deepseek/deepseek-flash": {"version": "test", "input": 2, "cached": 0.5, "output": 3}
    })
    os.environ["DEEPSEEK_RESUME_PARSER_MODEL"] = "deepseek-flash"
    with HTTPServer(("127.0.0.1", 0), Model) as server:
        os.environ["DEEPSEEK_API_BASE"] = f"http://127.0.0.1:{server.server_port}"
        Thread(target=server.serve_forever, daemon=True).start()
        from app.entrypoints.http.auth import password_reset_mailer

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
