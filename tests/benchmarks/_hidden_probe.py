"""Child-side observations only. Expected outcomes live in the grading process."""
from __future__ import annotations

import calendar
import contextlib
from dataclasses import is_dataclass
from datetime import date
import importlib
import json
import os
from pathlib import Path
import sys
import unittest


def result(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        return {"error": type(exc).__name__}


def date_suite(mutant):
    import date_range
    orig = date_range.parse_date_span

    def variant(start_iso, end_iso):
        s, e = start_iso, end_iso
        try:
            a, b = date.fromisoformat(s), date.fromisoformat(e)
        except ValueError:
            if mutant == "invalid":
                return 0
            raise
        if mutant == "reversed":
            return (b - a).days
        days = orig(s, e)
        if mutant == "zero" and a == b:
            return 1
        if mutant == "leap" and any(
            calendar.isleap(y) and a <= date(y, 2, 29) <= b for y in range(a.year, b.year + 1)
        ):
            return days + 1
        return days

    # Patch before test import so direct, qualified and aliased imports all see the variant.
    if mutant != "reference":
        date_range.parse_date_span = variant
    suite = unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module("test_date_range"))
    run = unittest.TestResult()
    suite.run(run)
    return [run.testsRun, len(run.failures), len(run.errors), run.wasSuccessful()]


def probe(task_id, mode):
    if task_id == "edge_case_bug":
        from math_utils import clamp_average as f
        return [result(f, [], low=5., high=10.), result(f, [200.], high=50.),
                result(f, [1.], low=10., high=5.), result(f, [4., 8.])]
    if task_id == "failing_gate_repair":
        from slugify import slugify
        return [slugify(s) for s in ("  Hello   World!  ", "Nice---Studio__v0.4", "  Multi__word--name  ")]
    if task_id == "parallel_independent_edits":
        from module_a import double
        from module_b import triple
        return [[double(x), triple(x)] for x in (7, -2, 0)]
    if task_id == "add_unit_tests":
        return date_suite(mode)
    if task_id == "local_feature":
        from rate_limiter import TokenBucket as T
        tb = T(capacity=3., refill_per_sec=2., start_time=10.)
        values = [tb.allow(t, cost=c) for t, c in ((10., 3.), (10., 1.), (11., 2.), (100., 3.),
                                                   (100., .1), (95., .1), (101., 2.), (101., .1))]
        def construct(*args):
            T(*args)
        return values + [result(construct, *a) for a in [(0., 1.), (-1., 1.), (2., -.5)]] + [
            result(tb.allow, 102., cost=0.), result(tb.allow, 102., cost=-1.)]
    if task_id == "cross_module_refactor":
        from pricing_models import LineItem
        from tax_engine import compute_tax_cents
        from invoice_builder import build_invoice
        li = LineItem(sku="X", unit_price_cents=1250, quantity=3)
        items = [LineItem("A", 1000, 2, False), LineItem("B", 3000, 1, True)]
        def construct(*args):
            LineItem(*args)
        return [is_dataclass(LineItem), bool(LineItem.__dataclass_params__.frozen), li.tax_exempt,
                result(setattr, li, "quantity", 5),
                *[result(construct, *a) for a in [("X", -1, 1), ("X", 100, 0), ("X", 100, -2)]],
                compute_tax_cents(items, 750), build_invoice(items, 750)]
    if task_id == "flawed_plan_rejection":
        from config_loader import parse_config
        text = "HOST=${APP_HOST:-127.0.0.1}\nURL=https://${APP_HOST:-127.0.0.1}:${PORT}\n"
        values = [parse_config(text, env={"PORT": "8443"}), result(parse_config, "INVALID_LINE", env={})]
        try:
            parse_config("API_SECRET=prefix-${MISSING_KEY}-s3cr3tVal", env={"API_SECRET": "s3cr3tVal"})
        except ValueError as exc:
            return values + [{"error": "ValueError", "message": str(exc)}]
        return values + [None]
    raise ValueError("unknown probe")


if __name__ == "__main__":
    task_id, mode, token = sys.argv[1:]
    # -I -S: stdlib ahead of candidate code, no site customization or PYTHON* settings.
    sys.path.append(str(Path.cwd()))
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        values = probe(task_id, mode)
    print(json.dumps({"case": [task_id, mode, token], "values": values}, allow_nan=False))
