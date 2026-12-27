"""Bilingual edit proposals through the same tool registry as the agent."""
from copy import deepcopy

import pytest

from app.tools.resume.registry import execute_resume_tool_call


# Each case specifies an original, an attempted rewrite and the expected decision.
CASES = [
    ("Reduced weekly reporting time from 6 hours to 2 hours by automating support reports with SQL.",
     "Cut weekly support reporting time from 6 hours to 2 hours by automating reports with SQL.", "no_gain"),
    ("调查复购行为", "分析复购行为", "no_gain"),
    ("Investigated repeat purchases.", "Analyzed repeat purchases.", "no_gain"),
    ("Built a dashboard", "Built a dashboard.", "no_gain"),
    ("Built a dashboard.", "Built a dashboard", "no_gain"),
    ("提升效率30%", "效率下降30%", "unsupported"),
    ("Worked for 6 hours", "Worked for 6 minutes", "numbers"),
    ("耗时5小时", "耗时5分钟", "numbers"),
    ("每周节约2小时", "每周节约2天", "numbers"),
    ("覆盖12家门店", "覆盖12家门店，复购率提高30%", "numbers"),
    ("Reduced cycle time from 6 hours to 2 hours.", "Cut cycle time from 2 hours to 6 hours.", "numbers"),
    ("自动生成日报，节省2小时", "节省2小时，自动生成日报", "accept"),
    ("用 Excel 整理库存数据", "用 Excel 建立库存台账并优化盘点流程", "unsupported"),
    ("参与系统开发。", "积极参与系统开发工作。", "no_gain"),
    ("负责客户支持", "主要负责客户支持工作。", "no_gain"),
    ("处理采购订单", "高效处理采购订单。", "no_gain"),
    ("整理面试记录", "认真整理面试记录", "no_gain"),
    ("审核合同", "审核合同！", "no_gain"),
    ("Managed invoices.", "Successfully managed invoices.", "no_gain"),
    ("Supported new clients", "Actively supported new clients.", "no_gain"),
    ("Built an API.", "Built an API!", "no_gain"),
    ("Used SQL", "used   SQL.", "no_gain"),
    ("Maintained a dashboard", "Effectively maintained a dashboard", "no_gain"),
    ("Analyzed repeat purchases.", "Analyzed repeat purchases and translated findings into retention recommendations.", "unsupported"),
    ("研究复购行为", "研究复购行为并提出留存建议", "unsupported"),
    ("分析客户行为", "通过 A/B 测试分析客户行为", "unsupported"),
    ("Analyzed orders", "Increased retention by 25%", "unsupported"),
    ("参与校内志愿活动", "主导校内志愿活动", "unsupported"),
    ("Built APIs", "Built APIs with Kubernetes", "unsupported"),
    ("覆盖12家门店", "覆盖12万家门店", "numbers"),
    ("Reduced time from 6 to 2 hours", "Reduced time to 2 hours", "numbers"),
    ("降低成本15%", "降低成本15万元", "numbers"),
    ("Served 80 users", "Served 800 users", "numbers"),
    ("用 Python 自动化周报，每周节省4小时", "每周节省4小时，通过 Python 自动化周报", "accept"),
    ("Built dashboards, cutting time from 6 to 2 hours.", "Cut reporting time from 6 to 2 hours with dashboards.", "accept"),
    ("参与课程项目，使用 SQL 分析订单", "使用 SQL 分析课程项目中的订单", "accept"),
    ("Worked with designers to review feedback.", "Reviewed feedback with designers.", "accept"),
    ("负责每个月的库存记录核对工作", "每月核对库存记录", "accept"),
    ("Coordinated 1,200 shipments.", "Coordinated delivery of 1200 shipments.", "accept"),
]


def propose(before, after, message="Improve this for the role", feedback="",
            target=("work_experience", "w", "b"), reason="Lead with the evidence most relevant to the role."):
    """JD, assistant text and another employer are deliberately untrusted."""
    resume = {"job_application": {"jd_text": after}, "work_experience": [
        {"id": "w", "highlights": [{"id": "b", "text": before}]},
        {"id": "other", "highlights": [{"id": "x", "text": after}]},
    ]}
    original = deepcopy(resume)
    output = execute_resume_tool_call(
        tool_name="update_bullet",
        raw_arguments={"section": "work_experience", "item_id": "w", "bullet_id": "b",
                       "text": after, "reason": reason},
        context={"resume_content": resume, "user_message": message, "edit_feedback": feedback, "feedback_target": target,
                 "conversation_history": [{"role": "assistant", "content": after}], "locale": "en"},
    )["result"]
    if not output["success"]:
        assert resume == original
        return output["error"]["type"]
    assert resume["work_experience"][0]["highlights"][0]["text"] == after
    assert output["diff_items"][0]["reason"] == reason
    return "accept"


@pytest.mark.parametrize(("before", "after", "decision"), CASES)
def test_review_edits(before, after, decision):
    """Exercise unsupported claims, cosmetic edits and worthwhile rewrites."""
    assert propose(before, after) == decision


def test_user_evidence_is_distinct_from_denial_or_a_question():
    """Only affirmative facts should justify the additional claim."""
    edit = "Analyzed purchases and proposed retention recommendations."
    assert propose("Analyzed purchases", edit, feedback="I proposed retention recommendations.") == "accept"
    assert propose("Analyzed purchases", edit, "I made no recommendations.") == "unsupported"
    assert propose("Analyzed purchases", edit, "Did I make recommendations?") == "unsupported"
    assert propose("Analyzed purchases", edit, "Q: Did you make recommendations?\nA: No.") == "unsupported"
    assert propose("分析订单", "分析12家门店的订单", "确实覆盖了12家门店") == "accept"

def test_feedback_scope_and_explicit_corrections():
    """A user may correct a metric but cannot supply unrelated evidence by accident."""
    assert propose("Served 12 stores", "Served 14 stores", "Correct 12 to 14 stores") == "accept"
    assert propose("Managed orders", "Managed 14 orders", feedback="14 orders",
                   target=("work_experience", "other", "b")) == "unsupported"
    assert propose("Built APIs", "Built APIs.", "Fix punctuation") == "accept"
    assert propose("分析订单", "使用 SQL 分析订单", "Q: 你用 SQL 吗？\nA: 跳过") == "unsupported"
    assert propose("分析订单", "使用 SQL 分析订单", "Q: 使用什么工具？\nA: SQL") == "accept"


def test_result_first_explanation_matches_actual_change():
    """Catch an observed mismatch between the approval text and reason."""
    before = "使用 Excel 整理库存数据，盘点时间从每周5小时降至2小时。"
    after = "使用 Excel 整理库存数据，将每周盘点时间从 5 小时降至 2 小时。"
    assert propose(before, after, reason="把量化结果前置") == "misleading_reason"
    assert propose(before, "每周盘点时间从5小时降至2小时，使用 Excel 整理库存数据。",
                   reason="把量化结果前置") == "accept"


@pytest.mark.parametrize("extra", [
    "for the team", "for senior leadership", "for stakeholders", "for customers",
    "for the sales team", "to help managers correct stock levels",
])
def test_unverified_audience_and_purpose(extra):
    """Do not invent users or downstream actions in the feedback rewrite."""
    assert propose("Built a dashboard", f"Built a dashboard {extra}.") == "unsupported"


def test_audience_must_be_grounded_and_match_the_current_edit():
    """An audience can come from the source or affirmative feedback, never a denial."""
    edit = "Built a dashboard for the team."
    assert propose("Built a dashboard", edit, feedback="The dashboard was for the team.") == "accept"
    assert propose("Built a dashboard", edit, feedback='Remove “for the team” because no audience was specified.') == "unsupported"
    assert propose("Built a dashboard", edit, feedback="Remove 'for the team'.") == "unsupported"
    assert propose("Built a dashboard for customers", edit) == "unsupported"
    assert propose("为团队制作了报表", "制作了供团队使用的报表") == "accept"
    assert propose("制作报表", "为团队制作报表") == "unsupported"
    assert propose("制作报表", "为管理层制作报表") == "unsupported"


def test_separate_actions_do_not_establish_shared_impact():
    """Two separate actions should not automatically share credit for a change."""
    source = "Built a dashboard and automated reports. Reporting time fell from 6 hours to 2 hours."
    inferred = "Reporting time fell from 6 hours to 2 hours after building a dashboard and automating reports."
    assert propose(source, inferred) == "unsupported"
    assert propose(source, inferred, "Keep both technologies.") == "unsupported"
    assert propose(source, "Reporting time fell from 6 hours to 2 hours. Built a dashboard and automated reports.") == "accept"
    assert propose(source, inferred, "Both actions together cut reporting time.") == "accept"
    assert propose("Flagged discrepancies for store managers.",
                   "Flagged discrepancies to help store managers correct stock levels.") == "unsupported"


def test_preserve_meaningful_reordering_but_skip_mid_sentence_synonyms():
    """Reproduce the applicant's unchanged collaboration and analysis scope."""
    source = "Partnered with product managers to investigate repeat purchases using cohort analysis."
    assert propose(source, source.replace("investigate", "analyze")) == "no_gain"
    assert propose(source, "Analyzed repeat purchases using cohort analysis, partnering with product managers.") == "accept"
    assert propose("与产品经理研究复购", "与产品经理分析复购") == "no_gain"


def test_metric_position_uses_first_clause_of_each_original_bullet():
    """Give the model a location check, keeping scope counts distinct from outcomes."""
    from app.agents.resume.agent import ResumeAgent

    intro = "Built a Tableau dashboard and automated a recurring report with Python."
    result = "Reporting time fell from 6 hours to 2 hours per week."
    bullets = [{"id": "late", "text": f"{intro} {result}"},
               {"id": "early", "text": f"{result} {intro}"},
               {"id": "scope", "text": "Used SQL for 12 stores."},
               {"id": "mixed", "text": "覆盖12家门店，盘点耗时从5小时降至2小时。"}]
    agent = ResumeAgent().definition
    context = agent.prompt_context_builder({"resume_content": {
        "work_experience": [{"id": "job", "highlights": bullets}]}})
    prompt = agent.prompt_spec.render(**context)
    assert "job/late：量化变化未前置" in prompt
    assert "job/mixed：量化变化未前置" in prompt
    assert "job/early：量化变化未前置" not in prompt
    assert "job/scope：量化变化" not in prompt


def test_reject_internal_process_as_the_applicant_reason():
    """Review explanations must describe the edit itself, including on retry."""
    original = "Automated reporting. Time fell from 6 hours to 2 hours."
    revised = "Time fell from 6 hours to 2 hours. Automated reporting."
    assert propose(original, revised, reason="The tool flagged the original wording.") == "internal_reason"
    assert propose(original, revised, reason="Show the reduction in reporting time first.") == "accept"
