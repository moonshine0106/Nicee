"""Shared policy, risk classification, review JSON parsing, and process-owner helpers for DAG workflows."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
from typing import Any, Iterable, Sequence

from nice.adapters.base import MissionError, ModelPolicyViolationError
from nice.config import (
    APPROVED_PROFILES,
    DEFAULT_PROTECTED_PATH_PATTERNS,
    ModelProfileName,
    Provider,
)
from nice.core.approval import _matches_protected_pattern, _strip_dot_slash
from nice.core.rework import review_fields, valid_blockers
from nice.core.acceptance import normalize_results
from nice.core.models import CommitDiffBundle, MissionRecord, StagePolicySpec

_VALID_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
_PATH_TOKEN_RE = re.compile(
    r"(?:^|[\s`'\"(（【，。；、]|[^\x00-\x7F])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)(?=$|[\s`'\"),.:;）】，。；、]|[^\x00-\x7F])"
)
_AUDIT_KEYWORDS = ("安全审计", "做审计", "审计一下", "security audit", "audit ", "漏洞扫描", "vulnerability")
_HIGH_RISK_KEYWORDS = ("鉴权", "认证", "权限", "支付", "迁移", "数据库迁移", "加密", "生产环境", "auth", "migration", "payment")
_SHELL_META_RE = re.compile(r"[|;&><`\r\n]|\$\(")
_ALLOWED_SHELL_WRAPPERS = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe", "bash", "sh"})
_SHELL_WRAPPER_CMD_FLAGS = frozenset({"-c", "-lc", "/c", "-command"})

_RISK_NOTE_HIGH_WORDS = (
    "high risk",
    "high_risk",
    "protected",
    "auth",
    "permission",
    "security",
    "migration",
    "payment",
    "credential",
    "secret",
    "高风险",
    "受保护",
    "鉴权",
    "权限",
    "迁移",
    "支付",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"Duplicate JSON key `{k}` is forbidden.")
        out[k] = v
    return out


def extract_single_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a standalone JSON object (rejecting duplicate keys and ambiguous multiple payloads)."""
    stripped = (raw_text or "").strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            stripped = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(stripped, object_pairs_hook=_reject_duplicate_json_keys)
        if not isinstance(parsed, dict):
            raise ValueError("Expected top-level JSON object.")
        return parsed
    except Exception:
        decoder = json.JSONDecoder(object_pairs_hook=_reject_duplicate_json_keys)
        candidates: list[dict[str, Any]] = []
        idx = 0
        while idx < len(stripped):
            start = stripped.find("{", idx)
            if start < 0:
                break
            try:
                obj, end = decoder.raw_decode(stripped, start)
                if isinstance(obj, dict):
                    candidates.append(obj)
                idx = end
            except ValueError:
                idx = start + 1
        if len(candidates) != 1:
            raise MissionError(
                "INVALID_STRUCTURED_JSON",
                f"Expected exactly 1 valid JSON object without duplicate keys, found {len(candidates)}.",
            )
        return candidates[0]


def _profile_for_provider_and_model(
    provider: Provider,
    native_model: str,
    *,
    allow_custom: bool = False,
    stage: int | None = None,
) -> ModelProfileName:
    for prof, spec in APPROVED_PROFILES.items():
        if spec.provider == provider and spec.native_model == native_model:
            return prof
    if isinstance(provider, Provider) and _VALID_MODEL_ID_RE.fullmatch(native_model):
        return ModelProfileName.CUSTOM
    raise ModelPolicyViolationError(
        f"Unapproved or invalid provider/model combination `{provider.value}:{native_model}`."
    )


def compute_policy_json(spec: StagePolicySpec) -> str:
    return json.dumps(spec.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def matches_protected_paths(
    target_paths: Iterable[str],
    protected_patterns: Iterable[str] = DEFAULT_PROTECTED_PATH_PATTERNS,
) -> list[str]:
    hits: list[str] = []
    patterns = [p.replace("\\", "/").lower() for p in protected_patterns]
    for raw in target_paths:
        norm = raw.replace("\\", "/").lstrip("./").lower()
        for pat in patterns:
            if pat.endswith("/"):
                if norm.startswith(pat) or f"/{pat}" in f"/{norm}":
                    hits.append(raw)
                    break
            elif norm == pat or norm.endswith(f"/{pat}"):
                hits.append(raw)
                break
    return hits


def _extract_candidate_paths(text: str) -> list[str]:
    seen: list[str] = []
    for m in _PATH_TOKEN_RE.finditer(text):
        p = m.group(1).strip()
        if p.startswith(("http://", "https://")):
            continue
        if p not in seen:
            seen.append(p)
    return seen


def _validate_relative_path(raw: str, *, label: str = "target") -> str:
    p_str = str(raw).strip().replace("\\", "/")
    if not p_str:
        return ""
    if Path(p_str).is_absolute() or ".." in Path(p_str).parts:
        raise ValueError(f"Rejected unsafe {label} path in task plan: `{p_str}`")
    return p_str


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or (token[0] == "'" and token[-1] == "'")):
        return token[1:-1]
    return token


def _split_shell_tokens(cmd: str) -> list[str] | None:
    """Split shell command tokens preserving Windows backslashes inside executable paths."""
    try:
        raw = shlex.split(cmd, posix=False)
    except ValueError:
        return None
    return [_strip_outer_quotes(tok) for tok in raw]


def _parse_exact_git_diff_argv(cmd: str) -> list[str] | None:
    """Strictly parse `cmd` into exact `git diff ...` argv tokens, rejecting chaining/redirection/substrings."""
    stripped = cmd.strip()
    if not stripped or _SHELL_META_RE.search(stripped):
        return None
    tokens = _split_shell_tokens(stripped)
    if not tokens:
        return None

    exe = Path(tokens[0].replace("\\", "/")).name.lower()
    if exe in _ALLOWED_SHELL_WRAPPERS:
        flag_idx: int | None = None
        for idx in range(1, len(tokens) - 1):
            if tokens[idx].lower() in _SHELL_WRAPPER_CMD_FLAGS:
                flag_idx = idx
                break
        if flag_idx is None:
            return None
        if flag_idx == len(tokens) - 2:
            inner = tokens[flag_idx + 1]
            if not inner or _SHELL_META_RE.search(inner):
                return None
            tokens = _split_shell_tokens(inner)
            if not tokens:
                return None
        else:
            tokens = tokens[flag_idx + 1 :]
            if any(_SHELL_META_RE.search(t) for t in tokens):
                return None

    if Path(tokens[0].replace("\\", "/")).name.lower() not in ("git", "git.exe"):
        return None
    return tokens


def _is_exact_full_git_diff_command(cmd: str, *, base_sha: str, head_sha: str) -> bool:
    """Return True ONLY when `cmd` is an exact unfiltered `git [--no-pager] diff ... <base> <head>`."""
    tokens = _parse_exact_git_diff_argv(cmd)
    if not tokens:
        return False
    idx = 1
    while idx < len(tokens) and tokens[idx] == "--no-pager":
        idx += 1
    if idx >= len(tokens) or tokens[idx] != "diff":
        return False
    rest = tokens[idx + 1 :]
    positional: list[str] = []
    for tok in rest:
        if tok in ("--no-color", "--no-ext-diff", "--no-textconv"):
            continue
        if tok.startswith("-"):
            return False
        positional.append(tok)
    if positional == [base_sha, head_sha]:
        return True
    if positional == [f"{base_sha}..{head_sha}"]:
        return True
    return False


def _verify_fixed_sha_full_diff_read(
    run_events: Sequence[Any],
    *,
    diff_bundle: CommitDiffBundle,
) -> tuple[bool, str]:
    """Verify exact-argv fixed-SHA `git diff` execution AND cryptographic SHA-256 match of complete output."""
    if not diff_bundle.diff_sha256:
        return False, "Missing expected full-diff SHA-256 digest."

    for ev in run_events:
        if getattr(ev, "kind", None) != "tool_completed":
            continue
        p = getattr(ev, "payload", None) or {}
        if p.get("item_type") != "commandExecution":
            continue
        if str(p.get("status") or "").lower() != "completed":
            continue
        if type(p.get("exit_code")) is not int or p["exit_code"] != 0:
            continue
        if p.get("output_truncated") is True:
            continue

        cmd = str(p.get("command") or "").strip()
        if not _is_exact_full_git_diff_command(
            cmd,
            base_sha=diff_bundle.base_sha,
            head_sha=diff_bundle.head_sha,
        ):
            continue

        out_sha = str(p.get("output_sha256") or "")
        out_chars = int(p.get("output_chars") or 0)
        if out_sha == diff_bundle.diff_sha256 and out_chars == diff_bundle.diff_total_chars:
            return True, ""

    return (
        False,
        "Inline diff was truncated and no exit-0 non-truncated exact `git diff` command execution "
        f"for `{diff_bundle.base_sha[:12]}..{diff_bundle.head_sha[:12]}` matching complete diff SHA-256 "
        f"`{diff_bundle.diff_sha256[:12]}` was verified.",
    )


def _classify_mission_risk_and_protected(
    prompt: str,
    canonical_plan_json: str | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Return `(is_high_risk_or_protected, reasons, matched_protected_paths)`."""
    reasons: list[str] = []
    matched_paths: list[str] = []
    is_high = False
    if prompt.strip():
        low = prompt.lower()
        target_paths = [
            norm
            for p in _extract_candidate_paths(prompt)
            if (norm := _validate_relative_path(p, label="target"))
        ]
        matched_paths = list(
            matches_protected_paths(target_paths, DEFAULT_PROTECTED_PATH_PATTERNS)
        )
        high_risk_prompt = (
            bool(matched_paths)
            or any(k in low for k in _HIGH_RISK_KEYWORDS)
            or any(k in low for k in _AUDIT_KEYWORDS)
        )
        is_high = high_risk_prompt
        if high_risk_prompt:
            reasons.append("high_risk_goal")
        if matched_paths:
            reasons.append("goal_mentions_protected_path")

    if canonical_plan_json:
        try:
            obj = json.loads(canonical_plan_json)
        except Exception:
            obj = {}
        if isinstance(obj, dict):
            cand_paths: list[str] = [
                str(p) for p in (obj.get("target_paths") or ()) if str(p).strip()
            ]
            for st in obj.get("steps") or ():
                if isinstance(st, dict):
                    cand_paths.extend(
                        str(p) for p in (st.get("target_paths") or ()) if str(p).strip()
                    )
            declared = [
                _strip_dot_slash(str(p))
                for p in (obj.get("declared_protected_paths") or ())
                if str(p).strip()
            ]
            if declared:
                is_high = True
                reasons.append("plan_declares_protected_paths")
                for d in declared:
                    if d not in matched_paths:
                        matched_paths.append(d)
            for hit in matches_protected_paths(cand_paths, DEFAULT_PROTECTED_PATH_PATTERNS):
                is_high = True
                if "plan_targets_protected_path" not in reasons:
                    reasons.append("plan_targets_protected_path")
                if hit not in matched_paths:
                    matched_paths.append(hit)
            notes_text = " ".join(str(r).lower() for r in (obj.get("risk_notes") or ()))
            if notes_text and any(w in notes_text for w in _RISK_NOTE_HIGH_WORDS):
                is_high = True
                reasons.append("plan_risk_notes_high_risk")
    return is_high, reasons, sorted(set(matched_paths))


def parse_plan_review_verdict(
    raw_text_or_obj: str | dict[str, Any],
    *,
    expected_canonical_plan_sha256: str,
) -> dict[str, Any]:
    """Fail-closed Stage 2 plan review JSON parser verifying verdict, plan hash, and zero P0/P1 findings on approval."""
    obj = (
        extract_single_json_object(raw_text_or_obj)
        if isinstance(raw_text_or_obj, str)
        else dict(raw_text_or_obj)
    )
    verdict = str(obj.get("verdict") or "").strip().upper()
    if verdict not in ("APPROVED", "NEEDS_REVISION", "BLOCKED"):
        raise MissionError("INVALID_PLAN_REVIEW_JSON", f"Invalid plan review verdict `{verdict!r}`.")
    reviewed_sha = str(obj.get("canonical_plan_sha256") or "").strip()
    if reviewed_sha != expected_canonical_plan_sha256:
        raise MissionError(
            "PLAN_REVIEW_HASH_MISMATCH",
            f"Plan review `canonical_plan_sha256` `{reviewed_sha!r}` != expected `{expected_canonical_plan_sha256}`.",
        )

    if "blocking_issues" not in obj or not isinstance(obj["blocking_issues"], list):
        raise MissionError("INVALID_PLAN_REVIEW_JSON", "`blocking_issues` must be an explicit list.")
    raw_issues = obj["blocking_issues"]

    raw_p0 = obj.get("p0_count")
    raw_p1 = obj.get("p1_count")
    if (
        not isinstance(raw_p0, int)
        or isinstance(raw_p0, bool)
        or raw_p0 < 0
        or not isinstance(raw_p1, int)
        or isinstance(raw_p1, bool)
        or raw_p1 < 0
    ):
        raise MissionError(
            "INVALID_PLAN_REVIEW_JSON",
            "`p0_count` and `p1_count` must be explicit non-negative integers.",
        )

    has_p0_or_p1 = raw_p0 > 0 or raw_p1 > 0
    for issue in [*raw_issues, *(obj.get("findings") if isinstance(obj.get("findings"), list) else [])]:
        if isinstance(issue, dict):
            sev = str(issue.get("severity") or "").strip().lower()
            if sev in ("p0", "p1", "critical", "blocker"):
                has_p0_or_p1 = True

    reason = None
    if obj.get("unverified"):
        verdict, reason = "BLOCKED", "REVIEW_UNVERIFIED"
    elif verdict == "NEEDS_REVISION" and not valid_blockers(raw_issues):
        verdict, reason = "BLOCKED", "REVIEW_REASON_CONFLICT"
    if verdict == "APPROVED" and (raw_issues or has_p0_or_p1):
        raise MissionError(
            "PLAN_REVIEW_CONFLICT",
            "Stage 2 verdict `APPROVED` cannot contain blocking issues or P0/P1 findings.",
        )

    return {
        "verdict": verdict,
        **review_fields(obj),
        **({"reason": reason} if reason else {}),
        "canonical_plan_sha256": reviewed_sha,
        "blocking_issues": list(raw_issues),
        "p0_count": raw_p0,
        "p1_count": raw_p1,
        "summary": str(obj.get("summary") or ""),
    }


def _find_undeclared_protected_touches(
    nul_changes: Sequence[tuple[str, tuple[str, ...]]],
    *,
    protected_patterns: Sequence[str] = DEFAULT_PROTECTED_PATH_PATTERNS,
    declared_protected_paths: Sequence[str] = (),
) -> list[dict[str, Any]]:
    declared_set = {_strip_dot_slash(p) for p in declared_protected_paths if p}
    hits: list[dict[str, Any]] = []
    for status, paths in nul_changes:
        for raw_p in paths:
            norm = _strip_dot_slash(raw_p)
            if norm in declared_set:
                continue
            matched_pat = _matches_protected_pattern(norm, protected_patterns)
            if matched_pat is not None:
                hits.append({"status": status, "path": norm, "pattern": matched_pat})
    return hits


def _parse_final_review_json(
    raw_text: str,
    *,
    expected_base_sha: str | None = None,
    expected_head_sha: str | None = None,
    scope_candidate_findings: bool = False,
) -> dict[str, Any]:
    obj = extract_single_json_object(raw_text)
    verdict = str(obj.get("verdict") or "").strip().upper()
    if verdict not in ("REVIEW_PASS", "REVIEW_FAIL", "REVIEW_BLOCK"):
        raise MissionError("INVALID_FINAL_REVIEW_JSON", f"Unexpected final review verdict `{verdict!r}`.")
    if "blocking_issues" not in obj or not isinstance(obj["blocking_issues"], list):
        raise MissionError("INVALID_FINAL_REVIEW_JSON", "`blocking_issues` must be an explicit list.")
    blocking = obj["blocking_issues"]
    raw_approved = obj.get("approved")
    if not isinstance(raw_approved, bool):
        raise MissionError("INVALID_FINAL_REVIEW_JSON", "`approved` must be an explicit boolean.")
    raw_full = obj.get("full_diff_reviewed")
    if not isinstance(raw_full, bool):
        raise MissionError("INVALID_FINAL_REVIEW_JSON", "`full_diff_reviewed` must be an explicit boolean.")
    reviewed_base = obj.get("reviewed_base_sha")
    reviewed_head = obj.get("reviewed_head_sha")
    if not isinstance(reviewed_base, str) or not reviewed_base.strip():
        raise MissionError("INVALID_FINAL_REVIEW_JSON", "`reviewed_base_sha` must be a non-empty string.")
    if not isinstance(reviewed_head, str) or not reviewed_head.strip():
        raise MissionError("INVALID_FINAL_REVIEW_JSON", "`reviewed_head_sha` must be a non-empty string.")
    reviewed_base = reviewed_base.strip()
    reviewed_head = reviewed_head.strip()

    reason = None
    unverified = obj.get("unverified")
    if (unverified and (not scope_candidate_findings or not isinstance(unverified, list))) or (
        verdict == "REVIEW_FAIL" and not raw_full
    ):
        verdict, reason = "REVIEW_BLOCK", "REVIEW_UNVERIFIED"
    elif verdict == "REVIEW_FAIL" and (raw_approved or not scope_candidate_findings and not valid_blockers(blocking)):
        verdict, reason = "REVIEW_BLOCK", "REVIEW_REASON_CONFLICT"
    is_approved = (raw_approved is True) and (verdict == "REVIEW_PASS") and (len(blocking) == 0)
    if verdict == "REVIEW_PASS" and not is_approved:
        raise MissionError(
            "FINAL_REVIEW_CONFLICT",
            "Final review `REVIEW_PASS` requires `approved=true` and empty `blocking_issues`.",
        )
    if scope_candidate_findings or verdict in ("REVIEW_PASS", "REVIEW_FAIL"):
        if expected_base_sha is not None and reviewed_base != expected_base_sha:
            raise MissionError(
                "FINAL_REVIEW_SHA_MISMATCH",
                f"Final review `reviewed_base_sha` `{reviewed_base}` != expected `{expected_base_sha}`.",
            )
        if expected_head_sha is not None and reviewed_head != expected_head_sha:
            raise MissionError(
                "FINAL_REVIEW_SHA_MISMATCH",
                f"Final review `reviewed_head_sha` `{reviewed_head}` != expected `{expected_head_sha}`.",
            )
    return {
        "verdict": verdict,
        **review_fields(obj),
        **({"acceptance_results": normalize_results(obj["acceptance_results"])} if "acceptance_results" in obj else {}),
        **({"reason": reason} if reason else {}),
        "approved": is_approved,
        "blocking_issues": list(blocking),
        "reviewed_base_sha": reviewed_base,
        "reviewed_head_sha": reviewed_head,
        "full_diff_reviewed": raw_full,
    }


def _matches_same_live_owner(
    mission: MissionRecord,
    *,
    current_supervisor_pid: int | None,
    current_supervisor_create_time_ns: int | None,
    current_worker_pid: int,
    current_worker_create_time_ns: int | None,
) -> bool:
    """Return True iff the mission is actively owned by this exact live worker (+ supervisor) tree."""
    if mission.job_tree_cleaned:
        return False
    if (
        mission.worker_pid is None
        or int(mission.worker_pid) != int(current_worker_pid)
        or mission.worker_create_time_ns is None
        or current_worker_create_time_ns is None
        or int(mission.worker_create_time_ns) != int(current_worker_create_time_ns)
    ):
        return False
    if mission.supervisor_pid is None:
        return current_supervisor_pid is None
    return (
        current_supervisor_pid is not None
        and int(mission.supervisor_pid) == int(current_supervisor_pid)
        and mission.supervisor_create_time_ns is not None
        and current_supervisor_create_time_ns is not None
        and int(mission.supervisor_create_time_ns) == int(current_supervisor_create_time_ns)
    )
