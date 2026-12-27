"""用于提供简历导出和下载入口。"""

import os
import re
from pathlib import Path
from typing import Any, Dict, cast

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.entrypoints.http.deps import get_current_user
from app.infra.database import get_db
from app.infra.security import verify_download_token
from app.schemas.export import ExportRequest, ExportResponse
from app.services.auth.account_deletion import locked_account
from app.services.domain import ResumeService
from app.services.processing import ExportService

router = APIRouter()


@router.post("/{resume_id}/export", response_model=ExportResponse)
async def export_resume(
    resume_id: int,
    export_request: ExportRequest,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用于把指定简历导出成目标格式文件。"""

    # Prevent in-flight exports from recreating files after deletion.
    locked_account(db, current_user["id"])
    # 验证简历权限
    resume_service = ResumeService(db)
    resume = resume_service.get_by_id(resume_id)

    if not resume:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found"
        )

    if resume.owner_id != current_user["id"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Not enough permissions"
        )

    try:
        export_service = ExportService(locale=export_request.locale)

        resume_data: Dict[str, Any] = cast(
            Dict[str, Any], resume.content if resume.content is not None else {}
        )
        template_name: str = export_request.template or "default"
        layout_config: Dict[str, Any] | None = export_request.layout_config
        if layout_config is None and resume.layout_config is not None:
            layout_config = cast(Dict[str, Any], resume.layout_config)

        artifact = await export_service.export_resume_artifact(
            resume_content=resume_data,
            export_format=export_request.format,
            template=template_name,
            layout_config=layout_config,
            user_id=current_user["id"],
        )

        return ExportResponse.model_validate(
            {
                "download_url": artifact.download_url,
                "filename": artifact.filename,
                "format": artifact.format,
            }
        )

    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid export format or content",
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to export resume",
        )


@router.get("/download/{filename}")
async def download_file(
    filename: str,
    expires: int = Query(...),
    user_id: int = Query(...),
    signature: str = Query(..., min_length=64, max_length=64),
):
    """用于校验签名后返回导出的文件内容。"""

    if not verify_download_token(
        filename=filename,
        user_id=user_id,
        expires=expires,
        signature=signature,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid download token"
        )

    export_service = ExportService()
    root = Path(export_service.export_dir) / str(user_id)
    filepath = root / filename
    if re.fullmatch(r"[a-f0-9]{32}\.(pdf|docx|html)", filename):
        directory = root / filepath.stem
        files = [] if directory.is_symlink() else list(directory.glob(f"*{filepath.suffix}"))
        if len(files) != 1:
            raise HTTPException(404, "File not found")
        filepath = files[0]

    if root.is_symlink() or filepath.is_symlink() or not filepath.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="File not found"
        )

    # 获取文件扩展名来设置media_type
    file_extension = os.path.splitext(filename)[1].lower()
    media_type_map = {
        ".pdf": "application/pdf",
        ".docx": (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        ".html": "text/html",
    }

    media_type = media_type_map.get(file_extension, "application/octet-stream")

    return FileResponse(path=filepath, media_type=media_type, filename=filepath.name,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
