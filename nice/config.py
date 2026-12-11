"""Static configuration, locked three-model profiles, and security boundary constants."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Provider(StrEnum):
    ANTIGRAVITY = "antigravity"
    CODEX = "codex"
    DEEPSEEK_HARNESS = "deepseek_harness"
    OPENCODE = "opencode"
    CLAUDE_CODE = "claude_code"  # Reserved for the Phase 2 stream-json adapter.


class ModelProfileName(StrEnum):
    NEON = "neon"
    HYDROGEN = "hydrogen"
    SOL = "sol"
    CUSTOM = "custom"  # Explicit desktop selection; never a fallback profile.


class PermissionMode(StrEnum):
    READ_ONLY = "read_only"
    ISOLATED_ACCEPT_EDITS = "isolated_accept_edits"
    STRICT_ASK = "strict_ask"


@dataclass(frozen=True)
class ModelProfile:
    """Immutable definition of one of Nice v1's three approved model profiles.

    Hard rule: Nice MUST NEVER silently fall back or switch to any model outside
    the explicitly approved profile set (`gemini-4-neon`, `gemini-4-hydrogen`,
    `gpt-6.2-sol`), including on degraded/fallback paths.
    """

    name: ModelProfileName
    provider: Provider
    native_model: str
    default_reasoning: str
    escalated_reasoning: str | None
    role_summary: str
    default_acp_mode: str | None = None
    default_codex_sandbox: str | None = None


APPROVED_PROFILES: dict[ModelProfileName, ModelProfile] = {
    ModelProfileName.NEON: ModelProfile(
        name=ModelProfileName.NEON,
        provider=Provider.ANTIGRAVITY,
        native_model="gemini-4-neon",
        default_reasoning="high",
        escalated_reasoning="xhigh",
        role_summary="Complex task planning, creative exploration, research, and design",
        default_acp_mode="plan",
    ),
    ModelProfileName.HYDROGEN: ModelProfile(
        name=ModelProfileName.HYDROGEN,
        provider=Provider.ANTIGRAVITY,
        native_model="gemini-4-hydrogen",
        default_reasoning="medium",
        escalated_reasoning="high",
        role_summary="Default execution workhorse for standard implementation and testing",
        default_acp_mode="default",
    ),
    ModelProfileName.SOL: ModelProfile(
        name=ModelProfileName.SOL,
        provider=Provider.CODEX,
        native_model="gpt-6.2-sol",
        default_reasoning="medium",
        escalated_reasoning="high",
        role_summary="Core backend development, architecture review, security audit, and hard debugging",
        default_codex_sandbox="workspace-write",
    ),
}

APPROVED_NATIVE_MODELS: frozenset[str] = frozenset(
    p.native_model for p in APPROVED_PROFILES.values()
)

# Default protected path patterns that force Sol involvement and elevated review/approval.
DEFAULT_PROTECTED_PATH_PATTERNS: tuple[str, ...] = (
    "auth/",
    "security/",
    "migrations/",
    "payment/",
    "billing/",
    "crypto/",
    "nice/core/approval.py",
    "nice/core/router.py",
    "nice/core/workspace.py",
    "nice/runtime/process.py",
    ".github/",
)

# Default JSON-RPC / stream limits and timeouts.
DEFAULT_STREAM_LIMIT_BYTES: int = 16 * 1024 * 1024  # 16 MiB (avoids asyncio 64 KiB LimitOverrunError)
DEFAULT_RPC_TIMEOUT_S: float = 45.0
DEFAULT_TURN_TIMEOUT_S: float = 300.0
DEFAULT_APPROVAL_TIMEOUT_S: float = 120.0
DEFAULT_SHUTDOWN_GRACE_S: float = 3.0
DEFAULT_STDERR_BUFFER_LINES: int = 200
DEFAULT_ESCALATION_FAILURE_THRESHOLD: int = 2
DEFAULT_MAX_ESCALATIONS: int = 1


def default_db_path(base_dir: Path | None = None) -> Path:
    root = base_dir if base_dir is not None else Path.cwd()
    return root / ".nice" / "nice.db"
