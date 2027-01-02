"""Track only saved, successful actions on the current resume version."""
from hashlib import sha256
import json

from app.models.resume import Resume


def fingerprint(content: dict) -> str:
    """Ignore preview visibility and hash the stable structured data."""
    data = {k: v for k, v in content.items() if k != "_visible_modules"}
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def progress(resume: Resume) -> str:
    """A reverted or replaced version cannot inherit a confirmed change."""
    data = resume.content or {}
    digest = fingerprint(data) if resume.applied_digest or resume.analyzed_digest else ""
    if digest and resume.applied_digest == digest:
        return "optimized"
    if digest and resume.analyzed_digest == digest:
        return "analyzed"
    job = data.get("job_application") or {}
    targeted = any(str(job.get(k) or "").strip() for k in ("target_company", "target_title", "jd_text"))
    return "target" if targeted else "draft"
