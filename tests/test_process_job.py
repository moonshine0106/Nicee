"""Tests for race-free Windows Job Object / process-tree termination and startup edge cases."""

from __future__ import annotations

import asyncio
import sys
import unittest
from unittest import mock

from nice.runtime.process import IS_WINDOWS, WindowsJobObject, is_pid_alive, spawn_managed_process


class TestManagedProcessTree(unittest.IsolatedAsyncioTestCase):
    async def test_job_object_kills_parent_and_grandchild_tree(self) -> None:
        parent_code = (
            "import subprocess, sys, time; "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(child.pid, flush=True); "
            "time.sleep(60)"
        )
        managed = await spawn_managed_process([sys.executable, "-c", parent_code])
        if IS_WINDOWS:
            self.assertTrue(managed.job_active, "Windows Job Object should be active")

        assert managed.stdout is not None
        line = await asyncio.wait_for(managed.stdout.readline(), timeout=10.0)
        grandchild_pid = int(line.decode("utf-8").strip())
        self.assertTrue(is_pid_alive(managed.pid))
        self.assertTrue(is_pid_alive(grandchild_pid))

        await managed.shutdown(grace_s=0.1)

        for _ in range(25):
            if not is_pid_alive(grandchild_pid) and not is_pid_alive(managed.pid):
                break
            await asyncio.sleep(0.05)

        self.assertFalse(is_pid_alive(managed.pid), "Parent process should be terminated")
        self.assertFalse(
            is_pid_alive(grandchild_pid),
            f"Grandchild pid={grandchild_pid} leaked after ManagedProcess.shutdown()!",
        )

    async def test_fast_exiting_parent_does_not_fail_spawn(self) -> None:
        managed = await spawn_managed_process([sys.executable, "-c", "print('fast', flush=True)"])
        assert managed.stdout is not None
        out = await asyncio.wait_for(managed.stdout.read(), timeout=5.0)
        rc = await asyncio.wait_for(managed.wait(), timeout=5.0)
        await managed.shutdown()
        self.assertEqual(out.decode().strip(), "fast")
        self.assertEqual(rc, 0)

    @unittest.skipUnless(IS_WINDOWS, "Windows Job Object assignment test")
    async def test_job_assignment_failure_reaps_suspended_process(self) -> None:
        captured_pids: list[int] = []

        def failing_assign(self_job, pid: int) -> None:
            captured_pids.append(pid)
            raise OSError("Simulated AssignProcessToJobObject failure")

        with mock.patch.object(WindowsJobObject, "assign_pid", failing_assign):
            with self.assertRaises(OSError):
                await spawn_managed_process([sys.executable, "-c", "import time; time.sleep(60)"])

        self.assertEqual(len(captured_pids), 1)
        for _ in range(20):
            if not is_pid_alive(captured_pids[0]):
                break
            await asyncio.sleep(0.05)
        self.assertFalse(is_pid_alive(captured_pids[0]), "Suspended process leaked after assign_pid failure!")

    @unittest.skipUnless(IS_WINDOWS, "Windows startup cancellation test")
    async def test_startup_cancellation_reaps_suspended_process(self) -> None:
        captured_pids: list[int] = []

        def cancel_during_assign(self_job, pid: int) -> None:
            captured_pids.append(pid)
            raise asyncio.CancelledError("Cancelled mid-spawn")

        with mock.patch.object(WindowsJobObject, "assign_pid", cancel_during_assign):
            with self.assertRaises(asyncio.CancelledError):
                await spawn_managed_process([sys.executable, "-c", "import time; time.sleep(60)"])

        self.assertEqual(len(captured_pids), 1)
        for _ in range(20):
            if not is_pid_alive(captured_pids[0]):
                break
            await asyncio.sleep(0.05)
        self.assertFalse(is_pid_alive(captured_pids[0]), "Suspended process leaked after startup cancellation!")


if __name__ == "__main__":
    unittest.main()
