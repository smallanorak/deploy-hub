"""发布流水线的节点化配置：节点目录、参数校验、默认流水线生成、YAML 输出。

设计要点：
1. 节点目录是封闭集合（`NODE_CATALOG`），不存在「任意脚本节点」；
2. 每个节点只允许目录里声明的参数，手写 YAML 拼错字段名会被拒，不会静默生效；
3. 老配置没有 `stages` 时，按部署形态生成一条与旧执行链等价的默认流水线；
4. 节点的 `step` 映射到既有的六个步骤位（checkout / preflight / build / deploy /
   healthcheck / cleanup），历史记录与前端步骤条无需迁移。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

import yaml

DEPLOY_TYPES = ("jar", "static", "docker")
ZONES = ("first", "pre", "build", "deploy", "post", "last")
KIND_STR = "str"
KIND_INT = "int"
KIND_ENUM = "enum"


class PipelineError(ValueError):
    """流水线配置不合法，消息直接给前端或落到发布日志。"""


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    kind: str = KIND_STR
    default: str = ""
    required: bool = False
    required_when: Optional[Callable[[dict], bool]] = None
    enum: tuple[str, ...] = ()
    labels: tuple[tuple[str, str], ...] = ()   # 枚举值的展示文案，界面不再直接暴露 systemd/always 这类代码
    min: Optional[int] = None
    max: Optional[int] = None
    pattern: str = ""
    path_like: bool = False
    wide: bool = False
    help: str = ""


@dataclass(frozen=True)
class NodeSpec:
    type: str
    cat: str
    label: str
    zone: str
    step: str
    params: tuple[Param, ...] = ()
    repeatable: bool = False
    deploy_type: Optional[str] = None
    summary: str = ""


def _p(key: str, label: str, **kw: Any) -> Param:
    return Param(key=key, label=label, **kw)


NODE_CATALOG: dict[str, NodeSpec] = {
    "source.checkout": NodeSpec(
        "source.checkout", "源码", "拉取代码", "first", "checkout",
        params=(_p("branch", "分支", help="留空即用服务配置里的分支"),),
        summary="强制对齐远端最新提交"),
    "check.preflight": NodeSpec(
        "check.preflight", "前置", "发布前预检", "pre", "preflight",
        summary="端口 / 目录 / unit 检查"),
    "build.maven": NodeSpec(
        "build.maven", "构建", "Maven 构建", "build", "build",
        params=(
            _p("goals", "构建目标", default="clean package -DskipTests", required=True, wide=True,
               help="拼成 mvn -B <构建目标>"),
        ),
        summary="mvn -B"),
    "build.npm": NodeSpec(
        "build.npm", "构建", "前端构建", "build", "build",
        params=(
            _p("pm", "包管理器", kind=KIND_ENUM, default="npm", enum=("npm", "pnpm", "yarn")),
            _p("run", "构建脚本", default="build", required=True),
        ),
        summary="run build"),
    "build.command": NodeSpec(
        "build.command", "构建", "自定义构建命令", "build", "build", repeatable=True,
        params=(
            _p("command", "命令", required=True, wide=True, help="在仓库目录下执行，超时即中止"),
            _p("timeout_sec", "超时（秒）", kind=KIND_INT, default="1800", min=30, max=7200),
        ),
        summary="自定义命令"),
    "build.skip": NodeSpec(
        "build.skip", "构建", "跳过构建", "build", "build",
        summary="产物已在仓库里"),
    "build.gradle": NodeSpec(
        "build.gradle", "构建", "Gradle 构建", "build", "build",
        params=(
            _p("tasks", "构建任务", default="build", required=True, wide=True,
               help="可写多个任务，如 assemble bootJar"),
            _p("wrapper", "启动方式", kind=KIND_ENUM, default="./gradlew",
               enum=("./gradlew", "gradle"),
               labels=(("./gradlew", "项目自带 gradlew"), ("gradle", "系统已装 gradle"))),
            _p("timeout_sec", "超时（秒）", kind=KIND_INT, default="1800", min=30, max=7200),
        ),
        summary="./gradlew build"),
    "deploy.jar": NodeSpec(
        "deploy.jar", "部署", "部署 jar", "deploy", "deploy", deploy_type="jar",
        params=(
            _p("runtime", "托管方式", kind=KIND_ENUM, default="systemd",
               enum=("systemd", "nohup", "none"),
               labels=(("systemd", "systemd 托管"), ("nohup", "nohup 常驻"),
                       ("none", "只放包不启动"))),
            _p("service_name", "unit / 进程名",
               required_when=lambda p: (p.get("runtime") or "systemd") == "systemd"),
            _p("artifact", "产物路径", required=True, path_like=True, wide=True),
        ),
        summary="systemd 托管"),
    "deploy.static": NodeSpec(
        "deploy.static", "部署", "发布静态站", "deploy", "deploy", deploy_type="static",
        params=(
            _p("source_dir", "产物目录", required=True, path_like=True, default="dist"),
            _p("web_root", "站点根目录", required=True, wide=True,
               help="nginx 站点目录；软链方式时会被指向新版本目录"),
            _p("strategy", "落地方式", kind=KIND_ENUM, default="symlink",
               enum=("copy", "symlink"),
               labels=(("copy", "复制覆盖"), ("symlink", "软链切换"))),
        ),
        summary="dist → 站点目录"),
    "deploy.docker": NodeSpec(
        "deploy.docker", "部署", "更新容器", "deploy", "deploy", deploy_type="docker",
        params=(_p("up_command", "启动命令", required=True, wide=True,
                   default="docker compose up -d --build"),),
        summary="compose 重建"),
    "check.health": NodeSpec(
        "check.health", "校验", "健康检查", "post", "healthcheck",
        params=(
            _p("url", "探活地址", pattern=r"^https?://", wide=True,
               help="留空即跳过健康检查"),
            _p("expect_status", "期望状态码", kind=KIND_INT, default="200", min=100, max=599),
            _p("timeout_sec", "总超时（秒）", kind=KIND_INT, default="90", min=5, max=1800),
            _p("interval_sec", "探测间隔（秒）", kind=KIND_INT, default="5", min=1, max=60),
        ),
        summary="期望 HTTP 200"),
    "check.http": NodeSpec(
        "check.http", "校验", "接口探活", "post", "healthcheck",
        params=(
            _p("url", "请求地址", required=True, pattern=r"^https?://", wide=True,
               help="部署后真实打一次业务接口，比健康检查更贴近用户视角"),
            _p("method", "请求方法", kind=KIND_ENUM, default="GET",
               enum=("GET", "POST", "HEAD")),
            _p("expect_status", "期望状态码", kind=KIND_INT, default="200", min=100, max=599),
            _p("expect_body", "响应需包含", wide=True,
               help="留空只校验状态码；填了就要求响应正文里出现这段文字"),
            _p("timeout_sec", "超时（秒）", kind=KIND_INT, default="15", min=1, max=300),
        ),
        summary="GET → 200"),
    "notify.result": NodeSpec(
        "notify.result", "收尾", "结果通知", "post", "cleanup",
        params=(
            _p("on", "通知时机", kind=KIND_ENUM, default="always",
               enum=("always", "success", "failure"),
               labels=(("always", "不论成功失败"), ("success", "仅成功时"),
                       ("failure", "仅失败时"))),
            _p("note", "附加说明", wide=True,
               help="写进通知正文，比如「已切到 v2 接口」"),
        ),
        summary="按结果发通知"),
    "housekeeping.rotate": NodeSpec(
        "housekeeping.rotate", "收尾", "轮转历史产物", "last", "cleanup",
        params=(_p("keep_count", "保留份数", kind=KIND_INT, default="5", min=1, max=50),),
        summary="保留 5 份"),
}

P1_NODES: tuple[dict[str, str], ...] = ()

DEFAULTS: dict[str, tuple[str, ...]] = {
    "jar": ("source.checkout", "check.preflight", "build.maven", "deploy.jar",
            "check.health", "housekeeping.rotate"),
    "static": ("source.checkout", "check.preflight", "build.npm", "deploy.static",
               "check.health", "housekeeping.rotate"),
    "docker": ("source.checkout", "check.preflight", "deploy.docker",
               "check.health", "housekeeping.rotate"),
}

_ABS_RE = re.compile(r"^(/|\\|[A-Za-z]:)")


# ---------------- 目录导出 ----------------

def catalog_payload() -> list[dict[str, Any]]:
    out = []
    for spec in NODE_CATALOG.values():
        out.append({
            "type": spec.type, "cat": spec.cat, "label": spec.label,
            "zone": spec.zone, "step": spec.step, "repeatable": spec.repeatable,
            "deploy_type": spec.deploy_type, "summary": spec.summary,
            "params": [_param_payload(p) for p in spec.params],
        })
    return out


def _param_payload(p: Param) -> dict[str, Any]:
    return {
        "key": p.key, "label": p.label, "kind": p.kind, "default": p.default,
        "required": p.required, "enum": list(p.enum), "min": p.min, "max": p.max,
        "labels": dict(p.labels),
        "wide": p.wide, "help": p.help, "path_like": p.path_like,
    }


# ---------------- 默认流水线 ----------------

def _node(node_type: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return {"type": node_type, "params": dict(params or {})}


def _build_node(svc: dict[str, Any]) -> Optional[dict[str, Any]]:
    """老配置的构建段 → 等价节点：有命令就用自定义命令节点，保证行为一致。"""
    build = svc.get("build") or {}
    if build.get("skip"):
        return _node("build.skip")
    cmd = str(build.get("command") or "").strip()
    if cmd:
        params = {"command": cmd}
        if build.get("timeout_sec"):
            params["timeout_sec"] = str(build["timeout_sec"])
        return _node("build.command", params)
    if svc.get("deploy_type") == "jar" and build.get("artifact"):
        return _node("build.maven", {"goals": "clean package -DskipTests"})
    return None


def default_stages(svc: dict[str, Any]) -> list[dict[str, Any]]:
    """按部署形态生成与旧执行链等价的默认流水线。"""
    dtype = svc.get("deploy_type")
    if dtype not in DEPLOY_TYPES:
        raise PipelineError(f"deploy_type 必须是 {' / '.join(DEPLOY_TYPES)} 之一，当前为 {dtype!r}")

    stages: list[dict[str, Any]] = [_node("source.checkout"), _node("check.preflight")]

    build_node = _build_node(svc)
    if build_node:
        stages.append(build_node)

    if dtype == "jar":
        jar = svc.get("jar") or {}
        stages.append(_node("deploy.jar", {
            "runtime": jar.get("runtime") or "none",
            "service_name": jar.get("service_name") or "",
            "artifact": (svc.get("build") or {}).get("artifact") or "",
        }))
    elif dtype == "static":
        st = svc.get("static") or {}
        stages.append(_node("deploy.static", {
            "source_dir": st.get("source_dir") or "",
            "web_root": st.get("web_root") or "",
            "strategy": st.get("strategy") or "copy",
        }))
    else:
        dk = svc.get("docker") or {}
        stages.append(_node("deploy.docker", {"up_command": dk.get("up_command") or ""}))

    hc = svc.get("healthcheck") or {}
    if hc.get("url"):
        expect = hc.get("expect_status", 200)
        # 老配置允许写成列表（[200, 204]），节点参数只表达「一个期望码」，取第一个
        if isinstance(expect, (list, tuple)):
            expect = expect[0] if expect else 200
        params = {"url": hc["url"], "expect_status": str(expect)}
        if hc.get("timeout_sec"):
            params["timeout_sec"] = str(hc["timeout_sec"])
        if hc.get("interval_sec"):
            params["interval_sec"] = str(hc["interval_sec"])
        stages.append(_node("check.health", params))

    stages.append(_node("housekeeping.rotate", {
        "keep_count": str(svc.get("keep_count") or 5)}))
    return stages


def normalize_stages(svc: dict[str, Any]) -> list[dict[str, Any]]:
    """取实际生效的节点序列：显式 stages 优先，否则按部署形态生成默认链。

    返回的每个节点都已把缺省参数补齐，执行侧不用再判空。
    """
    raw = svc.get("stages")
    stages = raw if isinstance(raw, list) and raw else default_stages(svc)
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(stages):
        if not isinstance(item, dict):
            raise PipelineError(f"第 {idx + 1} 个节点必须是映射（type / params）")
        node_type = item.get("type")
        spec = NODE_CATALOG.get(str(node_type))
        if spec is None:
            raise PipelineError(f"第 {idx + 1} 个节点类型未知：{node_type!r}")
        params = stage_params(spec, item.get("params") or {})
        out.append({"type": spec.type, "params": params})
    return out


def stage_params(spec: NodeSpec, params: dict[str, Any]) -> dict[str, str]:
    """补齐缺省值并统一成字符串，供执行侧稳定消费。"""
    out: dict[str, str] = {}
    for p in spec.params:
        value = params.get(p.key)
        if value is None:
            out[p.key] = p.default
        else:
            out[p.key] = str(value).strip()
    return out


def deploy_type_of(stages: list[dict[str, Any]]) -> Optional[str]:
    """由部署节点回填服务的 deploy_type，避免界面上两处填不一致。"""
    for stage in stages:
        spec = NODE_CATALOG.get(stage.get("type", ""))
        if spec and spec.deploy_type:
            return spec.deploy_type
    return None


# ---------------- 校验 ----------------

def _problem(level: str, message: str, index: Optional[int] = None,
             field: Optional[str] = None) -> dict[str, Any]:
    return {"level": level, "message": message, "index": index, "field": field}


def validate_stages(stages: Any, deploy_type: Optional[str] = None) -> list[dict[str, Any]]:
    """校验节点序列，返回问题列表（level=error 即拒绝保存）。"""
    problems: list[dict[str, Any]] = []
    if stages is None:
        return problems
    if not isinstance(stages, list):
        return [_problem("error", "stages 必须是节点列表")]
    if not stages:
        return [_problem("error", "流水线为空：至少要有拉取代码与部署节点")]

    seen: dict[str, int] = {}
    deploy_positions: list[int] = []
    for idx, item in enumerate(stages):
        pos = idx + 1
        if not isinstance(item, dict):
            problems.append(_problem("error", f"第 {pos} 个节点必须是映射（type / params）", idx))
            continue
        node_type = item.get("type")
        spec = NODE_CATALOG.get(str(node_type))
        if spec is None:
            problems.append(_problem("error", f"第 {pos} 个节点类型未知：{node_type!r}"
                                     "（只允许平台内置节点）", idx))
            continue
        seen[spec.type] = seen.get(spec.type, 0) + 1
        if seen[spec.type] > 1 and not spec.repeatable:
            problems.append(_problem("error", f"第 {pos} 个节点「{spec.label}」重复出现", idx))
        if spec.deploy_type:
            deploy_positions.append(idx)

        raw_params = item.get("params") or {}
        if not isinstance(raw_params, dict):
            problems.append(_problem("error", f"第 {pos} 个节点「{spec.label}」的 params 必须是映射", idx))
            continue
        known = {p.key for p in spec.params}
        for key in raw_params:
            if key not in known:
                problems.append(_problem(
                    "error", f"第 {pos} 个节点「{spec.label}」没有参数 {key!r}", idx, str(key)))
        for p in spec.params:
            problems.extend(_validate_param(p, raw_params.get(p.key), pos, idx, raw_params))

    # 顺序规则
    if str((stages[0] or {}).get("type")) != "source.checkout":
        problems.append(_problem("error", "第 1 个节点必须是「拉取代码」", 0))
    if len(deploy_positions) != 1:
        where = "缺少部署节点" if not deploy_positions else "部署节点重复"
        problems.append(_problem("error", f"必须且只能有 1 个部署节点（当前 {len(deploy_positions)} 个：{where}）"))
    else:
        deploy_idx = deploy_positions[0]
        spec = NODE_CATALOG[str(stages[deploy_idx]["type"])]
        if deploy_type and spec.deploy_type != deploy_type:
            problems.append(_problem(
                "error", f"第 {deploy_idx + 1} 个节点「{spec.label}」与服务部署形态 {deploy_type} 不一致",
                deploy_idx))
        for idx, item in enumerate(stages):
            t = str((item or {}).get("type"))
            spec_i = NODE_CATALOG.get(t)
            if not spec_i:
                continue
            if spec_i.zone == "build" and idx > deploy_idx:
                problems.append(_problem(
                    "error", f"第 {idx + 1} 个节点「{spec_i.label}」必须在部署节点之前", idx))
            if spec_i.zone == "post" and idx < deploy_idx:
                problems.append(_problem(
                    "error", f"第 {idx + 1} 个节点「{spec_i.label}」必须在部署节点之后", idx))
        has_verify = any((item or {}).get("type") in ("check.health", "check.http")
                         for item in stages)
        if not has_verify:
            problems.append(_problem("warn", "未配置健康检查或接口探活：发布失败不会自动回滚"))
        if not any((item or {}).get("type") == "check.preflight" for item in stages):
            problems.append(_problem("warn", "未配置发布前预检：端口占用、目录不可写要等部署时才暴露"))

    for idx, item in enumerate(stages):
        spec = NODE_CATALOG.get(str((item or {}).get("type")))
        if spec and spec.zone == "last" and idx != len(stages) - 1:
            problems.append(_problem("error", f"第 {idx + 1} 个节点「{spec.label}」只能放在最后", idx))

    return problems


def _validate_param(p: Param, value: Any, pos: int, idx: int,
                    raw_params: dict[str, Any]) -> list[dict[str, Any]]:
    text = "" if value is None else str(value).strip()
    required = p.required or bool(p.required_when and p.required_when(raw_params))
    where = f"第 {pos} 个节点 · {p.label}"
    if not text:
        if required:
            return [_problem("error", f"{where} 不能为空", idx, p.key)]
        return []
    if p.kind == KIND_INT:
        if not re.fullmatch(r"-?\d+", text):
            return [_problem("error", f"{where} 必须是整数", idx, p.key)]
        num = int(text)
        if p.min is not None and num < p.min:
            return [_problem("error", f"{where} 不能小于 {p.min}", idx, p.key)]
        if p.max is not None and num > p.max:
            return [_problem("error", f"{where} 不能大于 {p.max}", idx, p.key)]
    if p.enum and text not in p.enum:
        return [_problem("error", f"{where} 只能是 {' / '.join(p.enum)}", idx, p.key)]
    if p.pattern and not re.search(p.pattern, text):
        return [_problem("error", f"{where} 格式不对（应形如 {p.pattern}）", idx, p.key)]
    if p.path_like:
        if _ABS_RE.match(text) or ".." in text.replace("\\", "/").split("/"):
            return [_problem("error", f"{where} 必须是仓库内的相对路径，且不得越界", idx, p.key)]
    return []


# ---------------- 旧字段同步 ----------------

def sync_legacy_fields(svc: dict[str, Any]) -> dict[str, Any]:
    """把节点参数刷回旧字段，保证老版本代码 / 老界面读到的仍是同一条服务的等价描述。"""
    stages = normalize_stages(svc)
    for stage in stages:
        t, p = stage["type"], stage["params"]
        if t == "build.maven":
            svc.setdefault("build", {})["command"] = f"mvn -B {p['goals']}".strip()
        elif t == "build.npm":
            svc.setdefault("build", {})["command"] = f"{p['pm']} run {p['run']}".strip()
        elif t == "build.gradle":
            svc.setdefault("build", {})["command"] = f"{p['wrapper']} {p['tasks']}".strip()
            if p.get("timeout_sec"):
                svc["build"]["timeout_sec"] = int(p["timeout_sec"])
        elif t == "build.command":
            svc.setdefault("build", {})["command"] = p["command"]
            if p.get("timeout_sec"):
                svc["build"]["timeout_sec"] = int(p["timeout_sec"])
        elif t == "build.skip":
            svc.setdefault("build", {})["skip"] = True
        elif t == "deploy.jar":
            svc.setdefault("jar", {}).update({
                "runtime": p["runtime"],
                **({"service_name": p["service_name"]} if p["service_name"] else {}),
            })
            svc.setdefault("build", {})["artifact"] = p["artifact"]
        elif t == "deploy.static":
            svc.setdefault("static", {}).update({
                "source_dir": p["source_dir"], "web_root": p["web_root"],
                "strategy": p["strategy"],
            })
        elif t == "deploy.docker":
            svc.setdefault("docker", {})["up_command"] = p["up_command"]
        elif t == "check.health" and p.get("url"):
            svc["healthcheck"] = {
                "url": p["url"], "expect_status": int(p["expect_status"] or 200),
                "timeout_sec": int(p["timeout_sec"] or 90),
                "interval_sec": int(p["interval_sec"] or 5),
            }
        elif t == "housekeeping.rotate":
            svc["keep_count"] = int(p["keep_count"] or 5)
    return svc


def stages_yaml(svc: dict[str, Any], stages: list[dict[str, Any]]) -> str:
    """生成可粘贴的配置片段，用于界面右侧预览与用例断言。"""
    doc = {k: v for k, v in svc.items() if k != "env"}
    doc["stages"] = [{"type": s["type"], "params": s["params"]} for s in stages]
    return yaml.safe_dump([doc], allow_unicode=True, sort_keys=False,
                          default_flow_style=False, width=200)


def apply_stage(service: dict[str, Any], stage: dict[str, Any]) -> dict[str, Any]:
    """把某个节点的参数覆盖到服务副本上，供执行侧使用（不改动全局配置对象）。"""
    t, p = stage["type"], stage["params"]
    svc = dict(service)
    for key in ("build", "jar", "static", "docker", "healthcheck"):
        if isinstance(service.get(key), dict):
            svc[key] = dict(service[key])
    if t == "build.maven":
        svc.setdefault("build", {})["command"] = f"mvn -B {p['goals']}".strip()
    elif t == "build.npm":
        svc.setdefault("build", {})["command"] = f"{p['pm']} run {p['run']}".strip()
    elif t == "build.gradle":
        svc.setdefault("build", {})["command"] = f"{p['wrapper']} {p['tasks']}".strip()
        if p.get("timeout_sec"):
            svc["build"]["timeout_sec"] = int(p["timeout_sec"])
    elif t == "build.command":
        svc.setdefault("build", {})["command"] = p["command"]
        if p.get("timeout_sec"):
            svc["build"]["timeout_sec"] = int(p["timeout_sec"])
    elif t == "build.skip":
        svc.setdefault("build", {})["skip"] = True
    elif t == "deploy.jar":
        svc.setdefault("jar", {}).update({"runtime": p["runtime"]})
        if p["service_name"]:
            svc["jar"]["service_name"] = p["service_name"]
        svc.setdefault("build", {})["artifact"] = p["artifact"]
    elif t == "deploy.static":
        svc.setdefault("static", {}).update({
            "source_dir": p["source_dir"], "web_root": p["web_root"],
            "strategy": p["strategy"],
        })
    elif t == "deploy.docker":
        svc.setdefault("docker", {})["up_command"] = p["up_command"]
    elif t == "check.health":
        svc["healthcheck"] = {
            "url": p.get("url", ""), "expect_status": int(p["expect_status"] or 200),
            "timeout_sec": int(p["timeout_sec"] or 90),
            "interval_sec": int(p["interval_sec"] or 5),
        }
    elif t == "housekeeping.rotate":
        svc["keep_count"] = int(p["keep_count"] or 5)
    return svc
