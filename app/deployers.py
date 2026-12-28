"""三种部署形态：jar 裸跑 / docker compose / static 静态托管。

每个 deploy 函数拿到一个 DeployCtx（由 runner 提供），通过 ctx.log / ctx.exec 工作，
返回 (ok, message)。所有路径操作跨平台；systemd/nohup/nginx 等 Linux 动作按配置触发。
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Optional, Protocol

import httpx

from . import cleanup


class DeployCtx(Protocol):
    service: dict
    repo_dir: Path
    version_dir: Path
    env: dict[str, str]
    state: dict

    def log(self, line: str) -> None: ...
    def exec(self, cmd: str, cwd: Optional[Path] = None) -> int: ...


# ---------------- preflight ----------------

# 目标目录至少留出的余量：新包、临时文件、备份各一份，再留 200MB 给系统
DISK_MARGIN_BYTES = 200 * 1024 * 1024


def preflight(ctx: DeployCtx) -> tuple[bool, str]:
    """发布前的环境体检：目标目录能不能写、服务单元存不存在、磁盘够不够。

    放在构建之前跑，让权限/路径类问题在 1 秒内暴露，而不是构建 30 秒后才失败。
    """
    kind = (ctx.service.get("deploy_type") or "").lower()
    if kind == "jar":
        return _preflight_jar(ctx)
    if kind == "static":
        return _preflight_static(ctx)
    ctx.log(f"[preflight] {kind} 类型无需预检")
    return True, "跳过"


def _preflight_jar(ctx: DeployCtx) -> tuple[bool, str]:
    jar_cfg = ctx.service.get("jar", {}) or {}
    runtime = jar_cfg.get("runtime", "none")
    install_dir_raw = str(jar_cfg.get("install_dir", "") or "")
    service_name = jar_cfg.get("service_name", "")

    build = ctx.service.get("build", {}) or {}
    artifact = (ctx.repo_dir / build.get("artifact", "")).resolve()
    # 预检跑在构建之前，新包还不存在；用上一版 app.jar 的大小估个量级即可
    need = 0
    for candidate in (artifact, Path(install_dir_raw) / "app.jar" if install_dir_raw else None):
        try:
            if candidate is not None and candidate.exists():
                need = max(need, candidate.stat().st_size)
        except OSError:
            pass
    need = need or 50 * 1024 * 1024

    if runtime != "systemd":
        ctx.log(f"[preflight] runtime={runtime}，本次不做目录检查")
        return True, "无需检查"

    if not install_dir_raw:
        return False, "jar.install_dir 未配置"
    install_dir = Path(install_dir_raw)
    if not install_dir.is_absolute():
        return False, f"jar.install_dir 必须是绝对路径：{install_dir_raw}"

    # 1) 目录：不存在就建，建不了就是权限问题
    try:
        install_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        return False, f"无法创建发布目录 {install_dir}（当前用户对该路径无写权限）"
    if not os.access(install_dir, os.W_OK):
        return False, f"发布目录不可写：{install_dir}（检查属主与权限）"

    # 2) 目标文件：属主不是当前用户时提前说清楚，避免拷到一半报 Errno 13
    target = install_dir / "app.jar"
    if target.exists():
        st = target.stat()
        if st.st_uid != os.geteuid():
            ctx.log(f"[preflight] 警告：{target} 属主 uid={st.st_uid}，当前进程 uid={os.geteuid()}，"
                    "将用原子替换方式覆盖（需要目录写权限）")
        if not target.is_file():
            return False, f"{target} 不是普通文件，无法替换"

    # 3) 磁盘余量：新包 + 备份 + 暂存，大约 3 份，再加固定余量
    try:
        free = shutil.disk_usage(install_dir).free
        required = max(need, 1) * 3 + DISK_MARGIN_BYTES
        if free < required:
            return False, (f"磁盘空间不足：可用 {free // 1024 // 1024}MB，"
                           f"本次至少需要 {required // 1024 // 1024}MB")
        ctx.log(f"[preflight] 磁盘可用 {free // 1024 // 1024}MB，满足本次发布")
    except OSError as exc:
        ctx.log(f"[preflight] 读取磁盘空间失败，跳过该项：{exc}")

    # 4) systemd 单元：名字写错时现在就能发现，不用等 restart
    if service_name and _has_systemd():
        rc, out = _run_capture(ctx, f"systemctl show -p LoadState --value {service_name}")
        state = (out or "").strip()
        if rc == 0 and state in ("not-found", ""):
            return False, f"systemd 单元 {service_name} 不存在（检查 jar.service_name）"
        ctx.log(f"[preflight] systemd 单元 {service_name} 状态 {state or 'unknown'}")

    return True, "环境检查通过"


def _preflight_static(ctx: DeployCtx) -> tuple[bool, str]:
    st = ctx.service.get("static", {}) or {}
    raw = str(st.get("web_root", "") or "")
    if not raw:
        return True, "仅归档，无需检查"
    from .settings import BASE_DIR
    web_root = Path(raw)
    if not web_root.is_absolute():
        web_root = (BASE_DIR / web_root).resolve()
    parent = web_root.parent
    if not parent.exists():
        return False, f"静态目录的上级不存在：{parent}"
    if not os.access(parent, os.W_OK):
        return False, f"静态目录的上级不可写：{parent}（无法切换 {web_root.name}）"
    return True, "环境检查通过"


def _has_systemd() -> bool:
    return (not sys.platform.startswith("win")) and Path("/run/systemd/system").exists()


def _run_capture(ctx: DeployCtx, cmd: str) -> tuple[int, str]:
    """执行命令并回收输出；用临时文件接 stdout，避免额外改执行器接口。"""
    import tempfile

    with tempfile.NamedTemporaryFile("w+", suffix=".out", delete=False) as fh:
        out_path = fh.name
    try:
        rc = ctx.exec(f"{cmd} > {out_path} 2>&1")
        try:
            text = Path(out_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        return rc, text
    finally:
        Path(out_path).unlink(missing_ok=True)


# ---------------- jar ----------------

def _atomic_copy(src: Path, dst: Path) -> None:
    """同目录临时文件 + os.replace 原子落位。

    直接 copy 覆盖正在被进程占用的 jar，中途失败会留下半个文件；原子替换能保证
    目标要么是旧版、要么是新版，不会出现“写了 20MB 的新包”。
    """
    tmp = dst.with_name(f"{dst.name}.new-{os.getpid()}")
    try:
        shutil.copy2(src, tmp)
        if not sys.platform.startswith("win"):
            os.chmod(tmp, 0o644)
        # 把内容刷到磁盘再换名，断电场景下不至于换出空文件
        try:
            fd = os.open(str(tmp), os.O_RDWR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass  # 某些文件系统/平台不支持 fsync，不影响替换本身
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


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
    keep = max(2, int(svc.get("keep_count", 3)))

    if runtime == "systemd":
        if install_dir:
            install_dir.mkdir(parents=True, exist_ok=True)
            target = install_dir / "app.jar"
            backup: Optional[Path] = None
            # 保留上一份用于回滚
            if target.exists():
                backup = install_dir / f"app.jar.bak.{int(time.time())}"
                try:
                    shutil.copy2(target, backup)
                    ctx.log(f"[jar] 旧包备份为 {backup.name}")
                except OSError as exc:
                    ctx.log(f"[jar] 备份旧包失败，继续发布（本次将无法自动回滚）: {exc}")
                    backup = None
            try:
                _atomic_copy(staged, target)
            except PermissionError as exc:
                owner = ""
                try:
                    import pwd
                    owner = pwd.getpwuid(target.stat().st_uid).pw_name
                except Exception:
                    pass
                hint = (f"目标 {target} 不可写"
                        + (f"（属主 {owner}）" if owner else "")
                        + "，请修正目录/文件属主后重试："
                          f"sudo chown -R $(id -un):$(id -gn) {install_dir}")
                return False, f"{hint}；原始错误 {exc}"
            ctx.log(f"[jar] 已原子替换到 {target}")

            # 备份不是越多越好：按 keep_count 轮转，否则每次发布都多留一个 50MB
            removed = cleanup.prune_bak_files(install_dir, keep, ctx.log)
            if removed:
                ctx.log(f"[jar] 清理旧备份 {removed} 份（保留最近 {keep} 份）")

            ctx.state["rollback"] = {
                "kind": "jar",
                "backup": str(backup) if backup else "",
                "target": str(target),
                "service_name": service_name,
            }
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


def rollback(ctx: DeployCtx) -> tuple[bool, str]:
    """把上一次的 jar 还原回去并重启，健康检查失败时由 runner 调用。"""
    info = (ctx.state or {}).get("rollback") or {}
    backup = info.get("backup") or ""
    target = info.get("target") or ""
    service_name = info.get("service_name") or ""

    if not backup or not Path(backup).exists():
        return False, "没有可用的上一版备份（首次发布或备份失败），未回滚"
    if not target:
        return False, "回滚信息缺少目标路径"

    ctx.log(f"[rollback] 还原 {Path(backup).name} -> {target}")
    try:
        _atomic_copy(Path(backup), Path(target))
    except OSError as exc:
        return False, f"还原失败: {exc}"

    if service_name:
        rc = ctx.exec(f"systemctl restart {service_name}")
        if rc != 0:
            return False, f"回滚后 systemctl restart {service_name} 失败 (rc={rc})"
    ok, msg = wait_health(ctx)
    return ok, ("已回滚到上一版本且健康检查通过" if ok else f"已回滚但健康检查未通过（{msg}）")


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
    # 记下本次跑的是哪个镜像，手动回滚时靠它 retag 回去
    ref = _capture_image_ref(dk.get("image_patterns", []))
    if ref:
        ctx.state["artifact"] = ref
        ctx.log(f"[docker] 记录镜像引用 {ref.split('|')[0]}（{ref.split('|')[-1][:12]}）")
    return True, "docker compose 已更新"


def _capture_image_ref(patterns: list[str]) -> str:
    """按 image_patterns 取最新构建的镜像，返回 `repo:tag|image_id`。"""
    import fnmatch
    import subprocess
    try:
        r = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}|{{.ID}}"],
                           capture_output=True, text=True, timeout=15)
    except Exception:
        return ""
    if r.returncode != 0:
        return ""
    for line in r.stdout.splitlines():          # docker images 默认按创建时间倒序
        repo_tag, _, image_id = line.partition("|")
        if not image_id:
            continue
        for pat in (patterns or []):
            if fnmatch.fnmatchcase(repo_tag, pat):
                return f"{repo_tag}|{image_id}"
    return ""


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
        prev_target = None
        if web_root.is_symlink():
            try:
                prev_target = str(web_root.resolve())
            except OSError:
                prev_target = None
        tmp_link = web_root.with_name(f"{web_root.name}.new")
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(str(ctx.version_dir), str(tmp_link))
        os.replace(str(tmp_link), str(web_root))
        ctx.log(f"[static] 软链已切换 {web_root} -> {ctx.version_dir.name}")
        ctx.state["rollback"] = {"strategy": "symlink", "web_root": str(web_root),
                                 "prev_target": prev_target or ""}
        removed = cleanup.prune_legacy_dirs(web_root, int(svc.get("keep_count", 3)), ctx.log)
        if removed:
            ctx.log(f"[static] 清理历史实体目录 {removed} 份")
        return True, f"静态文件已发布（{copied} 个文件，版本 {ctx.version_dir.name}）"

    # 部署后校验（健康检查 / 接口探活）失败时要能把站点切回上一版本，这里先记下旧位置
    prev_target = None
    if web_root.is_symlink():
        try:
            prev_target = str(web_root.resolve())
        except OSError:
            prev_target = None
    elif web_root.is_dir():
        prev_target = str(web_root)
    backup = _swap_static_tree(ctx.version_dir, web_root, ctx.log)
    ctx.state["rollback"] = {"strategy": "copy", "web_root": str(web_root),
                             "backup": str(backup) if backup else "",
                             "prev_target": prev_target}
    removed = cleanup.prune_legacy_dirs(web_root, int(svc.get("keep_count", 3)), ctx.log)
    if removed:
        ctx.log(f"[static] 清理历史目录 {removed} 份")
    return True, f"静态文件已发布（{copied} 个文件，已原子切换 {web_root}）"


# ---------------- healthcheck ----------------

def wait_health(ctx: DeployCtx, timeout_sec: int | None = None,
                interval_sec: int | None = None) -> tuple[bool, str]:
    hc = ctx.service.get("healthcheck", {}) or {}
    url = hc.get("url")
    if not url:
        ctx.log("[health] 未配置 url，跳过健康检查")
        return True, "未配置健康检查"
    # 配置里的 timeout_sec / interval_sec 以前没被读取，长启动的服务会被 90 秒硬超时误杀
    if timeout_sec is None:
        timeout_sec = int(hc.get("timeout_sec", 90))
    if interval_sec is None:
        interval_sec = int(hc.get("interval_sec", 5))
    expect = hc.get("expect_status", 200)
    if isinstance(expect, int):
        expect = [expect]
    deadline = time.time() + timeout_sec
    ctx.log(f"[health] 等待 {url}（期望 {expect}，超时 {timeout_sec}s，间隔 {interval_sec}s）")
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


DISPATCH: dict[str, Callable[[DeployCtx], tuple[bool, str]]] = {
    "jar": deploy_jar,
    "docker": deploy_docker,
    "static": deploy_static,
}

PREFLIGHT: dict[str, Callable[[DeployCtx], tuple[bool, str]]] = {
    "jar": _preflight_jar,
    "static": _preflight_static,
}

def rollback_static_latest(ctx: DeployCtx) -> tuple[bool, str]:
    """部署后校验失败时把静态站切回上一版本。

    软链形态把链接指回切换前的目标目录；复制形态把当前目录挪开、把 `.pre-rollback-*`
    备份挪回来。两者都不再跑健康检查：校验本身已经失败，再等一遍只会重复等待。
    """
    info = dict((ctx.state or {}).get("rollback") or {})
    if not info:
        return False, "没有可用的回滚信息"
    web_root = Path(info.get("web_root") or "")
    if not info.get("web_root"):
        return False, "静态站没有站点目录，无法回滚"
    strategy = info.get("strategy") or "copy"

    if strategy == "symlink":
        prev_raw = str(info.get("prev_target") or "")
        prev = Path(prev_raw) if prev_raw else None
        if prev is None or not prev.is_dir():
            return False, f"上一版本目录不可用：{prev_raw or '未记录'}"
        tmp_link = web_root.with_name(f"{web_root.name}.new")
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(str(prev), str(tmp_link))
        os.replace(str(tmp_link), str(web_root))
        ctx.log(f"[rollback] 软链已切回 {web_root} -> {prev.name}")
        return True, f"已回滚到上一版本 {prev.name}"

    backup_raw = str(info.get("backup") or "")
    backup = Path(backup_raw) if backup_raw else None
    if backup is None or not backup.is_dir():
        return False, "没有上一版本的站点备份，无法回滚"
    if web_root.is_symlink() or web_root.exists():
        failed = _unique_sibling(web_root.with_name(
            f"{web_root.name}.failed-{time.strftime('%Y%m%d%H%M%S')}"))
        os.replace(str(web_root), str(failed))
        ctx.log(f"[rollback] 失败版本目录留存为 {failed.name}")
    os.replace(str(backup), str(web_root))
    ctx.log(f"[rollback] 站点已切回上一版本 {backup.name}")
    return True, "已回滚到上一版本站点目录"


ROLLBACK: dict[str, Callable[[DeployCtx], tuple[bool, str]]] = {
    "jar": rollback,
    "static": rollback_static_latest,
}


# ---------------- 手动回滚到指定版本 ----------------

def _rollback_jar_release(ctx: DeployCtx, info: dict) -> tuple[bool, str]:
    release_dir = Path(info.get("release_dir") or "")
    src = release_dir / "app.jar"
    if not release_dir.is_dir() or not src.exists():
        return False, f"目标版本缺少 app.jar：{src}"

    jar_cfg = ctx.service.get("jar", {}) or {}
    install_dir = Path(jar_cfg.get("install_dir", "") or "")
    service_name = jar_cfg.get("service_name", "")
    if not install_dir:
        return False, "jar.install_dir 未配置，无法回滚"

    install_dir.mkdir(parents=True, exist_ok=True)
    target = install_dir / "app.jar"
    if target.exists():
        keep = install_dir / f"app.jar.pre-rollback.{int(time.time())}"
        try:
            shutil.copy2(target, keep)
            ctx.log(f"[rollback] 当前版本已另存为 {keep.name}（回滚前状态可找回）")
        except OSError as exc:
            ctx.log(f"[rollback] 另存当前版本失败，继续回滚：{exc}")

    ctx.log(f"[rollback] 还原 {release_dir.name}/app.jar -> {target}")
    try:
        _atomic_copy(src, target)
    except OSError as exc:
        return False, f"还原失败：{exc}"

    if service_name:
        rc = ctx.exec(f"systemctl restart {service_name}")
        if rc != 0:
            return False, f"回滚后 systemctl restart {service_name} 失败 (rc={rc})"
        ctx.log(f"[rollback] systemctl restart {service_name} 完成")

    ok, msg = wait_health(ctx)
    if ok:
        return True, f"已回滚到 {release_dir.name} 且健康检查通过"
    return False, f"已回滚到 {release_dir.name} 但健康检查未通过（{msg}）"


def docker_image_available(image_ids: list[str]) -> dict[str, bool]:
    """查本地 docker 还留着哪些镜像（回滚依赖它没被 prune 掉）。

    只跑一次 `docker images`，按 ID 前缀比对；docker 不可用或超时就返回空字典，
    调用方据此保持原行为，不会把"查不到"误报成"不可回滚"。
    """
    ids = [i for i in {str(x).strip() for x in image_ids} if i]
    if not ids:
        return {}
    try:
        out = subprocess.run(["docker", "images", "--no-trunc", "--format", "{{.ID}}"],
                             capture_output=True, text=True, timeout=8)
    except Exception:
        return {}
    if out.returncode != 0:
        return {}
    have = [line.strip() for line in out.stdout.splitlines() if line.strip()]
    return {i: any(h.startswith(i) or i.startswith(h) for h in have) for i in ids}


def _unique_sibling(base: Path) -> Path:
    """同名目录已存在时补 -1/-2 后缀。

    切换/备份目录名只精确到秒，同一秒内连发两次就会撞名；Windows 上往已存在的
    目录 rename 会直接报"拒绝访问"，所以先确保目标名可用。
    """
    if not (base.exists() or base.is_symlink()):
        return base
    for i in range(1, 100):
        cand = base.with_name(f"{base.name}-{i}")
        if not (cand.exists() or cand.is_symlink()):
            return cand
    return base.with_name(f"{base.name}-{uuid.uuid4().hex[:6]}")


def _legacy_name(web_root: Path) -> Path:
    return _unique_sibling(
        web_root.with_name(f"{web_root.name}.pre-rollback-{time.strftime('%Y%m%d%H%M%S')}"))


def _swap_static_tree(source_dir: Path, web_root: Path, log) -> Path | None:
    """用 source_dir 整棵替换 web_root：先复制到同级临时目录，再两次 rename。

    直接往 web_root 里覆盖/先清空的话，中途失败会留下半个站点甚至空站；
    换成「临时目录 + rename」后，最坏情况只是多一个 .new-<ts> 目录，线上仍是旧内容，
    顺带也能带走上一版残留的旧文件。
    """
    ts = time.strftime("%Y%m%d%H%M%S")
    staging = _unique_sibling(web_root.with_name(f"{web_root.name}.new-{ts}"))
    if staging.is_symlink() or staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(source_dir), str(staging),
                    ignore=shutil.ignore_patterns(".meta.json"))
    backup: Path | None = None
    if web_root.is_symlink() or web_root.exists():
        backup = _legacy_name(web_root)
        os.replace(str(web_root), str(backup))
        log(f"[static] 原目录留存为 {backup.name}")
    os.replace(str(staging), str(web_root))
    log(f"[static] 目录已切换 {web_root} <- {source_dir.name}")
    return backup


def _rollback_static_release(ctx: DeployCtx, info: dict) -> tuple[bool, str]:
    release_dir = Path(info.get("release_dir") or "")
    if not release_dir.is_dir():
        return False, f"目标版本目录不存在：{release_dir}"

    st = ctx.service.get("static", {}) or {}
    web_root_raw = str(st.get("web_root", "") or "")
    if not web_root_raw:
        return True, f"仅归档服务，无需切换（目标版本 {release_dir.name}）"
    from .settings import BASE_DIR
    web_root = Path(web_root_raw)
    if not web_root.is_absolute():
        web_root = (BASE_DIR / web_root).resolve()
    strategy = st.get("strategy", "copy")

    if strategy == "symlink":
        web_root.parent.mkdir(parents=True, exist_ok=True)
        if web_root.exists() and not web_root.is_symlink():
            legacy = _legacy_name(web_root)
            shutil.move(str(web_root), str(legacy))
            ctx.log(f"[rollback] 原实体目录留存为 {legacy.name}")
        tmp_link = web_root.with_name(f"{web_root.name}.new")
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(str(release_dir), str(tmp_link))
        os.replace(str(tmp_link), str(web_root))
        ctx.log(f"[rollback] 软链切回 {web_root} -> {release_dir.name}")
    else:
        _swap_static_tree(release_dir, web_root, ctx.log)
        ctx.log(f"[rollback] 已用 {release_dir.name} 覆盖 {web_root}")

    ok, msg = wait_health(ctx)
    if ok:
        return True, f"已回滚到 {release_dir.name} 且健康检查通过"
    return False, f"已回滚到 {release_dir.name} 但健康检查未通过（{msg}）"


def _rollback_docker_release(ctx: DeployCtx, info: dict) -> tuple[bool, str]:
    """docker 回滚：把历史镜像重新打成 compose 里用的标签，再 up 一次。"""
    ref = str(info.get("image") or "")
    if not ref or "|" not in ref:
        return False, "该版本没有记录可用的镜像引用，无法回滚"
    repo_tag, image_id = ref.split("|", 1)
    ctx.log(f"[rollback] docker tag {image_id[:12]} -> {repo_tag}")
    rc = ctx.exec(f"docker tag {image_id} {repo_tag}")
    if rc != 0:
        return False, f"docker tag 失败 (rc={rc})，镜像可能已被清理"

    up_cmd = (ctx.service.get("docker", {}) or {}).get("up_command", "")
    if not up_cmd:
        return False, "docker.up_command 未配置"
    rc = ctx.exec(up_cmd, cwd=ctx.repo_dir)
    if rc != 0:
        return False, f"docker 启动命令失败 (rc={rc})"

    ok, msg = wait_health(ctx)
    if ok:
        return True, f"已回滚到镜像 {repo_tag} 且健康检查通过"
    return False, f"已回滚到镜像 {repo_tag} 但健康检查未通过（{msg}）"


def rollback_to_release(ctx: DeployCtx) -> tuple[bool, str]:
    """把手动回滚分派到对应形态；目标信息由 runner 放进 ctx.state。"""
    info = (ctx.state or {}).get("rollback_target") or {}
    kind = (ctx.service.get("deploy_type") or "").lower()
    if kind == "jar":
        return _rollback_jar_release(ctx, info)
    if kind == "static":
        return _rollback_static_release(ctx, info)
    if kind == "docker":
        return _rollback_docker_release(ctx, info)
    return False, f"部署形态 {kind} 不支持回滚"