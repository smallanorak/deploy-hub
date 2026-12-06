"""三种部署形态：jar 裸跑 / docker compose / static 静态托管。

每个 deploy 函数拿到一个 DeployCtx（由 runner 提供），通过 ctx.log / ctx.exec 工作，
返回 (ok, message)。所有路径操作跨平台；systemd/nohup/nginx 等 Linux 动作按配置触发。
"""
from __future__ import annotations

import glob
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Protocol

import httpx

from . import cleanup


class DeployCtx(Protocol):
    service: dict
    repo_dir: Path
    version_dir: Path
    env: dict[str, str]

    def log(self, line: str) -> None: ...
    def exec(self, cmd: str, cwd: Optional[Path] = None) -> int: ...


# ---------------- jar ----------------

def deploy_jar(ctx: DeployCtx) -> tuple[bool, str]:
    svc = ctx.service
    jar_cfg = svc.get("jar", {}) or {}
    build = svc.get("build", {}) or {}
    artifact = (ctx.repo_dir / build.get("artifact", "")).resolve()
    if not artifact.exists():
        return False, f"构建产物不存在: {artifact}"

    # 1) 落版本目录（version_dir 由平台按需创建，jar 形态不经过 static 的 mkdir）
    ctx.version_dir.mkdir(parents=True, exist_ok=True)
    staged = ctx.version_dir / "app.jar"
    shutil.copy2(artifact, staged)
    ctx.log(f"[jar] 已暂存 {artifact.name} -> {staged}")

    runtime = jar_cfg.get("runtime", "none")
    install_dir = Path(jar_cfg.get("install_dir", ""))
    service_name = jar_cfg.get("service_name", "")

    if runtime == "systemd":
        if install_dir:
            install_dir.mkdir(parents=True, exist_ok=True)
            target = install_dir / "app.jar"
            # 保留上一份用于回滚
            if target.exists():
                backup = install_dir / f"app.jar.bak.{int(time.time())}"
                shutil.copy2(target, backup)
                ctx.log(f"[jar] 旧包备份为 {backup.name}")
            shutil.copy2(staged, target)
            ctx.log(f"[jar] 已拷贝到 {target}")
        if service_name:
            rc = ctx.exec(f"systemctl restart {service_name}")
            if rc != 0:
                return False, f"systemctl restart {service_name} 失败 (rc={rc})"
            ctx.log(f"[jar] systemctl restart {service_name} 完成")
    elif runtime == "nohup":
        rc = _nohup_launch(ctx, staged, jar_cfg)
        if rc != 0:
            return False, f"nohup 启动失败 (rc={rc})"
    else:
        ctx.log("[jar] runtime=none：仅暂存产物，不启动进程（本地开发模式）")

    return True, f"jar 已发布（runtime={runtime}）"


def _nohup_launch(ctx: DeployCtx, jar_path: Path, jar_cfg: dict) -> int:
    pid_file = Path(jar_cfg.get("pid_file", "/tmp/deploy-hub.pid"))
    if pid_file.exists():
        try:
            old_pid = int(pid_file.read_text().strip())
            os.kill(old_pid, 15)
            ctx.log(f"[jar] 已停止旧进程 {old_pid}")
        except Exception as exc:
            ctx.log(f"[jar] 旧进程停止跳过: {exc}")
    java_opts = jar_cfg.get("java_opts", "")
    log_file = jar_cfg.get("log_file", "/tmp/deploy-hub-app.log")
    cmd = (f"nohup java {java_opts} -jar {jar_path} "
           f"> {log_file} 2>&1 & echo $! > {pid_file}")
    return ctx.exec(cmd)


# ---------------- docker ----------------

def deploy_docker(ctx: DeployCtx) -> tuple[bool, str]:
    svc = ctx.service
    dk = svc.get("docker", {}) or {}
    up_cmd = dk.get("up_command", "")
    if not up_cmd:
        return False, "docker.up_command 未配置"
    rc = ctx.exec(up_cmd, cwd=ctx.repo_dir)
    if rc != 0:
        return False, f"docker 启动命令失败 (rc={rc})"
    keep = int(svc.get("keep_count", 3))
    cleanup.prune_docker_images(dk.get("image_patterns", []), keep, ctx.log)
    return True, "docker compose 已更新"


# ---------------- static ----------------

def deploy_static(ctx: DeployCtx) -> tuple[bool, str]:
    svc = ctx.service
    st = svc.get("static", {}) or {}
    includes = st.get("include", ["**/*"])
    web_root_raw = str(st.get("web_root", "") or "")
    strategy = st.get("strategy", "copy")  # copy=覆盖实体目录；symlink=版本目录 + 原子软链

    # 相对路径一律以工程根为基准，避免受进程 cwd 影响
    from .settings import BASE_DIR
    source_dir = Path(st.get("source_dir", "."))
    if not source_dir.is_absolute():
        source_dir = (ctx.repo_dir / source_dir).resolve()
    web_root = Path(web_root_raw) if web_root_raw else Path("")
    if web_root_raw and not web_root.is_absolute():
        web_root = (BASE_DIR / web_root).resolve()

    ctx.version_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for pattern in includes:
        for match in glob.glob(str(source_dir / pattern), recursive=True):
            p = Path(match)
            if p.is_dir():
                continue
            rel = p.relative_to(source_dir)
            dest = ctx.version_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
            copied += 1
    if copied == 0:
        return False, f"源目录没有匹配到文件: {source_dir}"
    ctx.log(f"[static] 暂存 {copied} 个文件到 {ctx.version_dir}")

    if not web_root_raw:
        ctx.log("[static] 未配置 web_root，仅归档版本（不对外发布）")
        return True, f"已归档 {copied} 个文件（版本 {ctx.version_dir.name}）"

    if strategy == "symlink":
        # 与 build.sh publish_web 口径一致：新内容写独立版本目录，再原子切链，旧版本可回滚
        if web_root.exists() and not web_root.is_symlink():
            legacy = web_root.with_name(f"{web_root.name}.legacy-{time.strftime('%Y%m%d%H%M%S')}")
            shutil.move(str(web_root), str(legacy))
            ctx.log(f"[static] 原实体目录已留存为 {legacy}")
        web_root.parent.mkdir(parents=True, exist_ok=True)
        tmp_link = web_root.with_name(f"{web_root.name}.new")
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(str(ctx.version_dir), str(tmp_link))
        os.replace(str(tmp_link), str(web_root))
        ctx.log(f"[static] 软链已切换 {web_root} -> {ctx.version_dir.name}")
        return True, f"静态文件已发布（{copied} 个文件，版本 {ctx.version_dir.name}）"

    web_root.mkdir(parents=True, exist_ok=True)
    # 跨平台：直接把版本目录内容同步到 web_root（Linux 也可改 symlink 切换）
    for item in ctx.version_dir.iterdir():
        target = web_root / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            else:
                target.unlink(missing_ok=True)
        shutil.copy2(item, target) if item.is_file() else shutil.copytree(item, target)
    ctx.log(f"[static] 已同步到 {web_root}")
    return True, f"静态文件已发布（{copied} 个文件）"


# ---------------- healthcheck ----------------

def wait_health(ctx: DeployCtx, timeout_sec: int = 90, interval_sec: int = 5) -> tuple[bool, str]:
    hc = ctx.service.get("healthcheck", {}) or {}
    url = hc.get("url")
    if not url:
        ctx.log("[health] 未配置 url，跳过健康检查")
        return True, "未配置健康检查"
    expect = hc.get("expect_status", 200)
    if isinstance(expect, int):
        expect = [expect]
    deadline = time.time() + timeout_sec
    ctx.log(f"[health] 等待 {url}（期望 {expect}，超时 {timeout_sec}s）")
    attempt = 0
    time.sleep(2)  # 服务刚重启，端口需要时间监听；留出宽限，避免把正常启动窗口记成失败
    while time.time() < deadline:
        attempt += 1
        try:
            resp = httpx.get(url, timeout=5, follow_redirects=True)
            if resp.status_code in expect:
                ctx.log(f"[health] 检查通过 HTTP {resp.status_code}（第 {attempt} 次探测）")
                return True, f"HTTP {resp.status_code}"
            ctx.log(f"[health] 第 {attempt} 次探测 HTTP {resp.status_code}，继续等待")
        except (httpx.ConnectError, httpx.ConnectTimeout):
            ctx.log(f"[health] 第 {attempt} 次探测端口未就绪，继续等待")
        except Exception as exc:
            ctx.log(f"[health] 第 {attempt} 次探测异常: {exc}")
        time.sleep(interval_sec)
    return False, f"健康检查超时（{url}）"


DISPATCH = {"jar": deploy_jar, "docker": deploy_docker, "static": deploy_static}
