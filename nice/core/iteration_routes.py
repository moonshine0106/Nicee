"""Deterministic continuation routes over a frozen workflow and an optional candidate."""

from __future__ import annotations

from dataclasses import replace
import re

from nice.adapters.base import MissionError
from nice.core.workflow_graph import (
    DEFAULT_REWORK_ROUNDS,
    WorkflowGraphSnapshot,
    WorkflowNodeModel,
    WorkflowNodeSpec,
    build_default_four_stage_workflow,
    parse_and_validate_workflow_graph,
)
from nice.core.workflow_planner import (
    _collect_graph_protected_paths,
    _DEEP_COMPLEXITY_KEYWORDS,
    _distinct_top_modules,
    _normalize_catalog,
    should_trigger_on_demand_dag,
    validate_generated_workflow_policy,
)
from nice.core.workflow_policy import _extract_candidate_paths


_ROLES = ("plan", "plan_review", "write", "final")
_PREFERRED_ROLES = {
    "micro": ("write", "final"),
    "fix": ("write", "final"),
    "feature": ("plan", "write", "final"),
    "deep": _ROLES,
}
_ROUTE_TEXT = {
    "micro": ("局部微调", "实现并跑测试后暂停，继续独立审阅需另一次调用，合并需手动确认。"),
    "fix": ("明确修复", "实现并跑测试，再独立审阅。"),
    "feature": ("常规改动", "先规划，再实现并跑测试，最后独立审阅。"),
    "deep": ("完整四阶段", "规划、独立方案审阅、实现与测试、独立终审。"),
    "competition": ("继续双方案", "共用规划与方案审阅，分别实现、测试和终审 A、B，再手动选择。"),
    "original": ("沿用原流程", "保留上次的节点与连线。"),
}
_TINY_CHANGE = re.compile(
    r"错别字|拼写|标点|文案|字号|间距|边距|颜色|对齐|typo|spacing|punctuation|copy text"
    r"|(?:按钮|标题|图标|字体|文字).{0,6}(?:放大|缩小|调大|调小|大小|尺寸|加大|变大|变小)", re.I,
)
_MICRO_CANDIDATE = "实现并跑测试，按原任务设置保留候选。"
_BUG_FIX = re.compile(r"修复|纠正|修正|解决|补个?单测|\bfix\b|\bbugfix\b|\bhotfix\b", re.I)
_WIDER_CHANGE = re.compile(r"新增|新功能|重构|支持|实现|整套|所有|多个|以及|同时|另外|\band\b|\bfeature\b|\brefactor\b", re.I)
_COMPETITION_REQUEST = re.compile(r"双方案|两套方案|\b[ab]\s*[/／]\s*[ab]\b|\bcompetition\b", re.I)
_COMPETITION_PLAN = "围绕同一需求给出两种有明显区别的实现方向 A、B，共用一套验收条件。"
_COMPETITION_WRITE = "仅实现规划中的方案 {}，覆盖全部共同验收条件，使用项目统一的测试方式和入口。"


def _role(node: WorkflowNodeSpec) -> str | None:
    if node.execution_mode == "modify_code":
        return "write"
    if node.review_target == "candidate_diff":
        return "final"
    if node.review_target == "plan":
        return "plan_review"
    return "plan" if node.kind == "plan" else None


def _linear_roles(graph: WorkflowGraphSnapshot) -> dict[str, WorkflowNodeSpec]:
    nodes = {_role(n): n for n in graph.nodes}
    if None in nodes or len(nodes) != len(graph.nodes) or "write" not in nodes:
        return {}
    ordered = [nodes[r] for r in _ROLES if r in nodes]
    links = {(e.source_node_id, e.target_node_id) for e in graph.edges}
    if links != {(a.node_id, b.node_id) for a, b in zip(ordered, ordered[1:])}:
        return {}
    if "plan_review" in nodes and "plan" not in nodes:
        return {}
    return {r: nodes[r] for r in _ROLES if r in nodes}


def _variant_node(source: dict, current: WorkflowGraphSnapshot) -> str:
    if source.get("node_id") in ("variant_a", "variant_b"):
        return source["node_id"]
    label = str(source.get("variant_label") or "").upper()
    if label in ("A", "B"):
        return "variant_" + label.lower()
    writers = [n.node_id for n in current.nodes if _role(n) == "write"]
    return "variant_b" if writers == ["variant_b"] else "variant_a"


def _single_variant(graph: WorkflowGraphSnapshot, variant: str) -> dict[str, WorkflowNodeSpec]:
    nodes = {n.node_id: n for n in graph.nodes}
    other = "variant_a" if variant == "variant_b" else "variant_b"
    plan, review, write, final = [nodes[nid] for nid in ("node_plan", "node_plan_review", variant, variant + "_review")]
    # Competition text references both branches or a branch-specific plan. Only the stock
    # instructions can be removed safely when converting a competition to one writer.
    if (plan.instructions not in ("", _COMPETITION_PLAN)
            or write.instructions not in ("", _COMPETITION_WRITE.format(variant[-1].upper()))
            or review.instructions or final.instructions
            or any(nodes[nid].pause_after_complete or nodes[nid].instructions not in allowed
                   for nid, allowed in ((other, ("", _COMPETITION_WRITE.format(other[-1].upper()))),
                                        (other + "_review", ("",))))):
        return {}
    return {"plan": replace(plan, instructions=""), "plan_review": review,
            "write": replace(write, instructions=""), "final": final}


def _models(graphs: tuple[WorkflowGraphSnapshot, ...], snapshot: dict, catalog: list[dict]) -> list[WorkflowNodeModel]:
    frozen = [n.model for g in graphs for n in g.nodes]
    for item in snapshot.get("review_pool") or ():
        if isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ("provider", "native_model", "reasoning_level")):
            frozen.append(WorkflowNodeModel(item["provider"], item["native_model"], item["reasoning_level"]))
    available = {(m["provider"], m["native_model"]): m["supported_reasoning_levels"] for m in catalog if m["available"]}
    models = [m for m in frozen if m.reasoning_level in available.get((m.provider, m.native_model), [])]
    for (provider, native), levels in available.items():
        models.append(WorkflowNodeModel(provider, native, "high" if "high" in levels else levels[0]))
    return models


def _single_graph(
    current: WorkflowGraphSnapshot,
    current_roles: dict[str, WorkflowNodeSpec],
    template_roles: dict[str, WorkflowNodeSpec],
    models: list[WorkflowNodeModel],
    route: str,
    delivery: str | None,
    prior_micro_pause: bool,
    contributors: frozenset[str],
) -> WorkflowGraphSnapshot | None:
    roles = _PREFERRED_ROLES[route]
    if route == "micro" and delivery == "candidate":
        roles = ("write",)
    if any(role not in roles and (node.pause_after_complete or node.instructions or not node.auto_rework
                                 or node.max_rework_rounds not in (None, DEFAULT_REWORK_ROUNDS))
           for role, node in current_roles.items()):
        return None
    templates = {_role(n): n for n in build_default_four_stage_workflow().nodes}
    specs = {r: current_roles.get(r) or template_roles.get(r) or templates[r] for r in roles}
    writer = specs["write"]
    pause = writer.pause_after_complete
    if prior_micro_pause:
        previous_writer = template_roles.get("write")
        pause = bool(previous_writer and previous_writer.pause_after_complete)
    specs["write"] = replace(writer, gate_policy="run", pause_after_complete=pause or (route == "micro" and delivery == "confirm"))
    for review, target in (("plan_review", "plan"), ("final", "write")):
        if review not in specs:
            continue
        node = specs[review]
        excluded = {specs[target].model.provider}
        if review == "final":
            excluded.update(contributors)
        if node.model.provider not in excluded and (node.model in models or node.model.is_custom):
            model = node.model
        else:
            model = next((m for m in models if m.provider not in excluded), None)
        if model is None:
            return None
        spec = replace(node, model=model)
        if review == "plan_review" and spec.rework_target_node_id:
            spec = replace(spec, rework_target_node_id=specs["plan"].node_id)
        specs[review] = spec
    nodes = [specs[r].to_dict() for r in roles]
    for i, node in enumerate(nodes):
        node["position"] = {"x": 80 + i * 300, "y": 140}
    edges = [{"edge_id": f"edge_iteration_{i}", "source_node_id": a["node_id"], "target_node_id": b["node_id"]}
             for i, (a, b) in enumerate(zip(nodes, nodes[1:]), 1)]
    try:
        return parse_and_validate_workflow_graph({"format_version": 2, "nodes": nodes, "edges": edges,
                                                  "review_mode": current.review_mode,
                                                  **({"delivery_mode": delivery} if delivery else {})})
    except MissionError:
        # A historical node ID or rework reference can conflict with a newly added stage.
        return None


def _as_competition(graph: WorkflowGraphSnapshot) -> WorkflowGraphSnapshot:
    plan, plan_review, writer, final = graph.nodes
    plan = replace(plan, node_id="node_plan", instructions=_COMPETITION_PLAN)
    plan_review = replace(plan_review, node_id="node_plan_review",
                          rework_target_node_id=plan.node_id if plan_review.rework_target_node_id else None)
    nodes = [plan.to_dict(), plan_review.to_dict()]
    links = [(plan.node_id, plan_review.node_id)]
    for label, y in (("A", 40), ("B", 250)):
        variant = "variant_" + label.lower()
        review_id = variant + "_review"
        nodes.extend([
            {**writer.to_dict(), "node_id": variant, "title": "方案 " + label,
             "instructions": _COMPETITION_WRITE.format(label), "position": {"x": 680, "y": y}},
            {**final.to_dict(), "node_id": review_id, "title": "终审 " + label, "position": {"x": 980, "y": y}},
        ])
        links.extend([(plan_review.node_id, variant), (variant, review_id)])
    edges = [{"edge_id": f"edge_iteration_{i}", "source_node_id": start, "target_node_id": end}
             for i, (start, end) in enumerate(links, 1)]
    return parse_and_validate_workflow_graph({"format_version": 2, "nodes": nodes, "edges": edges,
                                              "review_mode": graph.review_mode, "delivery_mode": "competition"})


def _preferred_route(request: str, high_risk: bool) -> str:
    text = request.strip()
    if (high_risk or any(word in text.lower() for word in _DEEP_COMPLEXITY_KEYWORDS)
            or len(_distinct_top_modules(_extract_candidate_paths(text))) > 1
            or should_trigger_on_demand_dag(text)[0]):
        return "deep"
    if _COMPETITION_REQUEST.search(text):
        return "competition"
    if not _WIDER_CHANGE.search(text):
        if len(text) <= 64 and _TINY_CHANGE.search(text):
            return "micro"
        if 5 <= len(text) <= 120 and _BUG_FIX.search(text):
            return "fix"
    return "feature"


def _route_choices(snapshot: dict, request: str, source: dict | None) -> tuple[dict, dict[str, WorkflowGraphSnapshot]]:
    source = source or {}
    current = parse_and_validate_workflow_graph(snapshot.get("workflow"))
    iteration = snapshot.get("iteration") or {}
    template = parse_and_validate_workflow_graph(iteration.get("template") or current.to_dict())
    variant = _variant_node(source, current)
    current_roles = _single_variant(current, variant) if current.delivery_mode == "competition" else _linear_roles(current)
    template_roles = _single_variant(template, variant) if template.delivery_mode == "competition" else _linear_roles(template)
    subject = str(source.get("goal") or request)
    if request not in subject:
        subject = request + "\n" + subject
    protected = snapshot.get("declared_protected_paths") or ()
    high_risk = (snapshot.get("planning_risk_level") == "high"
                 or bool(source.get("is_high_risk"))
                 or _collect_graph_protected_paths(current, goal=subject, declared_protected_paths=protected)[0])
    preferred = _preferred_route(request, high_risk)
    raw_catalog = source.get("models_catalog") or None
    catalog = _normalize_catalog(raw_catalog)
    models = _models((current, template), snapshot, catalog)
    allow_write = snapshot.get("allow_write", True) is True
    strict = bool(snapshot.get("enforce_generated_policy") or snapshot.get("workflow_source") in ("auto_route", "generated"))
    gate_commands = snapshot.get("gate_commands") or ()
    gate_source = snapshot.get("gate_source") or "auto"
    tests_configured = bool(gate_commands or gate_source == "auto")
    selected_candidate = bool(source.get("node_id") or source.get("candidate_id") or source.get("variant_label"))
    explicit_auto_merge = current.delivery_mode == "auto_merge"
    automatic_delivery = (explicit_auto_merge or current.delivery_mode is None and (
        snapshot.get("auto_delivery") or snapshot.get("workflow_source") in ("auto_route", "generated")
        or snapshot.get("project_policy_auto_merge_local")))
    delivery = "confirm" if current.delivery_mode == "competition" or selected_candidate and automatic_delivery else current.delivery_mode
    prior_micro_pause = iteration.get("route") == "micro" and current.delivery_mode == "confirm"
    contributors = frozenset(source.get("contributing_providers") or ())
    graphs: dict[str, WorkflowGraphSnapshot] = {}

    def permitted(graph: WorkflowGraphSnapshot, *, original: bool = False) -> bool:
        if raw_catalog and not original:
            installed = {m["provider"] for m in catalog if m["available"]}
            if any(n.model not in models and (not n.model.is_custom or n.model.provider not in installed)
                   for n in graph.nodes):
                return False
        result = validate_generated_workflow_policy(
            graph, goal=subject, allow_write=allow_write, gate_source=gate_source,
            gate_commands=gate_commands, allowed_models_catalog=raw_catalog,
            declared_protected_paths=protected, inherited_high_risk=high_risk,
            enforce_model_whitelist=strict and not original,
            require_deliverable=graph.delivery_mode in ("auto_merge", "confirm", "competition"),
        )
        if high_risk:
            by_id = {n.node_id: n for n in graph.nodes}
            if any(_role(n) == "final" and n.model.provider in contributors for n in graph.nodes):
                return False
            for edge in graph.edges:
                parent, child = by_id[edge.source_node_id], by_id[edge.target_node_id]
                if _role(parent) == "plan" and _role(child) == "plan_review" and parent.model.provider == child.model.provider:
                    return False
        if original and not high_risk and graph.delivery_mode is None:
            return not any(v.code in ("POLICY_HIGH_RISK_MISSING_INDEPENDENT_PLAN_REVIEW", "POLICY_UNAUTHORIZED_WRITE_NODE")
                           for v in result.violations)
        return result.valid

    writer = current_roles.get("write")
    if (allow_write and writer and writer.gate_policy != "defer"
            and writer.candidate_source_policy in (None, "auto", "base")):
        for route in _PREFERRED_ROLES:
            if high_risk and route != "deep":
                continue
            mode = delivery
            if route == "micro":
                if (preferred != "micro" or not tests_configured or current.review_mode == "strict"
                        or snapshot.get("project_policy_auto_merge_local")):
                    continue
                mode = "candidate" if delivery == "candidate" else "confirm"
            graph = _single_graph(current, current_roles, template_roles, models, route, mode, prior_micro_pause, contributors)
            if graph and permitted(graph):
                graphs[route] = graph

    competition = next((g for g in (current, template) if g.delivery_mode == "competition"), None)
    if (not competition and "deep" in graphs and delivery != "candidate"
            and not snapshot.get("project_policy_auto_merge_local")
            and all(not n.instructions and not n.pause_after_complete and n.rework_target_node_id in (None, graphs["deep"].nodes[0].node_id)
                    for n in graphs["deep"].nodes)):
        competition = _as_competition(graphs["deep"])
    if competition:
        nodes = {n.node_id: n for n in competition.nodes}
        independent = True
        for variant_node in ("variant_a", "variant_b"):
            writer = nodes[variant_node]
            review = nodes[variant_node + "_review"]
            excluded = contributors | {writer.model.provider}
            if review.model.provider in excluded or (review.model not in models and not review.model.is_custom):
                model = next((m for m in models if m.provider not in excluded), None)
                if model:
                    nodes[review.node_id] = replace(review, model=model)
                else:
                    independent = False
        competition = replace(competition, nodes=tuple(nodes.values()))
        if independent and permitted(competition):
            graphs["competition"] = competition

    original = replace(current, delivery_mode="confirm") if selected_candidate and automatic_delivery else current
    if permitted(original, original=True):
        graphs["original"] = original
    if not graphs:
        raise MissionError("ITERATION_ROUTE_UNAVAILABLE", "现有工作流无法在保留测试、项目策略和独立审阅要求的前提下继续。请检查原工作流以及可用模型。")

    fallback = {
        "micro": ("fix", "feature", "deep", "original", "competition"),
        "fix": ("feature", "deep", "original", "competition"),
        "feature": ("deep", "original", "competition", "fix"),
        "deep": ("original", "competition"),
        "competition": ("deep", "feature", "original", "fix"),
    }
    recommended = next((route for route in (preferred, *fallback[preferred]) if route in graphs), None)
    if recommended is None:
        raise MissionError("ITERATION_ROUTE_UNAVAILABLE", "当前模型或门禁无法执行请求所需的续作路线。请检查原工作流配置。")
    if recommended == "original":
        reason = "原流程包含自定义编排或确认要求，或当前可用模型不足。保留原流程。"
    elif high_risk:
        reason = "涉及高风险或受保护路径，保留独立方案审阅、自动测试和独立终审。"
    elif recommended != preferred:
        reason = "按原任务的测试、审阅、暂停要求和当前可用模型选择可用路线。"
    elif recommended == "micro" and graphs[recommended].delivery_mode == "candidate":
        reason = _MICRO_CANDIDATE
    else:
        reason = _ROUTE_TEXT[recommended][1]
    if current.delivery_mode == "competition" and selected_candidate and recommended not in ("competition", "original"):
        reason = f"沿用方案 {variant[-1].upper()} 的实现模型。" + reason

    options = []
    for route, graph in graphs.items():
        label, description = _ROUTE_TEXT[route]
        if route == "micro" and graph.delivery_mode == "candidate":
            description = _MICRO_CANDIDATE
        mode = graph.delivery_mode or ("auto_merge" if automatic_delivery else "confirm")
        if mode == "confirm" and route not in ("micro", "competition"):
            description += "合并需手动确认。"
        calls = 1 if route == "micro" else len(graph.nodes)
        options.append({"id": route, "label": label, "calls": calls, "description": description, "delivery_mode": mode})
    return {"recommended": recommended, "reason": reason, "options": options}, graphs


def iteration_options(snapshot: dict, request: str, source: dict | None = None) -> dict:
    return _route_choices(snapshot, request, source)[0]


def iteration_graph(snapshot: dict, request: str, source: dict | None, route: str) -> dict:
    options, graphs = _route_choices(snapshot, request, source)
    selected = options["recommended"] if route == "auto" else route
    if selected not in graphs:
        raise MissionError("ITERATION_ROUTE_UNAVAILABLE", "所选续作路线不适用于当前请求、候选或原流程的约束。请重新选择。")
    return graphs[selected].to_dict()
