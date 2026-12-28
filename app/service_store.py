"""服务清单的在线维护：解析校验 → 写回 services.local.yaml（备份 + 原子写）→ 热重载。

约定三点：
1. 只写 `config/services.local.yaml`（gitignored 的本机清单），仓库里的 `services.yaml`
   保持模板身份不动，避免 `git pull` 冲突；
2. 写回时保留文档里的其它字段（`server:` 等），只替换 `services` 列表；
3. `env` 不在接口里回显，也不允许在线覆盖：提交里没有 `env` 就沿用原值，避免误删密钥。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import yaml

from . import pipeline
from .settings import settings

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
DEPLOY_TYPES = pipeline.DEPLOY_TYPES
STRATEGIES = ("copy", "symlink")
BACKUP_KEEP = 10

HEADER = (
    "# 本机真实配置：git 忽略，不入库\n"
    "# 在线新增/编辑/删除服务会重写本文件；每次写入前备份为 services.local.yaml.bak-online-<时间戳>\n"
)


class ConfigError(ValueError):
    """配置内容不合法，消息直接回给前端。"""


# ---------------- 读 ----------------

def _local_path() -> Path:
    return settings.local_path


def local_doc() -> dict[str, Any]:
    path = _local_path()
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"services.local.yaml 解析失败，先修好这个文件再操作：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("services.local.yaml 根节点必须是映射")
    return data


def as_yaml(svc: dict[str, Any]) -> str:
    """把一条服务配置导成可编辑的 YAML 文本（不含 env）。"""
    safe = {k: v for k, v in svc.items() if k not in ("env", "stages_source")}
    return yaml.safe_dump([safe], allow_unicode=True, sort_keys=False,
                          default_flow_style=False, width=200)


# ---------------- 校验 ----------------

def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def validate(svc: Any) -> dict[str, Any]:
    _require(isinstance(svc, dict), "服务配置必须是 YAML 映射（key: value）")
    name = str(svc.get("name") or "").strip()
    _require(bool(NAME_RE.match(name)),
             "name 必填，只允许小写字母、数字、点、下划线和短横线，且必须字母或数字开头")
    svc["name"] = name

    # 流水线节点：显式 stages 优先，缺省时按部署形态生成（归档条目不做节点化处理）
    stages_in = svc.get("stages")
    if stages_in is not None:
        _require(isinstance(stages_in, list), "stages 必须是节点列表（type / params）")
    if stages_in and not svc.get("archived"):
        derived = pipeline.deploy_type_of(stages_in)
        if not svc.get("deploy_type") and derived:
            svc["deploy_type"] = derived
        problems = pipeline.validate_stages(stages_in, svc.get("deploy_type"))
        errors = [p["message"] for p in problems if p["level"] == "error"]
        _require(not errors, "流水线校验未通过：" + "；".join(errors))

    dtype = svc.get("deploy_type")
    _require(dtype in DEPLOY_TYPES,
             f"deploy_type 必须是 {' / '.join(DEPLOY_TYPES)} 之一，当前为 {dtype!r}")

    # 节点参数是唯一事实来源：刷回旧字段，避免界面与 YAML 两处不一致
    if not svc.get("archived"):
        # 记下来源：显式编排还是由部署形态生成，界面据此说明「这套节点从哪来的」。
        # 来源可能已由 parse_payload 标好（校验会跑两遍，第二遍不能把 generated 改成 explicit）。
        source = svc.get("stages_source")
        if source not in ("explicit", "generated"):
            source = "explicit" if stages_in else "generated"
        svc["stages"] = pipeline.normalize_stages(svc)
        svc["stages_source"] = source
        pipeline.sync_legacy_fields(svc)

    git = svc.get("git")
    if git is not None:
        _require(isinstance(git, dict), "git 必须是映射（url / branch / mirror_url…）")

    if svc.get("port") is not None:
        _require(isinstance(svc["port"], int) and 0 <= svc["port"] <= 65535, "port 必须是 0~65535 的整数")
    if svc.get("keep_count") is not None:
        _require(isinstance(svc["keep_count"], int) and svc["keep_count"] >= 1, "keep_count 必须 ≥ 1")
    # weight = 该服务占几个并发槽位（重构建配 2，让同一时间只跑一个重构建）
    if svc.get("weight") is not None:
        _require(isinstance(svc["weight"], int) and not isinstance(svc["weight"], bool)
                 and 1 <= svc["weight"] <= 8, "weight 必须是 1~8 的整数")
    # group 只影响前端分组显示，留空即不分组；限制长度避免把整段说明塞进标题
    if svc.get("group") is not None:
        _require(isinstance(svc["group"], str), "group 必须是字符串（例如 业务系统 / 基础设施）")
        svc["group"] = svc["group"].strip()
        _require(len(svc["group"]) <= 40, "group 最长 40 个字符")

    # archived：归档退役条目，不再走平台部署 / 探测；允许空产物路径与健康检查
    archived = svc.get("archived")
    if archived is not None:
        _require(isinstance(archived, bool), "archived 必须是布尔值")
    svc["archived"] = bool(archived) if archived is not None else False

    build = svc.get("build") or {}
    _require(isinstance(build, dict), "build 必须是映射")

    cache_dirs = build.get("cache_dirs")
    if cache_dirs is not None:
        _require(isinstance(cache_dirs, list) and all(isinstance(x, str) for x in cache_dirs),
                 "build.cache_dirs 必须是字符串列表（相对 workdir 的依赖目录）")
        for rel in cache_dirs:
            p = Path(rel)
            is_abs = p.is_absolute() or rel.startswith(("/", "\\")) or bool(re.match(r"^[A-Za-z]:", rel))
            _require(not is_abs and ".." not in p.parts,
                     f"cache_dirs 路径必须相对 workdir 且不得越界：{rel}")
    cache_disable = build.get("cache_disable")
    if cache_disable is not None:
        _require(isinstance(cache_disable, bool), "build.cache_disable 必须是布尔值")

    if dtype == "jar":
        jar = svc.get("jar") or {}
        _require(isinstance(jar, dict), "jar 必须是映射")
        _require(bool(jar.get("runtime")), "jar 服务必须配置 jar.runtime（systemd / nohup / none）")
        if jar.get("runtime") == "systemd":
            _require(bool(jar.get("service_name")), "jar.runtime=systemd 时必须配置 jar.service_name")
        if not build.get("skip"):
            _require(bool(build.get("artifact")), "jar 服务必须配置 build.artifact（构建产物的相对路径）")

    if dtype == "static":
        st = svc.get("static") or {}
        _require(isinstance(st, dict), "static 必须是映射")
        _require(bool(st.get("source_dir")), "static 服务必须配置 static.source_dir")
        if not svc["archived"]:
            _require(bool(str(st.get("web_root") or "").strip()),
                     "非归档 static 服务必须配置 static.web_root（归档条目可留空）")
        if st.get("strategy") is not None:
            _require(st["strategy"] in STRATEGIES,
                     f"static.strategy 只能是 {' / '.join(STRATEGIES)}；web_root 是软链时用 symlink")

    if dtype == "docker":
        dk = svc.get("docker") or {}
        _require(bool(dk.get("up_command")), "docker 服务必须配置 docker.up_command")

    hc = svc.get("healthcheck")
    if hc is not None:
        _require(isinstance(hc, dict), "healthcheck 必须是映射")
        if hc.get("url"):
            _require(str(hc["url"]).startswith("http"), "healthcheck.url 必须是 http(s) 地址")

    return svc


def parse_text(text: str) -> dict[str, Any]:
    """把前端粘贴的 YAML 解析成一条服务配置。允许是单条映射或只含一项的列表。"""
    raw = (text or "").strip()
    _require(bool(raw), "配置内容为空")
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 解析失败：{exc}") from exc
    if isinstance(data, list):
        _require(len(data) == 1, "一次只能提交一条服务配置（YAML 列表长度必须为 1）")
        data = data[0]
    if isinstance(data, dict) and "services" in data and isinstance(data["services"], list):
        _require(len(data["services"]) == 1, "一次只能提交一条服务配置")
        data = data["services"][0]
    return validate(data)


def parse_payload(body: dict[str, Any]) -> dict[str, Any]:
    """把接口载荷转成一条服务配置：YAML 文本或 {service, stages} 表单二选一。"""
    text = body.get("yaml")
    service = body.get("service")
    if service is not None:
        _require(isinstance(service, dict), "service 必须是映射")
        svc = dict(service)
        if body.get("stages") is not None:
            svc["stages"] = body["stages"]
        # 在进入校验前就标明来源：validate 会被调用两次，靠它区分「人编排」和「按形态生成」
        svc["stages_source"] = "explicit" if (body.get("stages") is not None
                                             or svc.get("stages")) else "generated"
        return validate(svc)
    _require(bool(str(text or "").strip()), "请求体需要 yaml 或 service 之一")
    return parse_text(str(text))


# ---------------- 写 ----------------
def _backup(path: Path) -> None:
    if not path.exists():
        return
    stamp = time.strftime("%Y%m%d%H%M%S")
    target = path.with_name(f"{path.name}.bak-online-{stamp}")
    n = 1
    # 同一秒里连改两次（新增后立刻编辑）会撞名，直接覆盖就把上一份备份弄丢了
    while target.exists():
        target = path.with_name(f"{path.name}.bak-online-{stamp}-{n}")
        n += 1
    target.write_bytes(path.read_bytes())
    olds = sorted(path.parent.glob(f"{path.name}.bak-online-*"))
    for old in olds[:-BACKUP_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def _save(doc: dict[str, Any]) -> None:
    path = _local_path()
    _backup(path)
    text = HEADER + yaml.safe_dump(doc, allow_unicode=True, sort_keys=False,
                                   default_flow_style=False, width=200)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def upsert(svc: dict[str, Any], expect_name: str | None = None,
           must_be_new: bool = False) -> dict[str, Any]:
    """新增或替换一条服务，随后热重载。返回落盘后的配置。"""
    svc = validate(svc)
    name = svc["name"]
    if expect_name:
        _require(name == expect_name, f"URL 里的服务名 {expect_name} 与配置里的 name {name} 不一致")

    doc = local_doc()
    services = doc.get("services") or []
    _require(isinstance(services, list), "services 必须是列表")

    idx = next((i for i, s in enumerate(services) if (s or {}).get("name") == name), None)
    if must_be_new:
        _require(idx is None, f"服务 {name} 已存在，请用「编辑」修改，或换个名字")
    if idx is None:
        services.append(svc)
    else:
        # env 不在接口里回显，提交里没有就沿用原值，避免在线编辑把密钥删掉
        if "env" not in svc and isinstance(services[idx], dict) and services[idx].get("env"):
            svc["env"] = services[idx]["env"]
        services[idx] = svc

    doc["services"] = services
    _save(doc)
    settings.reload()
    return svc


def remove(name: str) -> bool:
    doc = local_doc()
    services = doc.get("services") or []
    left = [s for s in services if (s or {}).get("name") != name]
    if len(left) == len(services):
        return False
    doc["services"] = left
    _save(doc)
    settings.reload()
    return True