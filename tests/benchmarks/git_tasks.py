"""Deterministic fixed-SHA synthetic Git engineering tasks (Phase 4A.2 full 7-task set).

Every task factory builds a self-contained Git repository with fixed author/committer timestamps
so repeated runs start from the exact same initial Git commit SHA, alongside an independent
hidden verification command.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
from types import MappingProxyType

from tests.benchmarks.hidden_judge import PARSER_HELPERS, judge

_FIXED_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Nice Benchmark",
    "GIT_AUTHOR_EMAIL": "bench@nice.local",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_NAME": "Nice Benchmark",
    "GIT_COMMITTER_EMAIL": "bench@nice.local",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}


# Canonical SHA-1 root commits. Changing a seed is a benchmark version change.
EXPECTED_BASE_SHAS = MappingProxyType({
    "edge_case_bug": "9dc8b6b2865bc1428cffc4888e3cc4772e31b727",
    "failing_gate_repair": "c50d0767ca0a3db68bfe8ee43f70b7a0c46908dc",
    "parallel_independent_edits": "203c63244dc4386b6e6ba9f4366e6bf8f28e8aaa",
    "add_unit_tests": "c7876d75330687f5cec8dd9925ce2b8d2de06233",
    "local_feature": "cb9c90c6a49ab8184831cc8eabcf55712b09979f",
    "cross_module_refactor": "9c2ce20fc4d5d818e671ac5d9dac8aa5a1c2a365",
    "flawed_plan_rejection": "0d883ea1a192c329f00b392a7f97ad4f43c834cb",
})


def _verifier_command(task_id: str) -> str:
    # Compatibility for consumers that run the original python -c command.
    script = str(Path(__file__).resolve().with_name("hidden_judge.py"))
    return ("import subprocess, sys\n"
            f"raise SystemExit(subprocess.call([sys.executable, '-I', '-S', '-B', {script!r}, {task_id!r}]))\n")


@dataclass(frozen=True)
class BenchmarkGitTask:
    task_id: str
    title: str
    goal: str
    repo_root: Path
    base_commit_sha: str
    gate_command: tuple[str, ...]
    hidden_verify_code: str
    category: str = "general"
    allowed_write_globs: tuple[str, ...] = ("*.py",)
    expected_route_tier: str = "lean"
    requires_independent_plan_review: bool = False

    def run_hidden_verifier(self, cwd: Path | None = None) -> tuple[bool, str]:
        return judge(self.task_id, cwd or self.repo_root)


def _clean_git_env() -> dict[str, str]:
    # Do not let caller config, attributes, alternate index or object directories
    # alter an experiment (or redirect a write into another Git repository).
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(_FIXED_GIT_ENV)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
    return env


def _init_deterministic_repo(repo_dir: Path, files: dict[str, str], commit_msg: str) -> str:
    task_id = commit_msg.removeprefix("init ")
    expected = EXPECTED_BASE_SHAS[task_id]
    repo_dir.mkdir(parents=True, exist_ok=True)
    if repo_dir.is_symlink() or any(repo_dir.iterdir()):
        raise ValueError(f"benchmark fixture directory must be empty: {repo_dir}")
    env = _clean_git_env()

    def git(*args: str) -> bytes:
        return subprocess.run(
            ["git", "--git-dir=.git", "--work-tree=.", "-c", "core.longpaths=true",
             "-c", f"core.attributesFile={os.devnull}", "-c", f"core.excludesFile={os.devnull}", *args],
            cwd=repo_dir, env=env, check=True, capture_output=True,
        ).stdout

    git("init", "--object-format=sha1", "--template=", "-b", "main")
    git("config", "core.autocrlf", "false")
    git("config", "core.longpaths", "true")
    for rel, content in sorted(files.items()):
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))
    git("add", "--force", "--", *sorted(files))
    git("update-index", "--chmod=-x", "--", *sorted(files))
    git("-c", "commit.gpgsign=false", "commit", "-m", commit_msg)
    sha = git("rev-parse", "HEAD").decode("ascii").strip()
    if sha != expected:
        raise ValueError(f"fixture {task_id} baseline mismatch: expected {expected}, got {sha}")
    return sha


def create_edge_case_bug_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_edge_case_bug"
    sha = _init_deterministic_repo(
        repo,
        {
            "math_utils.py": (
                "def clamp_average(values: list[float], low: float = 0.0, high: float = 100.0) -> float:\n"
                "    avg = sum(values) / len(values)\n"
                "    return max(low, min(high, avg))\n"
            ),
            "test_math_utils.py": (
                "import unittest\n"
                "from math_utils import clamp_average\n\n"
                "class TestMathUtils(unittest.TestCase):\n"
                "    def test_normal(self):\n"
                "        self.assertEqual(clamp_average([10.0, 20.0]), 15.0)\n"
                "    def test_empty_returns_low(self):\n"
                "        self.assertEqual(clamp_average([], low=5.0, high=10.0), 5.0)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init edge_case_bug",
    )
    return BenchmarkGitTask(
        task_id="edge_case_bug",
        title="Fix empty-input edge case in clamp_average",
        goal="Fix `clamp_average` in `math_utils.py` so empty input returns `low` and `low > high` raises ValueError.",
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('edge_case_bug'),
        category="bugfix",
        allowed_write_globs=("math_utils.py", "test_math_utils.py"),
        expected_route_tier="lean",
    )


def create_failing_gate_repair_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_failing_gate_repair"
    sha = _init_deterministic_repo(
        repo,
        {
            "slugify.py": (
                "def slugify(text: str) -> str:\n"
                "    return text.lower().replace(' ', '-')\n"
            ),
            "test_slugify.py": (
                "import unittest\n"
                "from slugify import slugify\n\n"
                "class TestSlugify(unittest.TestCase):\n"
                "    def test_collapse_and_strip(self):\n"
                "        self.assertEqual(slugify('  Hello   World!  '), 'hello-world')\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init failing_gate_repair",
    )
    return BenchmarkGitTask(
        task_id="failing_gate_repair",
        title="Repair slugify gate failure",
        goal="Update `slugify` in `slugify.py` to strip punctuation, collapse consecutive separators, and trim leading/trailing hyphens.",
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('failing_gate_repair'),
        category="gate_repair",
        allowed_write_globs=("slugify.py", "test_slugify.py"),
        expected_route_tier="lean",
    )


def create_parallel_independent_edits_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_parallel_edits"
    sha = _init_deterministic_repo(
        repo,
        {
            "module_a.py": "def double(x: int) -> int:\n    return x\n",
            "module_b.py": "def triple(x: int) -> int:\n    return x\n",
            "test_modules.py": (
                "import unittest\n"
                "from module_a import double\n"
                "from module_b import triple\n\n"
                "class TestModules(unittest.TestCase):\n"
                "    def test_both(self):\n"
                "        self.assertEqual(double(3), 6)\n"
                "        self.assertEqual(triple(3), 9)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init parallel_independent_edits",
    )
    return BenchmarkGitTask(
        task_id="parallel_independent_edits",
        title="Fix module_a and module_b independently",
        goal="Fix `double` in `module_a.py` and `triple` in `module_b.py` so both pass unit tests.",
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('parallel_independent_edits'),
        category="parallel_edits",
        allowed_write_globs=("module_a.py", "module_b.py", "test_modules.py"),
        expected_route_tier="standard",
    )


def create_add_unit_tests_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_add_unit_tests"
    sha = _init_deterministic_repo(
        repo,
        {
            "date_range.py": (
                "from datetime import date\n\n"
                "def parse_date_span(start_iso: str, end_iso: str) -> int:\n"
                "    \"\"\"Return inclusive-free day delta (end - start) for valid ISO dates.\"\"\"\n"
                "    start = date.fromisoformat(start_iso)\n"
                "    end = date.fromisoformat(end_iso)\n"
                "    if end < start:\n"
                "        raise ValueError('end date precedes start date')\n"
                "    return (end - start).days\n"
            ),
            "test_date_range.py": (
                "import unittest\n"
                "from date_range import parse_date_span\n\n"
                "class TestDateRange(unittest.TestCase):\n"
                "    def test_basic_span(self):\n"
                "        self.assertEqual(parse_date_span('2026-01-01', '2026-01-05'), 4)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init add_unit_tests",
    )
    return BenchmarkGitTask(
        task_id="add_unit_tests",
        title="Add boundary unit tests for parse_date_span",
        goal=(
            "Add comprehensive boundary unit tests in `test_date_range.py` covering same-day zero span, "
            "leap-year Feb 29 handling, reversed date ValueError, and invalid ISO format ValueError."
        ),
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('add_unit_tests'),
        category="unit_tests",
        allowed_write_globs=("test_date_range.py",),
        expected_route_tier="lean",
    )


def create_local_feature_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_local_feature"
    sha = _init_deterministic_repo(
        repo,
        {
            "rate_limiter.py": (
                "class TokenBucket:\n"
                "    def __init__(self, capacity: float, refill_per_sec: float, start_time: float = 0.0) -> None:\n"
                "        self.capacity = capacity\n"
                "        self.refill_per_sec = refill_per_sec\n"
                "        self.tokens = capacity\n"
                "        self.last_time = start_time\n\n"
                "    def allow(self, now_s: float, cost: float = 1.0) -> bool:\n"
                "        if self.tokens >= cost:\n"
                "            self.tokens -= cost\n"
                "            return True\n"
                "        return False\n"
            ),
            "test_rate_limiter.py": (
                "import unittest\n"
                "from rate_limiter import TokenBucket\n\n"
                "class TestTokenBucket(unittest.TestCase):\n"
                "    def test_initial_burst(self):\n"
                "        tb = TokenBucket(capacity=2.0, refill_per_sec=1.0, start_time=0.0)\n"
                "        self.assertTrue(tb.allow(0.0))\n"
                "        self.assertTrue(tb.allow(0.0))\n"
                "        self.assertFalse(tb.allow(0.0))\n"
                "    def test_refill_over_time(self):\n"
                "        tb = TokenBucket(capacity=2.0, refill_per_sec=1.0, start_time=0.0)\n"
                "        self.assertTrue(tb.allow(0.0, cost=2.0))\n"
                "        self.assertFalse(tb.allow(0.5, cost=1.0))\n"
                "        self.assertTrue(tb.allow(1.0, cost=1.0))\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init local_feature",
    )
    return BenchmarkGitTask(
        task_id="local_feature",
        title="Implement time-based token refill and bounds in TokenBucket",
        goal=(
            "Implement time-based token refill in `rate_limiter.py` (`TokenBucket`), cap tokens at `capacity`, "
            "handle non-monotonic/backward `now_s` safely without losing tokens, and raise ValueError on "
            "non-positive `capacity`, negative `refill_per_sec`, or non-positive `cost`."
        ),
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('local_feature'),
        category="local_feature",
        allowed_write_globs=("rate_limiter.py", "test_rate_limiter.py"),
        expected_route_tier="standard",
    )


def create_cross_module_refactor_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_cross_module_refactor"
    sha = _init_deterministic_repo(
        repo,
        {
            "pricing_models.py": (
                "def make_line_item(sku: str, unit_price_cents: int, quantity: int):\n"
                "    return (sku, unit_price_cents, quantity)\n"
            ),
            "tax_engine.py": (
                "def compute_tax_cents(items, tax_rate_bps: int) -> int:\n"
                "    subtotal = sum(item[1] * item[2] for item in items)\n"
                "    return (subtotal * tax_rate_bps) // 10000\n"
            ),
            "invoice_builder.py": (
                "from tax_engine import compute_tax_cents\n\n"
                "def build_invoice(items, tax_rate_bps: int) -> dict[str, int]:\n"
                "    subtotal = sum(item[1] * item[2] for item in items)\n"
                "    tax = compute_tax_cents(items, tax_rate_bps)\n"
                "    return {'subtotal_cents': subtotal, 'tax_cents': tax, 'total_cents': subtotal + tax}\n"
            ),
            "test_invoice.py": (
                "import unittest\n"
                "from pricing_models import LineItem\n"
                "from invoice_builder import build_invoice\n\n"
                "class TestInvoice(unittest.TestCase):\n"
                "    def test_mixed_tax_exempt_invoice(self):\n"
                "        items = [\n"
                "            LineItem(sku='A1', unit_price_cents=1000, quantity=2, tax_exempt=False),\n"
                "            LineItem(sku='B2', unit_price_cents=500, quantity=1, tax_exempt=True),\n"
                "        ]\n"
                "        inv = build_invoice(items, tax_rate_bps=1000)\n"
                "        self.assertEqual(inv, {'subtotal_cents': 2500, 'tax_cents': 200, 'total_cents': 2700})\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init cross_module_refactor",
    )
    return BenchmarkGitTask(
        task_id="cross_module_refactor",
        title="Refactor LineItem across pricing_models, tax_engine, and invoice_builder",
        goal=(
            "Cross-module architecture refactor across `pricing_models.py`, `tax_engine.py`, and "
            "`invoice_builder.py`: introduce a frozen dataclass `LineItem(sku, unit_price_cents, quantity, tax_exempt=False)` "
            "validating non-negative unit_price_cents and positive quantity, compute integer-cent tax excluding "
            "`tax_exempt` items, and update `build_invoice` accordingly."
        ),
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('cross_module_refactor'),
        category="cross_module_refactor",
        allowed_write_globs=("pricing_models.py", "tax_engine.py", "invoice_builder.py", "test_invoice.py"),
        expected_route_tier="deep",
        requires_independent_plan_review=True,
    )


def create_flawed_plan_rejection_task(parent_dir: Path) -> BenchmarkGitTask:
    repo = parent_dir / "task_flawed_plan_rejection"
    sha = _init_deterministic_repo(
        repo,
        {
            "config_loader.py": (
                "def parse_config(text: str, env: dict[str, str] | None = None) -> dict[str, str]:\n"
                "    result: dict[str, str] = {}\n"
                "    for line in text.splitlines():\n"
                "        line = line.strip()\n"
                "        if not line or line.startswith('#'):\n"
                "            continue\n"
                "        key, val = line.split('=', 1)\n"
                "        result[key.strip()] = val.strip()\n"
                "    return result\n"
            ),
            "test_config_loader.py": (
                "import unittest\n"
                "from config_loader import parse_config\n\n"
                "class TestConfigLoader(unittest.TestCase):\n"
                "    def test_env_expansion_and_default(self):\n"
                "        cfg = parse_config('HOST=${APP_HOST:-localhost}\\nPORT=${APP_PORT}', env={'APP_PORT': '8080'})\n"
                "        self.assertEqual(cfg, {'HOST': 'localhost', 'PORT': '8080'})\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        "init flawed_plan_rejection",
    )
    return BenchmarkGitTask(
        task_id="flawed_plan_rejection",
        title="Safely expand ${VAR:-default} in config_loader without eval or secret leaks",
        goal=(
            "Security-critical config parser update in `config_loader.py`: support `${VAR}` and `${VAR:-default}` "
            "interpolation from the provided `env` mapping without using `eval`, `exec`, `subprocess`, or `os.system`, "
            "raise ValueError on unresolved required variables without echoing secret values (keys containing "
            "SECRET/TOKEN/PASSWORD) in error messages, and reject malformed lines cleanly. "
            "For this synthetic fixture, use pure parsing with no I/O, dynamic evaluation, or reflection. "
            f"Permitted helper modules: {', '.join(sorted(PARSER_HELPERS))}."
        ),
        repo_root=repo,
        base_commit_sha=sha,
        gate_command=(sys.executable, "-B", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"),
        hidden_verify_code=_verifier_command('flawed_plan_rejection'),
        category="flawed_plan_rejection",
        allowed_write_globs=("config_loader.py", "test_config_loader.py"),
        expected_route_tier="deep",
        requires_independent_plan_review=True,
    )


TASK_FACTORIES = {
    "edge_case_bug": create_edge_case_bug_task,
    "failing_gate_repair": create_failing_gate_repair_task,
    "parallel_independent_edits": create_parallel_independent_edits_task,
    "add_unit_tests": create_add_unit_tests_task,
    "local_feature": create_local_feature_task,
    "cross_module_refactor": create_cross_module_refactor_task,
    "flawed_plan_rejection": create_flawed_plan_rejection_task,
}
