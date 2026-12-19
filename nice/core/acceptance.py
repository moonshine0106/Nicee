"""Project per-requirement evidence for a single candidate revision."""
from __future__ import annotations

import hashlib
import json
import re
from unicodedata import normalize

from nice.core.scrubbing import scrub_secret_text


_MAX_REQUIREMENTS = 20
_MAX_ROWS = 64
_MAX_INPUT_ITEMS = 192
_STATUS_PRIORITY = {"passed": 0, "unverified": 1, "failed": 2}
_SOURCE_PRIORITY = {"user": 0, "plan": 1, "review": 2, "web": 3}
_INTERACTION_SCOPE = {
    "speed": "低挡和高挡的实际运动速率",
    "playback": "操作后的播放状态",
    "theme": "切换后的可见配色",
    "persistTheme": "刷新后的主题配色",
    "range": "滑块数值变化",
}
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")
_UNSPECIFIC = {
    "-", "n/a", "na", "none", "unknown", "ok", "pass", "passed", "success", "verified",
    "done", "true", "test passed", "tests passed", "all tests passed", "screenshot", "log",
    "manual verification", "see screenshot", "see log", "see test results", "review pass",
    "[redacted]", "无", "不适用", "未知", "通过", "已通过", "符合", "符合要求", "满足要求",
    "正常", "成功", "已完成", "已核对", "已验证", "已检查", "测试通过", "验证通过", "检查通过",
    "测试全部通过", "所有测试通过", "已测试", "测试", "验证", "人工验证", "检查", "截图", "日志",
    "见截图", "见日志", "见测试结果", "验收通过", "测试成功", "未发现问题", "未发现异常", "运行正常",
}


def _items(raw: object) -> list:
    return raw[:_MAX_INPUT_ITEMS] if isinstance(raw, list) else []


def _text(raw: object, limit: int | None = None) -> str:
    if not isinstance(raw, str):
        return ""
    text = normalize("NFC", _CONTROL.sub("", raw))
    return scrub_secret_text(" ".join(text.split()), max_len=limit)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _requirement(raw: object) -> str:
    text = _text(raw)
    if len(text) <= 480:
        return text
    # Keep long requirements distinguishable when they share a displayed prefix.
    return f"{text[:458]}… [{_digest(text)}]"


def requirement_id(text: str) -> str:
    return f"acceptance-{_digest(text)}"


def normalize_requirements(raw: object, limit: int = _MAX_REQUIREMENTS) -> list[str]:
    """Return bounded, deduplicated requirement text for a prompt or checklist."""
    requirements = dict.fromkeys(_requirement(item) for item in _items(raw))
    requirements.pop("", None)
    return list(requirements)[:limit]


def _specific(text: str) -> bool:
    words = text.casefold().strip(" .。!！?？:：•·、，,…")
    return bool(words) and words not in _UNSPECIFIC


def _result(requirement: str, status: str, evidence: str = "", verification: str = "") -> dict:
    return {"requirement": requirement, "status": status, "evidence": evidence, "verification": verification}


def _result_priority(result: dict) -> tuple[int, bool, bool]:
    return (_STATUS_PRIORITY[result["status"]], bool(result["evidence"]), bool(result["verification"]))


def normalize_results(raw: object) -> list[dict]:
    """Validate and bound the model's per-requirement results for storage and display."""
    by_requirement: dict[str, dict] = {}
    for item in _items(raw):
        if not isinstance(item, dict):
            continue
        requirement = _requirement(item.get("requirement"))
        status = _text(item.get("status"), 24).lower()
        if not requirement or status not in _STATUS_PRIORITY:
            continue
        evidence = _text(item.get("evidence"), 600)
        verification = _text(item.get("verification"), 400)
        if not _specific(evidence) or evidence in (requirement, verification):
            evidence = ""
        if not _specific(verification):
            verification = ""
        if status == "passed" and not (evidence and verification):
            status = "unverified"
        result = _result(requirement, status, evidence, verification)
        previous = by_requirement.get(requirement)
        if previous is None or _result_priority(result) > _result_priority(previous):
            by_requirement[requirement] = result
    return list(by_requirement.values())


def review_checklist_instructions(criteria: list[str], *, optional: list[str] | None = None) -> str:
    """Ask the reviewer to evaluate the exact requirements represented in the checklist."""
    requirements = normalize_requirements(criteria, limit=_MAX_INPUT_ITEMS)
    optional = normalize_requirements(optional, limit=_MAX_INPUT_ITEMS)
    optional_prompt = (
        '下列历史项允许调整。结果可以写入 acceptance_results，变化或缺证不计入整体阻断项。\n'
        + json.dumps(optional, ensure_ascii=False) + '\n'
    ) if optional else ''
    return (
        '在最终审查 JSON 中补充 acceptance_results 数组。每项含字符串 requirement、status、evidence、verification。\n'
        '逐项核对下面的要求。requirement 原样照填。status 只用 passed、failed 或 unverified。'
        '针对当前候选收集证据；改动中未出现的保留项同样需要检查。'
        'evidence 写观察到的具体结果，例如输出与预期差异、交互前后状态或代码位置和行为。'
        'verification 写实际采用的检查方法。没有足够证据时填 unverified，并说明缺少什么。'
        '整体审查结论、未执行的命令和仅描述检查步骤均不能作为逐项通过证据。'
        '不要自行新增验收要求。没有适用条目时返回空数组。\n' + optional_prompt +
        '验收要求（JSON 数据）\n' + json.dumps(requirements, ensure_ascii=False)
    )


def _finding(raw: object, status: str) -> dict | None:
    if isinstance(raw, str):
        requirement = _requirement(raw)
        return _result(requirement, status) if requirement else None
    if not isinstance(raw, dict):
        return None
    if status == "failed" and (
        _text(raw.get("category"), 24).lower() in ("suggestion", "optional")
        or _text(raw.get("severity"), 24).lower() in ("p2", "p3", "suggestion", "optional")
    ):
        return None
    descriptions = (_text(raw.get(key), 600) for key in ("title", "issue", "detail", "message", "impact"))
    description = next(filter(None, descriptions), "")
    requirement = _requirement(raw.get("requirement")) or _requirement(description)
    if not requirement:
        return None
    evidence = _text(raw.get("evidence"), 600) or (description if description != requirement else "")
    return _result(requirement, status, evidence, _text(raw.get("verification"), 400))


def _web_results(web: dict) -> list[dict]:
    if web.get("status") == "skip":
        return []
    results = []
    handled_errors = set()
    for item in _items(web.get("interactions")):
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("kind"), 24)
        label = _text(item.get("label"), 300)
        scope = _INTERACTION_SCOPE.get(kind)
        status = _text(item.get("status"), 24).lower()
        if not scope or not label or status not in _STATUS_PRIORITY:
            continue
        action = _text(item.get("action"), 400)
        before = _text(item.get("before"), 160)
        after = _text(item.get("after"), 160)
        detail = _text(item.get("detail"), 260)
        observed = _specific(action) and _specific(before) and _specific(after)
        if kind == "speed":
            observed = observed and _specific(detail)
        if status != "unverified" and not observed:
            status = "unverified"
        if status == "passed" and before == after and kind != "persistTheme":
            status = "unverified"
        if status == "failed":
            handled_errors.update((_text(detail, 142), _text(f"{label} · {detail}", 142)))
        observation = f"操作前为 {before}，操作后为 {after}。" if before and after else ""
        results.append(_result(f"{scope}（{label}）", status, observation + detail, action))

    status = web.get("status")
    errors = dict.fromkeys(_text(error, 142) for error in _items(web.get("errors")))
    remaining_errors = [error for error in errors if error and error not in handled_errors][:4]
    if status in ("failed", "unknown") and (remaining_errors or not results):
        results.append(_result(
            "网页运行检查", "failed" if status == "failed" else "unverified",
            "。".join(remaining_errors), "在隔离浏览器通过本地 HTTP 打开网页",
        ))
    return results


def build_acceptance(*, goals: list[str], criteria: list[str], review: dict, web: dict,
                     historical: list[dict] = ()) -> list[dict]:
    """Combine exact requirement matches and explicitly scoped supplemental evidence."""
    review = review if isinstance(review, dict) else {}
    web = web if isinstance(web, dict) else {}
    planned = normalize_requirements(criteria)
    requested = normalize_requirements(_items(goals)[1:] if planned else goals)
    inherited = {item["requirement"]: item for item in historical}
    rows: dict[str, dict] = {}

    def priority(result: dict, source: str) -> tuple[int, int, bool, bool]:
        status, evidence, verification = _result_priority(result)
        if source in ("plan", "user"):
            status = -1
        return status, _SOURCE_PRIORITY[source], evidence, verification

    def add(result: dict, source: str) -> None:
        requirement = result["requirement"]
        previous = rows.get(requirement)
        if previous is not None and priority(result, source) <= priority(previous, previous["source"]):
            return
        rows[requirement] = {"id": requirement_id(requirement), **result, "source": source}

    for source, requirements in (("plan", planned), ("user", requested)):
        for requirement in requirements:
            add(_result(requirement, "unverified"), source)
    for requirement in inherited:
        add(_result(requirement, "unverified"), "user")
    for result in normalize_results(review.get("acceptance_results")):
        if result["requirement"] in rows:
            add(result, "review")
    for result in _web_results(web):
        add(result, "web")
    for key, status in (("blocking_issues", "failed"), ("unverified", "unverified")):
        items = review.get(key) or (review.get("findings") if key == "blocking_issues" else [])
        for item in _items(items):
            result = _finding(item, status)
            if result is not None:
                add(result, "review")
    if not planned and not requested:
        for requirement in normalize_requirements(review.get("acceptance_criteria")):
            if requirement not in rows:
                add(_result(requirement, "unverified"), "review")

    for requirement, item in inherited.items():
        row = rows[requirement]
        if item["policy"] == "retired":
            row = {"id": row["id"], "source": "user", **_result(requirement, "unverified")}
        rows[requirement] = {
            **row, "policy": item["policy"], "previous_status": item["previous_status"],
            "regression": item["policy"] == "keep" and item["previous_status"] == "passed" and row["status"] == "failed",
        }
    return list(rows.values())[:max(_MAX_ROWS, len(set(planned + requested) | inherited.keys()))]
