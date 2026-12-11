# Nice Studio — Agent Development & Testing Guide

## Start at the owner of the behavior

| Task | Start here |
| --- | --- |
| Plan, freeze, schedule or resume a DAG | [Route and generate](nice/core/workflow_planner.py) → [validate the graph](nice/core/workflow_graph.py) → [schedule nodes](nice/core/workflow_scheduler.py). |
| Understand a tool approval or candidate merge | [Project policy](nice/core/project_policy.py) defines the terms; [approval](nice/core/approval.py) dispatches tool decisions, and [merge](nice/core/workflow_merge.py) handles candidate authorization. |
| Trace a desktop action | [Preload API](desktop/electron/preload.ts) → [trusted main process](desktop/electron/main.ts) → [NDJSON worker](nice/desktop_workflow_worker.py). For stale UI state, check the [main-process registry](desktop/electron/security.ts) and [renderer reducer](desktop/src/state/missionState.ts) separately. |
| Change persistence or budget accounting | [Store](nice/core/store.py) owns the SQLite schema, migrations and atomic writes; [budget](nice/core/budget.py) owns reservation policy. |
| Compare benchmark outcomes | [Eval runner](tests/benchmarks/eval_runner.py) defines the offline matrix, metrics and live gates; [benchmark tests](tests/test_phase4a2_eval.py) check the contract. |

## Verification from the repository root

- Affected Python cases: `python tests/run_parallel.py test_phase4a2_eval -v` (replace the filter with a test ID substring).
- Fast development loop including desktop typecheck and unit tests: `python tests/run_parallel.py --fast --desktop`.
- Pre-push: `python tests/run_parallel.py --all` runs the full Python suite plus desktop typecheck, unit tests and Electron smoke. Desktop checks require dependencies installed in `desktop/`.
- The [parallel runner](tests/run_parallel.py) forces zero live model calls. T3 live evaluation is a separate, opt-in path, not part of routine verification. Reserve `python -m unittest discover -s tests` for sequential audit reproduction.

## Hard Constraints

- Never modify the sibling `../nice` reference repository.
- Keep `pyproject.toml` pure Python stdlib (`dependencies = []`).
