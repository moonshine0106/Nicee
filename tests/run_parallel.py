"""Pure-stdlib multi-process parallel runner for Nice unit, integration, and Desktop tests.

Usage:
    python tests/run_parallel.py             # Full Python parallel suite (LPT, up to 16 workers)
    python tests/run_parallel.py --fast      # Fast dev-loop subset (~10-15s)
    python tests/run_parallel.py --all       # Full Python + Desktop (typecheck/unit/smoke) together
    python tests/run_parallel.py -w 12 -v
    python tests/run_parallel.py --by-file
    python tests/run_parallel.py test_workflow_phase_c
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Iterator
import unittest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TESTS_DIR = Path(__file__).resolve().parent
_DESKTOP_DIR = _REPO_ROOT / "desktop"

# Slow multi-worktree/mock-protocol soak modules skipped only when `--fast` or `--tier t0` is requested.
_T1_PROTOCOL_MODULES = frozenset(
    {
        "test_adapters_mock",
        "test_workflow_adapter_t1",
        "test_phase4b_telemetry",
        "test_phase4b_budget",
        "test_phase4c_context_and_resume",
    }
)
_SLOW_INTEGRATION_MODULES = _T1_PROTOCOL_MODULES

# Longest-Processing-Time-First (LPT) hints so slower cases start immediately at t=0.
_CASE_DURATION_HINTS: dict[str, float] = {}

_SOLO_TIMING_SENSITIVE: frozenset[str] = frozenset()

if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _sanitize_git_test_env() -> None:
    """Clear inherited broken Git config env vars (common in CI/harness shells on Windows)."""
    for key in list(os.environ.keys()):
        if key == "GIT_CONFIG_COUNT" or key == "GIT_CONFIG_PARAMETERS" or key.startswith("GIT_CONFIG_KEY_") or key.startswith("GIT_CONFIG_VALUE_"):
            os.environ.pop(key, None)


def _iter_test_cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_test_cases(item)
        else:
            yield item


def _discover_test_targets(
    *,
    pattern: str,
    filters: list[str],
    by_file: bool,
    fast: bool,
    tier: str | None = None,
) -> tuple[list[str], list[str]]:
    if str(_TESTS_DIR) not in sys.path:
        sys.path.insert(0, str(_TESTS_DIR))
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(_TESTS_DIR),
        pattern=pattern,
        top_level_dir=str(_TESTS_DIR),
    )

    import_errors: list[str] = []
    cases: list[str] = []
    seen_files: list[str] = []
    seen_file_set: set[str] = set()

    for case in _iter_test_cases(suite):
        cls_name = type(case).__name__
        if cls_name == "ModuleImportFailure":
            import_errors.append(case.id())
            continue
        cid = case.id()
        mod_name = cid.split(".", 1)[0]
        if tier == "t0" and mod_name in _T1_PROTOCOL_MODULES:
            continue
        if tier == "t1" and mod_name not in _T1_PROTOCOL_MODULES:
            continue
        if fast and not filters and not tier and mod_name in _SLOW_INTEGRATION_MODULES:
            continue
        if filters and not any(f in cid for f in filters):
            continue
        if mod_name not in seen_file_set:
            seen_file_set.add(mod_name)
            seen_files.append(mod_name)
        cases.append(cid)

    heavy_module_order = {
        "test_workflow_adapter_t1": 0,
        "test_adapters_mock": 1,
        "test_workflow_phase_c": 2,
        "test_workflow_dag_scheduler": 3,
        "test_security_invariants": 4,
    }
    targets = seen_files if by_file else cases
    if by_file:
        targets.sort(key=lambda t: (heavy_module_order.get(t, 50), t))
    else:
        targets.sort(
            key=lambda t: (
                -_CASE_DURATION_HINTS.get(t, 0.0),
                heavy_module_order.get(t.split(".", 1)[0], 50),
                t,
            )
        )
    return targets, import_errors


def _init_worker() -> None:
    _sanitize_git_test_env()
    # Hard default: zero live LLM invocations inside standard T0/T1 test suites.
    os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    if str(_TESTS_DIR) not in sys.path:
        sys.path.insert(0, str(_TESTS_DIR))


def _execute_target(target: str) -> dict[str, Any]:
    buf = io.StringIO()
    loader = unittest.defaultTestLoader
    t0 = time.monotonic()
    suite = loader.loadTestsFromName(target)
    runner = unittest.TextTestRunner(stream=buf, verbosity=1, buffer=True)
    result = runner.run(suite)
    dt = time.monotonic() - t0
    return {
        "target": target,
        "run": result.testsRun,
        "failures": [(str(t), tb) for t, tb in result.failures],
        "errors": [(str(t), tb) for t, tb in result.errors],
        "skipped": [(str(t), reason) for t, reason in result.skipped],
        "duration_s": dt,
        "ok": result.wasSuccessful(),
    }


def _run_desktop_checks(include_smoke: bool) -> dict[str, Any]:
    npm_cmd = shutil.which("npm.cmd") or shutil.which("npm") or ("npm.cmd" if os.name == "nt" else "npm")
    steps = [
        ("typecheck", [npm_cmd, "run", "typecheck"]),
        ("test:unit", [npm_cmd, "run", "test:unit"]),
    ]
    if include_smoke:
        steps.append(("test:smoke", [npm_cmd, "run", "test:smoke"]))

    t0 = time.monotonic()
    outputs: list[str] = []
    for label, cmd in steps:
        res = subprocess.run(
            cmd,
            cwd=str(_DESKTOP_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        outputs.append(f"[desktop:{label}] exit={res.returncode}\n{res.stdout}{res.stderr}")
        if res.returncode != 0:
            return {
                "ok": False,
                "failed_step": label,
                "duration_s": time.monotonic() - t0,
                "output": "\n".join(outputs),
            }
    return {
        "ok": True,
        "failed_step": None,
        "duration_s": time.monotonic() - t0,
        "output": "\n".join(outputs),
    }


def _build_parser() -> argparse.ArgumentParser:
    cpu = os.cpu_count() or 4
    p = argparse.ArgumentParser(
        prog="run_parallel",
        description="Run Nice unittest suite across multiple worker processes (pure stdlib).",
    )
    p.add_argument("filters", nargs="*", help="Optional substring filters on test IDs (e.g. test_mission_m2).")
    p.add_argument(
        "-w",
        "--workers",
        type=int,
        default=max(2, min(cpu, 12)),
        help="Number of worker processes (default: min(cpu_count, 12)).",
    )
    p.add_argument("-p", "--pattern", default="test_*.py", help="Test filename glob pattern (default: test_*.py).")
    p.add_argument("--by-file", action="store_true", help="Shard by test module instead of individual test cases.")
    p.add_argument(
        "--tier",
        choices=("t0", "t1"),
        default=None,
        help="Run a specific zero-LLM test tier (`t0`: pure logic/invariants; `t1`: real-adapter protocol mock suites).",
    )
    p.add_argument(
        "--fast",
        action="store_true",
        help="Fast dev-loop suite (skips heavy protocol soak suites; pairs well with --desktop).",
    )
    p.add_argument(
        "--desktop",
        action="store_true",
        help="Also run Desktop typecheck + unit tests in parallel with Python tests.",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="Run FULL Python parallel suite + Desktop typecheck, unit tests, and Electron smoke tests concurrently.",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="Print every completed test target with duration.")
    p.add_argument("-f", "--failfast", action="store_true", help="Stop scheduling remaining tests on first failure.")
    p.add_argument(
        "--slowest",
        type=int,
        default=5,
        help="Print the N slowest completed test targets (default: 5, set 0 to disable).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    _sanitize_git_test_env()
    os.environ["NICE_ALLOW_LIVE_MODELS"] = "0"
    args = _build_parser().parse_args(argv)
    os.chdir(_REPO_ROOT)

    fast_mode = bool(args.fast and not args.all)
    run_desktop = bool(args.desktop or args.all)
    include_smoke = bool(args.all)

    targets, import_errors = _discover_test_targets(
        pattern=args.pattern,
        filters=list(args.filters),
        by_file=bool(args.by_file),
        fast=fast_mode,
        tier=args.tier,
    )
    if import_errors:
        print(f"Import errors detected ({len(import_errors)}): {', '.join(import_errors)}", file=sys.stderr)
        return 2
    if not targets:
        print("No matching tests found.", file=sys.stderr)
        return 5

    parallel_targets = [t for t in targets if t not in _SOLO_TIMING_SENSITIVE]
    solo_targets = [t for t in targets if t in _SOLO_TIMING_SENSITIVE]

    workers = max(1, min(int(args.workers), max(1, len(parallel_targets))))
    mode_label = "module" if args.by_file else "case"
    extra = []
    if fast_mode and not args.filters:
        extra.append("fast dev profile")
    if run_desktop:
        extra.append("desktop+smoke" if include_smoke else "desktop typecheck+unit")
    extra_txt = f" [{', '.join(extra)}]" if extra else ""
    print(
        f"Running {len(targets)} {mode_label} target(s) across {workers} worker(s)"
        + (f" (+ {len(solo_targets)} timing-sensitive solo)" if solo_targets else "")
        + f"{extra_txt}...",
        flush=True,
    )

    t_start = time.monotonic()
    total_tests = 0
    all_failures: list[tuple[str, str]] = []
    all_errors: list[tuple[str, str]] = []
    all_skipped: list[tuple[str, str]] = []
    timings: list[tuple[float, str]] = []
    completed = 0
    aborted = False
    desktop_result: dict[str, Any] | None = None

    def _record_result(res: dict[str, Any]) -> None:
        nonlocal completed, total_tests
        completed += 1
        total_tests += int(res["run"])
        all_failures.extend(res["failures"])
        all_errors.extend(res["errors"])
        all_skipped.extend(res["skipped"])
        timings.append((float(res["duration_s"]), str(res["target"])))

        status = "OK"
        if res["errors"]:
            status = "ERROR"
        elif res["failures"]:
            status = "FAIL"
        elif res["skipped"] and int(res["run"]) == len(res["skipped"]):
            status = "SKIP"

        if args.verbose or status in ("FAIL", "ERROR"):
            print(
                f"[{completed}/{len(targets)}] {status:5s} ({res['duration_s']:.2f}s) {res['target']}",
                flush=True,
            )
        elif completed % 20 == 0 or completed == len(targets):
            print(
                f"  progress: {completed}/{len(targets)} targets done ({time.monotonic() - t_start:.1f}s)",
                flush=True,
            )

    desktop_executor: ThreadPoolExecutor | None = None
    desktop_future = None

    try:
        # Run timing-sensitive solo targets BEFORE heavy pool bursts or Desktop builds,
        # so multi-worktree sleep windows aren't starved by concurrent Vite/Electron/Windows AV churn.
        if solo_targets and not aborted:
            with ProcessPoolExecutor(max_workers=1, initializer=_init_worker) as solo_pool:
                for tgt in solo_targets:
                    res = solo_pool.submit(_execute_target, tgt).result()
                    _record_result(res)
                    if args.failfast and (res["failures"] or res["errors"]):
                        aborted = True
                        break

        if run_desktop and not aborted and (_DESKTOP_DIR / "package.json").is_file():
            desktop_executor = ThreadPoolExecutor(max_workers=1)
            desktop_future = desktop_executor.submit(_run_desktop_checks, include_smoke)

        if parallel_targets and not aborted:
            with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker) as pool:
                future_map = {pool.submit(_execute_target, tgt): tgt for tgt in parallel_targets}
                for fut in as_completed(future_map):
                    res = fut.result()
                    _record_result(res)
                    if args.failfast and (res["failures"] or res["errors"]):
                        aborted = True
                        for pending in future_map:
                            pending.cancel()
                        break

        if desktop_future is not None:
            desktop_result = desktop_future.result()
    finally:
        if desktop_executor is not None:
            desktop_executor.shutdown(wait=True)

    elapsed = time.monotonic() - t_start

    for label, tb in all_failures:
        print(f"\n{'=' * 70}\nFAIL: {label}\n{'-' * 70}\n{tb}", file=sys.stderr)
    for label, tb in all_errors:
        print(f"\n{'=' * 70}\nERROR: {label}\n{'-' * 70}\n{tb}", file=sys.stderr)
    if desktop_result is not None and not desktop_result["ok"]:
        print(f"\n{'=' * 70}\nDESKTOP CHECK FAILED ({desktop_result['failed_step']})\n{'-' * 70}\n{desktop_result['output']}", file=sys.stderr)

    if args.slowest > 0 and timings:
        print(f"\nTop {min(args.slowest, len(timings))} slowest target(s):")
        for dt_s, tgt_name in sorted(timings, reverse=True)[: args.slowest]:
            print(f"  {dt_s:6.2f}s  {tgt_name}")

    print(f"\n{'-' * 70}")
    desktop_summary = ""
    if desktop_result is not None:
        desktop_summary = f", desktop={'OK' if desktop_result['ok'] else 'FAILED'} ({desktop_result['duration_s']:.1f}s)"
    print(f"Ran {total_tests} Python tests in {elapsed:.3f}s (workers={workers}{desktop_summary})")

    desktop_failed = desktop_result is not None and not desktop_result["ok"]
    if all_failures or all_errors or desktop_failed:
        parts = []
        if all_failures:
            parts.append(f"failures={len(all_failures)}")
        if all_errors:
            parts.append(f"errors={len(all_errors)}")
        if desktop_failed:
            parts.append("desktop_failed=1")
        if all_skipped:
            parts.append(f"skipped={len(all_skipped)}")
        print(f"FAILED ({', '.join(parts)})")
        return 1

    if all_skipped:
        print(f"OK (skipped={len(all_skipped)})")
    else:
        print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
