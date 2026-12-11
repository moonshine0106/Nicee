"""Explicit opt-in T2 live CLI protocol smoke runner (NEVER auto-discovered by unittest).

Requires ALL of:
  1. CLI flag `--allow-live-models`
  2. Environment variable `NICE_ALLOW_LIVE_MODELS=1`
  3. Explicit budget limits (`--max-turns` <= 4, `--max-seconds` <= 120)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from nice.core.discovery import discover_provider_capabilities


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Explicit opt-in T2 live CLI compatibility smoke check.")
    p.add_argument(
        "--allow-live-models",
        action="store_true",
        help="Explicit acknowledgement that local Codex/Antigravity CLIs may be invoked.",
    )
    p.add_argument(
        "--max-turns",
        type=int,
        default=0,
        help="Hard cap on model generation turns (default 0 = capability/handshake discovery only; max 4).",
    )
    p.add_argument(
        "--max-seconds",
        type=float,
        default=60.0,
        help="Hard wall-clock budget in seconds (max 120s).",
    )
    return p


async def _run_smoke(max_turns: int, max_seconds: float) -> int:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="nice_t2_smoke_") as tmp:
        caps = await asyncio.wait_for(
            discover_provider_capabilities(Path(tmp), timeout_s=min(30.0, max_seconds)),
            timeout=max_seconds,
        )
    elapsed = round(time.perf_counter() - t0, 3)
    report = {
        "tier": "T2",
        "max_turns": max_turns,
        "elapsed_s": elapsed,
        "antigravity_ok": bool((caps.get("antigravity") or {}).get("ok")),
        "codex_ok": bool((caps.get("codex") or {}).get("ok")),
        "antigravity_cli": (caps.get("antigravity") or {}).get("cli_version"),
        "codex_cli": (caps.get("codex") or {}).get("cli_version"),
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if (report["antigravity_ok"] and report["codex_ok"]) else 1


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.allow_live_models or os.environ.get("NICE_ALLOW_LIVE_MODELS") != "1":
        print(
            "REFUSED: T2 live smoke requires BOTH `--allow-live-models` and `NICE_ALLOW_LIVE_MODELS=1`.",
            file=sys.stderr,
        )
        return 2
    if not (0 <= args.max_turns <= 4):
        print("REFUSED: `--max-turns` must be between 0 and 4.", file=sys.stderr)
        return 2
    if not (5.0 <= args.max_seconds <= 120.0):
        print("REFUSED: `--max-seconds` must be between 5 and 120.", file=sys.stderr)
        return 2
    return asyncio.run(_run_smoke(args.max_turns, args.max_seconds))


if __name__ == "__main__":
    raise SystemExit(main())
