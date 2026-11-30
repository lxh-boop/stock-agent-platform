from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from core.config.service_settings import get_service_settings

from server.task_runtime.store import ACTIVE_STATUSES, TERMINAL_STATUSES, TaskStore, utc_now
from server.task_runtime.routing import execution_service_for, service_tasks

ALLOWED_TASK_TYPES = {
    "diagnostic.sleep",
    "diagnostic.flaky",
    "agent.run",
    "agent.resume",
    "dashboard.rolling_update",
    "backtest.run",
    "paper-trading.update",
    "paper-trading.backfill",
    "paper-profile.ai-news-adjustment",
    "paper-profile.scheduler-manual",
}


class TaskManager:
    def __init__(self, db_path: str | Path | None = None) -> None:
        del db_path
        self.store = TaskStore()
        self._lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen[Any]] = {}
        # IMPORTANT: construction must be side-effect free for persisted task state.
        # Tests, helper scripts, or a second in-process manager may construct
        # TaskManager while the real API owns live tasks. Startup recovery is
        # therefore explicit and is invoked only by the real API lifespan.
        self._startup_recovery_done = False

    def recover_on_api_startup(self) -> list[str]:
        """Mark stale active tasks interrupted exactly once for this API manager.

        This method is intentionally explicit. Merely importing task modules or
        constructing a helper/test TaskManager must never mutate production task
        state. The real FastAPI lifespan owns startup recovery.
        """
        with self._lock:
            if self._startup_recovery_done:
                return []
            interrupted = self.store.recover_interrupted()
            self._startup_recovery_done = True
            return interrupted

    def submit(
        self,
        *,
        task_type: str,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        owner_id: str = "",
        session_id: str = "",
        metadata: dict[str, Any] | None = None,
        timeout_seconds: int = 99600,
        max_retries: int = 0,
        secrets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        task_type = str(task_type)
        if task_type not in ALLOWED_TASK_TYPES:
            raise KeyError(f"Task type is not allowed: {task_type}")
        service = execution_service_for(task_type)
        if service != "api":
            from core.user_scope import validate_owner
            owner_id = validate_owner(owner_id)
            if task_type == "agent.run":
                descriptor = (kwargs or {}).get("llm_settings_descriptor") or {}
                if (not isinstance(descriptor, dict) or descriptor.get("mode") != "api"
                        or not descriptor.get("config_hash")):
                    raise ValueError("distributed_agent_requires_saved_api_profile")
                if str((kwargs or {}).get("user_id") or "") != owner_id:
                    raise PermissionError("task_owner_scope_mismatch")
                if set(secrets or {}) - {"llm_credential"}:
                    raise ValueError("unsupported_queued_secret")
            elif secrets:
                raise ValueError("unsupported_queued_secret")
            # Secret values are NOT stored. The Agent service resolves current
            # account credentials and validates the frozen profile before use.
            max_retries = 0
        max_concurrent = get_service_settings().max_concurrent_tasks
        task_id = f"task_{uuid.uuid4().hex}"
        self.store.create(
            task_id=task_id,
            task_type=task_type,
            request={"args": list(args or []), "kwargs": dict(kwargs or {})},
            owner_id=str(owner_id or ""),
            session_id=str(session_id or ""),
            metadata=dict(metadata or {}),
            timeout_seconds=max(1, int(timeout_seconds)),
            max_retries=max(0, int(max_retries)),
            max_active=max_concurrent,
            execution_service=service,
        )
        if service != "api":
            return self.store.get(task_id)
        return self._spawn(task_id, owner_id, secrets=secrets)

    def launch_claimed(self, task_id: str, service: str, claim_token: str) -> dict[str, Any]:
        task = self.store.get(task_id)
        if (task.get("execution_service") != service or task.get("task_type") not in service_tasks(service)
                or task.get("status") not in {"running", "cancelling"} or not self.store.owns_claim(task_id, claim_token)):
            raise PermissionError("task_execution_claim_mismatch")
        if task.get("cancel_requested"):
            return self.store.update(task_id, _claim_token=claim_token, status="cancelled",
                finished_at=utc_now(), progress=1, message="任务启动前已取消", worker_pid=None)
        return self._spawn(task_id, str(task.get("owner_id") or ""), claim_token=claim_token, service=service)

    def active_processes(self) -> dict[str, subprocess.Popen[Any]]:
        with self._lock:
            return dict(self._processes)

    def stop_processes(self) -> None:
        for process in self.active_processes().values():
            self._terminate_tree(process)

    def _spawn(self, task_id: str, owner_id: str, *, secrets: dict[str, str] | None = None,
               claim_token: str = "", service: str = "api") -> dict[str, Any]:
        worker_log = None
        try:
            env = os.environ.copy()
            for key in ("STOCK_AGENT_TASK_ID", "STOCK_TASK_CLAIM_TOKEN", "STOCK_TASK_EXECUTION_SERVICE", "STOCK_TASK_SECRET_B64"):
                env.pop(key, None)
            if claim_token:
                env["STOCK_TASK_CLAIM_TOKEN"] = claim_token
                env["STOCK_TASK_EXECUTION_SERVICE"] = service
            worker_cwd = Path.cwd()
            if owner_id:
                from core.user_scope import worker_environment, workspace
                env = worker_environment(owner_id, env)
                worker_cwd = workspace(owner_id)
                worker_cwd.mkdir(parents=True, exist_ok=True)
            if secrets:
                env["STOCK_TASK_SECRET_B64"] = base64.b64encode(
                    json.dumps(secrets, ensure_ascii=False).encode("utf-8")
                ).decode("ascii")
            command = [
                sys.executable,
                "-m",
                "server.task_runtime.worker",
                "--task-id",
                task_id,
                "--parent-pid",
                str(os.getpid()),
            ]
            creationflags = 0
            start_new_session = False
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                start_new_session = True
            # Worker stdout/stderr must survive a crash that happens before the
            # worker can record an error itself (e.g. import or DB failures).
            log_dir = worker_cwd / "logs" / "task_workers"
            log_dir.mkdir(parents=True, exist_ok=True)
            worker_log = open(
                log_dir / f"{task_id}.log", "w", encoding="utf-8", buffering=1
            )
            process = subprocess.Popen(
                command,
                cwd=str(worker_cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=worker_log,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
                start_new_session=start_new_session,
            )
        except Exception as exc:
            if worker_log is not None:
                worker_log.close()
            # A failed spawn cannot consume a concurrency slot forever.
            self.store.update(task_id, _claim_token=claim_token, status="failed", finished_at=utc_now(), progress=1,
                              message="Worker 启动失败", error={"code": type(exc).__name__}, worker_pid=None)
            self.store.add_event(task_id, "worker_start_failed", {"code": type(exc).__name__}, _claim_token=claim_token)
            return self.store.get(task_id)
        try:
            self.store.update(task_id, _claim_token=claim_token, worker_pid=int(process.pid))
            with self._lock:
                self._processes[task_id] = process
            threading.Thread(
                target=self._monitor,
                args=(task_id, process, worker_log, claim_token),
                name=f"task-monitor-{task_id[-8:]}",
                daemon=True,
            ).start()
        except Exception:
            # The worker may already have performed an operation; do not replay.
            self._terminate_tree(process)
            with self._lock:
                self._processes.pop(task_id, None)
            worker_log.close()
            current = self.store.get(task_id)
            if current["status"] not in TERMINAL_STATUSES:
                self.store.update(task_id, _claim_token=claim_token, status="interrupted", finished_at=utc_now(),
                                  message="Worker 管理状态异常，请核实结果后重新提交",
                                  error={"code": "worker_monitor_start_failed"}, worker_pid=None)
        return self.store.get(task_id)

    def _terminate_tree(self, process: subprocess.Popen[Any]) -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    @staticmethod
    def _llm_descriptor(task: dict[str, Any]) -> dict[str, Any]:
        request = task.get("request") if isinstance(task, dict) else {}
        kwargs = request.get("kwargs") if isinstance(request, dict) else {}
        descriptor = kwargs.get("llm_settings_descriptor") if isinstance(kwargs, dict) else {}
        return dict(descriptor) if isinstance(descriptor, dict) else {}

    @staticmethod
    def _native_ollama_base_url(base_url: str) -> str:
        parsed = urlsplit(str(base_url or "").strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return ""
        path = str(parsed.path or "").rstrip("/")
        if path.endswith("/v1"):
            path = path[:-3]
        return urlunsplit((parsed.scheme, parsed.netloc, path.rstrip("/"), "", ""))

    def _other_task_uses_local_model(
        self,
        *,
        task_id: str,
        descriptor: dict[str, Any],
    ) -> bool:
        model = str(descriptor.get("model") or "").strip().lower()
        base_url = self._native_ollama_base_url(str(descriptor.get("base_url") or "")).lower()
        if not model or not base_url:
            return False
        for item in self.store.list(active_only=True, limit=200):
            if str(item.get("task_id") or "") == str(task_id):
                continue
            other = self._llm_descriptor(item)
            if str(other.get("mode") or "").strip().lower() != "local":
                continue
            if str(other.get("model") or "").strip().lower() != model:
                continue
            if self._native_ollama_base_url(str(other.get("base_url") or "")).lower() == base_url:
                return True
        return False

    def _clear_local_model_cache(
        self,
        *,
        task_id: str,
        descriptor: dict[str, Any],
    ) -> None:
        if str(descriptor.get("mode") or "").strip().lower() != "local":
            return
        model = str(descriptor.get("model") or "").strip()
        base_url = self._native_ollama_base_url(str(descriptor.get("base_url") or ""))
        if not model or not base_url:
            self.store.add_event(
                task_id,
                "ollama_cache_clear_failed",
                {"message": "Local model descriptor is incomplete"},
            )
            return
        if self._other_task_uses_local_model(task_id=task_id, descriptor=descriptor):
            self.store.add_event(
                task_id,
                "ollama_cache_clear_skipped",
                {
                    "message": "The same local model is still used by another active task",
                    "model": model,
                },
            )
            return

        self.store.add_event(
            task_id,
            "ollama_cache_clear_requested",
            {"message": "Requesting Ollama runner unload", "model": model},
        )
        payload = json.dumps(
            {
                "model": model,
                "prompt": "",
                "stream": False,
                "keep_alive": 0,
            }
        ).encode("utf-8")
        request = Request(
            f"{base_url}/api/generate",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=12) as response:  # nosec B310: descriptor is server-built
                response.read()
            self.store.add_event(
                task_id,
                "ollama_cache_cleared",
                {
                    "message": "Ollama runner unload request completed",
                    "model": model,
                },
            )
        except (HTTPError, URLError, OSError) as exc:
            self.store.add_event(
                task_id,
                "ollama_cache_clear_failed",
                {
                    "message": f"Ollama runner unload failed: {type(exc).__name__}",
                    "model": model,
                },
            )

    def _monitor(self, task_id: str, process: subprocess.Popen[Any], worker_log: Any, claim_token: str = "") -> None:
        started = time.monotonic()
        try:
            while process.poll() is None:
                task = self.store.get(task_id)
                if claim_token and not self.store.owns_claim(task_id, claim_token):
                    self._terminate_tree(process)
                    return
                if task.get("cancel_requested"):
                    self._terminate_tree(process)
                    current = self.store.get(task_id)
                    if current["status"] not in TERMINAL_STATUSES:
                        self.store.update(task_id, _claim_token=claim_token, status="cancelled", finished_at=utc_now(), progress=1, message="任务已取消", worker_pid=None)
                        self.store.add_event(task_id, "cancelled", {"message": "任务进程已终止"}, _claim_token=claim_token)
                    return
                if time.monotonic() - started > int(task.get("timeout_seconds") or 99600):
                    self._terminate_tree(process)
                    current = self.store.get(task_id)
                    if current["status"] not in TERMINAL_STATUSES:
                        self.store.update(task_id, _claim_token=claim_token, status="timed_out", finished_at=utc_now(), progress=1, message="任务执行超时", worker_pid=None)
                        self.store.add_event(task_id, "timed_out", {"message": "任务超过服务端超时限制，进程已终止"}, _claim_token=claim_token)
                    return
                time.sleep(0.5)
            current = self.store.get(task_id)
            if current["status"] not in TERMINAL_STATUSES:
                code = int(process.returncode or 0)
                error_payload: dict[str, Any] = {
                    "code": "WORKER_EXIT",
                    "message": f"Worker exited with code {code}",
                }
                if code and not claim_token:
                    tail = self._worker_log_tail(task_id)
                    if tail:
                        error_payload["worker_log_tail"] = tail
                self.store.update(
                    task_id,
                    _claim_token=claim_token,
                    status="failed" if code else "interrupted",
                    finished_at=utc_now(),
                    progress=1,
                    message=f"任务 Worker 异常退出，返回码 {code}",
                    error=error_payload,
                    worker_pid=None,
                )
                self.store.add_event(task_id, "worker_exit", {"returncode": code}, _claim_token=claim_token)
        except Exception:
            # A disconnected monitor must not leave an unmanaged child running.
            self._terminate_tree(process)
            try:
                current = self.store.get(task_id)
                if current.get("status") not in TERMINAL_STATUSES:
                    self.store.update(task_id, _claim_token=claim_token, status="interrupted",
                        finished_at=utc_now(), worker_pid=None, message="执行监控异常，未自动重放")
            except Exception:
                pass
        finally:
            with self._lock:
                self._processes.pop(task_id, None)
            try:
                worker_log.close()
            except OSError:
                pass

    @staticmethod
    def _worker_log_path(task_id: str) -> Path:
        return Path("logs") / "task_workers" / f"{task_id}.log"

    @classmethod
    def _worker_log_tail(cls, task_id: str, limit: int = 4000) -> str:
        try:
            text = cls._worker_log_path(task_id).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return text[-limit:]

    def cancel(self, task_id: str) -> dict[str, Any]:
        task = self.store.request_cancel(task_id)
        if task.get("execution_service", "api") != "api":
            # Only the owning executor can signal its child. Queued commands
            # cancel atomically; running work remains cancelling until stopped.
            return task
        descriptor = self._llm_descriptor(task)
        with self._lock:
            process = self._processes.get(str(task_id))

        if process is not None and process.poll() is None:
            self.store.add_event(
                task_id,
                "worker_termination_requested",
                {"message": "Terminating the task process tree", "worker_pid": process.pid},
            )
            self._terminate_tree(process)

        current = self.store.get(task_id)
        if current.get("status") not in TERMINAL_STATUSES:
            self.store.update(
                task_id,
                status="cancelled",
                finished_at=utc_now(),
                progress=1,
                message="任务已取消",
                worker_pid=None,
            )
            self.store.add_event(
                task_id,
                "cancelled",
                {"message": "任务进程已终止"},
            )

        # Closing the worker process aborts the in-flight HTTP request. The
        # keep_alive=0 request then unloads Ollama's runner and KV cache without
        # deleting the model files. API-mode tasks never call this branch.
        self._clear_local_model_cache(task_id=task_id, descriptor=descriptor)
        return self.store.get(task_id)

