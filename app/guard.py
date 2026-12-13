"""运行环境自检：磁盘、内存、单实例锁。

都是纯函数 + 极薄的系统读取，方便单测；被 /healthz、/api/meta 和启动流程复用。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Optional

GB = 1024 ** 3
MB = 1024 ** 2


# ---------------- 磁盘 ----------------

def disk_free_gb(path: Path) -> Optional[float]:
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    return round(usage.free / GB, 2)


def classify_disk(free_gb: Optional[float], warn_gb: float, block_gb: float) -> str:
    """返回 ok / degraded / blocked；读不到就按 ok，不因为探测失败挡住发布。"""
    if free_gb is None:
        return "ok"
    if free_gb <= block_gb:
        return "blocked"
    if free_gb <= warn_gb:
        return "degraded"
    return "ok"


# ---------------- 内存 ----------------

def _cgroup_memory() -> tuple[Optional[float], Optional[float]]:
    """读 cgroup v2 的 memory.current / memory.max（systemd MemoryMax 就是它）。"""
    base = Path("/sys/fs/cgroup")
    try:
        used = float((base / "memory.current").read_text().strip())
        raw_max = (base / "memory.max").read_text().strip()
        if raw_max == "max":
            return used, None
        return used, float(raw_max)
    except (OSError, ValueError):
        return None, None


def _proc_meminfo() -> tuple[Optional[float], Optional[float]]:
    try:
        info: dict[str, float] = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            if rest:
                info[key.strip()] = float(rest.strip().split()[0]) * 1024
        total = info.get("MemTotal")
        avail = info.get("MemAvailable")
        if total and avail:
            return total - avail, total
    except (OSError, ValueError):
        pass
    return None, None


def _win_memory() -> tuple[Optional[float], Optional[float]]:
    """Windows 下取物理内存：总量 - 可用量。本地自测/Windows 部署也能看到内存水位。"""
    if os.name != "nt":
        return None, None
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MemStatus()
        stat.dwLength = ctypes.sizeof(_MemStatus)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return None, None
        total = float(stat.ullTotalPhys)
        avail = float(stat.ullAvailPhys)
        if total and avail:
            return total - avail, total
    except (OSError, AttributeError, ValueError):
        pass
    return None, None


def memory_snapshot() -> dict[str, Any]:
    used, limit = _cgroup_memory()
    if used is None:
        used, limit = _proc_meminfo()
    if used is None:
        used, limit = _win_memory()
    if used is None or not limit:
        return {"used_mb": None, "max_mb": None, "percent": None}
    return {
        "used_mb": int(used / MB),
        "max_mb": int(limit / MB),
        "percent": round(used / limit * 100, 1),
    }


# ---------------- 单实例锁 ----------------

def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Windows 没有 os.kill(pid, 0) 的"只探测"语义，走 OpenProcess + 退出码
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_instance_lock(path: Path) -> tuple[bool, str]:
    """尝试占锁。返回 (成功, 说明)；失败时说明里带持有者 pid，方便直接排查。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"无法创建锁目录：{exc}"
    if path.exists():
        try:
            holder = int(path.read_text().strip() or "0")
        except (OSError, ValueError):
            holder = 0
        if holder and holder != os.getpid() and pid_alive(holder):
            return False, f"已有实例在运行（pid {holder}，锁文件 {path}）"
    try:
        path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        return False, f"写锁文件失败：{exc}"
    return True, ""


def release_instance_lock(path: Path) -> None:
    try:
        if path.exists() and path.read_text().strip() == str(os.getpid()):
            path.unlink()
    except OSError:
        pass