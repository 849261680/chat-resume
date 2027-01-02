"""用于覆盖 Resume Tool Catalog 公开执行接口的回归测试。"""

import sys
import unittest
from pathlib import Path
from typing import Any, cast

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.tools.resume.registry import execute_prepared_resume_tool_call  # noqa: E402


class ResumeToolCatalogTests(unittest.TestCase):
    def test_execute_wraps_success_result(self):
        """用于验证executewrapssuccess结果。"""
        resume = {
            "projects": [{"id": "proj_1", "name": "Chat Resume", "overview": "旧简介"}]
        }

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="update_overview",
            tool_input={
                "section": "projects",
                "item_id": "proj_1",
                "overview": "新简介",
            },
            context={"resume_content": resume, "allowed_sections": {"projects"}},
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual(result["tool_name"], "优化简介")
        self.assertEqual(resume["projects"][0]["overview"], "新简介")


    def test_execute_rejects_internal_is_current_field(self):
        """用于验证条目字段工具不允许模型直接修改内部派生字段。"""
        resume = {
            "work_experience": [
                {
                    "id": "work_1",
                    "company": "示例公司",
                    "duration": "2025.08-至今",
                    "is_current": False,
                }
            ]
        }

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="update_item_fields",
            tool_input={
                "section": "work_experience",
                "item_id": "work_1",
                "fields": {"is_current": True},
            },
            context={"resume_content": resume, "allowed_sections": {"work_experience"}},
        ))

        self.assertFalse(result["result"]["success"])
        self.assertIn("is_current", result["result"]["message"])
        self.assertFalse(resume["work_experience"][0]["is_current"])

    def test_execute_returns_structured_hidden_section_error(self):
        """用于验证executereturnsstructuredhiddensection错误。"""

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="add_bullet",
            tool_input={
                "section": "projects",
                "item_id": "proj_1",
                "text": "新增成果",
            },
            context={
                "resume_content": {"projects": []},
                "allowed_sections": {"skills"},
            },
        ))

        self.assertFalse(result["result"]["success"])
        self.assertEqual(result["result"]["error"]["type"], "hidden_section")
        self.assertFalse(result["result"]["error"]["recoverable"])

    def test_show_section_can_show_hidden_section(self):
        """用于验证show_section打开关闭的板块开关，不改动内容。"""
        skills_data = [{"id": "skill_1", "category": "AI", "items": ["Agent"]}]
        resume: dict[str, Any] = {
            "projects": [],
            "skills": skills_data,
            "_visible_modules": ["projects"],
        }

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="show_section",
            tool_input={
                "section": "skills",
                "reason": "恢复技能板块",
            },
            context={"resume_content": resume, "allowed_sections": {"projects"}},
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual(result["result"]["updated_section"], "skills")
        self.assertIn("skills", resume["_visible_modules"])
        self.assertEqual(resume["skills"], skills_data)

    def test_add_resume_item_creates_visible_empty_education_section(self):
        """用于验证从零创建简历时可新增可见教育条目。"""
        resume: dict[str, Any] = {"summary": {"text": ""}}

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="add_resume_item",
            tool_input={
                "section": "education",
                "item_id": "edu_1",
                "fields": {"school": "东北大学", "major": "信息安全", "degree": "本科"},
                "reason": "用户补充教育经历",
            },
            context={
                "resume_content": resume,
                "allowed_sections": {"education", "summary"},
            },
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual(resume["education"][0]["id"], "edu_1")
        self.assertEqual(resume["education"][0]["school"], "东北大学")

    def test_remove_resume_item_deletes_project_item(self):
        """用于验证删除条目工具可以删除整段项目经历。"""
        resume: dict[str, Any] = {
            "projects": [
                {"id": "proj_1", "name": "Chat Resume"},
                {"id": "proj_2", "name": "Other"},
            ]
        }

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="remove_resume_item",
            tool_input={
                "section": "projects",
                "item_id": "proj_1",
                "reason": "用户要求删除该项目",
            },
            context={"resume_content": resume, "allowed_sections": {"projects"}},
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual([item["id"] for item in resume["projects"]], ["proj_2"])
        self.assertIn("Chat Resume", result["result"]["diff_summary"])

    def test_remove_resume_item_respects_hidden_section_guard(self):
        """用于验证删除整条经历也受隐藏板块保护。"""
        resume: dict[str, Any] = {"projects": [{"id": "proj_1", "name": "Chat Resume"}]}

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="remove_resume_item",
            tool_input={
                "section": "projects",
                "item_id": "proj_1",
                "reason": "用户要求删除该项目",
            },
            context={"resume_content": resume, "allowed_sections": {"skills"}},
        ))

        self.assertFalse(result["result"]["success"])
        self.assertEqual(result["result"]["error"]["type"], "hidden_section")
        self.assertEqual(len(resume["projects"]), 1)

    def test_update_skills_can_create_new_category(self):
        """用于验证技能工具能新增技能分类，避免技能板块只能改不能增。"""
        resume: dict[str, Any] = {"skills": []}

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="update_skills",
            tool_input={
                "category_id": "skill_ai",
                "category": "AI Agent",
                "items": ["OpenAI Agents SDK", "RAG"],
                "mode": "replace",
                "reason": "用户补充 Agent 技能",
            },
            context={"resume_content": resume, "allowed_sections": {"skills"}},
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual(resume["skills"][0]["id"], "skill_ai")
        self.assertEqual(resume["skills"][0]["category"], "AI Agent")

    def test_update_skills_can_remove_category(self):
        """用于验证技能工具能删除整个技能分类。"""
        resume: dict[str, Any] = {
            "skills": [
                {"id": "skill_ai", "category": "AI", "items": ["Agent"]},
                {"id": "skill_web", "category": "Web", "items": ["React"]},
            ]
        }

        result = cast(dict[str, Any], execute_prepared_resume_tool_call(
            tool_name="update_skills",
            tool_input={
                "category_id": "skill_ai",
                "mode": "remove",
                "reason": "用户要求删除该技能分类",
            },
            context={"resume_content": resume, "allowed_sections": {"skills"}},
        ))

        self.assertTrue(result["result"]["success"])
        self.assertEqual([item["id"] for item in resume["skills"]], ["skill_web"])


def test_resume_update_skills_schema_uses_provider_safe_field_name():
    """update_skills 不应暴露 items 作为参数名，避免 provider 误判 schema。"""
    from app.tools.resume.registry import RESUME_TOOLS_SCHEMA

    schema = next(
        item
        for item in RESUME_TOOLS_SCHEMA
        if item.get("function", {}).get("name") == "update_skills"
    )
    parameters = schema["function"]["parameters"]
    properties = parameters["properties"]

    assert "skills" in properties
    assert "items" not in properties
    assert "skills" in parameters["required"]
