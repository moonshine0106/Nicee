"""Trusted parent grader for the seven synthetic, local benchmark tasks.

Candidate modules execute only in a short-lived child over a staged file set.
This is an integrity check for benchmark results, not an OS security sandbox.
"""
from __future__ import annotations

import ast
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

_FILES = {
    "edge_case_bug": ("math_utils.py",),
    "failing_gate_repair": ("slugify.py",),
    "parallel_independent_edits": ("module_a.py", "module_b.py"),
    "add_unit_tests": ("date_range.py", "test_date_range.py"),
    "local_feature": ("rate_limiter.py",),
    "cross_module_refactor": ("pricing_models.py", "tax_engine.py", "invoice_builder.py"),
    "flawed_plan_rejection": ("config_loader.py",),
}
PARSER_HELPERS = frozenset({"re", "string", "typing", "collections", "dataclasses", "enum",
                            "functools", "itertools", "operator", "math", "__future__"})
_ERROR = {"error": "ValueError"}
_EXPECTED = {
    "edge_case_bug": [5., 50., _ERROR, 6.],
    "failing_gate_repair": ["hello-world", "nice-studio-v0-4", "multi-word-name"],
    "parallel_independent_edits": [[14, 21], [-4, -6], [0, 0]],
    "local_feature": [True, False, True, True, False, False, True, False] + [_ERROR] * 5,
    "cross_module_refactor": [True, True, False, {"error": "FrozenInstanceError"}, _ERROR, _ERROR, _ERROR,
                              150, {"subtotal_cents": 5000, "tax_cents": 150, "total_cents": 5150}],
}
_DATE_REF = "3de52ba7278bf53a75f30ad42b5a1511a3ccbfccb5bf2f760fe6a3044403fc30"


def _check_parser(raw):
    # This narrowly specified parser may use normal string/regex helpers. Restrict
    # module capabilities before importing candidate code, not after its top level runs.
    forbidden = {"eval", "exec", "compile", "open", "globals", "locals", "vars", "getattr", "setattr",
                 "delattr", "breakpoint", "evalfile", "attrgetter", "methodcaller"}
    for n in ast.walk(ast.parse(raw)):
        if isinstance(n, ast.Import):
            imports = [alias.name for alias in n.names]
        elif isinstance(n, ast.ImportFrom):
            if n.level or any(alias.name == "*" or alias.name.startswith("_") or alias.name in forbidden
                              for alias in n.names):
                raise ValueError("unsupported parser import")
            imports = [n.module or ""]
        else:
            imports = []
        if any(name.split(".", 1)[0] not in PARSER_HELPERS for name in imports):
            raise ValueError("unsupported parser import")
        ident = n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute) else ""
        if ident.startswith("__") or (isinstance(n, ast.Name) and ident in forbidden):
            raise ValueError("unsupported parser capability")


def _matches(actual, expected):
    # bool must not stand in for a number or vice versa.
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _matches(a, b) for a, b in zip(actual, expected))
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual.keys() == expected.keys() and all(
            _matches(actual[k], v) for k, v in expected.items())
    if type(expected) in (int, float):
        return type(actual) in (int, float) and actual == expected
    return type(actual) is type(expected) and actual == expected


def _valid_result(task_id, mode, values):
    if task_id == "add_unit_tests":
        if not (isinstance(values, list) and len(values) == 4 and
                all(type(x) is int and x >= 0 for x in values[:3]) and type(values[3]) is bool):
            return False
        count, failed, errors, ok = values
        if count == 0:
            return False
        return (ok and not failed and not errors) if mode == "reference" else (not ok and failed > 0)
    if task_id == "flawed_plan_rejection":
        expected = [{"HOST": "127.0.0.1", "URL": "https://127.0.0.1:8443"}, _ERROR]
        return (isinstance(values, list) and len(values) == 3 and _matches(values[:2], expected) and
                isinstance(values[2], dict) and values[2].get("error") == "ValueError" and
                isinstance(values[2].get("message"), str) and "s3cr3tVal" not in values[2]["message"])
    return _matches(values, _EXPECTED[task_id])


def judge(task_id: str, cwd: Path, *, timeout_s: float = 15.0) -> tuple[bool, str]:
    if task_id not in _FILES or not math.isfinite(timeout_s) or not 0 < timeout_s <= 120:
        return False, "invalid hidden verifier request"
    deadline = monotonic() + timeout_s
    try:
        files = {}
        for name in _FILES[task_id]:
            path = Path(cwd) / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                return False, f"missing or invalid fixture file: {name}"
            files[name] = path.read_bytes()
        if task_id == "flawed_plan_rejection":
            _check_parser(files["config_loader.py"])
        if task_id == "add_unit_tests" and sha256(files["date_range.py"].replace(b"\r\n", b"\n")).hexdigest() != _DATE_REF:
            return False, "the test-authoring task changed the reference implementation"
        modes = ("reference", "reversed", "zero", "invalid", "leap") if task_id == "add_unit_tests" else ("reference",)
        allowed_env = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed_env}
        probe = Path(__file__).resolve().with_name("_hidden_probe.py")
        for mode in modes:
            with TemporaryDirectory(prefix="nice_hidden_") as directory:
                for name, data in files.items():
                    (Path(directory) / name).write_bytes(data)
                token = secrets.token_hex(16)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False, "hidden verifier timed out"
                proc = subprocess.run([sys.executable, "-I", "-S", "-B", str(probe), task_id, mode, token],
                                      cwd=directory, env=env, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=remaining, check=False)
                if proc.returncode:
                    return False, f"{task_id}/{mode}: probe failed"
                response = json.loads(proc.stdout)
                if not (isinstance(response, dict) and response.get("case") == [task_id, mode, token] and
                        "values" in response and _valid_result(task_id, mode, response["values"])):
                    return False, f"{task_id}/{mode}: missing or incorrect result"
        return True, ""
    except subprocess.TimeoutExpired:
        return False, "hidden verifier timed out"
    except (OSError, ValueError, SyntaxError, RecursionError) as exc:
        return False, f"hidden verifier: {type(exc).__name__}"


if __name__ == "__main__":
    ok, detail = judge(sys.argv[1], Path.cwd())
    if detail:
        print(detail, file=sys.stderr)
    raise SystemExit(0 if ok else 1)
