"""Phase 4B.2 Transactional BudgetManager, Quota Guard, and Rate-Limit Cooldown Policy.

Pure Python stdlib implementation enforcing:
- Three-phase persistent reservation protocol (`reserved -> dispatched -> settled / refunded`)
- Fresh lease `reservation_id` on every reactivation so stale holders can never hijack reactivated slots
- Strict `missions.owner_generation` fencing against stale workers
- Crash recovery refunding ONLY provably undispatched (`reserved`) slots and conservatively settling `dispatched` slots
- Global (unbounded) cooldown lookup + verified `resetsAt`/post-cooldown refresh requiring explicit
  `ordinaryUsageAllowed=True`, non-empty matching `limitId`, matching `accountId`, and no `spendControlReached`
- Final-review slot reservation bound to actual pending review obligation & eligible independent reviewer(s)
- Next-turn admission control for observed tokens (honestly scoped to next-turn gating, never mid-stream truncation)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
import sqlite3
import time
from typing import Any, Sequence
import uuid

from nice.core.models import (
    BudgetReservationRecord,
    ObservationKind,
    ProviderQuotaSnapshotRecord,
    utc_now_iso,
)
from nice.core.scrubbing import scrub_secret_text
from nice.core.store import NiceStore

PAUSE_REASON_QUOTA_EXHAUSTED = "PROVIDER_QUOTA_EXHAUSTED"
_RL_SUFFIX_RE = re.compile(r":rl(\d+)$")


class RateLimitedNodeError(Exception):
    """Raised when a provider turn fails terminally with a rate-limit / quota signal."""

    def __init__(
        self,
        *,
        provider: str,
        error_code: str,
        message: str,
        retry_after_s: float | None = None,
        resets_at_epoch_s: int | None = None,
        side_effect_observed: bool = False,
        side_effect_uncertain: bool = False,
    ) -> None:
        super().__init__(message or error_code or "rate_limited")
        self.provider = str(provider)
        self.error_code = str(error_code or "rate_limited")
        self.message = str(message or error_code or "Provider rate limited")
        self.retry_after_s = float(retry_after_s) if retry_after_s is not None else None
        self.resets_at_epoch_s = int(resets_at_epoch_s) if resets_at_epoch_s is not None else None
        self.side_effect_observed = bool(side_effect_observed)
        self.side_effect_uncertain = bool(side_effect_uncertain)


class QuotaBlockedBeforeDispatchError(Exception):
    """Raised when fresh pre-RPC quota read denies admission BEFORE `mark_dispatched`."""

    def __init__(
        self,
        *,
        reason_code: str,
        message: str,
        provider: str,
        cooldown_until_epoch_s: float | None = None,
        snapshot: ProviderQuotaSnapshotRecord | None = None,
    ) -> None:
        super().__init__(message or reason_code)
        self.reason_code = str(reason_code)
        self.message = str(message)
        self.provider = str(provider)
        self.cooldown_until_epoch_s = cooldown_until_epoch_s
        self.snapshot = snapshot


def make_budget_scope_key(
    scope_kind: str,
    *,
    node_id: str = "",
    candidate_id: str = "",
    retry_index: int = 0,
) -> str:
    """Build a deterministic non-null scope key for `budget_reservations.UNIQUE(...)`."""
    kind = str(scope_kind or "").strip()
    suffix = f":rl{int(retry_index)}" if int(retry_index) > 0 else ""
    if kind == "dag_node":
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("`node_id` is required for `dag_node` budget reservation scope_key.")
        return f"dag:{nid}{suffix}"
    if kind == "candidate_review":
        cid = str(candidate_id or "").strip()
        if not cid:
            raise ValueError("`candidate_id` is required for `candidate_review` budget reservation scope_key.")
        return f"rev:{cid}{suffix}"
    raise ValueError(f"Unsupported budget scope_kind: {scope_kind!r}")


def _is_spend_control_reached(snap: ProviderQuotaSnapshotRecord | None) -> bool:
    if snap is None or not snap.raw_sanitized_json:
        return False
    try:
        raw = json.loads(snap.raw_sanitized_json)
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    if raw.get("spendControlReached") is True:
        return True
    bucket = raw.get("bucket")
    if isinstance(bucket, dict) and bucket.get("spendControlReached") is True:
        return True
    return False


@dataclass(frozen=True)
class BudgetPolicy:
    """Configurable Phase 4B.2 budget & quota policy with one-switch rollback to v0.4.0 behavior."""

    enabled: bool = True
    codex_soft_headroom_pct: int = 20
    max_calls_per_mission: int | None = None
    max_calls_per_provider: dict[str, int] = field(default_factory=dict)
    max_observed_tokens_next_turn: int | None = None
    reserve_final_review_slot: bool = True
    max_rate_limit_retries_per_attempt: int = 2
    rate_limit_backoff_base_s: float = 2.0
    rate_limit_backoff_max_s: float = 30.0
    max_auto_wait_cooldown_s: float = 60.0

    def is_enforced(self) -> bool:
        if not self.enabled:
            return False
        env_raw = os.environ.get("NICE_BUDGET_ENFORCEMENT", "").strip().lower()
        if env_raw in ("0", "false", "off", "no"):
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.is_enforced()),
            "codex_soft_headroom_pct": int(self.codex_soft_headroom_pct),
            "max_calls_per_mission": self.max_calls_per_mission,
            "max_calls_per_provider": dict(self.max_calls_per_provider),
            "max_observed_tokens_next_turn": self.max_observed_tokens_next_turn,
            "reserve_final_review_slot": bool(self.reserve_final_review_slot),
            "max_rate_limit_retries_per_attempt": int(self.max_rate_limit_retries_per_attempt),
            "max_auto_wait_cooldown_s": float(self.max_auto_wait_cooldown_s),
        }


@dataclass(frozen=True)
class BudgetDecision:
    """Result of an atomic `BudgetManager.try_reserve(...)` admission check."""

    allowed: bool
    reservation: BudgetReservationRecord | None = None
    pause_reason: str = ""
    reason_code: str = ""
    message: str = ""
    cooldown_until_epoch_s: float | None = None
    requires_quota_refresh: bool = False
    snapshot: ProviderQuotaSnapshotRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "reservation_id": self.reservation.reservation_id if self.reservation else None,
            "pause_reason": self.pause_reason,
            "reason_code": self.reason_code,
            "message": self.message,
            "cooldown_until_epoch_s": self.cooldown_until_epoch_s,
            "requires_quota_refresh": bool(self.requires_quota_refresh),
        }


class BudgetManager:
    """Transactional budget, quota, and rate-limit controller backed by SQLite `NiceStore`."""

    def __init__(
        self,
        store: NiceStore,
        *,
        policy: BudgetPolicy | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or BudgetPolicy()

    def is_enforced(self) -> bool:
        return self.policy.is_enforced()

    def compute_backoff_delay_s(
        self,
        *,
        retry_index: int,
        retry_after_s: float | None = None,
        resets_at_epoch_s: int | None = None,
        now_epoch_s: float | None = None,
    ) -> float:
        """Compute bounded backoff delay prioritizing explicit provider `retry_after_s` / `resetsAt`."""
        now = time.time() if now_epoch_s is None else float(now_epoch_s)
        if retry_after_s is not None and retry_after_s >= 0:
            return float(retry_after_s)
        if resets_at_epoch_s is not None and float(resets_at_epoch_s) > now:
            return float(resets_at_epoch_s) - now
        base = max(0.05, float(self.policy.rate_limit_backoff_base_s))
        cap = max(base, float(self.policy.rate_limit_backoff_max_s))
        return min(cap, base * (2 ** max(0, int(retry_index))))

    @staticmethod
    def _select_provider_snapshots(
        conn: sqlite3.Connection,
        provider: str,
    ) -> tuple[ProviderQuotaSnapshotRecord | None, ProviderQuotaSnapshotRecord | None]:
        """Return `(primary_snapshot, highest_uncleared_cooldown_snapshot)` without a 50-row blind window."""
        if provider == "codex":
            p_row = conn.execute(
                """
                SELECT * FROM provider_quota_snapshots
                WHERE provider = 'codex' AND limit_id = 'codex'
                ORDER BY observed_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
            if p_row is None:
                p_row = conn.execute(
                    """
                    SELECT * FROM provider_quota_snapshots
                    WHERE provider = 'codex'
                    ORDER BY observed_at DESC, rowid DESC
                    LIMIT 1
                    """
                ).fetchone()
        else:
            p_row = conn.execute(
                """
                SELECT * FROM provider_quota_snapshots
                WHERE provider = ?
                ORDER BY observed_at DESC, rowid DESC
                LIMIT 1
                """,
                (provider,),
            ).fetchone()

        cd_row = conn.execute(
            """
            SELECT * FROM provider_quota_snapshots
            WHERE provider = ? AND cooldown_until_epoch_s IS NOT NULL
            ORDER BY cooldown_until_epoch_s DESC, observed_at DESC, rowid DESC
            LIMIT 1
            """,
            (provider,),
        ).fetchone()

        primary_snap = NiceStore._row_to_provider_quota_snapshot(p_row) if p_row is not None else None
        cd_snap = NiceStore._row_to_provider_quota_snapshot(cd_row) if cd_row is not None else None
        return primary_snap, cd_snap

    def _evaluate_codex_snapshot_admission(
        self,
        snap: ProviderQuotaSnapshotRecord,
        *,
        is_final_review: bool,
        now: float,
    ) -> BudgetDecision | None:
        """Evaluate a Codex quota snapshot; return denying `BudgetDecision` or `None` if admitted."""
        resets_candidates = [
            r for r in (snap.primary_resets_at, snap.secondary_resets_at) if r is not None
        ]
        earliest_reset = min(resets_candidates) if resets_candidates else None
        any_reset_passed = any(float(r) <= now for r in resets_candidates)

        if snap.ordinary_usage_allowed is False or _is_spend_control_reached(snap):
            reason = (
                "CODEX_SPEND_CONTROL_REACHED"
                if _is_spend_control_reached(snap) and snap.ordinary_usage_allowed is not False
                else "CODEX_ORDINARY_USAGE_DISALLOWED"
            )
            return BudgetDecision(
                allowed=False,
                pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                reason_code=reason,
                message=(
                    "Codex 上游报告额度硬拒绝（`ordinaryUsageAllowed=false` 或 `spendControlReached=true`），"
                    "已暂停包括终审在内的所有 Codex 调用，需等待刷新核验后再恢复。"
                ),
                cooldown_until_epoch_s=float(earliest_reset) if (earliest_reset and earliest_reset > now) else None,
                requires_quota_refresh=any_reset_passed,
                snapshot=snap,
            )

        headroom = max(0, min(100, int(self.policy.codex_soft_headroom_pct)))
        if not is_final_review and headroom > 0:
            used_limit = 100 - headroom
            p_hit = snap.primary_used_percent is not None and int(snap.primary_used_percent) >= used_limit
            s_hit = snap.secondary_used_percent is not None and int(snap.secondary_used_percent) >= used_limit
            if p_hit or s_hit:
                hit_resets: list[int] = []
                if p_hit and snap.primary_resets_at is not None:
                    hit_resets.append(int(snap.primary_resets_at))
                if s_hit and snap.secondary_resets_at is not None:
                    hit_resets.append(int(snap.secondary_resets_at))
                reset_passed = any(float(r) <= now for r in hit_resets)
                future_resets = [float(r) for r in hit_resets if float(r) > now]
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="CODEX_SOFT_HEADROOM_LOW",
                    message=(
                        f"Codex 额度剩余不足软保护阈值 {headroom}%"
                        f"（primary={snap.primary_used_percent}% / secondary={snap.secondary_used_percent}%），"
                        "已暂停非终审 Codex 调用以为关键终审保留余量。"
                    ),
                    cooldown_until_epoch_s=min(future_resets) if future_resets else None,
                    requires_quota_refresh=reset_passed,
                    snapshot=snap,
                )
        return None

    def check_fresh_quota_admission(
        self,
        provider: str,
        snapshots: Sequence[ProviderQuotaSnapshotRecord],
        *,
        is_final_review: bool,
        now_epoch_s: float | None = None,
    ) -> BudgetDecision:
        """Re-check freshly read pre-turn quota snapshots BEFORE sending the turn RPC (P1-2)."""
        if not self.policy.is_enforced() or provider != "codex" or not snapshots:
            return BudgetDecision(allowed=True, reason_code="ADMITTED")
        now = time.time() if now_epoch_s is None else float(now_epoch_s)
        chosen: ProviderQuotaSnapshotRecord | None = None
        for s in snapshots:
            if s.limit_id == "codex":
                chosen = s
                break
        if chosen is None:
            chosen = snapshots[0]
        denial = self._evaluate_codex_snapshot_admission(chosen, is_final_review=is_final_review, now=now)
        if denial is not None:
            return denial
        return BudgetDecision(allowed=True, reason_code="ADMITTED", snapshot=chosen)

    def count_persisted_dispatches(
        self,
        *,
        mission_id: str,
        owner_generation: int,
        scope_kind: str,
        node_id: str = "",
        candidate_id: str = "",
        attempt_no: int = 1,
    ) -> int:
        """Count persisted `dispatched`/`settled` reservations for this `(scope, attempt_no)` across restarts."""
        base_key = make_budget_scope_key(scope_kind, node_id=node_id, candidate_id=candidate_id, retry_index=0)
        rows = self.store.list_budget_reservations(mission_id, statuses=("dispatched", "settled"))
        count = 0
        for r in rows:
            if int(r.owner_generation) != int(owner_generation) or int(r.attempt_no) != int(attempt_no):
                continue
            if r.scope_key == base_key or r.scope_key.startswith(base_key + ":rl"):
                count += 1
        return count

    @staticmethod
    def _next_scope_key_in_txn(
        conn: sqlite3.Connection,
        *,
        mission_id: str,
        owner_generation: int,
        scope_kind: str,
        node_id: str,
        candidate_id: str,
        attempt_no: int,
    ) -> str:
        """Compute the next non-consumed deterministic `scope_key` from persisted reservations."""
        base_key = make_budget_scope_key(scope_kind, node_id=node_id, candidate_id=candidate_id, retry_index=0)
        rows = conn.execute(
            """
            SELECT scope_key, status FROM budget_reservations
            WHERE mission_id = ? AND owner_generation = ? AND attempt_no = ?
              AND (scope_key = ? OR scope_key LIKE ?)
            """,
            (mission_id, int(owner_generation), int(attempt_no), base_key, base_key + ":rl%"),
        ).fetchall()
        if not rows:
            return base_key

        max_consumed_idx = -1
        for r in rows:
            sk = str(r["scope_key"])
            st = str(r["status"])
            if st in ("dispatched", "settled"):
                if sk == base_key:
                    idx = 0
                else:
                    m = _RL_SUFFIX_RE.search(sk)
                    idx = int(m.group(1)) if m else 0
                if idx > max_consumed_idx:
                    max_consumed_idx = idx
        next_idx = max_consumed_idx + 1
        return make_budget_scope_key(
            scope_kind, node_id=node_id, candidate_id=candidate_id, retry_index=next_idx
        )

    def try_reserve(
        self,
        *,
        mission_id: str,
        owner_generation: int,
        scope_kind: str,
        node_id: str = "",
        candidate_id: str = "",
        attempt_no: int = 1,
        retry_index: int = 0,
        auto_next_retry_index: bool = False,
        provider: str,
        native_model: str = "",
        estimated_tokens: int | None = None,
        is_final_review: bool = False,
        has_review_obligation: bool = True,
        has_unreviewed_candidates: bool | None = None,
        eligible_review_providers: Sequence[str] | None = None,
        diff_truncated_requires_codex: bool = False,
        now_epoch_s: float | None = None,
    ) -> BudgetDecision:
        """Atomically evaluate quota/budget policy and create a fresh `reserved` budget lease."""
        now = time.time() if now_epoch_s is None else float(now_epoch_s)
        explicit_scope_key = make_budget_scope_key(
            scope_kind,
            node_id=node_id,
            candidate_id=candidate_id,
            retry_index=retry_index,
        )
        enforced = self.policy.is_enforced()

        def _txn(conn: sqlite3.Connection) -> BudgetDecision:
            m_row = conn.execute(
                "SELECT owner_generation FROM missions WHERE mission_id = ?",
                (mission_id,),
            ).fetchone()
            if m_row is None:
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="MISSION_NOT_FOUND",
                    message=f"Mission `{mission_id}` not found.",
                )
            if int(m_row["owner_generation"]) != int(owner_generation):
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="STALE_MISSION_GENERATION",
                    message=(
                        f"Stale mission owner_generation: expected {m_row['owner_generation']}, "
                        f"got {owner_generation}."
                    ),
                )

            if not enforced:
                return BudgetDecision(allowed=True, reservation=None, reason_code="BUDGET_DISABLED")

            # 1. Global provider cooldown & real observed quota checks (never truncated to last 50 rows)
            snap, cd_snap = self._select_provider_snapshots(conn, provider)
            if cd_snap is not None and cd_snap.cooldown_until_epoch_s is not None:
                cd_until = float(cd_snap.cooldown_until_epoch_s)
                if cd_until > now:
                    wait_s = max(0.0, cd_until - now)
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="PROVIDER_COOLDOWN_ACTIVE",
                        message=f"Provider `{provider}` 处于限流冷却期（约剩余 {wait_s:.1f}s）。",
                        cooldown_until_epoch_s=cd_until,
                        requires_quota_refresh=(provider == "codex"),
                        snapshot=cd_snap,
                    )
                # Cooldown timestamp has elapsed (`cd_until <= now`) but has NOT yet been verified/cleared!
                if provider == "codex":
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="PROVIDER_COOLDOWN_REQUIRES_REFRESH",
                        message=(
                            "Codex 冷却时间已到点，但尚未通过上游全量 `account/rateLimits/read` 核验放行证据，"
                            "严禁凭本地时钟自动放行。"
                        ),
                        cooldown_until_epoch_s=None,
                        requires_quota_refresh=True,
                        snapshot=cd_snap,
                    )
                # Provider without quota RPC (e.g. Antigravity): clear ONLY elapsed cooldowns (<= now)
                conn.execute(
                    """
                    UPDATE provider_quota_snapshots
                    SET cooldown_until_epoch_s = NULL
                    WHERE provider = ? AND cooldown_until_epoch_s IS NOT NULL AND cooldown_until_epoch_s <= ?
                    """,
                    (provider, now),
                )

            if provider == "codex" and snap is not None:
                denial = self._evaluate_codex_snapshot_admission(snap, is_final_review=is_final_review, now=now)
                if denial is not None:
                    return denial

            # 2. Resolve deterministic non-null `scope_key` (persisted sequence when auto_next_retry_index=True)
            scope_key = (
                self._next_scope_key_in_txn(
                    conn,
                    mission_id=mission_id,
                    owner_generation=int(owner_generation),
                    scope_kind=scope_kind,
                    node_id=node_id,
                    candidate_id=candidate_id,
                    attempt_no=int(attempt_no),
                )
                if auto_next_retry_index
                else explicit_scope_key
            )

            existing = conn.execute(
                """
                SELECT * FROM budget_reservations
                WHERE mission_id = ? AND owner_generation = ? AND scope_key = ? AND attempt_no = ?
                """,
                (mission_id, int(owner_generation), scope_key, int(attempt_no)),
            ).fetchone()
            existing_refunded_row_id: str | None = None
            if existing is not None:
                ex_rec = NiceStore._row_to_budget_reservation(existing)
                if ex_rec.status == "reserved":
                    if (
                        ex_rec.provider == provider
                        and ex_rec.native_model == native_model
                        and ex_rec.estimated_tokens == estimated_tokens
                    ):
                        return BudgetDecision(allowed=True, reservation=ex_rec, reason_code="IDEMPOTENT_RESERVED")
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="RESERVATION_CONFLICT",
                        message=(
                            f"Active reservation `{ex_rec.reservation_id}` for `{scope_key}` attempt {attempt_no} "
                            f"conflicts with requested provider/model (`{provider}`/`{native_model}`)."
                        ),
                    )
                if ex_rec.status in ("dispatched", "settled"):
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="RESERVATION_ALREADY_CONSUMED",
                        message=(
                            f"Budget reservation `{ex_rec.reservation_id}` for `{scope_key}` attempt "
                            f"{attempt_no} is already `{ex_rec.status}`."
                        ),
                    )
                if ex_rec.status == "refunded":
                    existing_refunded_row_id = ex_rec.reservation_id

            # 3. Mission-level & per-provider call budgets + final-review slot reservation
            active_rows = conn.execute(
                """
                SELECT provider FROM budget_reservations
                WHERE mission_id = ? AND status IN ('reserved', 'dispatched', 'settled')
                """,
                (mission_id,),
            ).fetchall()
            used_total = len(active_rows)
            used_by_provider: dict[str, int] = {}
            for r in active_rows:
                p_name = str(r["provider"] or "")
                used_by_provider[p_name] = used_by_provider.get(p_name, 0) + 1

            if has_unreviewed_candidates is not None:
                pending_review_needed = bool(has_unreviewed_candidates)
            else:
                # Check if any active candidate still lacks a valid approved review; if no candidates yet,
                # rely on `has_review_obligation` (e.g. graph contains modify_code nodes).
                cand_rows = conn.execute(
                    """
                    SELECT c.candidate_id
                    FROM workflow_candidates c
                    WHERE c.mission_id = ? AND c.status IN ('active', 'ready_to_merge')
                    """,
                    (mission_id,),
                ).fetchall()
                if cand_rows:
                    pending_review_needed = False
                    for cr in cand_rows:
                        approved_row = conn.execute(
                            """
                            SELECT 1 FROM workflow_candidate_reviews
                            WHERE candidate_id = ? AND status = 'valid' AND verdict = 'approved'
                            LIMIT 1
                            """,
                            (cr["candidate_id"],),
                        ).fetchone()
                        if approved_row is None:
                            pending_review_needed = True
                            break
                else:
                    pending_review_needed = bool(has_review_obligation)

            reserve_review = bool(
                self.policy.reserve_final_review_slot
                and not is_final_review
                and pending_review_needed
            )

            elig_specified = eligible_review_providers is not None
            elig_list = [str(p) for p in (eligible_review_providers or ()) if str(p)]
            if is_final_review and diff_truncated_requires_codex and provider != "codex":
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="INDEPENDENT_REVIEWER_UNAVAILABLE",
                    message="截断 diff 必须由 Codex 出具独立终审凭证，已拒绝非 Codex 终审调用。",
                )
            if (reserve_review or is_final_review) and elig_specified and not elig_list:
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="INDEPENDENT_REVIEWER_UNAVAILABLE",
                    message="当前不存在满足独立性要求的可用审阅 Provider，拒绝占用或预留终审槽位。",
                )
            if is_final_review and elig_specified and provider not in elig_list:
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="INDEPENDENT_REVIEWER_UNAVAILABLE",
                    message=f"Provider `{provider}` 不在合格独立审阅池（{', '.join(elig_list)}）中，拒绝占用终审槽位。",
                )
            if reserve_review and diff_truncated_requires_codex and elig_specified and "codex" not in elig_list:
                return BudgetDecision(
                    allowed=False,
                    pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                    reason_code="INDEPENDENT_REVIEWER_UNAVAILABLE",
                    message="截断 diff 需由 Codex 出具完整审阅凭证，但当前无满足独立性要求的 Codex 审阅资格。",
                )

            if self.policy.max_calls_per_mission is not None:
                max_calls = int(self.policy.max_calls_per_mission)
                if used_total + 1 > max_calls:
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="MISSION_CALL_BUDGET_EXHAUSTED",
                        message=f"任务调用预算已耗尽（已用 {used_total}/{max_calls} 次）。",
                    )
                if reserve_review and used_total + 1 > max(0, max_calls - 1):
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="FINAL_REVIEW_SLOT_RESERVED",
                        message=(
                            f"任务剩余最后 1 次调用预算（已用 {used_total}/{max_calls}），"
                            "已为最终独立审阅保留该槽位，暂停非终审节点。"
                        ),
                    )

            cap_map = {str(k): int(v) for k, v in (self.policy.max_calls_per_provider or {}).items()}
            if cap_map:
                if provider in cap_map and used_by_provider.get(provider, 0) + 1 > cap_map[provider]:
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="PROVIDER_CALL_BUDGET_EXHAUSTED",
                        message=(
                            f"Provider `{provider}` 调用预算已耗尽"
                            f"（已用 {used_by_provider.get(provider, 0)}/{cap_map[provider]} 次）。"
                        ),
                    )
                if reserve_review:
                    if diff_truncated_requires_codex:
                        review_pool: tuple[str, ...] = ("codex",)
                    else:
                        review_pool = tuple(elig_list)
                    if review_pool:
                        used_after = dict(used_by_provider)
                        used_after[provider] = used_after.get(provider, 0) + 1
                        can_still_review = any(
                            (rp not in cap_map) or (used_after.get(rp, 0) + 1 <= cap_map[rp])
                            for rp in review_pool
                        )
                        if not can_still_review:
                            return BudgetDecision(
                                allowed=False,
                                pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                                reason_code="FINAL_REVIEW_SLOT_RESERVED",
                                message=(
                                    f"必须为可用独立终审 Provider（{', '.join(review_pool)}）保留最后 1 次调用槽位，"
                                    f"已暂停非终审 `{provider}` 调用。"
                                ),
                            )

            # 4. Observed token next-turn admission control (explicitly next-turn only)
            if self.policy.max_observed_tokens_next_turn is not None:
                tok_row = conn.execute(
                    """
                    SELECT COALESCE(SUM(total_tokens), 0) AS obs_total
                    FROM node_telemetry
                    WHERE mission_id = ? AND total_tokens IS NOT NULL
                    """,
                    (mission_id,),
                ).fetchone()
                observed_total = int(tok_row["obs_total"] or 0) if tok_row is not None else 0
                tok_cap = int(self.policy.max_observed_tokens_next_turn)
                if observed_total >= tok_cap:
                    return BudgetDecision(
                        allowed=False,
                        pause_reason=PAUSE_REASON_QUOTA_EXHAUSTED,
                        reason_code="OBSERVED_TOKEN_BUDGET_EXHAUSTED",
                        message=(
                            f"已观测累计 Token（{observed_total}）达到下一回合准入上限（{tok_cap}），"
                            "已暂停下一回合派发。"
                        ),
                    )

            # 5. Persist `reserved` slot atomically with a FRESH lease `reservation_id` on reactivation (P1-5)
            now_iso = utc_now_iso()
            new_lease_id = f"bres_{uuid.uuid4().hex[:14]}"
            if existing_refunded_row_id is not None:
                conn.execute(
                    """
                    UPDATE budget_reservations
                    SET reservation_id = ?,
                        status = 'reserved',
                        provider = ?,
                        native_model = ?,
                        estimated_tokens = ?,
                        updated_at = ?
                    WHERE reservation_id = ? AND status = 'refunded'
                    """,
                    (new_lease_id, provider, native_model, estimated_tokens, now_iso, existing_refunded_row_id),
                )
                row = conn.execute(
                    "SELECT * FROM budget_reservations WHERE reservation_id = ?",
                    (new_lease_id,),
                ).fetchone()
                assert row is not None
                return BudgetDecision(
                    allowed=True,
                    reservation=NiceStore._row_to_budget_reservation(row),
                    reason_code="RESERVED",
                )

            rec = BudgetReservationRecord(
                reservation_id=new_lease_id,
                mission_id=mission_id,
                owner_generation=int(owner_generation),
                scope_kind=scope_kind,
                scope_key=scope_key,
                node_id=str(node_id or ""),
                candidate_id=str(candidate_id or ""),
                attempt_no=int(attempt_no),
                provider=provider,
                native_model=native_model,
                status="reserved",
                estimated_tokens=estimated_tokens,
                created_at=now_iso,
                updated_at=now_iso,
            )
            conn.execute(
                """
                INSERT INTO budget_reservations (
                    reservation_id, mission_id, owner_generation, scope_kind, scope_key,
                    node_id, candidate_id, attempt_no, provider, native_model, status,
                    estimated_tokens, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.reservation_id,
                    rec.mission_id,
                    rec.owner_generation,
                    rec.scope_kind,
                    rec.scope_key,
                    rec.node_id,
                    rec.candidate_id,
                    rec.attempt_no,
                    rec.provider,
                    rec.native_model,
                    rec.status,
                    rec.estimated_tokens,
                    rec.created_at,
                    rec.updated_at,
                ),
            )
            return BudgetDecision(allowed=True, reservation=rec, reason_code="RESERVED")

        return self.store.run_in_immediate_transaction(_txn)

    def mark_dispatched(self, reservation_id: str, owner_generation: int) -> tuple[bool, str]:
        return self.store.mark_budget_reservation_dispatched(
            reservation_id, expected_generation=owner_generation
        )

    def settle(self, reservation_id: str, owner_generation: int) -> tuple[bool, str]:
        return self.store.settle_budget_reservation(
            reservation_id, expected_generation=owner_generation
        )

    def refund_if_undispatched(self, reservation_id: str, owner_generation: int) -> tuple[bool, str]:
        return self.store.refund_budget_reservation_if_undispatched(
            reservation_id, expected_generation=owner_generation
        )

    def reconcile_crash_reservations(self, mission_id: str, *, active_generation: int) -> dict[str, int]:
        return self.store.reconcile_stale_budget_reservations(
            mission_id, active_generation=active_generation
        )

    def record_rate_limit_cooldown(
        self,
        provider: str,
        *,
        cooldown_until_epoch_s: float,
        error_category: str = "",
        raw_message: str = "",
        limit_id: str = "",
    ) -> ProviderQuotaSnapshotRecord:
        """Persist a provider cooldown timestamp (preserving previously observed quota fields)."""
        existing = self.store.list_provider_quota_snapshots(provider, limit=20)
        base: ProviderQuotaSnapshotRecord | None = None
        target_limit_id = limit_id or ("codex" if provider == "codex" else "")
        for s in existing:
            if target_limit_id and s.limit_id == target_limit_id:
                base = s
                break
        if base is None and existing:
            base = existing[0]

        snap = ProviderQuotaSnapshotRecord(
            id=f"pqs_{uuid.uuid4().hex[:14]}",
            provider=provider,
            account_id=base.account_id if base else "",
            limit_id=target_limit_id or (base.limit_id if base else ""),
            plan_type=base.plan_type if base else "",
            primary_used_percent=base.primary_used_percent if base else None,
            primary_window_mins=base.primary_window_mins if base else None,
            primary_resets_at=base.primary_resets_at if base else None,
            secondary_used_percent=base.secondary_used_percent if base else None,
            secondary_window_mins=base.secondary_window_mins if base else None,
            secondary_resets_at=base.secondary_resets_at if base else None,
            ordinary_usage_allowed=base.ordinary_usage_allowed if base else None,
            rate_limit_reached_type=error_category or (base.rate_limit_reached_type if base else "rate_limited"),
            cooldown_until_epoch_s=float(cooldown_until_epoch_s),
            observation=base.observation if base else ObservationKind.UNKNOWN.value,
            raw_sanitized_json=scrub_secret_text(
                json.dumps(
                    {
                        "source": "rate_limit_cooldown",
                        "error_category": error_category,
                        "message": scrub_secret_text(raw_message, max_len=400),
                        "cooldown_until_epoch_s": float(cooldown_until_epoch_s),
                    },
                    ensure_ascii=False,
                )
            ),
        )
        return self.store.record_provider_quota_snapshot(snap)

    def verify_quota_refresh(
        self,
        previous_snapshot: ProviderQuotaSnapshotRecord | None,
        refreshed_snapshots: Sequence[ProviderQuotaSnapshotRecord],
        *,
        is_final_review: bool = False,
        now_epoch_s: float | None = None,
    ) -> tuple[bool, str, ProviderQuotaSnapshotRecord | None]:
        """Verify fresh upstream quota evidence matching `accountId` & non-empty `limitId` with explicit allow."""
        now = time.time() if now_epoch_s is None else float(now_epoch_s)
        if not refreshed_snapshots:
            return False, "QUOTA_REFRESH_EMPTY", None

        expected_limit_id = (
            previous_snapshot.limit_id
            if (previous_snapshot is not None and previous_snapshot.limit_id)
            else "codex"
        )
        expected_account_id = previous_snapshot.account_id if previous_snapshot is not None else ""

        matched: ProviderQuotaSnapshotRecord | None = None
        for snap in refreshed_snapshots:
            if not snap.limit_id:
                continue
            if expected_limit_id and snap.limit_id != expected_limit_id:
                continue
            matched = snap
            break
        if matched is None:
            return False, "QUOTA_LIMIT_ID_MISMATCH", None

        if not matched.account_id or not str(matched.account_id).strip():
            return False, "QUOTA_ACCOUNT_ID_MISSING", matched
        if expected_account_id and matched.account_id != expected_account_id:
            return False, "QUOTA_ACCOUNT_ID_MISMATCH", matched

        # Fail-closed: MUST observe explicit `ordinary_usage_allowed is True` and no spendControlReached!
        if matched.ordinary_usage_allowed is not True:
            return (
                False,
                "CODEX_ORDINARY_USAGE_DISALLOWED"
                if matched.ordinary_usage_allowed is False
                else "CODEX_ORDINARY_USAGE_UNKNOWN",
                matched,
            )
        if _is_spend_control_reached(matched):
            return False, "CODEX_SPEND_CONTROL_REACHED", matched
        if matched.rate_limit_reached_type:
            return False, "CODEX_RATE_LIMIT_REACHED", matched
        if matched.cooldown_until_epoch_s is not None and float(matched.cooldown_until_epoch_s) > now:
            return False, "PROVIDER_COOLDOWN_ACTIVE", matched

        headroom = max(0, min(100, int(self.policy.codex_soft_headroom_pct)))
        if not is_final_review and headroom > 0:
            used_limit = 100 - headroom
            if (
                (matched.primary_used_percent is not None and int(matched.primary_used_percent) >= used_limit)
                or (matched.secondary_used_percent is not None and int(matched.secondary_used_percent) >= used_limit)
            ):
                return False, "CODEX_SOFT_HEADROOM_LOW", matched

        return True, "VERIFIED_AVAILABLE", matched

    def summarize_mission(self, mission_id: str) -> dict[str, Any]:
        summary = self.store.summarize_mission_budget(mission_id)
        summary["policy"] = self.policy.to_dict()
        return summary
