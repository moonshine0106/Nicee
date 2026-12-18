"""Pure-stdlib DAG workflow graph validator and topology utilities (1:1 with workflowGraph.ts)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import re
from typing import Any

from nice.adapters.base import MissionError
from nice.adapters.registry import ACTIVE_PROVIDERS

WORKFLOW_NODE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
WORKFLOW_EDGE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
VALID_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")

MAX_WORKFLOW_NODES = 32
MAX_WORKFLOW_EDGES = 96
MAX_INSTRUCTIONS_CHARS = 2000
MAX_REWORK_ROUNDS = 5
DEFAULT_REWORK_ROUNDS = 2

VALID_PROVIDERS: frozenset[str] = frozenset(p.value for p in ACTIVE_PROVIDERS)
VALID_REASONING_LEVELS: frozenset[str] = frozenset({"off", "low", "medium", "high", "xhigh", "max", "ultra"})
VALID_NODE_KINDS: frozenset[str] = frozenset({"plan", "execute", "review", "summarize"})
VALID_EXECUTION_MODES: frozenset[str] = frozenset({"answer", "modify_code"})
VALID_REVIEW_TARGETS: frozenset[str] = frozenset({"auto", "plan", "candidate_diff", "review_feedback"})
VALID_CANDIDATE_SOURCE_POLICIES: frozenset[str] = frozenset({"auto", "base", "explicit"})
VALID_GATE_POLICIES: frozenset[str] = frozenset({"run", "defer"})


@dataclass(frozen=True)
class WorkflowNodeModel:
    provider: str
    native_model: str
    reasoning_level: str
    is_custom: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "provider": self.provider,
            "native_model": self.native_model,
            "reasoning_level": self.reasoning_level,
        }
        if self.is_custom is not None:
            out["is_custom"] = self.is_custom
        return out


@dataclass(frozen=True)
class WorkflowNodePosition:
    x: int
    y: int

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y}


@dataclass(frozen=True)
class WorkflowNodeSpec:
    node_id: str
    kind: str
    title: str
    model: WorkflowNodeModel
    instructions: str = ""
    execution_mode: str | None = None
    review_target: str | None = None
    candidate_source_policy: str | None = None
    selected_source_node_ids: tuple[str, ...] = ()
    gate_policy: str | None = None
    pause_after_complete: bool = False
    rework_target_node_id: str | None = None
    max_rework_rounds: int | None = None
    position: WorkflowNodePosition = WorkflowNodePosition(x=0, y=0)
    auto_rework: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "node_id": self.node_id,
            "kind": self.kind,
            "title": self.title,
            "model": self.model.to_dict(),
            "instructions": self.instructions,
            "position": self.position.to_dict(),
        }
        if self.execution_mode is not None:
            out["execution_mode"] = self.execution_mode
        if self.review_target is not None:
            out["review_target"] = self.review_target
        if self.candidate_source_policy is not None:
            out["candidate_source_policy"] = self.candidate_source_policy
        if self.selected_source_node_ids:
            out["selected_source_node_ids"] = list(self.selected_source_node_ids)
        if self.gate_policy is not None:
            out["gate_policy"] = self.gate_policy
        if self.pause_after_complete:
            out["pause_after_complete"] = True
        if not self.auto_rework:
            out["auto_rework"] = False
        if self.rework_target_node_id is not None:
            out["rework_target_node_id"] = self.rework_target_node_id
        if self.max_rework_rounds is not None:
            out["max_rework_rounds"] = self.max_rework_rounds
        return out


@dataclass(frozen=True)
class WorkflowEdgeSpec:
    edge_id: str
    source_node_id: str
    target_node_id: str

    def to_dict(self) -> dict[str, str]:
        return {
            "edge_id": self.edge_id,
            "source_node_id": self.source_node_id,
            "target_node_id": self.target_node_id,
        }


@dataclass(frozen=True)
class WorkflowGraphSnapshot:
    format_version: int
    nodes: tuple[WorkflowNodeSpec, ...]
    edges: tuple[WorkflowEdgeSpec, ...]
    review_mode: str = "standard"
    delivery_mode: str | None = None

    def __post_init__(self) -> None:
        if self.delivery_mode != "competition":
            return
        # Both terminal reviews must have exactly one writer, with no path between writers.
        expected = {("node_plan", "node_plan_review")}
        roles = {"node_plan": ("plan", None), "node_plan_review": ("review", "plan")}
        for key in ("variant_a", "variant_b"):
            expected.update({("node_plan_review", key), (key, key + "_review")})
            roles[key] = ("execute", "modify_code")
            roles[key + "_review"] = ("review", "candidate_diff")
        if ({n.node_id: (n.kind, n.execution_mode or n.review_target) for n in self.nodes} != roles
                or {(e.source_node_id, e.target_node_id) for e in self.edges} != expected):
            raise _invalid_graph("双方案需要共用规划和方案审阅，A、B 分别实现并单独终审。请恢复双方案模板。")

    def to_dict(self) -> dict[str, Any]:
        return {
            "format_version": self.format_version,
            **({"delivery_mode": self.delivery_mode} if self.delivery_mode else {}),
            **({"review_mode": self.review_mode} if self.review_mode != "standard" else {}),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }


def _invalid_graph(
    message: str,
    *,
    node_ids: list[str] | tuple[str, ...] = (),
    edge_ids: list[str] | tuple[str, ...] = (),
) -> MissionError:
    return MissionError(
        "INVALID_WORKFLOW_GRAPH",
        message,
        details={"node_ids": list(node_ids), "edge_ids": list(edge_ids)},
    )


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def parse_and_validate_workflow_graph(raw: Any) -> WorkflowGraphSnapshot:
    """Strictly parse and validate a v2 DAG workflow payload without silent coercion."""
    if not isinstance(raw, dict):
        raise _invalid_graph("工作流对象格式无效。")

    delivery = raw.get("delivery_mode")
    if "delivery_mode" in raw and delivery not in ("auto_merge", "confirm", "candidate", "competition"):
        raise _invalid_graph("交付方式无效。")
    mode = raw.get("review_mode", "standard")
    if mode not in ("light", "standard", "strict"):
        raise _invalid_graph("验收模式无效。")
    fmt = raw.get("format_version")
    if isinstance(fmt, bool) or fmt != 2:
        raise _invalid_graph("工作流仅支持 format_version=2。")

    raw_nodes = raw.get("nodes")
    raw_edges = raw.get("edges")
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise _invalid_graph("工作流缺少有效的 nodes 或 edges 数组。")

    if len(raw_nodes) < 1:
        raise _invalid_graph("工作流至少需要包含 1 个节点。")
    if len(raw_nodes) > MAX_WORKFLOW_NODES:
        raise _invalid_graph(f"节点数量不能超过 {MAX_WORKFLOW_NODES} 个。")
    if len(raw_edges) > MAX_WORKFLOW_EDGES:
        raise _invalid_graph(f"连线数量不能超过 {MAX_WORKFLOW_EDGES} 条。")

    nodes: list[WorkflowNodeSpec] = []
    node_map: dict[str, WorkflowNodeSpec] = {}

    for idx, item in enumerate(raw_nodes):
        if not isinstance(item, dict):
            raise _invalid_graph(f"第 {idx + 1} 个节点格式无效。")

        node_id = item.get("node_id")
        if not isinstance(node_id, str) or not WORKFLOW_NODE_ID_RE.match(node_id):
            raise _invalid_graph(f"第 {idx + 1} 个节点的 node_id 不合法。")
        if node_id in node_map:
            raise _invalid_graph(f"存在重复节点 ID：{node_id}", node_ids=[node_id])

        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in VALID_NODE_KINDS:
            raise _invalid_graph(f"节点「{node_id}」类型无效。", node_ids=[node_id])

        raw_title = item.get("title")
        if not isinstance(raw_title, str):
            raise _invalid_graph(f"节点「{node_id}」缺少名称。", node_ids=[node_id])
        title = raw_title.strip()
        if len(title) == 0 or len(title) > 80:
            raise _invalid_graph(f"节点「{node_id}」名称需为 1–80 字。", node_ids=[node_id])

        raw_model = item.get("model")
        if not isinstance(raw_model, dict):
            raise _invalid_graph(f"节点「{title}」缺少模型配置。", node_ids=[node_id])
        provider = raw_model.get("provider")
        native_model = raw_model.get("native_model")
        reasoning_level = raw_model.get("reasoning_level")
        is_custom_raw = raw_model.get("is_custom")
        if not isinstance(provider, str) or provider not in VALID_PROVIDERS:
            raise _invalid_graph(f"节点「{title}」的 Provider 无效。", node_ids=[node_id])
        if not isinstance(native_model, str) or not VALID_MODEL_ID_RE.match(native_model):
            raise _invalid_graph(f"节点「{title}」的模型 ID 不合法。", node_ids=[node_id])
        if not isinstance(reasoning_level, str) or reasoning_level not in VALID_REASONING_LEVELS:
            raise _invalid_graph(f"节点「{title}」的推理档位无效。", node_ids=[node_id])
        if is_custom_raw is not None and not isinstance(is_custom_raw, bool):
            raise _invalid_graph(f"节点「{title}」的 is_custom 字段无效。", node_ids=[node_id])

        if "instructions" in item and item["instructions"] is not None:
            if not isinstance(item["instructions"], str):
                raise _invalid_graph(f"节点「{title}」的任务说明必须为文本。", node_ids=[node_id])
            instructions = item["instructions"]
        else:
            instructions = ""
        if len(instructions) > MAX_INSTRUCTIONS_CHARS:
            raise _invalid_graph(
                f"节点「{title}」的任务说明不能超过 {MAX_INSTRUCTIONS_CHARS} 字。",
                node_ids=[node_id],
            )

        raw_pos = item.get("position")
        if not isinstance(raw_pos, dict):
            raise _invalid_graph(f"节点「{title}」缺少坐标信息。", node_ids=[node_id])
        px = raw_pos.get("x")
        py = raw_pos.get("y")
        if not _is_finite_number(px) or not _is_finite_number(py):
            raise _invalid_graph(f"节点「{title}」的坐标无效。", node_ids=[node_id])

        has_exec_mode = "execution_mode" in item and item["execution_mode"] is not None
        has_review_target = "review_target" in item and item["review_target"] is not None
        has_cand_policy = "candidate_source_policy" in item and item["candidate_source_policy"] is not None
        has_selected_sources = (
            "selected_source_node_ids" in item and item["selected_source_node_ids"] is not None
        )
        has_gate_policy = "gate_policy" in item and item["gate_policy"] is not None
        if "auto_rework" in item and (kind != "review" or not isinstance(item["auto_rework"], bool)):
            raise _invalid_graph("只有审阅节点可以设置自动重做开关。")
        has_rework_target = "rework_target_node_id" in item and item["rework_target_node_id"] != ""
        has_max_rework = "max_rework_rounds" in item
        raw_pause_after = item.get("pause_after_complete")
        if "pause_after_complete" in item and not isinstance(raw_pause_after, bool):
            raise _invalid_graph(
                f"节点「{title}」的 pause_after_complete 必须为布尔值。",
                node_ids=[node_id],
            )
        pause_after_complete = bool(raw_pause_after) if raw_pause_after is not None else False

        execution_mode: str | None = None
        review_target: str | None = None
        candidate_source_policy: str | None = None
        selected_source_node_ids: tuple[str, ...] = ()
        gate_policy: str | None = None
        rework_target_node_id: str | None = None
        max_rework_rounds: int | None = None

        if kind == "execute":
            raw_mode = item.get("execution_mode")
            if not isinstance(raw_mode, str) or raw_mode not in VALID_EXECUTION_MODES:
                raise _invalid_graph(
                    f"执行节点「{title}」必须明确指定有效的 execution_mode（answer 或 modify_code）。",
                    node_ids=[node_id],
                )
            if has_review_target or has_rework_target or has_max_rework:
                raise _invalid_graph(f"执行节点「{title}」携带了不匹配的审阅专属字段。", node_ids=[node_id])
            execution_mode = raw_mode
            if raw_mode == "modify_code":
                if has_cand_policy:
                    raw_pol = item.get("candidate_source_policy")
                    if not isinstance(raw_pol, str) or raw_pol not in VALID_CANDIDATE_SOURCE_POLICIES:
                        raise _invalid_graph(
                            f"执行节点「{title}」的 candidate_source_policy 无效。",
                            node_ids=[node_id],
                        )
                    candidate_source_policy = raw_pol
                if has_selected_sources:
                    raw_sel = item.get("selected_source_node_ids")
                    if not isinstance(raw_sel, list) or not all(
                        isinstance(sid, str) and WORKFLOW_NODE_ID_RE.match(sid) for sid in raw_sel
                    ):
                        raise _invalid_graph(
                            f"执行节点「{title}」的 selected_source_node_ids 格式无效。",
                            node_ids=[node_id],
                        )
                    # Deduplicate while preserving order
                    dedup_sel: list[str] = []
                    for sid in raw_sel:
                        if sid not in dedup_sel:
                            dedup_sel.append(sid)
                    selected_source_node_ids = tuple(dedup_sel)
                if candidate_source_policy == "explicit" and not selected_source_node_ids:
                    raise _invalid_graph(
                        f"执行节点「{title}」选择指定上游候选时，至少需要选定 1 个上游节点。",
                        node_ids=[node_id],
                    )
                if candidate_source_policy != "explicit" and selected_source_node_ids:
                    raise _invalid_graph(
                        f"执行节点「{title}」仅在 candidate_source_policy='explicit' 时可指定 selected_source_node_ids。",
                        node_ids=[node_id],
                    )
                if has_gate_policy:
                    raw_gp = item.get("gate_policy")
                    if not isinstance(raw_gp, str) or raw_gp not in VALID_GATE_POLICIES:
                        raise _invalid_graph(
                            f"执行节点「{title}」的 gate_policy 无效（仅支持 run 或 defer）。",
                            node_ids=[node_id],
                        )
                    gate_policy = raw_gp
            elif has_cand_policy or has_selected_sources or has_gate_policy:
                raise _invalid_graph(
                    f"问答执行节点「{title}」不能携带代码候选来源或门禁策略配置。",
                    node_ids=[node_id],
                )
        elif kind == "review":
            raw_target = item.get("review_target")
            if not isinstance(raw_target, str) or raw_target not in VALID_REVIEW_TARGETS:
                raise _invalid_graph(
                    f"审阅节点「{title}」必须明确指定有效的 review_target。",
                    node_ids=[node_id],
                )
            if has_exec_mode or has_cand_policy or has_selected_sources or has_gate_policy:
                raise _invalid_graph(f"审阅节点「{title}」携带了不匹配的专属字段。", node_ids=[node_id])
            review_target = raw_target
            if has_rework_target:
                raw_rw = item.get("rework_target_node_id")
                if not isinstance(raw_rw, str) or not WORKFLOW_NODE_ID_RE.match(raw_rw):
                    raise _invalid_graph(
                        f"审阅节点「{title}」的 rework_target_node_id 格式无效。",
                        node_ids=[node_id],
                    )
                if raw_rw == node_id:
                    raise _invalid_graph(
                        f"审阅节点「{title}」的打回重做目标不能指向自身。",
                        node_ids=[node_id],
                    )
                rework_target_node_id = raw_rw
            if has_max_rework:
                if rework_target_node_id is None:
                    raise _invalid_graph(
                        f"审阅节点「{title}」仅在指定打回重做目标时才可设置 max_rework_rounds。",
                        node_ids=[node_id],
                    )
                raw_mr = item.get("max_rework_rounds")
                if (
                    type(raw_mr) not in (int, float)
                    or not (1 <= raw_mr <= MAX_REWORK_ROUNDS)
                    or raw_mr != int(raw_mr)
                ):
                    raise _invalid_graph(
                        f"审阅节点「{title}」的 max_rework_rounds 必须为 1–{MAX_REWORK_ROUNDS} 的整数。",
                        node_ids=[node_id],
                    )
                max_rework_rounds = int(raw_mr)
            elif rework_target_node_id is not None:
                max_rework_rounds = DEFAULT_REWORK_ROUNDS
        else:
            if (
                has_exec_mode
                or has_review_target
                or has_cand_policy
                or has_selected_sources
                or has_gate_policy
                or has_rework_target
                or has_max_rework
            ):
                raise _invalid_graph(f"节点「{title}」携带了不匹配的专属字段。", node_ids=[node_id])

        spec = WorkflowNodeSpec(
            node_id=node_id,
            kind=kind,
            title=title,
            model=WorkflowNodeModel(
                provider=provider,
                native_model=native_model,
                reasoning_level=reasoning_level,
                is_custom=is_custom_raw if isinstance(is_custom_raw, bool) else None,
            ),
            instructions=instructions,
            execution_mode=execution_mode,
            review_target=review_target,
            candidate_source_policy=candidate_source_policy,
            selected_source_node_ids=selected_source_node_ids,
            gate_policy=gate_policy,
            pause_after_complete=pause_after_complete,
            rework_target_node_id=rework_target_node_id,
            max_rework_rounds=max_rework_rounds,
            auto_rework=item.get("auto_rework", True),
            position=WorkflowNodePosition(
                x=min(4000, max(0, round(float(px)))),
                y=min(4000, max(0, round(float(py)))),
            ),
        )
        nodes.append(spec)
        node_map[node_id] = spec

    edges: list[WorkflowEdgeSpec] = []
    seen_edge_ids: set[str] = set()
    seen_pairs: dict[tuple[str, str], str] = {}

    for idx, item in enumerate(raw_edges):
        if not isinstance(item, dict):
            raise _invalid_graph(f"第 {idx + 1} 条连线格式无效。")
        edge_id = item.get("edge_id")
        src = item.get("source_node_id")
        dst = item.get("target_node_id")
        if not isinstance(edge_id, str) or not WORKFLOW_EDGE_ID_RE.match(edge_id):
            raise _invalid_graph(f"第 {idx + 1} 条连线的 edge_id 不合法。")
        if edge_id in seen_edge_ids:
            raise _invalid_graph(f"存在重复连线 ID：{edge_id}", edge_ids=[edge_id])
        seen_edge_ids.add(edge_id)

        if not isinstance(src, str) or not WORKFLOW_NODE_ID_RE.match(src):
            raise _invalid_graph(f"连线「{edge_id}」的 source_node_id 不合法。", edge_ids=[edge_id])
        if not isinstance(dst, str) or not WORKFLOW_NODE_ID_RE.match(dst):
            raise _invalid_graph(f"连线「{edge_id}」的 target_node_id 不合法。", edge_ids=[edge_id])

        if src == dst:
            node_title = node_map[src].title if src in node_map else src
            raise _invalid_graph(
                f"节点「{node_title}」不能连接到自身",
                node_ids=[src] if src in node_map else [],
                edge_ids=[edge_id],
            )

        if src not in node_map or dst not in node_map:
            present = [nid for nid in (src, dst) if nid in node_map]
            raise _invalid_graph(
                f"连线「{edge_id}」指向了不存在的节点",
                node_ids=present,
                edge_ids=[edge_id],
            )

        pair = (src, dst)
        if pair in seen_pairs:
            prev_edge_id = seen_pairs[pair]
            raise _invalid_graph(
                f"存在重复连线：{node_map[src].title} → {node_map[dst].title}",
                node_ids=[src, dst],
                edge_ids=[prev_edge_id, edge_id],
            )
        seen_pairs[pair] = edge_id
        edges.append(WorkflowEdgeSpec(edge_id=edge_id, source_node_id=src, target_node_id=dst))

    for node in nodes:
        for sid in node.selected_source_node_ids:
            if (sid, node.node_id) not in seen_pairs:
                src_label = node_map[sid].title if sid in node_map else sid
                raise _invalid_graph(
                    f"执行节点「{node.title}」指定的上游「{src_label}」不是它的直接父节点。",
                    node_ids=[node.node_id] + ([sid] if sid in node_map else []),
                )
        if node.rework_target_node_id is not None:
            rtid = node.rework_target_node_id
            if (rtid, node.node_id) not in seen_pairs:
                src_label = node_map[rtid].title if rtid in node_map else rtid
                raise _invalid_graph(
                    f"审阅节点「{node.title}」指定的打回重做目标「{src_label}」不是它的直接上游节点。",
                    node_ids=[node.node_id] + ([rtid] if rtid in node_map else []),
                )

    # Exact directed cycle detection matching workflowGraph.ts
    adjacency: dict[str, list[WorkflowEdgeSpec]] = {n.node_id: [] for n in nodes}
    for edge in edges:
        adjacency[edge.source_node_id].append(edge)

    def _can_reach(start_id: str, goal_id: str) -> list[str] | None:
        visited: set[str] = {start_id}
        queue: deque[tuple[str, list[str]]] = deque([(start_id, [start_id])])
        while queue:
            cur_id, path = queue.popleft()
            for out_edge in adjacency.get(cur_id, ()):
                if out_edge.target_node_id == goal_id:
                    return [*path, goal_id]
                if out_edge.target_node_id not in visited:
                    visited.add(out_edge.target_node_id)
                    queue.append((out_edge.target_node_id, [*path, out_edge.target_node_id]))
        return None

    cycle_edge_ids: list[str] = []
    cycle_node_ids: list[str] = []
    seen_cycle_nodes: set[str] = set()
    sample_cycle_path: list[str] | None = None

    for edge in edges:
        back_path = _can_reach(edge.target_node_id, edge.source_node_id)
        if back_path is not None:
            cycle_edge_ids.append(edge.edge_id)
            for nid in (edge.source_node_id, edge.target_node_id):
                if nid not in seen_cycle_nodes:
                    seen_cycle_nodes.add(nid)
                    cycle_node_ids.append(nid)
            if sample_cycle_path is None:
                sample_cycle_path = [edge.source_node_id, *back_path]

    if cycle_edge_ids:
        readable = " → ".join(node_map[nid].title for nid in (sample_cycle_path or []))
        msg = f"检测到环路：{readable}" if readable else "工作流中存在环路，请断开循环连线"
        raise _invalid_graph(msg, node_ids=cycle_node_ids, edge_ids=cycle_edge_ids)

    return WorkflowGraphSnapshot(
        format_version=2,
        nodes=tuple(nodes),
        edges=tuple(edges),
        review_mode=mode,
        delivery_mode=delivery,
    )


def compute_topological_order(graph: WorkflowGraphSnapshot) -> list[str]:
    """Return a deterministic topological ordering of all node_ids in an acyclic graph."""
    in_degree: dict[str, int] = {n.node_id: 0 for n in graph.nodes}
    outgoing: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
    for e in graph.edges:
        outgoing[e.source_node_id].append(e.target_node_id)
        in_degree[e.target_node_id] += 1

    queue: deque[str] = deque(n.node_id for n in graph.nodes if in_degree[n.node_id] == 0)
    order: list[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for nxt in outgoing[nid]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(graph.nodes):
        raise _invalid_graph("工作流中存在环路，无法计算拓扑顺序。")
    return order


def compute_downstream_nodes(graph: WorkflowGraphSnapshot, start_node_id: str) -> list[str]:
    """Return all reachable downstream node_ids starting from `start_node_id` (excluding itself)."""
    outgoing: dict[str, list[str]] = {n.node_id: [] for n in graph.nodes}
    for e in graph.edges:
        if e.source_node_id in outgoing:
            outgoing[e.source_node_id].append(e.target_node_id)

    visited: set[str] = {start_node_id}
    queue: deque[str] = deque([start_node_id])
    downstream: list[str] = []
    while queue:
        cur = queue.popleft()
        for nxt in outgoing.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                downstream.append(nxt)
                queue.append(nxt)
    return downstream


def is_standard_four_stage_graph(graph: WorkflowGraphSnapshot) -> bool:
    """Return True if the graph matches the standard linear 4-stage topology."""
    if len(graph.nodes) != 4 or len(graph.edges) != 3:
        return False
    ids = [n.node_id for n in graph.nodes]
    if ids != ["node_plan", "node_plan_review", "node_implement", "node_code_review"]:
        return False
    edge_pairs = {(e.source_node_id, e.target_node_id) for e in graph.edges}
    return edge_pairs == {
        ("node_plan", "node_plan_review"),
        ("node_plan_review", "node_implement"),
        ("node_implement", "node_code_review"),
    }


def _extract_stage_model_entry(
    stage_models: dict[str, Any] | None,
    num_key: str,
    name_key: str,
    fallback: WorkflowNodeModel,
) -> WorkflowNodeModel:
    if not isinstance(stage_models, dict):
        return fallback
    alt = "final_review" if name_key == "code_review" else None
    entry: dict[str, Any] | None = None
    for key in (name_key, num_key, alt):
        if key and isinstance(stage_models.get(key), dict):
            entry = stage_models[key]
            break
    if entry is None:
        return fallback
    provider = str(entry.get("provider") or fallback.provider)
    native_model = str(entry.get("native_model") or fallback.native_model)
    reasoning_level = str(entry.get("reasoning_level") or fallback.reasoning_level)
    is_custom = entry.get("is_custom") if isinstance(entry.get("is_custom"), bool) else fallback.is_custom
    return WorkflowNodeModel(
        provider=provider,
        native_model=native_model,
        reasoning_level=reasoning_level,
        is_custom=is_custom,
    )


def has_conflicting_stage_models(
    graph: WorkflowGraphSnapshot,
    stage_models: dict[str, Any],
) -> bool:
    """Return True if a standard 4-stage graph's node models conflict with passed `stage_models`/`stage_policies`."""
    if not is_standard_four_stage_graph(graph):
        return False
    by_id = {n.node_id: n for n in graph.nodes}
    slots = (
        ("node_plan", "1", "plan"),
        ("node_plan_review", "2", "plan_review"),
        ("node_implement", "3", "implement"),
        ("node_code_review", "4", "code_review"),
    )
    for node_id, num_key, name_key in slots:
        node = by_id.get(node_id)
        if node is None:
            continue
        alt = "final_review" if name_key == "code_review" else None
        sel: dict[str, Any] | None = None
        for key in (num_key, name_key, alt):
            if key and isinstance(stage_models.get(key), dict):
                sel = stage_models[key]
                break
        if sel is None:
            continue
        if (
            node.model.provider != str(sel.get("provider") or "")
            or node.model.native_model != str(sel.get("native_model") or "")
            or node.model.reasoning_level != str(sel.get("reasoning_level") or "medium")
        ):
            return True
    return False


def pick_adaptive_stage_models(models_catalog: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Recommend only live entries; callers with a saved preset must not use this."""
    entries = [m for m in models_catalog if m.get("available") is True
               and m.get("provider") in VALID_PROVIDERS and isinstance(m.get("native_model"), str)
               and VALID_MODEL_ID_RE.fullmatch(m["native_model"])]
    if not entries:
        return {}
    ordered = sorted(dict.fromkeys(m["provider"] for m in entries),
                     key=lambda p: list(ACTIVE_PROVIDERS).index(p))
    writer = ordered[0]
    reviewer = next((p for p in ordered if p != writer), writer)

    def pick(provider: str, preferred: str, level: str) -> dict[str, str]:
        options = [m for m in entries if m["provider"] == provider]
        m = next((item for item in options if item["native_model"] == preferred), options[0])
        levels = [v for v in (m.get("supported_reasoning_levels") or []) if v in VALID_REASONING_LEVELS]
        return {"provider": provider, "native_model": m["native_model"],
                "reasoning_level": level if not levels or level in levels else levels[0]}

    return {"1": pick(writer, "gemini-4-neon", "high"), "2": pick(reviewer, "gpt-6.2-sol", "high"),
            "3": pick(writer, "gemini-4-hydrogen", "medium"), "4": pick(reviewer, "gpt-6.2-sol", "high")}


def build_default_four_stage_workflow(
    stage_models: dict[str, Any] | None = None,
    *,
    pause_after_plan_approved: bool = False,
) -> WorkflowGraphSnapshot:
    """Construct the canonical 4-stage DAG workflow (with automatic plan rework loop)."""
    from nice.config import APPROVED_PROFILES, ModelProfileName

    neon = APPROVED_PROFILES[ModelProfileName.NEON]
    sol = APPROVED_PROFILES[ModelProfileName.SOL]
    hydrogen = APPROVED_PROFILES[ModelProfileName.HYDROGEN]

    m_plan = _extract_stage_model_entry(
        stage_models,
        "1",
        "plan",
        WorkflowNodeModel(provider=neon.provider.value, native_model=neon.native_model, reasoning_level="high"),
    )
    m_plan_rev = _extract_stage_model_entry(
        stage_models,
        "2",
        "plan_review",
        WorkflowNodeModel(provider=sol.provider.value, native_model=sol.native_model, reasoning_level="high"),
    )
    m_impl = _extract_stage_model_entry(
        stage_models,
        "3",
        "implement",
        WorkflowNodeModel(
            provider=hydrogen.provider.value, native_model=hydrogen.native_model, reasoning_level="medium"
        ),
    )
    m_code_rev = _extract_stage_model_entry(
        stage_models,
        "4",
        "code_review",
        WorkflowNodeModel(provider=sol.provider.value, native_model=sol.native_model, reasoning_level="high"),
    )

    raw = {
        "format_version": 2,
        "nodes": [
            {
                "node_id": "node_plan",
                "kind": "plan",
                "title": "需求规划",
                "model": m_plan.to_dict(),
                "instructions": "",
                "position": {"x": 80, "y": 140},
            },
            {
                "node_id": "node_plan_review",
                "kind": "review",
                "title": "方案审阅",
                "model": m_plan_rev.to_dict(),
                "instructions": "",
                "review_target": "plan",
                "rework_target_node_id": "node_plan",
                "max_rework_rounds": DEFAULT_REWORK_ROUNDS,
                "pause_after_complete": bool(pause_after_plan_approved),
                "position": {"x": 380, "y": 140},
            },
            {
                "node_id": "node_implement",
                "kind": "execute",
                "title": "实现与门禁",
                "model": m_impl.to_dict(),
                "instructions": "",
                "execution_mode": "modify_code",
                "position": {"x": 680, "y": 140},
            },
            {
                "node_id": "node_code_review",
                "kind": "review",
                "title": "核验与合并",
                "model": m_code_rev.to_dict(),
                "instructions": "",
                "review_target": "candidate_diff",
                "position": {"x": 980, "y": 140},
            },
        ],
        "edges": [
            {"edge_id": "edge_plan_to_review", "source_node_id": "node_plan", "target_node_id": "node_plan_review"},
            {
                "edge_id": "edge_review_to_implement",
                "source_node_id": "node_plan_review",
                "target_node_id": "node_implement",
            },
            {
                "edge_id": "edge_implement_to_code_review",
                "source_node_id": "node_implement",
                "target_node_id": "node_code_review",
            },
        ],
    }
    return parse_and_validate_workflow_graph(raw)


def apply_pause_after_plan_to_graph(
    graph: WorkflowGraphSnapshot,
    *,
    pause_after_plan_approved: bool,
) -> WorkflowGraphSnapshot:
    """When `pause_after_plan_approved=True`, enable `pause_after_complete` on plan-review (or plan) gate nodes."""
    if not pause_after_plan_approved:
        return graph
    has_downstream = {e.source_node_id for e in graph.edges}
    plan_review_ids = {
        n.node_id
        for n in graph.nodes
        if n.kind == "review" and n.review_target == "plan" and n.node_id in has_downstream
    }
    target_ids = plan_review_ids or {
        n.node_id for n in graph.nodes if n.kind == "plan" and n.node_id in has_downstream
    }
    if not target_ids:
        return graph
    updated_nodes: list[WorkflowNodeSpec] = []
    for n in graph.nodes:
        if n.node_id in target_ids and not n.pause_after_complete:
            updated_nodes.append(
                WorkflowNodeSpec(
                    node_id=n.node_id,
                    kind=n.kind,
                    title=n.title,
                    model=n.model,
                    instructions=n.instructions,
                    execution_mode=n.execution_mode,
                    review_target=n.review_target,
                    candidate_source_policy=n.candidate_source_policy,
                    selected_source_node_ids=n.selected_source_node_ids,
                    gate_policy=n.gate_policy,
                    pause_after_complete=True,
                    rework_target_node_id=n.rework_target_node_id,
                    max_rework_rounds=n.max_rework_rounds,
                    auto_rework=n.auto_rework,
                    position=n.position,
                )
            )
        else:
            updated_nodes.append(n)
    return WorkflowGraphSnapshot(
        format_version=graph.format_version,
        nodes=tuple(updated_nodes),
        edges=graph.edges,
        review_mode=graph.review_mode,
        delivery_mode=graph.delivery_mode,
    )
