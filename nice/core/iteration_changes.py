"""Recognize explicit, independently scoped requirement changes without a model."""
from __future__ import annotations

import re

from nice.core.acceptance import normalize_requirements, requirement_id


_SEPARATOR = re.compile(r"[，,；;。！!\n]+")
_CLAUSE_START = re.compile(
    r"^(?:请)?(?:做|制作|构建|背景|场景|支持|可以|允许|能够|按|改|换|把|将|"
    r"增加|新增|加上|添加|恢复|重新启用|移除|去掉|删除|取消|废弃|不再需要|不需要|保留|保持|继续保留)"
)
_UNSAFE_SCOPE = re.compile(r"[\"“”‘’「」『』`（）()《》?？：:]")
_AMBIGUOUS = re.compile(r"如果|假如|除非|暂时|试试|可选|或者|考虑|不用|不要|不必")
_DAYLIGHT = r"白天|日间|夜晚|夜间|晚上"
_BACKGROUND = re.compile(rf"^(?P<scope>背景|场景)(?:是|为|设为|设置为)?(?P<value>{_DAYLIGHT})$")
_TIME_CHANGE = re.compile(
    rf"^(?:把|将)?(?P<scope>背景|场景)?(?:(?:从)?(?P<old>{_DAYLIGHT}))?(?:改成|改为|改回|换成|换为)(?P<new>{_DAYLIGHT})$"
)
_REPLACEMENT = re.compile(r"^(?:把|将)(?P<old>.+?)(?:改成|改为|换成|换为)(?P<new>.+)$")
_REMOVE = re.compile(r"^(?:移除|去掉|删除|取消|废弃|不再需要|不需要)(?P<target>.+)$")
_KEEP = re.compile(r"^(?:继续保留|保留|保持)(?P<target>.+?)(?:不变)?$")
_ADD = re.compile(r"^(?:增加|新增|加上|添加|恢复|重新启用)(?P<target>.+)$")
_TIME_OF_DAY = {"白天": "day", "日间": "day", "夜晚": "night", "夜间": "night", "晚上": "night"}


def _clauses(text: str) -> list[str]:
    if _UNSAFE_SCOPE.search(text):
        return [text]
    parts = [part.strip() for part in _SEPARATOR.split(text) if part.strip()]
    if 2 <= len(parts) <= 12 and all(_CLAUSE_START.match(part) for part in parts):
        return parts
    return [text]


def _command(text: str) -> str:
    return text.removesuffix("。").removesuffix("！").removesuffix("!").removeprefix("请").strip()


def _subject(text: str) -> str:
    text = re.sub(r"^(?:支持|可以|允许|能够)", "", _command(text))
    return {"调速": "调节速度", "调整速度": "调节速度"}.get(text, text)


def _partition_history(items: list[dict]) -> list[dict]:
    original = {item["requirement"]: item for item in items}
    result = {}
    for item in items:
        for text in _clauses(item["requirement"]):
            # Preserve exact evidence only. An old receipt for the whole sentence
            # does not identify which of its individual behaviors were verified.
            result.setdefault(text, original.get(text) or {
                **item, "id": requirement_id(text), "requirement": text, "previous_status": "unverified",
            })
    return list(result.values())


def _match(text: str, items: list[dict]) -> tuple[dict, str, str] | None:
    """Select a single target. Shared vocabulary alone never relaxes a requirement."""
    term = _command(text)
    if _UNSAFE_SCOPE.search(term) or _AMBIGUOUS.search(term):
        return None
    time_change = _TIME_CHANGE.fullmatch(term)
    if time_change:
        scope, old, new = time_change.group("scope", "old", "new")
        matches = []
        for item in items:
            background = _BACKGROUND.fullmatch(_command(item["requirement"]))
            if not background or item["policy"] != "keep":
                continue
            scene, value = background.group("scope", "value")
            if (not scope or scope == scene) and (not old or _TIME_OF_DAY[old] == _TIME_OF_DAY[value]):
                matches.append((item, f"{scene}是{new}", _TIME_OF_DAY[value] != _TIME_OF_DAY[new]))
        if len(matches) == 1:
            item, updated, changes_value = matches[0]
            return item, "replace" if changes_value else "keep", updated
        return None
    replacement = _REPLACEMENT.fullmatch(term)
    if replacement:
        target, kind = replacement["old"], "replace"
        # An instruction that keeps the named feature in its new form can go
        # on the current checklist while the original capability stays required.
        if _subject(target) in _subject(replacement["new"]):
            return None
    else:
        action = _REMOVE.fullmatch(term) or _KEEP.fullmatch(term) or _ADD.fullmatch(term)
        if not action:
            return None
        target = action["target"]
        kind = "retire" if action.re is _REMOVE else "keep" if action.re is _KEEP else "restore"

    direct = [item for item in items if _subject(item["requirement"]) == _subject(target)]
    if len(direct) != 1 or (kind == "restore" and direct[0]["policy"] == "keep"):
        return None
    return direct[0], kind, text


def recommend_changes(
    items: list[dict], request: str, policies: dict[str, str],
) -> tuple[list[dict], list[dict], str]:
    """Apply local recommendations, then honor any explicitly selected policies."""
    items = _partition_history(items)
    clauses = _clauses(request)
    matches = [_match(text, items) for text in clauses]
    by_id = {}
    for match in matches:
        if match:
            item, kind, revised = match
            by_id.setdefault(item["id"], set()).add((kind, revised if kind in ("replace", "restore") else ""))

    decisions = {}
    for item in items:
        id_, policy = item["id"], item["policy"]
        commands = by_id.get(id_, set())
        kind, revised = next(iter(commands)) if len(commands) == 1 else ("keep", "")
        if len(commands) > 1:
            reason = "本次要求对这一项有不同指示，请核对保留方式。"
        elif kind == "replace":
            policy, reason = "flexible", f"本次明确要求「{revised}」，旧要求允许随之调整。"
        elif kind == "retire":
            policy, reason = "retired", "本次明确要求移除此项。"
        elif kind == "restore" or commands:
            policy, kind, reason = "keep", "keep", "本次明确要求保留或恢复此项。"
        else:
            reason = {
                "keep": "本次没有明确修改这一项，继续保留。",
                "flexible": "沿用上一版的允许调整设置。",
                "retired": "沿用上一版的废弃设置。",
            }[policy]
            kind = "retire" if policy == "retired" else "keep"
        effective = policies.get(id_, policy)
        if kind in ("replace", "retire") and commands and effective == "keep" and len(commands) == 1:
            reason += " 已按你的选择保留，本次对应改动不执行。"
        decisions[id_] = {**item, "policy": effective,
                          "recommendation": {"kind": kind, "policy": policy, "reason": reason}}

    additions = {}
    effective_clauses = []
    for text, match in zip(clauses, matches):
        reason = "来自本次修改要求。"
        replaces_id = ""
        if match:
            item, kind, revised = match
            id_ = item["id"]
            decision = decisions[id_]
            if len(by_id[id_]) == 1:
                if kind in ("keep", "restore"):
                    # Represent retention once, using the effective historical policy.
                    continue
                if kind in ("replace", "retire") and decision["policy"] == "keep":
                    continue
                if kind == "replace":
                    text, reason = revised, f"替换旧要求「{item['requirement']}」。"
                    replaces_id = id_
                if kind == "retire":
                    reason = f"确认已移除「{item['requirement']}」。"
        normalized = normalize_requirements([text])
        if normalized:
            row = {"requirement": normalized[0], "reason": reason}
            if replaces_id:
                row["replaces_id"] = replaces_id
                # A previously replaced value can become current again. It
                # needs fresh evidence when this explicit change restores it.
                restored_id = requirement_id(normalized[0])
                restored = decisions.get(restored_id)
                if restored and restored["policy"] != "keep":
                    if restored_id in policies:
                        decision["policy"] = policies.get(id_, item["policy"])
                        decision["recommendation"] = {
                            "kind": "keep", "policy": item["policy"],
                            "reason": "已按你的选择处理替换后的要求，本次对应改动不执行。",
                        }
                        continue
                    restored["policy"] = "keep"
                    restored["recommendation"] = {
                        "kind": "keep", "policy": "keep", "reason": "本次明确恢复此项，需在当前版本重新验收。",
                    }
                additions[normalized[0]] = row
            else:
                additions.setdefault(normalized[0], row)
            effective_clauses.append(text)
    # Checklist rows use the usual bounded representation. The implementation
    # still receives the complete surviving instructions, including long clauses.
    effective_request = request if effective_clauses == clauses else "\n".join(effective_clauses)
    return list(decisions.values()), list(additions.values()), effective_request
