"""Run the repository's offline checks and browser workflows with synthetic data."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
PYTHON = ROOT / "backend/.venv/bin/python"
FLOWS = {
    "accept": "English edit is reviewed and saved in one tab",
    "reject": "中文界面刷新后拒绝英文修改并用短回复继续",
    "conflict": "双窗口冲突后保留草稿，加载最新版并重新保存",
    "continuation": "首轮确认后续写失败不会同时显示完成",
}


def check_workspace():
    """Reject local configuration and occupied fixture ports before starting services."""
    for directory in (ROOT, ROOT / "frontend", ROOT / "backend"):
        for name in (".env", ".env.local", ".env.production", ".env.production.local"):
            if (directory / name).exists():
                raise RuntimeError("dotenv present")
    for port in (13000, 18080):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))


def verify(tmp, evidence):
    """Keep child output private and record only fixed labels and counts."""
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), TMPDIR=str(tmp),
               PLAYWRIGHT_BROWSERS_PATH=os.environ.get("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache/ms-playwright")),
               NEXT_TELEMETRY_DISABLED="1", NEXT_PUBLIC_API_URL="http://127.0.0.1:18080",
               DATABASE_URL="sqlite://", UPLOAD_DIR=str(tmp), SECRET_KEY="isolated-synthetic-only-testing-key-123")

    def run(stage, *args, cwd=ROOT):
        """Propagate failures without copying application logs or test inputs."""
        evidence["stage"] = stage
        print(stage, flush=True)
        subprocess.run(args, cwd=cwd, env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)

    check_workspace()
    run("pytest", PYTHON, "-m", "pytest", "-q", "eval/test_resume_gate.py", "eval/test_agent_eval.py",
        f"--junitxml={tmp}/tests.xml")
    tests = ET.parse(tmp / "tests.xml").findall(".//testcase")
    if not tests or any(t.find("skipped") is not None for t in tests):
        raise RuntimeError("missing pytest coverage")
    evidence["pytest"] = len(tests)
    run("offline", PYTHON, "-m", "eval.agent_eval", "--out", tmp / "eval.json")
    report = json.loads((tmp / "eval.json").read_text())
    if report["mode"] != "mock" or report["requests"] or not report["passed"]:
        raise RuntimeError("offline contract")
    evidence.update(cases=len(report["summary"]), trials=len(report["rows"]), eval_requests=report["requests"])
    run("build", "npm", "run", "build", cwd=ROOT / "frontend")
    env["PLAYWRIGHT_JSON_OUTPUT_FILE"] = str(tmp / "browser.json")
    run("browser", "bash", "frontend/e2e/resume/run.sh", "--forbid-only", "--retries=0",
        "--grep", "|".join(FLOWS.values()), "--reporter=json", "--output", tmp / "results")
    data = json.loads((tmp / "browser.json").read_text())
    specs = [s for suite in data["suites"] for s in suite["specs"]]
    passed = [s["title"] for s in specs if len(s["tests"]) == 1 and s["tests"][0]["status"] == "expected"
              and s["tests"][0]["results"][0]["status"] == "passed"]
    evidence["flows"] = {k: v in passed for k, v in FLOWS.items()}
    if len(specs) != len(FLOWS) or not all(evidence["flows"].values()):
        raise RuntimeError("missing browser coverage")


def main():
    """Write one private JSON summary for both successful and failed runs."""
    out = Path(tempfile.mkdtemp(prefix="chat-resume-verify-")) / "summary.json"
    evidence = dict(stage="preflight", model="fixture", database="temporary SQLite", exit=1)
    try:
        evidence["commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with tempfile.TemporaryDirectory(dir=out.parent) as work:
            verify(Path(work), evidence)
        evidence.update(stage="complete", exit=0)
    except Exception as exc:
        evidence["error"] = type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            evidence["exit"] = exc.returncode
    finally:
        out.write_text(json.dumps(evidence, indent=2) + "\n")
        print(out, flush=True)
    return evidence["exit"]


if __name__ == "__main__":
    sys.exit(main())
