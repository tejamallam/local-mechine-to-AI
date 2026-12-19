"""Background jobs, for commands that take longer than a chat request can wait (builds, big copies, downloads).

Each job runs one PowerShell command with its output going to a log file in the jobs folder.
Jobs live as long as the server; the log files stay after it stops.
"""

from __future__ import annotations

import secrets
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .shell import CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, build_args, child_env, decode, kill_tree
from .files import ToolError

FINISHED_KEEP = 50


@dataclass
class Job:
    id: str
    command: str
    cwd: str
    log_path: Path
    proc: subprocess.Popen
    started: float = field(default_factory=time.time)
    stopped_by_user: bool = False

    def status(self) -> dict:
        code = self.proc.poll()
        size = self.log_path.stat().st_size if self.log_path.exists() else 0
        return {
            "job_id": self.id,
            "command": self.command,
            "working_directory": self.cwd,
            "state": "running" if code is None else ("stopped" if self.stopped_by_user else "finished"),
            "exit_code": code,
            "started": datetime.fromtimestamp(self.started).astimezone().isoformat(timespec="seconds"),
            "elapsed_seconds": round(time.time() - self.started, 1),
            "output_bytes": size,
        }


class JobManager:
    def __init__(self, jobs_dir: Path, max_running: int = 5, shell: str = "auto") -> None:
        self.jobs_dir = jobs_dir
        self.max_running = max_running
        self.shell = shell
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        jobs_dir.mkdir(parents=True, exist_ok=True)

    def start(self, command: str, cwd: Path) -> dict:
        with self._lock:
            running = [j for j in self._jobs.values() if j.proc.poll() is None]
            if len(running) >= self.max_running:
                raise ToolError(f"{len(running)} jobs are already running (limit {self.max_running}). "
                                "Wait for one to finish or stop one with stop_job.")
            job_id = secrets.token_hex(3)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            log_path = self.jobs_dir / f"{stamp}-{job_id}.log"
            log = log_path.open("wb")
            try:
                proc = subprocess.Popen(
                    build_args(self.shell), cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log,
                    stderr=subprocess.STDOUT, env=child_env(command),
                    creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
                )
            finally:
                log.close()  # the child keeps its own handle
            job = Job(id=job_id, command=command, cwd=str(cwd), log_path=log_path, proc=proc)
            self._jobs[job_id] = job
            self._forget_old()
            return job.status() | {"log_file": str(log_path)}

    def get(self, job_id: str) -> Job:
        job = self._jobs.get((job_id or "").strip().lower())
        if job is None:
            known = ", ".join(self._jobs) or "none"
            raise ToolError(f"no job {job_id!r}. Known jobs: {known}. Jobs are forgotten when the server restarts.")
        return job

    def output(self, job_id: str, max_bytes: int = 20_000) -> dict:
        job = self.get(job_id)
        max_bytes = max(100, min(max_bytes, 100_000))
        try:
            with job.log_path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                data = fh.read()
        except OSError as exc:
            raise ToolError(f"can't read the job log: {exc}") from exc
        text = decode(data)
        return job.status() | {
            "output": text,
            "note": f"Showing the last {len(data):,} of {size:,} bytes." if size > len(data) else "",
        }

    def stop(self, job_id: str) -> dict:
        job = self.get(job_id)
        if job.proc.poll() is None:
            job.stopped_by_user = True
            kill_tree(job.proc.pid)
            try:
                job.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                job.proc.kill()
        return job.status()

    def list(self) -> list[dict]:
        return [j.status() for j in sorted(self._jobs.values(), key=lambda j: j.started, reverse=True)]

    def stop_all(self) -> None:
        for job in list(self._jobs.values()):
            if job.proc.poll() is None:
                kill_tree(job.proc.pid)

    def _forget_old(self) -> None:
        finished = [j for j in self._jobs.values() if j.proc.poll() is not None]
        finished.sort(key=lambda j: j.started)
        for job in finished[:-FINISHED_KEEP] if len(finished) > FINISHED_KEEP else []:
            self._jobs.pop(job.id, None)
