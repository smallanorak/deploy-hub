"""执行器抽象层。

本期只实现 LocalExecutor（本机子进程串行执行）。RemoteSshExecutor 仅预留接口，
配置 executor: ssh 时会明确报错而不是静默走错。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Optional


class ExecutorTimeout(RuntimeError):
    """命令超过约定时长仍未结束，子进程树已被终止。"""


# 全局登记正在跑的子进程：进程收到 SIGTERM 时统一收掉，避免构建变孤儿
_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[int, subprocess.Popen] = {}


def terminate_all() -> int:
    """终止所有登记中的子进程树，返回处理数量（供平台退出时调用）。"""
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE.values())
        _ACTIVE.clear()
    posix = not sys.platform.startswith("win")
    for proc in procs:
        try:
            LocalExecutor._terminate_tree(proc, posix)
        except Exception:
            pass
    return len(procs)


def _register(proc: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE[proc.pid] = proc


def _unregister(proc: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.pop(proc.pid, None)


class Executor(ABC):
    name = "base"

    @abstractmethod
    def run(self, cmd: str, cwd: Path, env: dict[str, str],
            on_line: Callable[[str, str], None],
            cancel: Optional[threading.Event] = None,
            timeout: Optional[float] = None) -> int:
        """同步执行命令，逐行回调 on_line(stream, line)，返回退出码。

        timeout 单位为秒，超时会杀掉整棵进程树并抛 ExecutorTimeout；
        不传表示不限时（仅用于短命令）。
        """


class LocalExecutor(Executor):
    name = "local"

    def run(self, cmd: str, cwd: Path, env: dict[str, str],
            on_line: Callable[[str, str], None],
            cancel: Optional[threading.Event] = None,
            timeout: Optional[float] = None) -> int:
        posix = not sys.platform.startswith("win")
        # Windows 走 cmd /d /s /c "……"：/s 让 cmd 只剥最外层引号，
        # 否则命令里自带引号（如 python "D:\a b\x.py"）会被拆坏
        shell = ["sh", "-c", cmd] if posix else f'cmd /d /s /c "{cmd}"'
        merged = {**os.environ, **env}
        proc = subprocess.Popen(
            shell,
            cwd=str(cwd),
            env=merged,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            # 独立进程组：取消时能把 npm→node 这类孙进程一起收掉，
            # 否则只 terminate 掉 sh，构建进程会变孤儿继续吃内存
            start_new_session=posix,
        )
        assert proc.stdout is not None
        _register(proc)
        reader = threading.Thread(target=self._pump, args=(proc, on_line), daemon=True)
        reader.start()

        deadline = time.monotonic() + timeout if timeout else None
        while proc.poll() is None:
            if cancel is not None and cancel.is_set():
                self._terminate_tree(proc, posix)
                reader.join(timeout=2)
                on_line("stderr", "[deploy-hub] 收到取消信号，已终止子进程树")
                self._close_pipe(proc)
                _unregister(proc)
                return -1
            if deadline is not None and time.monotonic() > deadline:
                self._terminate_tree(proc, posix)
                reader.join(timeout=2)
                msg = f"[deploy-hub] 命令超过 {int(timeout)} 秒仍未结束，已终止子进程树"
                on_line("stderr", msg)
                self._close_pipe(proc)
                _unregister(proc)
                raise ExecutorTimeout(msg)
            if cancel is not None:
                cancel.wait(0.3)
            else:
                time.sleep(0.3)

        reader.join(timeout=5)
        self._close_pipe(proc)
        _unregister(proc)
        return proc.returncode or 0

    @staticmethod
    def _close_pipe(proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass

    @staticmethod
    def _terminate_tree(proc: subprocess.Popen, posix: bool) -> None:
        """先礼后兵地清掉整棵进程树：SIGTERM 后等 10 秒，仍在就 SIGKILL。"""
        if posix:
            import signal

            try:
                pgid = os.getpgid(proc.pid)
            except ProcessLookupError:
                return
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    return
                try:
                    proc.wait(timeout=10)
                    return
                except subprocess.TimeoutExpired:
                    continue
            return
        # Windows 上 terminate 只杀掉 cmd.exe，真正的 mvn/java/python 仍在跑，
        # 管道不关闭 → 读线程和 close() 都会被拖到子进程自然结束。用 taskkill /T 连坐。
        if sys.platform.startswith("win"):
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            return
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    @staticmethod
    def _pump(proc: subprocess.Popen, on_line: Callable[[str, str], None]) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            on_line("stdout", line.rstrip("\r\n"))


class RemoteSshExecutor(Executor):
    """预留：SSH 远程执行。本期不实现，配置即报错。"""
    name = "ssh"

    def __init__(self, host: str, user: str, port: int = 22, key_path: str = "") -> None:
        self.host, self.user, self.port, self.key_path = host, user, port, key_path

    def run(self, cmd: str, cwd: Path, env: dict[str, str],
            on_line: Callable[[str, str], None],
            cancel: Optional[threading.Event] = None,
            timeout: Optional[float] = None) -> int:
        raise NotImplementedError(
            "SSH 远程执行本期未实现（接口已预留）。当前请使用 executor: local 同机执行。"
        )


def build_executor(service: dict) -> Executor:
    kind = (service.get("executor") or "local").lower()
    if kind == "local":
        return LocalExecutor()
    if kind == "ssh":
        ssh = service.get("ssh", {}) or {}
        return RemoteSshExecutor(
            host=ssh.get("host", ""), user=ssh.get("user", ""),
            port=int(ssh.get("port", 22)), key_path=ssh.get("key_path", ""),
        )
    raise ValueError(f"未知 executor: {kind}")
