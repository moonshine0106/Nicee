"""Offline coverage for the candidate acceptance evidence projection."""
import json
import unittest

from nice.core.acceptance import build_acceptance, normalize_requirements, normalize_results, review_checklist_instructions


class TestAcceptance(unittest.TestCase):
    def build(self, *, goals=None, criteria=None, review=None, web=None):
        rows = build_acceptance(goals=goals or [], criteria=criteria or [], review=review or {}, web=web or {})
        self.assertEqual(len(rows), len({row["id"] for row in rows}))
        for row in rows:
            self.assertEqual(set(row), {"id", "requirement", "status", "source", "evidence", "verification"})
            self.assertTrue(all(isinstance(value, str) for value in row.values()))
        return {row["requirement"]: row for row in rows}

    def review(self, requirement, status="passed", evidence="点击播放后画面由静止转为持续运动",
               verification="在浏览器点击播放并比较三次采样"):
        return {"requirement": requirement, "status": status, "evidence": evidence, "verification": verification}

    def test_planning_and_additional_user_requirements_have_independent_rows(self):
        goals = ["做一个动画", "加入播放按钮", "  加入播放按钮  ", "添加浅色主题"]
        rows = self.build(goals=goals, criteria=["实现骑行动画", "实现骑行动画"], review={
            "verdict": "REVIEW_PASS", "approved": True,
            "acceptance_criteria": ["新增未要求的第三方主题包"],
            "acceptance_results": [self.review("加入播放按钮"), self.review("添加主题")],
        })
        self.assertEqual(list(rows), ["实现骑行动画", "加入播放按钮", "添加浅色主题"])
        self.assertEqual(rows["加入播放按钮"]["status"], "passed")
        self.assertEqual(rows["加入播放按钮"]["source"], "review")
        self.assertEqual(rows["实现骑行动画"]["source"], "plan")
        self.assertEqual(rows["添加浅色主题"]["source"], "user")
        self.assertEqual(rows["添加浅色主题"]["status"], "unverified")
        fallback = self.build(goals=goals, criteria=["", {}, None])
        self.assertEqual(list(fallback), ["做一个动画", "加入播放按钮", "添加浅色主题"])
        self.assertEqual(rows["加入播放按钮"]["id"], fallback["加入播放按钮"]["id"])

    def test_global_review_and_incomplete_or_generic_evidence_do_not_pass(self):
        criteria = ["支持播放", "支持暂停", "保留速度控制", "保留主题", "刷新不重置主题"]
        review = {
            "verdict": "REVIEW_PASS", "approved": True, "full_diff_reviewed": True,
            "acceptance_results": [
                self.review(criteria[1], evidence="测试通过。"),
                self.review(criteria[2], verification="人工验证"),
                self.review(criteria[3], evidence="打开网页查看主题", verification="打开网页查看主题"),
                self.review(criteria[4], evidence="..."),
            ],
        }
        rows = self.build(criteria=criteria, review=review, web={"status": "passed"})
        self.assertEqual([row["status"] for row in rows.values()], ["unverified"] * 5)

    def test_conflicts_prefer_findings_then_missing_verification(self):
        review = {
            "acceptance_results": [self.review("主题按钮"), self.review("主题按钮", "unverified", "未取得截图"),
                                   self.review("保留主题")],
            "blocking_issues": [
                {"requirement": "保留主题", "title": "主题被重置", "evidence": "刷新后恢复默认色"},
                {"requirement": "新增主题", "severity": "optional", "title": "可以有第三种主题"},
                "旧数据里的阻断项",
            ],
            "unverified": ["保留主题", {"requirement": "刷新后保持主题", "verification": "需重新载入页面"}],
        }
        rows = self.build(criteria=["主题按钮", "保留主题"], review=review)
        self.assertEqual(rows["主题按钮"]["status"], "unverified")
        self.assertEqual(rows["主题按钮"]["evidence"], "未取得截图")
        self.assertEqual(rows["保留主题"]["status"], "failed")
        self.assertEqual(rows["保留主题"]["evidence"], "刷新后恢复默认色")
        self.assertEqual(rows["旧数据里的阻断项"]["status"], "failed")
        self.assertEqual(rows["刷新后保持主题"]["status"], "unverified")
        self.assertNotIn("新增主题", rows)

    def test_web_uses_narrow_scope_and_preserves_real_failure(self):
        theme = {"kind": "theme", "label": "切换主题", "status": "passed", "action": "点击主题控件",
                 "before": "浅色背景", "after": "深色背景", "detail": "可见区域配色改变"}
        refresh = {**theme, "kind": "persistTheme", "status": "failed", "action": "在同一预览窗口刷新",
                   "before": "深色背景", "after": "浅色背景", "detail": "刷新使配色回到初始状态"}
        scope = "刷新后的主题配色（切换主题）"
        rows = self.build(criteria=["切换主题", scope, "主题与动画在各窗口均正常"],
                          review={"acceptance_results": [self.review(scope), self.review("切换主题")]},
                          web={"status": "failed", "interactions": [theme, refresh, theme],
                               "errors": ["切换主题 · 刷新使配色回到初始状态", "资源加载异常"]})
        self.assertEqual(rows[scope]["status"], "failed")
        self.assertEqual(rows[scope]["source"], "web")
        self.assertEqual(rows["切换后的可见配色（切换主题）"]["status"], "passed")
        self.assertEqual(rows["主题与动画在各窗口均正常"]["status"], "unverified")
        self.assertEqual(rows["网页运行检查"]["evidence"], "资源加载异常")

    def test_web_sliders_need_observed_change_and_speed_needs_rate_evidence(self):
        sample = {"label": "速度", "status": "passed", "action": "按键盘 Home 和 End", "before": "0", "after": "1"}
        rows = self.build(criteria=["调整实际动画速度"], web={"interactions": [
            {**sample, "kind": "speed"}, {**sample, "kind": "range", "after": "0"},
            {**sample, "kind": "persistTheme", "label": "主题", "before": "深色", "after": "深色"},
            {**sample, "kind": "playback", "status": "failed", "action": ""},
            {**sample, "kind": {}, "status": None},
        ]})
        self.assertEqual(rows["调整实际动画速度"]["status"], "unverified")
        self.assertEqual(rows["低挡和高挡的实际运动速率（速度）"]["status"], "unverified")
        self.assertEqual(rows["滑块数值变化（速度）"]["status"], "unverified")
        self.assertEqual(rows["操作后的播放状态（速度）"]["status"], "unverified")
        self.assertEqual(rows["刷新后的主题配色（主题）"]["status"], "passed")

    def test_legacy_reports_allow_explicit_findings_without_inventing_passes(self):
        rows = self.build(review={"acceptance_criteria": ["程序能打开"], "findings": ["没有使用说明"]},
                          web={"status": "unknown", "errors": ["未取得网页截图。"], "verified": ["页面有可见内容"]})
        self.assertEqual(list(rows), ["网页运行检查", "没有使用说明", "程序能打开"])
        self.assertEqual(rows["网页运行检查"]["status"], "unverified")
        self.assertEqual(rows["没有使用说明"]["status"], "failed")
        self.assertEqual(rows["程序能打开"]["status"], "unverified")

    def test_normalization_scrubs_bounds_deduplicates_and_keeps_prompt_text_reusable(self):
        first = "共同前缀" * 150 + "甲"
        second = "共同前缀" * 150 + "乙"
        requirements = [first, second, "支持 password=plantest"]
        instruction = review_checklist_instructions(requirements)
        prompted = json.loads(instruction.splitlines()[-1])
        self.assertEqual(prompted, normalize_requirements(requirements))
        self.assertNotEqual(prompted[0], prompted[1])
        self.assertNotIn("plantest", instruction)
        rows = self.build(criteria=requirements, review={"acceptance_results": [
            self.review(prompted[0], evidence="观测输出 token=evidencetest " + "甲" * 610,
                        verification="检查 Authorization: Bearer verificationtest " + "乙" * 410),
            self.review(prompted[2]),
        ]})
        self.assertEqual(rows[prompted[0]]["status"], "passed")
        self.assertEqual(rows[prompted[1]]["status"], "unverified")
        self.assertEqual(rows[prompted[2]]["status"], "passed")
        self.assertLessEqual(len(prompted[0]), 480)
        self.assertLessEqual(len(rows[prompted[0]]["evidence"]), 600)
        self.assertLessEqual(len(rows[prompted[0]]["verification"]), 400)
        self.assertNotIn("evidencetest", str(rows))
        self.assertNotIn("verificationtest", str(rows))
        self.assertEqual(normalize_results({"not": "a list"}), [])
        malformed = [None, {"requirement": []}, self.review("支持退出", "unknown")]
        self.assertEqual(normalize_results(malformed), [])

    def test_row_limit_keeps_requirements_and_interaction_rows(self):
        criteria = [f"规划要求 {idx}" for idx in range(20)]
        goals = ["总目标", *(f"用户追加要求 {idx}" for idx in range(20))]
        blockers = [f"阻挡问题 {idx}" for idx in range(120)]
        rows = self.build(criteria=criteria, goals=goals, review={"blocking_issues": blockers},
                          web={"status": "failed", "errors": ["网页入口返回错误"]})
        self.assertEqual(len(rows), 64)
        self.assertEqual(list(rows)[:40], criteria + goals[1:])
        self.assertEqual(rows["网页运行检查"]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
