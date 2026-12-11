"""Win32 Job Object supervisor launcher for Nice Mission Worker.

Shutdown ordering contract (§4.2):
1. Hold the outer Win32 Job Object handle (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`,
   no `JOB_OBJECT_LIMIT_BREAKAWAY_OK`) open across the entire worker lifetime.
2. Monitor BOTH the Electron Main OS process handle (`OpenProcess(SYNCHRONIZE, ...)`)
   AND control pipe (`stdin`) EOF.
3. Launch worker `CREATE_SUSPENDED` -> `AssignProcessToJobObject` -> `ResumeThread`.
4. On shutdown / Main exit / EOF:
   a. Keep `job_handle` open, request worker shutdown and wait up to `grace_s`.
   b. Call `TerminateJobObject(job_handle, 1)`.
   c. While STILL holding `job_handle`, poll `QueryInformationJobObject(JobObjectBasicProcessIdList)`
      until active process count == 0.
   d. Only after active count == 0 is proven, persist `job_tree_cleaned = 1`.
   e. Finally call `CloseHandle(job_handle)`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Sequence

if __name__ == "__main__":
    _repo_root = str(Path(__file__).resolve().parents[2])
    sys.path = [_repo_root] + [p for p in sys.path if p not in ("", ".", _repo_root)]

from nice.runtime.process import (
    IS_WINDOWS,
    WindowsJobObject,
    _resume_process_threads,
    close_os_handle,
    get_process_create_time_ns,
    is_process_handle_signaled,
    open_process_synchronize,
    probe_process_identity,
)

if IS_WINDOWS:
    from nice.runtime.process import CREATE_SUSPENDED


def _persist_job_state_sqlite(
    db_path: Path | None,
    *,
    mission_id: str | None,
    generation: int | None,
    supervisor_pid: int | None = None,
    supervisor_create_time_ns: int | None = None,
    worker_pid: int | None = None,
    worker_create_time_ns: int | None = None,
    job_tree_cleaned: int | None = None,
) -> None:
    if db_path is None or not mission_id:
        return
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            fields: list[str] = []
            vals: list[Any] = []
            if supervisor_pid is not None:
                fields.append("supervisor_pid = ?")
                vals.append(int(supervisor_pid))
            if supervisor_create_time_ns is not None:
                fields.append("supervisor_create_time_ns = ?")
                vals.append(int(supervisor_create_time_ns))
            if worker_pid is not None:
                fields.append("worker_pid = ?")
                vals.append(int(worker_pid))
            if worker_create_time_ns is not None:
                fields.append("worker_create_time_ns = ?")
                vals.append(int(worker_create_time_ns))
            if job_tree_cleaned is not None:
                fields.append("job_tree_cleaned = ?")
                vals.append(int(job_tree_cleaned))
            if fields:
                where = "mission_id = ?"
                vals.append(mission_id)
                if generation is not None:
                    where += " AND owner_generation = ?"
                    vals.append(int(generation))
                conn.execute(f"UPDATE missions SET {', '.join(fields)} WHERE {where}", vals)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _write_state_file(state_file: Path | None, payload: dict[str, Any]) -> None:
    if state_file is None:
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_file)


class JobSupervisor:
    """Synchronous supervisor binding a child worker tree to a Win32 Job Object (or POSIX PGID)."""

    def __init__(
        self,
        worker_argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        env: dict[str, str] | None = None,
        main_pid: int | None = None,
        main_create_time_ns: int | None = None,
        db_path: Path | str | None = None,
        mission_id: str | None = None,
        generation: int | None = None,
        state_file: Path | str | None = None,
        manifest_file: Path | str | None = None,
        grace_s: float = 2.0,
        zero_poll_timeout_s: float = 5.0,
        forward_stdin: bool = True,
        stdout_pipe: Any = None,
        stderr_pipe: Any = None,
    ) -> None:
        self.worker_argv = list(worker_argv)
        self.cwd = Path(cwd) if cwd is not None else None
        self.env = env
        self.main_pid = main_pid
        self.main_create_time_ns = main_create_time_ns
        self.db_path = Path(db_path) if db_path is not None else None
        self.mission_id = mission_id
        self.generation = generation
        self.state_file = Path(state_file) if state_file is not None else None
        self.manifest_file = Path(manifest_file) if manifest_file is not None else None
        self.grace_s = float(grace_s)
        self.zero_poll_timeout_s = float(zero_poll_timeout_s)
        self.forward_stdin = forward_stdin
        self.stdout_pipe = stdout_pipe
        self.stderr_pipe = stderr_pipe

        self._job: WindowsJobObject | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._main_handle: int | None = None
        self._stop_event = threading.Event()
        self.supervisor_pid = os.getpid()
        self.supervisor_create_time_ns = get_process_create_time_ns(self.supervisor_pid)
        self.worker_pid: int | None = None
        self.worker_create_time_ns: int | None = None
        self.job_tree_cleaned: bool = False
        self.cleanup_sequence: list[str] = []

    def start_worker(self) -> int:
        if not self.worker_argv:
            raise ValueError("worker_argv cannot be empty.")

        if self.main_pid is not None and IS_WINDOWS:
            self._main_handle = open_process_synchronize(int(self.main_pid))

        self._job = WindowsJobObject() if IS_WINDOWS else None
        popen_kwargs: dict[str, Any] = {
            "cwd": str(self.cwd) if self.cwd is not None else None,
            "env": self.env,
            "stdin": subprocess.PIPE if self.forward_stdin else subprocess.DEVNULL,
            "stdout": self.stdout_pipe if self.stdout_pipe is not None else sys.stdout.buffer,
            "stderr": self.stderr_pipe if self.stderr_pipe is not None else sys.stderr.buffer,
        }
        if IS_WINDOWS:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED
        else:
            popen_kwargs["start_new_session"] = True

        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(self.worker_argv, **popen_kwargs)
            self._proc = proc
            self.worker_pid = int(proc.pid)
            if self._job is not None:
                self._job.assign_pid(proc.pid)
                resumed = _resume_process_threads(proc.pid)
                if resumed == 0 and proc.poll() is None:
                    raise RuntimeError(f"Failed to resume suspended worker pid={proc.pid}.")
            self.worker_create_time_ns = get_process_create_time_ns(self.worker_pid)
            self.job_tree_cleaned = False
            self._persist_state(job_tree_cleaned=0)
            return self.worker_pid
        except BaseException:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
            if self._job is not None:
                try:
                    self._job.terminate(1)
                except Exception:
                    pass
                self._job.close()
                self._job = None
            close_os_handle(self._main_handle)
            self._main_handle = None
            raise

    def _persist_state(self, *, job_tree_cleaned: int) -> None:
        _persist_job_state_sqlite(
            self.db_path,
            mission_id=self.mission_id,
            generation=self.generation,
            supervisor_pid=self.supervisor_pid,
            supervisor_create_time_ns=self.supervisor_create_time_ns,
            worker_pid=self.worker_pid,
            worker_create_time_ns=self.worker_create_time_ns,
            job_tree_cleaned=job_tree_cleaned,
        )
        if self.manifest_file is not None and self.manifest_file.is_file():
            try:
                manifest_data = json.loads(self.manifest_file.read_text(encoding="utf-8"))
                for item in manifest_data.get("missions") or []:
                    if not isinstance(item, dict):
                        continue
                    mdb = item.get("db_path")
                    mid = item.get("mission_id")
                    mgen = item.get("owner_generation")
                    if mdb and mid:
                        _persist_job_state_sqlite(
                            Path(str(mdb)),
                            mission_id=str(mid),
                            generation=int(mgen) if mgen is not None else None,
                            supervisor_pid=self.supervisor_pid,
                            supervisor_create_time_ns=self.supervisor_create_time_ns,
                            worker_pid=self.worker_pid,
                            worker_create_time_ns=self.worker_create_time_ns,
                            job_tree_cleaned=job_tree_cleaned,
                        )
            except Exception:
                pass
        _write_state_file(
            self.state_file,
            {
                "supervisor_pid": self.supervisor_pid,
                "supervisor_create_time_ns": self.supervisor_create_time_ns,
                "worker_pid": self.worker_pid,
                "worker_create_time_ns": self.worker_create_time_ns,
                "mission_id": self.mission_id,
                "generation": self.generation,
                "job_tree_cleaned": int(job_tree_cleaned),
            },
        )

    def _is_main_dead(self) -> bool:
        if self.main_pid is None:
            return False
        if IS_WINDOWS and self._main_handle:
            if is_process_handle_signaled(self._main_handle, timeout_ms=0):
                return True
        if self.main_create_time_ns is not None:
            return probe_process_identity(self.main_pid, self.main_create_time_ns) == "dead"
        return probe_process_identity(self.main_pid, None) == "dead"

    def shutdown_and_cleanup(
        self,
        *,
        on_after_zero_active_before_persist: Callable[[], None] | None = None,
    ) -> bool:
        """Execute exact shutdown order: grace wait -> TerminateJobObject -> poll 0 active -> persist -> CloseHandle."""
        self._stop_event.set()
        proc = self._proc
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if proc.poll() is None and self.grace_s > 0:
                deadline = time.monotonic() + self.grace_s
                while proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)

        zero_proven = False
        if IS_WINDOWS and self._job is not None:
            self.cleanup_sequence.append("terminate_job")
            self._job.terminate(exit_code=1)
            self.cleanup_sequence.append("poll_zero_while_handle_open")
            zero_proven = self._job.wait_for_zero_active_processes(
                timeout_s=self.zero_poll_timeout_s,
                poll_interval_s=0.02,
            )
            if proc is not None and proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            if zero_proven:
                if on_after_zero_active_before_persist is not None:
                    on_after_zero_active_before_persist()
                self.job_tree_cleaned = True
                self.cleanup_sequence.append("persist_job_tree_cleaned")
                self._persist_state(job_tree_cleaned=1)
            self.cleanup_sequence.append("close_job_handle")
            self._job.close()
            self._job = None
        else:
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            if self.worker_pid is None or probe_process_identity(self.worker_pid, self.worker_create_time_ns) == "dead":
                zero_proven = True
                if on_after_zero_active_before_persist is not None:
                    on_after_zero_active_before_persist()
                self.job_tree_cleaned = True
                self.cleanup_sequence.append("persist_job_tree_cleaned")
                self._persist_state(job_tree_cleaned=1)

        close_os_handle(self._main_handle)
        self._main_handle = None
        return zero_proven

    def run(self) -> int:
        if self._proc is None:
            self.start_worker()
        assert self._proc is not None
        proc = self._proc

        def _pump_stdin() -> None:
            assert proc.stdin is not None
            try:
                in_fd = sys.stdin.buffer.fileno()
            except Exception:
                in_fd = None
            try:
                while not self._stop_event.is_set():
                    if in_fd is not None:
                        chunk = os.read(in_fd, 65536)
                    else:
                        chunk = sys.stdin.buffer.read1(65536)  # type: ignore[attr-defined]
                    if not chunk:
                        # Control pipe EOF!
                        break
                    proc.stdin.write(chunk)
                    proc.stdin.flush()
            except (OSError, ValueError):
                pass
            finally:
                self._stop_event.set()
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        pump_thread: threading.Thread | None = None
        if self.forward_stdin and proc.stdin is not None:
            pump_thread = threading.Thread(target=_pump_stdin, name="nice-job-stdin-pump", daemon=True)
            pump_thread.start()

        try:
            while not self._stop_event.is_set():
                if proc.poll() is not None:
                    break
                if self._is_main_dead():
                    self._stop_event.set()
                    break
                time.sleep(0.05)
        finally:
            self.shutdown_and_cleanup()
            if pump_thread is not None:
                pump_thread.join(timeout=0.3)

        return int(proc.returncode if proc.returncode is not None else 0)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nice-job-launcher",
        description="Win32 Job Object supervisor for Nice Mission Worker.",
    )
    p.add_argument("--main-pid", "--parent-pid", dest="main_pid", type=int, default=None)
    p.add_argument("--main-create-time-ns", type=int, default=None)
    p.add_argument("--db", "--unsafe-test-db", dest="db", type=Path, default=None)
    p.add_argument("--state-root", type=Path, default=None)
    p.add_argument("--mock-mode", action="store_true")
    p.add_argument("--mission-id", default=None)
    p.add_argument("--generation", type=int, default=None)
    p.add_argument("--state-file", type=Path, default=None)
    p.add_argument("--launcher-manifest", type=Path, default=None)
    p.add_argument("--grace-s", type=float, default=2.0)
    p.add_argument("--no-stdin-forward", action="store_true")
    p.add_argument("worker_argv", nargs=argparse.REMAINDER)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    worker_argv = list(args.worker_argv)
    if worker_argv and worker_argv[0] == "--":
        worker_argv = worker_argv[1:]
    created_manifest: Path | None = None
    manifest_path = args.launcher_manifest
    if not worker_argv:
        if manifest_path is None:
            fd, tmp_m = tempfile.mkstemp(prefix="nice_launcher_manifest_", suffix=".json")
            os.close(fd)
            manifest_path = Path(tmp_m)
            created_manifest = manifest_path
        worker_script = Path(__file__).resolve().parents[1] / "desktop_workflow_worker.py"
        sup_pid = os.getpid()
        sup_ctime = get_process_create_time_ns(sup_pid)
        worker_argv = [
            sys.executable,
            "-s",
            "-E",
            str(worker_script),
            "--supervisor-pid",
            str(sup_pid),
            "--launcher-manifest",
            str(manifest_path),
        ]
        if sup_ctime is not None:
            worker_argv.extend(["--supervisor-create-time-ns", str(sup_ctime)])
        if args.db is not None:
            worker_argv.extend(["--unsafe-test-db", str(args.db)])
        if args.state_root is not None:
            worker_argv.extend(["--state-root", str(args.state_root)])
        if args.mock_mode:
            worker_argv.append("--mock-mode")
    sup = JobSupervisor(
        worker_argv,
        main_pid=args.main_pid,
        main_create_time_ns=args.main_create_time_ns,
        db_path=args.db,
        mission_id=args.mission_id,
        generation=args.generation,
        state_file=args.state_file,
        manifest_file=manifest_path,
        grace_s=args.grace_s,
        forward_stdin=not args.no_stdin_forward,
    )
    try:
        return sup.run()
    finally:
        if created_manifest is not None:
            try:
                created_manifest.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
