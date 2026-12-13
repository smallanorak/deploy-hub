"""配置加载：config/services.yaml + config/services.local.yaml 覆盖 + 环境变量。

真实密码/密钥只允许出现在 .env（环境变量）或 services.local.yaml（gitignored），
本模块负责把它们读进内存，不负责打印。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """极简 .env 加载（不引入 python-dotenv 依赖），只设置尚未存在的环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


class Settings:
    def __init__(self) -> None:
        self.config_path = BASE_DIR / "config" / "services.yaml"
        self.local_path = BASE_DIR / "config" / "services.local.yaml"
        self.raw = self._load_yaml()
        server = self.raw.get("server", {}) or {}

        self.host = os.environ.get("DEPLOY_HUB_HOST", server.get("host", "0.0.0.0"))
        self.port = int(os.environ.get("DEPLOY_HUB_PORT", server.get("port", 9900)))
        self.token = os.environ.get("DEPLOY_HUB_TOKEN", server.get("token", "")) or ""

        self.data_dir = self._resolve(server.get("data_dir", "./data"))
        self.workspace_dir = self._resolve(server.get("workspace_dir", "./workspace"))
        self.releases_dir = self._resolve(server.get("releases_dir", "./releases"))
        # 发布日志保留策略：超过 keep_days 天且超出 keep_min 份的部分才会被清理
        self.log_keep_days = int(server.get("log_keep_days", 14))
        self.log_keep_min = int(server.get("log_keep_min", 50))
        # 队列上限：等待中的任务超过这个数就直接拒绝（429），避免一窝蜂堆积
        self.queue_max = int(os.environ.get("DEPLOY_HUB_QUEUE_MAX", server.get("queue_max", 20)))
        # 并发发布数：默认 1 保持原来的单 worker 行为；调到 2+ 才按"不同服务"并行，
        # 同一服务的两次发布会自动串行，避免共用仓库目录互相踩。
        self.max_parallel = max(1, int(os.environ.get(
            "DEPLOY_HUB_MAX_PARALLEL", server.get("max_parallel", 1))))
        # 对外访问前缀，用于通知里的详情链接
        self.public_base_url = str(server.get("public_base_url") or "").rstrip("/")
        # 磁盘水位：低于 warn 顶栏黄条，低于 block 直接拒绝新发布（长构建会把盘写满）
        self.disk_warn_gb = float(os.environ.get(
            "DEPLOY_HUB_DISK_WARN_GB", server.get("disk_warn_gb", 2)))
        self.disk_block_gb = float(os.environ.get(
            "DEPLOY_HUB_DISK_BLOCK_GB", server.get("disk_block_gb", 0.5)))
        # 内存水位：超过这个百分比顶栏提示，避免并行构建把 cgroup 顶爆
        self.memory_warn_pct = float(server.get("memory_warn_pct", 80))
        # 审计保留：超过 keep_days 天且总量超过 keep_min 的部分才清理
        self.audit_keep_days = int(server.get("audit_keep_days", 90))
        self.audit_keep_min = int(server.get("audit_keep_min", 2000))
        for d in (self.data_dir, self.workspace_dir, self.releases_dir,
                  self.data_dir / "logs"):
            d.mkdir(parents=True, exist_ok=True)

    def _resolve(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else (BASE_DIR / path).resolve()

    def _load_yaml(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        if self.config_path.exists():
            data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        if self.local_path.exists():
            local = yaml.safe_load(self.local_path.read_text(encoding="utf-8")) or {}
            data = _deep_merge(data, local)
        return data

    @property
    def services(self) -> list[dict[str, Any]]:
        return self.raw.get("services", []) or []

    def reload(self) -> list[dict[str, Any]]:
        """重新读盘，热替换服务清单。

        只重读 services（以及 yaml 其它非运行期字段）；host/port/token 已被 uvicorn 与
        鉴权依赖持有，改这些仍需重启进程，这里不做「假热更」。
        """
        self.raw = self._load_yaml()
        self._refresh_runtime()
        return self.services

    def _refresh_runtime(self) -> None:
        """重读后刷新"改完就能生效"的字段。

        host/port/token 由 uvicorn 与鉴权依赖在启动时持有，改它们仍需重启；
        队列上限、日志/审计保留策略、对外地址属于纯运行期参数，允许热更新。
        """
        server = self.raw.get("server", {}) or {}
        self.queue_max = int(os.environ.get(
            "DEPLOY_HUB_QUEUE_MAX", server.get("queue_max", self.queue_max)))
        self.max_parallel = max(1, int(os.environ.get(
            "DEPLOY_HUB_MAX_PARALLEL", server.get("max_parallel", self.max_parallel))))
        self.log_keep_days = int(server.get("log_keep_days", self.log_keep_days))
        self.log_keep_min = int(server.get("log_keep_min", self.log_keep_min))
        self.audit_keep_days = int(server.get("audit_keep_days", self.audit_keep_days))
        self.audit_keep_min = int(server.get("audit_keep_min", self.audit_keep_min))
        self.disk_warn_gb = float(server.get("disk_warn_gb", self.disk_warn_gb))
        self.disk_block_gb = float(server.get("disk_block_gb", self.disk_block_gb))
        self.memory_warn_pct = float(server.get("memory_warn_pct", self.memory_warn_pct))
        self.public_base_url = str(
            server.get("public_base_url") or self.public_base_url).rstrip("/")

    def get_service(self, name: str) -> dict[str, Any] | None:
        for svc in self.services:
            if svc.get("name") == name:
                return svc
        return None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


settings = Settings()
