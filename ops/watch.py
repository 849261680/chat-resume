"""Local macOS watchdog for encrypted snapshots and scheduled production probes."""
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def fresh(root: Path, now: datetime) -> bool:
    """Use snapshot timestamps, ignoring unrelated files and symlinks."""
    for file in root.glob('*.fernet'):
        if file.is_symlink() or not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z\.fernet', file.name):
            continue
        created = datetime.strptime(file.stem, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        if timedelta() <= now - created <= timedelta(hours=26) and file.stat().st_size:
            return True
    return False


def running(runs: list[dict], now: datetime) -> bool:
    """Use the last completed scheduled run, ignoring manual drills."""
    completed = next((run for run in runs if run.get('conclusion')), None)
    if not completed or completed['conclusion'] != 'success':
        return False
    created = datetime.fromisoformat(completed['createdAt'].replace('Z', '+00:00'))
    return timedelta() <= now - created <= timedelta(hours=2)


def monitor_ok(now: datetime) -> bool:
    """Treat unavailable monitoring history as an unknown, actionable state."""
    try:
        output = subprocess.check_output([
            'gh', 'run', 'list', '--repo', '849261680/chat-resume', '--workflow',
            'availability.yml', '--event', 'schedule', '--limit', '5', '--json', 'createdAt,conclusion'
        ], timeout=40, stderr=subprocess.DEVNULL)
        return running(json.loads(output), now)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return False


def quote_ok(provider: str) -> bool:
    """Check each public quote directly even when GitHub scheduling is delayed."""
    url = f'https://www.chatresume.tech/api/billing/{provider}/plan'
    try:
        output = subprocess.check_output(['/usr/bin/curl', '-qfsS', '--max-time', '12', '--retry', '1', url],
                                         timeout=30, stderr=subprocess.DEVNULL)
        quote = json.loads(output)
        return (isinstance(quote, dict) and quote.get('interval') == 'MONTH'
                and quote.get('currency_code') == 'USD' and str(quote.get('price')) in {'10', '10.0', '10.00'})
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def main() -> int:
    """Send local alerts on changes, including recovery, without external mail."""
    now = datetime.now(timezone.utc)
    state = ROOT / '.watch-state'
    problems = []
    if not fresh(ROOT, now):
        problems.append('26 小时内无新备份')
    if not monitor_ok(now):
        problems.append('生产监控失败、超过 2 小时或无法读取')
    for provider in ('paypal', 'creem'):
        if not quote_ok(provider):
            problems.append(f'{provider} 月付报价异常或不可达')
    message = '，'.join(problems)
    previous = state.read_text() if state.exists() else ''
    print(now.isoformat(), message or 'OK')
    if message != previous:
        notice = message or '备份和生产监控已恢复'
        subprocess.run(['/usr/bin/osascript', '-e',
                        f'display notification "{notice}" with title "Chat Resume"'], check=True, timeout=15)
        state.write_text(message)
    return int(bool(problems))


if __name__ == '__main__':
    sys.exit(main())
