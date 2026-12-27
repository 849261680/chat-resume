"""
文件管理服务模块

负责处理文件上传、存储、下载等文件操作相关的功能。
包括文件验证、格式转换和存储管理。
"""

import os
import unicodedata
import uuid
from dataclasses import dataclass

import pdfplumber
from docx import Document
from docx.document import Document as WordDocument
from docx.table import Table, _Cell

from app.infra.config import settings
from app.services.errors import ServicePayloadTooLargeError, ServiceValidationError


# 仅将 PDF 中的康熙部首映射回普通汉字，保留编号、单位等其他符号。
_PDF_RADICALS = {
    code: unicodedata.normalize("NFKC", chr(code)) for code in range(0x2F00, 0x2FD6)
}


@dataclass(frozen=True)
class UploadedFileContent:
    """Framework-neutral uploaded file payload."""

    filename: str
    content: bytes
    content_type: str | None = None


def _word_text(container: WordDocument | _Cell) -> str:
    """Read paragraphs and nested tables in document order."""
    parts = []
    for block in container.iter_inner_content():
        parts.append(_table_text(block) if isinstance(block, Table) else block.text)
    return "\n".join(part for part in parts if part.strip())


def _table_text(table: Table) -> str:
    """Merged cells may appear multiple times in the Word layout grid."""
    cells = {cell._tc: cell for row in table.rows for cell in row.cells}
    return "\n".join(_word_text(cell) for cell in cells.values())


class FileService:
    def __init__(self):
        """用于初始化当前对象。"""
        self.upload_dir = settings.UPLOAD_DIR
        os.makedirs(self.upload_dir, exist_ok=True)

    async def save_uploaded_file(self, file: UploadedFileContent) -> str:
        """保存上传的文件并返回文件路径"""
        if len(file.content) > settings.MAX_FILE_SIZE:
            raise ServicePayloadTooLargeError("File too large")

        # 生成唯一文件名
        file_extension = os.path.splitext(file.filename)[1].lower()
        unique_filename = f"{uuid.uuid4()}{file_extension}"
        file_path = os.path.join(self.upload_dir, unique_filename)

        # 保存文件
        with open(file_path, "wb") as f:
            f.write(file.content)

        return file_path

    def extract_text_from_pdf(self, file_path: str) -> str:
        """从PDF提取文本"""
        try:
            text = ""
            with pdfplumber.open(file_path) as pdf:
                for page in pdf.pages:
                    page_text = page.extract_text()
                    if page_text:
                        text += page_text.translate(_PDF_RADICALS) + "\n"
            return text.strip()
        except Exception as e:
            raise ServiceValidationError(
                f"Failed to extract text from PDF: {str(e)}"
            ) from e

    def extract_text_from_docx(self, file_path: str) -> str:
        """从Word文档提取文本"""
        try:
            doc = Document(file_path)
            return _word_text(doc).strip()
        except Exception as e:
            raise ServiceValidationError(
                f"Failed to extract text from DOCX: {str(e)}"
            ) from e

    def extract_text_from_txt(self, file_path: str) -> str:
        """从文本文件提取文本"""
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except UnicodeDecodeError:
            # 尝试其他编码
            try:
                with open(file_path, "r", encoding="gbk") as f:
                    return f.read().strip()
            except Exception as e:
                raise ServiceValidationError(
                    f"Failed to read text file: {str(e)}"
                ) from e
        except Exception as e:
            raise ServiceValidationError(f"Failed to read text file: {str(e)}") from e

    def extract_text_from_file(self, file_path: str, filename: str) -> str:
        """根据文件类型提取文本"""
        file_extension = os.path.splitext(filename)[1].lower()

        if file_extension == ".pdf":
            return self.extract_text_from_pdf(file_path)
        elif file_extension == ".docx":
            return self.extract_text_from_docx(file_path)
        elif file_extension in [".txt", ".text"]:
            return self.extract_text_from_txt(file_path)
        else:
            raise ServiceValidationError(f"Unsupported file format: {file_extension}")

    def delete_file(self, file_path: str) -> bool:
        """删除文件"""
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
                return True
            return False
        except Exception:
            return False
