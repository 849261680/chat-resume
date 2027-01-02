"""
文件上传API端点模块

提供文件上传相关的API端点，包括简历文件上传、验证和存储。
处理文件格式检查、大小限制和上传错误处理。
"""

import asyncio
import logging
from time import perf_counter
from typing import NoReturn
from uuid import uuid4

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    UploadFile,
    status,
)
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.entrypoints.http.deps import get_current_user, require_active_subscription
from app.infra.config import settings
from app.services.llm import gateway
from app.infra.rate_limit import limit
from app.infra.database import SessionLocal, get_db, run_db
from app.models.resume import Resume, ResumeUploadJob
from app.schemas.resume import ResumeCreate
from app.services.auth.account_deletion import locked_account
from app.services.entitlements import require_resume_slot
from app.services.domain import FileService, ResumeService, UploadedFileContent
from app.services.errors import (
    ServiceError,
    ServicePayloadTooLargeError,
    ServiceValidationError,
)
from app.services.processing import JDOcrService, ResumeParser

logger = logging.getLogger(__name__)

router = APIRouter()

_ALLOWED_JD_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
_RESUME_UPLOAD_STATUS_QUEUED = "queued"
_RESUME_UPLOAD_STATUS_PROCESSING = "processing"
_RESUME_UPLOAD_STATUS_COMPLETED = "completed"
_RESUME_UPLOAD_STATUS_FAILED = "failed"
_JD_OCR_PROVIDER_REJECTION_DETAIL = (
    "JD 图片识别失败：当前视觉模型请求被供应商拒绝。"
    "请检查 OPENROUTER_VISION_MODEL 是否配置为支持图片输入的模型。"
)


class JDOcrResponse(BaseModel):
    """用于承载 JD 图片 OCR 的识别结果。"""

    text: str


class ResumeUploadJobCreated(BaseModel):
    """用于返回已入队的简历解析任务。"""

    job_id: str
    status: str


class ResumeUploadJobStatus(BaseModel):
    """用于返回简历上传解析任务的当前状态。"""

    job_id: str
    status: str
    resume_id: int | None = None
    error: str | None = None
    original_filename: str


def _raise_service_http_error(exc: ServiceError) -> NoReturn:
    """用于抛出服务HTTP错误。"""
    if isinstance(exc, ServicePayloadTooLargeError):
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc
    if isinstance(exc, ServiceValidationError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=str(exc),
    ) from exc


def _format_jd_ocr_error(exc: Exception) -> str:
    """用于避免把 OpenRouter/provider 原始错误直接暴露到前端。"""
    message = str(exc)
    if (
        "provider Terms Of Service" in message
        or "violation of provider Terms Of Service" in message
        or "AI服务请求失败: 403" in message
    ):
        if gateway.enabled():
            return "JD 图片识别请求被拒绝，请检查模型权限、图片支持和额度。"
        return _JD_OCR_PROVIDER_REJECTION_DETAIL
    return "JD 图片识别失败，请稍后重试"


def _is_jd_ocr_provider_rejection(exc: Exception) -> bool:
    """用于判断jdocr提供方拒绝响应。"""
    message = str(exc)
    return (
        "provider Terms Of Service" in message
        or "violation of provider Terms Of Service" in message
        or "AI服务请求失败: 403" in message
    )


def _validate_jd_image(file: UploadFile) -> None:
    """用于校验 JD OCR 上传的图片格式是否受支持。"""
    content_type = (file.content_type or "").lower()
    if content_type not in _ALLOWED_JD_IMAGE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Unsupported image format. "
                "Please upload PNG, JPG, JPEG, or WEBP images."
            ),
        )


def _build_upload_job_status(job: ResumeUploadJob) -> ResumeUploadJobStatus:
    """用于构建上传任务状态。"""
    return ResumeUploadJobStatus(
        job_id=job.id,
        status=job.status,
        resume_id=job.resume_id,
        error=job.error,
        original_filename=job.original_filename,
    )


def _claim_upload(job_id: str) -> tuple[int, str, str | None] | None:
    """只在领取任务期间持有数据库连接。"""
    with SessionLocal() as db:
        job = db.query(ResumeUploadJob).filter_by(id=job_id, status="queued").with_for_update().first()
        if not job:
            return None
        job.status = _RESUME_UPLOAD_STATUS_PROCESSING
        job.error = None
        source = job.user_id, job.original_filename, job.file_path
        db.commit()
        return source


def _save_upload(job_id: str, uid: int, filename: str, resume_data: dict, path: str, retry_id: int | None) -> int | None:
    """以同一事务保存解析数据与上传结果，失效的任务不能写回。"""
    with SessionLocal() as db:
        locked_account(db, uid)
        current = db.query(ResumeUploadJob).filter_by(
            id=job_id, user_id=uid, status="processing", file_path=path
        ).with_for_update().first()
        if current is None:
            return
        if current.resume_id != retry_id:
            raise ServiceValidationError("upload_draft_changed")
        resume_service = ResumeService(db)
        resume_create = ResumeCreate.model_validate(
            {
                "title": filename.rsplit(".", 1)[0],
                "content": resume_data,
                "original_filename": filename,
            }
        )
        partial = resume_data.get("parsing_method") == "fallback"
        if retry_id is None:
            current.resume_id = resume_service.create(resume_create, uid, commit=False).id
        elif not partial:
            resume_service.update(retry_id, {"content": resume_create.content}, owner_id=uid, revision=1)
        resume_id = current.resume_id
        current.status = "partial" if partial else _RESUME_UPLOAD_STATUS_COMPLETED
        current.error = "parse_incomplete" if partial else None
        current.file_path = None
        db.commit()
        return resume_id


def _fail_upload(job_id: str, error: str, path: str | None) -> None:
    """只有同一份临时文件对应的工作任务可以回写失败。"""
    with SessionLocal() as db:
        db.query(ResumeUploadJob).filter_by(id=job_id, status="processing", file_path=path).update(
            {"status": _RESUME_UPLOAD_STATUS_FAILED, "error": error, "file_path": None}
        )
        db.commit()


async def process_resume_upload_job(job_id: str, retry_id: int | None = None) -> None:
    """提取和模型推理期间不持有任务表的连接。"""
    request_started_at = perf_counter()
    source = await asyncio.to_thread(_claim_upload, job_id)
    if source is None:
        logger.warning("resume_upload.job.missing job_id=%s", job_id)
        return
    uid, filename, file_path = source
    stage = "load_job"
    file_service = FileService()
    try:
        if not file_path:
            raise ServiceValidationError("Uploaded file path is missing")

        stage = "extract_text"
        extract_started_at = perf_counter()
        text = await asyncio.to_thread(file_service.extract_text_from_file, file_path, filename)
        extract_elapsed_ms = (perf_counter() - extract_started_at) * 1000

        if not text.strip():
            raise ServiceValidationError("upload_no_text")
        stage = "parse_resume"
        parser = ResumeParser()
        logger.info(
            "resume_upload.parse.started model=%s job_id=%s",
            parser.model,
            job_id,
        )
        parse_started_at = perf_counter()
        async with asyncio.timeout(600):
            resume_data = await parser.parse_resume_text_async(text)
        parse_elapsed_ms = (perf_counter() - parse_started_at) * 1000

        stage = "save_resume"
        save_started_at = perf_counter()
        partial = resume_data.get("parsing_method") == "fallback"
        resume_id = await asyncio.to_thread(_save_upload, job_id, uid, filename, resume_data, file_path, retry_id)
        if resume_id is None:
            return
        save_elapsed_ms = (perf_counter() - save_started_at) * 1000

        total_elapsed_ms = (perf_counter() - request_started_at) * 1000
        logger.info(
            (
                "resume_upload.%s model=%s job_id=%s resume_id=%s method=%s "
                "quality=%s extract_ms=%.2f parse_ms=%.2f save_ms=%.2f total_ms=%.2f"
            ),
            "partial" if partial else "completed",
            parser.model,
            job_id,
            resume_id,
            resume_data.get("parsing_method", "unknown"),
            resume_data.get("parsing_quality", 0),
            extract_elapsed_ms,
            parse_elapsed_ms,
            save_elapsed_ms,
            total_elapsed_ms,
        )
    except Exception as exc:
        logger.error(
            "resume_upload.job.failed",
            extra={
                "job_id": job_id,
                "stage": stage,
                "error_type": type(exc).__name__,
                "total_ms": round((perf_counter() - request_started_at) * 1000, 2),
            },
        )
        error = "upload_no_text" if stage == "extract_text" else "upload_failed"
        await asyncio.to_thread(_fail_upload, job_id, error, file_path)
    finally:
        if file_path:
            await asyncio.to_thread(file_service.delete_file, file_path)


def _queue_upload(db: Session, uid: int, filename: str, path: str, retry: str | None) -> ResumeUploadJob:
    """同一份未编辑的降级草稿可以重新解析，重试不额外占用简历名额。"""
    if retry is None:
        require_resume_slot(db, uid)
        job = ResumeUploadJob(id=uuid4().hex, user_id=uid, original_filename=filename)
        db.add(job)
    else:
        locked_account(db, uid)
        job = db.query(ResumeUploadJob).filter_by(id=retry, user_id=uid).with_for_update().first()
        if not job or not job.resume_id or job.status not in {"partial", "failed"}:
            raise HTTPException(409, "upload_not_retryable")
        draft = db.get(Resume, job.resume_id)
        if not draft or draft.owner_id != uid or draft.revision != 1 or draft.content.get("parsing_method") != "fallback":
            raise HTTPException(409, "upload_draft_changed")
    job.status = _RESUME_UPLOAD_STATUS_QUEUED
    job.file_path = path
    job.error = None
    db.flush()
    db.expunge(job)
    db.commit()
    return job


@router.post(
    "/resume",
    response_model=ResumeUploadJobCreated,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_resume(
    background_tasks: BackgroundTasks,
    retry_job_id: str | None = None,
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于接收用户上传的简历并创建后台解析任务。"""

    # 验证文件类型
    allowed_extensions = {".pdf", ".docx", ".txt"}
    if not file.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No filename provided.",
        )
    filename = file.filename
    file_extension = filename.split(".")[-1].lower()
    if f".{file_extension}" not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Unsupported file format. Please upload PDF, DOCX, or TXT files. Save older Word files as DOCX."
            ),
        )

    await run_db(db, limit, db, "upload", current_user["id"], 10, 60)
    file_service = FileService()
    file_path = None
    request_started_at = perf_counter()
    stage = "validate"

    try:
        stage = "save_file"
        file_content = await file.read(settings.MAX_FILE_SIZE + 1)
        file_path = await file_service.save_uploaded_file(
            UploadedFileContent(
                filename=filename,
                content=file_content,
                content_type=file.content_type,
            )
        )

        stage = "create_job"
        job = await run_db(db, _queue_upload, db, current_user["id"], filename, file_path, retry_job_id)
        logger.info(
            "resume_upload.job.created job_id=%s size=%s extension=%s total_ms=%.2f",
            job.id,
            len(file_content),
            file_extension,
            (perf_counter() - request_started_at) * 1000,
        )
        background_tasks.add_task(process_resume_upload_job, job.id, job.resume_id)

        return ResumeUploadJobCreated(
            job_id=job.id,
            status=job.status,
        )

    except HTTPException:
        if file_path:
            await asyncio.to_thread(file_service.delete_file, file_path)
        raise
    except ServiceError as e:
        if file_path:
            await asyncio.to_thread(file_service.delete_file, file_path)
        logger.warning(
            "resume_upload.failed",
            extra={
                "extension": file_extension,
                "stage": stage,
                "error_type": type(e).__name__,
                "total_ms": round((perf_counter() - request_started_at) * 1000, 2),
            },
        )
        _raise_service_http_error(e)
    except Exception as e:
        if file_path:
            await asyncio.to_thread(file_service.delete_file, file_path)
        logger.error(
            "resume_upload.failed",
            extra={
                "extension": file_extension,
                "stage": stage,
                "error_type": type(e).__name__,
                "total_ms": round((perf_counter() - request_started_at) * 1000, 2),
            },
        )

        # 根据错误类型返回不同的错误信息
        if "数据库" in str(e) or "database" in str(e).lower():
            detail = "数据库保存失败，请稍后重试"
        elif "解析" in str(e) or "parsing" in str(e).lower():
            detail = "简历解析失败，请检查文件格式"
        else:
            detail = "简历处理失败，请稍后重试"

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=detail
        )


@router.get("/resume-jobs/{job_id}", response_model=ResumeUploadJobStatus)
def get_resume_upload_job(
    job_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于查询当前用户的一次简历上传解析任务状态。"""
    job = (
        db.query(ResumeUploadJob)
        .filter(
            ResumeUploadJob.id == job_id,
            ResumeUploadJob.user_id == current_user["id"],
        )
        .first()
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Upload job not found",
        )
    return _build_upload_job_status(job)


@router.post("/jd-ocr", response_model=JDOcrResponse)
async def upload_jd_image_for_ocr(
    file: UploadFile = File(...),
    current_user: dict = Depends(require_active_subscription),
    db: Session = Depends(get_db),
):
    """用于接收 JD 图片并调用视觉模型识别文字。"""
    await run_db(db, limit, db, "ocr", current_user["id"], 10, 60)
    _validate_jd_image(file)

    image_bytes = await file.read(settings.JD_OCR_MAX_FILE_SIZE + 1)
    if not image_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded image is empty.",
        )
    if len(image_bytes) > settings.JD_OCR_MAX_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="JD image is too large.",
        )

    try:
        ocr_service = JDOcrService()
        text = await ocr_service.extract_text_from_image(
            image_bytes=image_bytes,
            mime_type=(file.content_type or "image/png").lower(),
        )
    except Exception as exc:
        if _is_jd_ocr_provider_rejection(exc):
            logger.warning("JD OCR provider rejected all configured vision models")
        else:
            logger.error("JD OCR failed")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=_format_jd_ocr_error(exc),
        )

    return JDOcrResponse(text=text)
