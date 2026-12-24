"""检查 PDF 提取结果可以按普通汉字搜索。"""

from unittest.mock import Mock, patch

from app.services.domain.file_service import FileService


def test_pdf_radicals_are_searchable_without_changing_other_symbols():
    """浏览器导出的 PDF 会把部分汉字编码成康熙部首。"""
    with patch("pdfplumber.open") as pdf:
        page = Mock()
        pdf.return_value.__enter__.return_value.pages = [page]
        page.extract_text.return_value = "个⼈简介：⽉桥科技，⾃动化报表 ①"
        assert FileService().extract_text_from_pdf("sample.pdf") == "个人简介：月桥科技，自动化报表 ①"
