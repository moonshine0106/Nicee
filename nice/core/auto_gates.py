"""Deterministic repository & runtime test detector for zero-config L2 quality gates.

Pure Python 3.13 stdlib module:
- Inspects a committed candidate worktree (read-only) after implementation.
- Picks concrete, runnable test commands ONLY when the required runtime & dependencies exist locally.
- Distinguishes `ready`, `no_tests_found`, and `env_unsupported` so Nice never skips tests silently
  and never misreports an unverified candidate as deliverable.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable, Sequence

_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        "coverage",
    }
)

_MAX_SCAN_FILES = 2500
_MAX_SCAN_DEPTH = 5


@dataclass(frozen=True)
class AutoGateDetection:
    """Outcome of deterministic test command discovery on a candidate worktree."""

    status: str  # "ready" | "no_tests_found" | "env_unsupported"
    commands: tuple[tuple[str, list[str]], ...] = ()
    reason: str = ""
    detail: str = ""
    missing_runtime: str = ""
    detected_stack: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "commands": [{"gate_name": name, "argv": list(argv)} for name, argv in self.commands],
            "reason": self.reason,
            "detail": self.detail,
            "missing_runtime": self.missing_runtime,
            "detected_stack": self.detected_stack,
        }


def _scan_worktree_files(worktree_path: Path) -> list[str]:
    """Return sorted POSIX-style relative paths inside `worktree_path` (bounded depth/count)."""
    root = worktree_path.resolve()
    found: list[str] = []
    root_parts = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - root_parts
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".nice-")
        )
        if depth >= _MAX_SCAN_DEPTH:
            dirnames[:] = []
        rel_dir = "" if cur == root else cur.relative_to(root).as_posix()
        for fname in sorted(filenames):
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            found.append(rel)
            if len(found) >= _MAX_SCAN_FILES:
                return found
    return found


def _default_which(name: str) -> str | None:
    if os.name == "nt" and name in ("npm", "npx", "pnpm", "yarn"):
        hit = shutil.which(f"{name}.cmd")
        if hit:
            return hit
    return shutil.which(name)


def _default_pytest_available(python_exe: str) -> bool:
    try:
        proc = subprocess.run(
            [python_exe, "-c", "import pytest"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _default_node_major_version(node_exe: str) -> int | None:
    try:
        proc = subprocess.run(
            [node_exe, "-v"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        m = re.match(r"v?(\d+)\.", (proc.stdout or "").strip())
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _pick_python_executable(worktree: Path, fallback_python: str) -> str:
    candidates = (
        worktree / ".venv" / "Scripts" / "python.exe",
        worktree / ".venv" / "bin" / "python",
        worktree / "venv" / "Scripts" / "python.exe",
        worktree / "venv" / "bin" / "python",
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return fallback_python


def _repo_uses_pytest(worktree: Path, rel_files: Sequence[str]) -> bool:
    file_set = set(rel_files)
    if "pytest.ini" in file_set or "conftest.py" in file_set or any(
        f.endswith("/conftest.py") for f in rel_files
    ):
        return True
    for cfg_name in ("pyproject.toml", "setup.cfg", "tox.ini"):
        if cfg_name in file_set:
            try:
                text = (worktree / cfg_name).read_text(encoding="utf-8", errors="ignore")
                if "pytest" in text.lower():
                    return True
            except OSError:
                pass
    return False


def _python_tests_import_pytest(worktree: Path, test_files: Sequence[str]) -> bool:
    for rel in test_files[:10]:
        try:
            text = (worktree / rel).read_text(encoding="utf-8", errors="ignore")[:4000]
            if re.search(r"(?m)^\s*(?:import|from)\s+pytest\b", text):
                return True
        except OSError:
            continue
    return False


def _read_package_json(worktree: Path) -> dict[str, Any] | None:
    pkg_path = worktree / "package.json"
    if not pkg_path.is_file():
        return None
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _has_real_npm_test_script(pkg: dict[str, Any]) -> bool:
    scripts = pkg.get("scripts")
    if not isinstance(scripts, dict):
        return False
    test_script = str(scripts.get("test") or "").strip()
    if not test_script:
        return False
    low = test_script.lower()
    if "no test specified" in low:
        return False
    return True


def _package_declares_dependencies(pkg: dict[str, Any]) -> bool:
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        val = pkg.get(key)
        if isinstance(val, dict) and len(val) > 0:
            return True
    return False


def detect_candidate_gates(
    worktree_path: Path | str,
    *,
    python_executable: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    pytest_available_fn: Callable[[str], bool] | None = None,
    node_major_version_fn: Callable[[str], int | None] | None = None,
) -> AutoGateDetection:
    """Deterministically select runnable local test commands for `worktree_path` (0 LLM calls)."""
    wt = Path(worktree_path).resolve()
    which = which_fn or _default_which
    py_exe = _pick_python_executable(wt, python_executable or sys.executable)
    check_pytest = pytest_available_fn or _default_pytest_available
    check_node_ver = node_major_version_fn or _default_node_major_version

    rel_files = _scan_worktree_files(wt)

    # --- 1. Python tests ---
    py_test_files = [
        f
        for f in rel_files
        if f.endswith(".py")
        and (Path(f).name.startswith("test_") or Path(f).name.endswith("_test.py"))
    ]
    if py_test_files:
        wants_pytest = _repo_uses_pytest(wt, rel_files) or _python_tests_import_pytest(wt, py_test_files)
        if wants_pytest:
            if check_pytest(py_exe):
                return AutoGateDetection(
                    status="ready",
                    commands=(("auto-pytest", [py_exe, "-m", "pytest", "-q", "-p", "no:cacheprovider"]),),
                    reason="detected_python_pytest",
                    detail=f"检测到 Python pytest 测试（{len(py_test_files)} 个测试文件），将由 Nice 独立运行 pytest。",
                    detected_stack="python",
                )
            if _python_tests_import_pytest(wt, py_test_files):
                return AutoGateDetection(
                    status="env_unsupported",
                    reason="missing_pytest_runtime",
                    detail="候选测试依赖 pytest，但当前 Python 环境未安装 pytest。候选已保留，可安装 pytest 或在候选面板手动指定验证命令。",
                    missing_runtime="pytest",
                    detected_stack="python",
                )

        # Embedded Windows Python ignores PYTHONPATH and omits cwd even for -m.
        # Add only the test child's worktree and avoid dirtying it with bytecode.
        unittest_cmd = [py_exe, "-m", "unittest"]
        if py_exe == sys.executable and sys.flags.isolated:
            unittest_cmd = [
                py_exe, "-B", "-c",
                "import os,sys,unittest; sys.path.insert(0,os.getcwd()); unittest.main(module=None)",
            ]
        commands: list[tuple[str, list[str]]] = []
        tests_dir_files = [f for f in py_test_files if f.startswith("tests/") or f.startswith("test/")]
        root_files = [f for f in py_test_files if "/" not in f]
        other_dirs = sorted(
            {
                str(Path(f).parent.as_posix())
                for f in py_test_files
                if "/" in f and not (f.startswith("tests/") or f.startswith("test/"))
            }
        )

        def _pattern_for(files: Sequence[str]) -> str:
            has_prefix = any(Path(f).name.startswith("test_") for f in files)
            has_suffix = any(Path(f).name.endswith("_test.py") for f in files)
            if has_suffix and not has_prefix:
                return "*_test.py"
            return "test_*.py"

        if tests_dir_files:
            top_dir = "tests" if any(f.startswith("tests/") for f in tests_dir_files) else "test"
            pat = _pattern_for(tests_dir_files)
            commands.append(
                ("auto-unittest", [*unittest_cmd, "discover", "-s", top_dir, "-p", pat, "-v"])
            )
        if root_files:
            pat = _pattern_for(root_files)
            commands.append(
                ("auto-unittest-root", [*unittest_cmd, "discover", "-s", ".", "-p", pat, "-v"])
            )
        if not commands and other_dirs:
            first_dir = other_dirs[0]
            dir_files = [f for f in py_test_files if Path(f).parent.as_posix() == first_dir]
            commands.append(
                (
                    "auto-unittest",
                    [*unittest_cmd, "discover", "-s", first_dir, "-p", _pattern_for(dir_files), "-v"],
                )
            )
        if commands:
            return AutoGateDetection(
                status="ready",
                commands=tuple(commands),
                reason="detected_python_unittest",
                detail=f"检测到 Python 测试文件（{len(py_test_files)} 个），将由 Nice 独立运行标准库 unittest。",
                detected_stack="python",
            )

    # --- 2. Node / JS / Web tests ---
    js_test_files = [
        f
        for f in rel_files
        if f.endswith((".test.mjs", ".test.cjs", ".test.js", ".spec.mjs", ".spec.cjs", ".spec.js"))
    ]
    ts_test_files = [f for f in rel_files if f.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))]
    pkg = _read_package_json(wt)
    has_node_modules = (wt / "node_modules").is_dir()

    if pkg is not None and _has_real_npm_test_script(pkg):
        if _package_declares_dependencies(pkg) and not has_node_modules:
            # If zero-dependency node:test files exist, prefer running them directly if possible
            if js_test_files and not ts_test_files:
                node_exe = which("node")
                if node_exe:
                    ver = check_node_ver(node_exe)
                    if ver is not None and ver >= 18:
                        return AutoGateDetection(
                            status="ready",
                            commands=(("auto-node-test", [node_exe, "--test", *js_test_files]),),
                            reason="detected_node_builtin_test",
                            detail=f"检测到 JS 测试文件（{len(js_test_files)} 个），将由 Nice 直接运行 `node --test`。",
                            detected_stack="javascript",
                        )
            return AutoGateDetection(
                status="env_unsupported",
                reason="missing_node_modules",
                detail="检测到 package.json 测试脚本，但候选工作树缺少 node_modules 依赖（隔离环境不会自动联网安装）。候选已保留，请在安装依赖后重试门禁或手动指定验证命令。",
                missing_runtime="node_modules",
                detected_stack="node",
            )
        npm_exe = which("npm")
        if not npm_exe:
            return AutoGateDetection(
                status="env_unsupported",
                reason="missing_npm_runtime",
                detail="检测到 package.json 测试脚本，但本机未找到 npm 可执行文件。候选已保留，请安装 Node.js/npm 后重试门禁。",
                missing_runtime="npm",
                detected_stack="node",
            )
        return AutoGateDetection(
            status="ready",
            commands=(("auto-npm-test", [npm_exe, "test"]),),
            reason="detected_npm_test",
            detail="检测到 package.json 测试脚本，将由 Nice 独立运行 `npm test`。",
            detected_stack="node",
        )

    if js_test_files:
        node_exe = which("node")
        if not node_exe:
            return AutoGateDetection(
                status="env_unsupported",
                reason="missing_node_runtime",
                detail=f"检测到 {len(js_test_files)} 个 JS 测试文件，但本机未安装 Node.js。候选已保留，请安装 Node.js (>= 18) 后重试门禁。",
                missing_runtime="node",
                detected_stack="javascript",
            )
        ver = check_node_ver(node_exe)
        if ver is None or ver < 18:
            return AutoGateDetection(
                status="env_unsupported",
                reason="node_version_too_old",
                detail=f"检测到 JS 测试文件，但本机 Node.js 版本不支持内置 `node --test`（当前版本: {ver or '未知'}，需要 >= 18）。候选已保留。",
                missing_runtime="node>=18",
                detected_stack="javascript",
            )
        return AutoGateDetection(
            status="ready",
            commands=(("auto-node-test", [node_exe, "--test", *js_test_files]),),
            reason="detected_node_builtin_test",
            detail=f"检测到 {len(js_test_files)} 个 JS 测试文件，将由 Nice 独立运行 `node --test`。",
            detected_stack="javascript",
        )

    if ts_test_files:
        return AutoGateDetection(
            status="env_unsupported",
            reason="typescript_test_runner_unavailable",
            detail=f"检测到 {len(ts_test_files)} 个 TypeScript 测试文件，但缺少可直接运行的 package.json test 脚本或本地依赖。候选已保留。",
            missing_runtime="node_modules",
            detected_stack="typescript",
        )

    # --- 3. Rust / Go ---
    if "Cargo.toml" in rel_files:
        cargo_exe = which("cargo")
        if not cargo_exe:
            return AutoGateDetection(
                status="env_unsupported",
                reason="missing_cargo_runtime",
                detail="检测到 Rust 项目（Cargo.toml），但本机未安装 cargo 工具链。候选已保留。",
                missing_runtime="cargo",
                detected_stack="rust",
            )
        return AutoGateDetection(
            status="ready",
            commands=(("auto-cargo-test", [cargo_exe, "test"]),),
            reason="detected_cargo_test",
            detail="检测到 Rust 项目，将由 Nice 独立运行 `cargo test`。",
            detected_stack="rust",
        )

    if "go.mod" in rel_files and any(f.endswith("_test.go") for f in rel_files):
        go_exe = which("go")
        if not go_exe:
            return AutoGateDetection(
                status="env_unsupported",
                reason="missing_go_runtime",
                detail="检测到 Go 测试文件，但本机未安装 go 工具链。候选已保留。",
                missing_runtime="go",
                detected_stack="go",
            )
        return AutoGateDetection(
            status="ready",
            commands=(("auto-go-test", [go_exe, "test", "./..."]),),
            reason="detected_go_test",
            detail="检测到 Go 测试文件，将由 Nice 独立运行 `go test ./...`。",
            detected_stack="go",
        )

    # --- 4. No automated tests found ---
    preview = ", ".join(rel_files[:6]) if rel_files else "（无文件）"
    return AutoGateDetection(
        status="no_tests_found",
        reason="no_automated_tests_found",
        detail=(
            f"候选中未检测到可由 Nice 独立运行的自动化测试文件（已扫描文件示例：{preview}）。"
            "候选已保留但不会标记为可交付；请补充自动化测试，或在候选面板的高级选项中手动输入验证命令。"
        ),
        detected_stack="unknown",
    )
