/* deploy-hub 前端：原生 HTML + ES 普通脚本，无框架 / 无构建 / 无 CDN。 */
(function () {
  "use strict";

  // ---------- 常量与状态 ----------
  var TOKEN_KEY = "dh_token";
  var STATUS_META = {
    success:    { label: "成功",  cls: "st-success" },
    failed:     { label: "失败",  cls: "st-failed" },
    running:    { label: "进行中", cls: "st-running" },
    pending:    { label: "排队中", cls: "st-pending" },
    cancelled:  { label: "已取消", cls: "st-cancelled" }
  };
  var TYPE_META = {
    jar:    { label: "jar",    cls: "type-jar" },
    docker: { label: "docker", cls: "type-docker" },
    static: { label: "static", cls: "type-static" }
  };
  var STEP_ORDER = ["checkout", "preflight", "build", "deploy", "healthcheck", "rollback", "cleanup"];

  // 「新增服务」弹窗的默认模板：一条能直接跑起来的 jar 服务，改名字/端口/产物即可
  var SERVICE_TEMPLATE = [
    "# 一条服务 = 一张卡片。保存后写回 config/services.local.yaml 并热重载",
    "name: my-service",
    'description: "一句话说明（技术栈 / 托管方式）"',
    "enabled: true",
    "executor: local",
    "git:",
    "  url: https://gitee.com/cxb-work/my-service.git",
    "  branch: main",
    "deploy_type: jar            # jar / static / docker",
    "port: 8085",
    "keep_count: 2",
    "build:",
    "  workdir: .                  # 单模块写 .；多模块写 server / web",
    "  skip: false",
    '  command: "MAVEN_OPTS=-Xmx500m mvn -B -q clean package -DskipTests"',
    '  artifact: "target/my-service.jar"',
    "jar:",
    "  runtime: systemd            # systemd / nohup / none",
    "  service_name: my-service",
    "  install_dir: /opt/apps/my-service",
    "healthcheck:",
    '  url: "http://127.0.0.1:8085/actuator/health"',
    "  expect_status: [200]",
    "  interval_sec: 5",
    "  timeout_sec: 120"
  ].join("\n");

  var state = {
    meta: null,
    services: [],
    active: null,          // { deployId, serviceName, esReader, pollTimer, done }
    detailTab: "steps",
    pendingService: null,
    editorName: null,      // 服务配置弹窗当前编辑的服务名，null 表示新增
    busy: false,
    historyLimit: 20,      // 历史表分页：首屏 20 条，点「加载更多」每次 +20
    historyHasMore: false,
    historyLoading: false
  };

  // ---------- DOM 引用 ----------
  function $(id) { return document.getElementById(id); }
  var els = {
    version: $("meta-version"),
    engineDot: $("engine-dot"),
    engineText: $("engine-text"),
    currentDeployWrap: $("current-deploy-wrap"),
    currentDeployId: $("current-deploy-id"),
    tokenBox: $("token-box"),
    tokenFields: $("token-fields"),
    tokenToggle: $("token-toggle"),
    tokenInput: $("token-input"),
    tokenSave: $("token-save"),

    servicesGrid: $("services-grid"),
    addService: $("add-service"),
    refreshServices: $("refresh-services"),

    serviceModal: $("service-modal"),
    serviceTitle: $("service-title"),
    serviceSub: $("service-sub"),
    serviceYaml: $("service-yaml"),
    serviceHint: $("service-hint"),
    serviceError: $("service-error"),
    serviceDelete: $("service-delete"),
    serviceCancel: $("service-cancel"),
    serviceSave: $("service-save"),

    activeSection: $("active-section"),
    autoscrollToggle: $("autoscroll-toggle"),
    cancelDeploy: $("cancel-deploy"),
    closeActive: $("close-active"),
    activeBanner: $("active-banner"),
    activeMeta: $("active-meta"),
    activeSteps: $("active-steps"),
    activeLog: $("active-log"),

    historyBody: $("history-body"),
    historyFilter: $("history-service-filter"),
    refreshHistory: $("refresh-history"),
    historyFoot: $("history-foot"),
    historyCount: $("history-count"),
    historyMore: $("history-more"),

    reasonModal: $("reason-modal"),
    reasonTitle: $("reason-title"),
    reasonSub: $("reason-sub"),
    reasonInput: $("reason-input"),
    reasonError: $("reason-error"),
    branchInput: $("branch-input"),
    branchHint: $("branch-hint"),
    reasonCancel: $("reason-cancel"),
    reasonConfirm: $("reason-confirm"),

    detailDrawer: $("detail-drawer"),
    detailClose: $("detail-close"),
    detailTitle: $("detail-title"),
    detailMeta: $("detail-meta"),
    tabSteps: $("tab-steps"),
    tabLog: $("tab-log"),

    toast: $("toast")
  };

  // ---------- 工具 ----------
  function getToken() { return localStorage.getItem(TOKEN_KEY) || ""; }
  function setToken(t) {
    if (t) localStorage.setItem(TOKEN_KEY, t);
    else localStorage.removeItem(TOKEN_KEY);
  }
  function authHeaders() {
    var h = { "Content-Type": "application/json" };
    var t = getToken();
    if (t) h["Authorization"] = "Bearer " + t;
    return h;
  }

  function esc(s) {
    if (s === null || s === undefined) return "";
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function shortCommit(c) { return c ? String(c).slice(0, 8) : "—"; }

  function fmtTime(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    var p = function (n) { return n < 10 ? "0" + n : "" + n; };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
      " " + p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function pad2(n) { return n < 10 ? "0" + n : "" + n; }

  // 表格里的时间拆成「日期 + 时刻」两行，日期弱化，扫视时以时刻为主
  function fmtDate(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    var sameYear = d.getFullYear() === new Date().getFullYear();
    return sameYear
      ? pad2(d.getMonth() + 1) + "-" + pad2(d.getDate())
      : d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
  }

  function fmtClock(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  function fmtRelative(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    var diff = Date.now() - d.getTime();
    if (diff < 0) return fmtTime(iso);
    var min = Math.floor(diff / 60000);
    if (min < 1) return "刚刚";
    if (min < 60) return min + " 分钟前";
    var hour = Math.floor(min / 60);
    if (hour < 24) return hour + " 小时前";
    if (hour < 48) return "昨天 " + fmtClock(iso).slice(0, 5);
    return fmtDate(iso) + " " + fmtClock(iso).slice(0, 5);
  }

  // 耗时统一成 117ms / 22.0s / 3m30s，位宽一致，便于纵向比较
  function fmtDuration(ms) {
    if (ms === null || ms === undefined) return "—";
    if (ms < 1000) return ms + "ms";
    var s = ms / 1000;
    if (s < 60) return s.toFixed(1) + "s";
    var m = Math.floor(s / 60);
    var rest = Math.round(s % 60);
    return m + "m" + (rest < 10 ? "0" + rest : rest) + "s";
  }

  function statusBadge(status) {
    var m = STATUS_META[status] || { label: status || "未知", cls: "st-pending" };
    return '<span class="badge ' + m.cls + '"><i class="st-dot"></i>' + esc(m.label) + "</span>";
  }

  function typeBadge(type) {
    var m = TYPE_META[type] || { label: type || "—", cls: "type-static" };
    return '<span class="badge type ' + m.cls + '">' + esc(m.label) + "</span>";
  }

  var toastTimer = null;
  function toast(msg, kind) {
    els.toast.textContent = msg;
    els.toast.className = "toast show " + (kind || "info");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      els.toast.className = "toast";
    }, 3200);
  }

  // ---------- API ----------
  async function apiFetch(method, url, body) {
    var opts = { method: method, headers: authHeaders() };
    if (body !== undefined) opts.body = JSON.stringify(body);
    // 30 秒超时：出网卡住时不要让人对着"无反应"的按钮干等
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, 30000);
    opts.signal = ctrl.signal;
    var resp;
    try {
      resp = await fetch(url, opts);
    } finally {
      clearTimeout(timer);
    }
    if (resp.status === 401) {
      // 令牌缺失或错误时自动露出输入框，避免用户无处输入
      els.tokenBox.hidden = false;
      els.tokenFields.hidden = false;
      throw new Error("鉴权失败：请在上方输入访问令牌");
    }
    var text = await resp.text();
    var data = null;
    if (text) { try { data = JSON.parse(text); } catch (e) { data = text; } }
    if (!resp.ok) {
      var detail = (data && data.detail) ? data.detail : ("HTTP " + resp.status);
      var err = new Error(detail);
      err.status = resp.status;
      err.body = data;
      throw err;
    }
    return data;
  }

  // ---------- 顶部元信息 ----------
  async function loadMeta() {
    try {
      var meta = await apiFetch("GET", "/api/meta");
      state.meta = meta;
      els.version.textContent = "v" + (meta.version || "");
      var running = meta.engine_status === "running";
      els.engineDot.className = "dot " + (running ? "dot-running" : "dot-idle");
      els.engineText.textContent = running ? "引擎运行中" : "引擎空闲";
      if (meta.current_deploy_id) {
        els.currentDeployWrap.hidden = false;
        els.currentDeployId.textContent = meta.current_deploy_id;
      } else {
        els.currentDeployWrap.hidden = true;
      }
      els.tokenBox.hidden = !meta.auth_enabled;
      if (meta.auth_enabled) {
        var saved = getToken();
        // 已存令牌时收起输入框，只留一个「令牌」按钮，避免顶栏常驻一个密码框
        els.tokenFields.hidden = !!saved;
        els.tokenInput.value = els.tokenInput.value || saved;
      }
      // 定时轮询时跟随引擎忙闲变化：任务结束自动刷新服务卡片与历史
      var busy = !!meta.current_deploy_id;
      if (state.busy !== busy) {
        state.busy = busy;
        if (!busy) { loadServices(); loadHistory(); }
      }
    } catch (e) {
      els.engineText.textContent = "无法连接";
      toast(e.message, "error");
    }
  }

  // ---------- 服务列表 ----------
  async function loadServices() {
    try {
      var list = await apiFetch("GET", "/api/services");
      state.services = list || [];
      renderServices();
      renderFilter();
    } catch (e) {
      els.servicesGrid.innerHTML = '<p class="empty-hint">加载失败：' + esc(e.message) + "</p>";
    }
  }

  function renderFilter() {
    var cur = els.historyFilter.value;
    els.historyFilter.innerHTML = '<option value="">全部服务</option>';
    state.services.forEach(function (s) {
      var opt = document.createElement("option");
      opt.value = s.name;
      opt.textContent = s.name;
      els.historyFilter.appendChild(opt);
    });
    if (cur) els.historyFilter.value = cur;
  }

  function renderServices() {
    if (!state.services.length) {
      els.servicesGrid.innerHTML =
        '<div class="empty">' +
          '<div class="empty-icon">＋</div>' +
          "<strong>还没有配置任何服务</strong>" +
          "<span>点右上角「新增服务」，粘贴一条 YAML 即可热生效</span>" +
        "</div>";
      return;
    }
    els.servicesGrid.innerHTML = "";
    state.services.forEach(function (svc) {
      var card = document.createElement("div");
      card.className = "card" + (svc.enabled === false ? " disabled" : "");

      var last = svc.last_deploy;
      var lastHtml = last
        ? statusBadge(last.status) +
          '<span class="muted" title="' + esc(fmtTime(last.finished_at)) + '">' +
          esc(fmtRelative(last.finished_at)) + "</span>"
        : '<span class="muted">尚未发布</span>';

      if (last && last.status) card.className += " card--" + last.status;

      card.innerHTML =
        '<div class="card-head">' +
          '<h3 class="card-title">' + esc(svc.name) + "</h3>" +
          typeBadge(svc.deploy_type) +
        "</div>" +
        '<p class="card-desc">' + esc(svc.description || "无描述") + "</p>" +
        '<dl class="card-meta">' +
          "<div><dt>端口</dt><dd>" +
            (svc.port != null && svc.port !== 0
              ? esc(svc.port)
              : '<span class="muted">静态站点</span>') + "</dd></div>" +
          "<div><dt>分支</dt><dd>" + esc(svc.branch || "—") + "</dd></div>" +
          "<div><dt>保留</dt><dd>" +
            (svc.keep_count != null ? esc(svc.keep_count) + " 份" : "—") + "</dd></div>" +
        "</dl>" +
        '<div class="card-last">最近发布：' + lastHtml + "</div>" +
        '<div class="card-actions">' +
          '<button type="button" class="btn btn-primary btn-deploy" data-name="' + esc(svc.name) + '">发布</button>' +
          '<button type="button" class="btn btn-ghost btn-small btn-config" data-name="' + esc(svc.name) + '">配置</button>' +
          '<button type="button" class="btn btn-ghost btn-small btn-edit" data-name="' + esc(svc.name) + '">编辑</button>' +
        "</div>" +
        '<div class="card-config" hidden></div>';

      card.querySelector(".btn-deploy").addEventListener("click", function () {
        openReasonModal(svc);
      });
      card.querySelector(".btn-config").addEventListener("click", function () {
        toggleConfig(card, svc.name);
      });
      card.querySelector(".btn-edit").addEventListener("click", function () {
        openServiceEditor(svc.name);
      });
      els.servicesGrid.appendChild(card);
    });
  }

  async function toggleConfig(card, name) {
    var box = card.querySelector(".card-config");
    if (!box.hidden) { box.hidden = true; return; }
    box.hidden = false;
    box.textContent = "加载中…";
    try {
      var cfg = await apiFetch("GET", "/api/services/" + encodeURIComponent(name));
      box.textContent = JSON.stringify(cfg, null, 2);
    } catch (e) {
      box.textContent = "加载失败：" + e.message;
    }
  }

  // ---------- 发布原因弹窗 ----------
  function openReasonModal(svc) {
    state.pendingService = svc;
    els.reasonTitle.textContent = "触发发布 · " + svc.name;
    els.reasonSub.textContent = svc.description || "";
    els.reasonInput.value = "手动触发";
    hideReasonError();

    var def = svc.branch || "main";
    els.branchInput.value = def;
    els.branchHint.textContent = "默认分支 " + def + "，可改为 develop、release/x.y 等；远端不存在会直接失败";
    els.reasonModal.hidden = false;
    els.reasonInput.focus();
  }
  function closeReasonModal() {
    els.reasonModal.hidden = true;
    state.pendingService = null;
  }

  function showReasonError(msg) {
    els.reasonError.textContent = msg;
    els.reasonError.className = "modal-hint error";
    els.reasonError.hidden = false;
  }
  function hideReasonError() {
    els.reasonError.textContent = "";
    els.reasonError.className = "modal-hint";
    els.reasonError.hidden = true;
  }

  async function confirmDeploy() {
    var svc = state.pendingService;
    if (!svc) return;
    var reason = els.reasonInput.value.trim() || "手动触发";
    var branch = (els.branchInput.value || "").trim() || (svc.branch || "main");
    var label = els.reasonConfirm.textContent;
    hideReasonError();
    els.reasonConfirm.disabled = true;
    els.reasonConfirm.textContent = "提交中…";
    try {
      var res = await apiFetch("POST",
        "/api/services/" + encodeURIComponent(svc.name) + "/deploy",
        { reason: reason, branch: branch });
      closeReasonModal();
      toast("发布已提交：" + res.deploy_id + " · " + (res.branch || branch), "success");
      openActivePanel(res.deploy_id, svc.name);
      loadMeta();
      loadHistory();
    } catch (e) {
      if (e.status === 409) {
        showReasonError("引擎正忙：" + e.message + "。等它结束后再点，或先关掉弹窗看「发布进行中」的日志。");
      } else if (e.name === "AbortError") {
        showReasonError("请求超时（服务端 30 秒无响应），可稍后重试。");
      } else {
        showReasonError("提交失败：" + e.message);
      }
      toast(e.message, "error");
    } finally {
      els.reasonConfirm.disabled = false;
      els.reasonConfirm.textContent = label;
    }
  }

  // ---------- 服务配置弹窗（在线新增 / 编辑 / 删除，保存即热生效） ----------
  function hideServiceError() {
    els.serviceError.textContent = "";
    els.serviceError.hidden = true;
  }
  function showServiceError(msg) {
    els.serviceError.textContent = msg;
    els.serviceError.className = "modal-hint error";
    els.serviceError.hidden = false;
  }

  async function openServiceEditor(name) {
    state.editorName = name || null;
    hideServiceError();
    els.serviceDelete.hidden = !name;
    els.serviceTitle.textContent = name ? "编辑服务 · " + name : "新增服务";
    els.serviceSub.textContent = name
      ? "保存后覆盖这一条并热生效；改名请先删再建（name 必须与 URL 一致）。"
      : "粘贴一条服务 YAML，保存即写入 services.local.yaml 并热重载，无需重启进程。";
    els.serviceHint.textContent =
      "env 段不在此处回显、保存时原样保留；新增 systemd 托管的 jar 服务，别忘了把 unit 加进 polkit 白名单，否则发布会在 restart 处失败。";
    els.serviceYaml.value = name ? "加载中…" : SERVICE_TEMPLATE;
    els.serviceModal.hidden = false;
    if (!name) { els.serviceYaml.focus(); return; }
    try {
      var cfg = await apiFetch("GET", "/api/services/" + encodeURIComponent(name) + "/yaml");
      els.serviceYaml.value = cfg.yaml;
    } catch (e) {
      els.serviceYaml.value = "";
      showServiceError("读取配置失败：" + e.message);
    }
  }

  function closeServiceModal() {
    els.serviceModal.hidden = true;
    state.editorName = null;
  }

  async function saveService() {
    var name = state.editorName;
    hideServiceError();
    els.serviceSave.disabled = true;
    var label = els.serviceSave.textContent;
    els.serviceSave.textContent = "保存中…";
    try {
      var res = name
        ? await apiFetch("PUT", "/api/services/" + encodeURIComponent(name), { yaml: els.serviceYaml.value })
        : await apiFetch("POST", "/api/services", { yaml: els.serviceYaml.value });
      closeServiceModal();
      toast((name ? "已更新 " : "已新增 ") + res.name + "（当前 " + res.services_count + " 个服务）", "success");
      loadMeta();
      loadServices();
    } catch (e) {
      showServiceError(e.message);
    } finally {
      els.serviceSave.disabled = false;
      els.serviceSave.textContent = label;
    }
  }

  async function deleteService() {
    var name = state.editorName;
    if (!name) return;
    if (!window.confirm("删除服务 " + name + " 的配置？\n只删平台里的这条配置，不会卸载服务、不删已发布版本。")) return;
    hideServiceError();
    els.serviceDelete.disabled = true;
    try {
      await apiFetch("DELETE", "/api/services/" + encodeURIComponent(name));
      closeServiceModal();
      toast("已删除 " + name + " 的配置", "success");
      loadMeta();
      loadServices();
    } catch (e) {
      showServiceError(e.message);
    } finally {
      els.serviceDelete.disabled = false;
    }
  }

  // ---------- 进行中面板（实时日志 + 步骤） ----------
  async function openActivePanel(deployId, serviceName) {
    if (state.active) closeActivePanel(false);
    state.active = { deployId: deployId, serviceName: serviceName, done: false };

    els.activeSection.hidden = false;
    els.activeBanner.hidden = true;
    els.activeBanner.className = "active-banner";
    els.activeLog.textContent = "";
    els.activeMeta.innerHTML = "";
    els.activeSteps.innerHTML = "";
    els.cancelDeploy.disabled = false;

    // 先看任务是否已结束：终态任务由 /stream 从头回放，此时再回填一次会整段重复
    var snapshot = null;
    try { snapshot = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId)); } catch (e) { /* 忽略 */ }
    var finished = snapshot && ["success", "failed", "cancelled"].indexOf(snapshot.status) >= 0;

    if (finished) {
      try {
        var full = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId) + "/log");
        appendLog(typeof full === "string" ? full : "");
      } catch (e) { /* 日志可能尚未落盘 */ }
      renderActiveMeta(snapshot);
      renderSteps(els.activeSteps, snapshot.steps || []);
      finishActive(snapshot.status, snapshot.commit, snapshot.error);
      els.activeSection.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }

    // 进行中：先回填已产生的日志（events 流只推订阅之后的事件），再订阅增量
    try {
      var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId) + "/log");
      appendLog(typeof log === "string" ? log : "");
    } catch (e) { /* 日志可能尚未生成 */ }

    await refreshActiveDetail();

    // 轮询步骤与状态（步骤事件不落 SSE，靠详情接口刷新）
    state.active.pollTimer = setInterval(refreshActiveDetail, 3000);

    // 订阅 SSE（fetch + ReadableStream，便于携带 Authorization 头）
    streamDeploy(deployId, {
      onLine: appendLog,
      onCommit: function (c) { if (c) appendLog("[commit] " + c); },
      onStep: function () { refreshActiveDetail(true); },
      onDone: function (info) { finishActive(info.status, info.commit, info.error); },
      onFailed: function (info) { finishActive(info.status || "failed", info.commit, info.error); }
    }).catch(function (e) {
      appendLog("[stream] 日志流中断：" + e.message);
    });

    els.activeSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // 任务结束后用完整日志重刷，避免订阅/回填竞态导致首尾缺行
  async function reloadActiveLog() {
    if (!state.active) return;
    try {
      var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(state.active.deployId) + "/log");
      els.activeLog.textContent = "";
      appendLog(typeof log === "string" ? log : "");
    } catch (e) { /* 忽略 */ }
  }

  async function refreshActiveDetail(force) {
    if (!state.active) return;
    if (state.active.done && !force) return;
    try {
      var d = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(state.active.deployId));
      renderActiveMeta(d);
      renderSteps(els.activeSteps, d.steps || []);
      if (!state.active.done && (d.status === "success" || d.status === "failed" || d.status === "cancelled")) {
        finishActive(d.status, d.commit, d.error);
      }
    } catch (e) { /* 忽略轮询瞬时错误 */ }
  }

  function renderActiveMeta(d) {
    els.activeMeta.innerHTML =
      '<span>发布 ID：<code>' + esc(d.id) + "</code></span>" +
      '<span>服务：<b>' + esc(d.service_name) + "</b></span>" +
      '<span>分支：<b>' + esc(d.branch || "—") + "</b></span>" +
      '<span>触发：' + esc(d.trigger || "—") + "</span>" +
      '<span>状态：' + statusBadge(d.status) + "</span>" +
      '<span>耗时：' + esc(fmtDuration(d.duration_ms)) + "</span>";
  }

  function finishActive(status, commit, error) {
    if (!state.active || state.active.done) return;
    state.active.done = true;
    if (state.active.pollTimer) { clearInterval(state.active.pollTimer); state.active.pollTimer = null; }

    var banner = els.activeBanner;
    banner.hidden = false;
    if (status === "success") {
      banner.className = "active-banner banner-success";
      banner.textContent = "✓ 发布成功" + (commit ? " · commit " + shortCommit(commit) : "");
    } else if (status === "cancelled") {
      banner.className = "active-banner banner-cancelled";
      banner.textContent = "✕ 发布已取消";
    } else {
      banner.className = "active-banner banner-failed";
      banner.textContent = "✕ 发布失败" + (error ? "：" + error : "");
    }
    els.cancelDeploy.disabled = true;
    refreshActiveDetail(true);
    reloadActiveLog();
    loadMeta();
    loadServices();
    loadHistory();
  }

  function closeActivePanel(refresh) {
    if (state.active) {
      if (state.active.pollTimer) clearInterval(state.active.pollTimer);
      state.active = null;
    }
    els.activeSection.hidden = true;
    if (refresh !== false) { loadMeta(); loadServices(); loadHistory(); }
  }

  // 单行日志着色：阶段行/错误/stderr/阶段标签/普通输出
  function buildLogNode(ln) {
    var div = document.createElement("div");
    div.className = "log-line";
    if (/^=====/.test(ln)) {
      div.className += " log-stage";
      div.textContent = ln;
    } else if (/^\[error\]/.test(ln) || /(Exception|Traceback|失败)/.test(ln)) {
      div.className += " log-err";
      div.textContent = ln;
    } else if (/^\[stderr\]/.test(ln)) {
      div.className += " log-warn";
      div.textContent = ln;
    } else {
      var m = ln.match(/^\[([a-z]+)\]\s?([\s\S]*)$/);
      if (m) {
        div.innerHTML = '<span class="log-tag">' + esc(m[1]) + "</span>" + esc(m[2]);
      } else {
        div.className += " log-dim";
        div.textContent = ln;
      }
    }
    return div;
  }

  // 全量渲染（详情抽屉里看历史日志时用，和实时面板保持同一套着色）
  function renderLogInto(el, text) {
    el.innerHTML = "";
    String(text || "").split("\n").forEach(function (ln) {
      if (ln === "") return;
      el.appendChild(buildLogNode(ln));
    });
  }

  function appendLog(text) {
    if (!text) return;
    String(text).split("\n").forEach(function (ln) {
      if (ln === "") return;
      els.activeLog.appendChild(buildLogNode(ln));
    });
    autoScroll(els.activeLog);
  }

  function autoScroll(panel) {
    if (!els.autoscrollToggle.checked) return;
    panel.scrollTop = panel.scrollHeight;
  }

  // SSE 解析（fetch 流式读取，兼容 Authorization 头）
  async function streamDeploy(deployId, handlers) {
    var resp = await fetch("/api/deploys/" + encodeURIComponent(deployId) + "/stream", {
      headers: authHeaders()
    });
    if (!resp.ok) throw new Error("日志流请求失败 HTTP " + resp.status);
    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buffer = "";
    var eventName = "message";

    while (true) {
      var chunk = await reader.read();
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      var sep;
      while ((sep = buffer.indexOf("\n\n")) >= 0) {
        var block = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        var dataLines = [];
        block.split("\n").forEach(function (line) {
          if (line.indexOf("event:") === 0) eventName = line.slice(6).trim();
          else if (line.indexOf("data:") === 0) dataLines.push(line.slice(5).trim());
        });
        var raw = dataLines.join("\n");
        var payload = raw;
        try { payload = JSON.parse(raw); } catch (e) { /* 非 JSON，按字符串 */ }
        dispatchEvent(eventName, payload, handlers);
        eventName = "message";
      }
    }
  }

  function dispatchEvent(name, payload, handlers) {
    switch (name) {
      case "line": handlers.onLine && handlers.onLine(payload); break;
      case "commit": handlers.onCommit && handlers.onCommit(payload); break;
      case "step": handlers.onStep && handlers.onStep(payload); break;
      case "done": handlers.onDone && handlers.onDone(payload || {}); break;
      case "failed": handlers.onFailed && handlers.onFailed(payload || {}); break;
      default: handlers.onLine && handlers.onLine(payload);
    }
  }

  async function cancelActive() {
    if (!state.active) return;
    if (!confirm("确定取消当前发布 " + state.active.deployId + " 吗？")) return;
    try {
      await apiFetch("POST", "/api/deploys/" + encodeURIComponent(state.active.deployId) + "/cancel");
      toast("取消指令已发送", "success");
    } catch (e) {
      toast("取消失败：" + e.message, "error");
    }
  }

  // ---------- 历史记录 ----------
  async function loadHistory(reset) {
    if (state.historyLoading) return;
    if (reset) state.historyLimit = 20;
    state.historyLoading = true;
    var svc = els.historyFilter.value;
    // 多取一条：返回条数超出 limit 说明还有更早的记录，按钮才显示
    var url = "/api/deploys?limit=" + (state.historyLimit + 1) +
      (svc ? "&service=" + encodeURIComponent(svc) : "");
    try {
      var list = (await apiFetch("GET", url)) || [];
      state.historyHasMore = list.length > state.historyLimit;
      renderHistory(list.slice(0, state.historyLimit));
    } catch (e) {
      state.historyHasMore = false;
      els.historyFoot.hidden = true;
      els.historyBody.innerHTML = '<tr><td colspan="8" class="empty-hint">加载失败：' + esc(e.message) + "</td></tr>";
    } finally {
      state.historyLoading = false;
    }
  }

  function loadMoreHistory() {
    state.historyLimit += 20;
    loadHistory(false);
  }

  function renderHistory(list) {
    els.historyFoot.hidden = false;
    els.historyCount.textContent = list.length
      ? "已加载 " + list.length + " 条" + (state.historyHasMore ? "，更早的记录未展开" : "")
      : "";
    els.historyMore.hidden = !state.historyHasMore;

    if (!list.length) {
      els.historyBody.innerHTML = '<tr><td colspan="8" class="empty-hint">暂无发布记录，触发一次发布后这里会出现结果</td></tr>';
      return;
    }
    els.historyBody.innerHTML = "";
    list.forEach(function (d) {
      var tr = document.createElement("tr");
      tr.className = "history-row";
      tr.innerHTML =
        '<td class="cell-time" title="' + esc(fmtTime(d.started_at)) + '">' +
          '<span class="t-date">' + esc(fmtDate(d.started_at)) + "</span>" +
          '<span class="t-clock">' + esc(fmtClock(d.started_at)) + "</span>" +
        "</td>" +
        '<td class="cell-service">' + esc(d.service_name) + "</td>" +
        '<td><code class="chip">' + esc(d.branch || "—") + "</code></td>" +
        '<td class="cell-muted">' + esc(d.trigger || "—") + "</td>" +
        "<td>" + statusBadge(d.status) + "</td>" +
        '<td><code class="commit">' + esc(shortCommit(d.commit)) + "</code></td>" +
        '<td class="cell-duration" title="' + esc(fmtDuration(d.duration_ms)) + '">' +
          esc(fmtDuration(d.duration_ms)) + "</td>" +
        '<td class="err-cell" title="' + esc(d.error || "") + '">' + esc(d.error || "") + "</td>";
      tr.addEventListener("click", function () { openDetail(d.id); });
      els.historyBody.appendChild(tr);
    });
  }

  // ---------- 详情抽屉 ----------
  async function openDetail(deployId) {
    els.detailDrawer.hidden = false;
    els.detailTitle.textContent = "发布详情";
    els.detailMeta.innerHTML = "加载中…";
    els.tabSteps.innerHTML = "";
    els.tabLog.textContent = "";
    try {
      var d = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId));
      els.detailTitle.textContent = "发布 · " + d.service_name;
      els.detailMeta.innerHTML =
        '<span>ID：<code>' + esc(d.id) + "</code></span>" +
        '<span>分支：<b>' + esc(d.branch || "—") + "</b></span>" +
        '<span>触发：' + esc(d.trigger || "—") + "</span>" +
        "<span>" + statusBadge(d.status) + "</span>" +
        '<span>Commit：<code>' + esc(shortCommit(d.commit)) + "</code></span>" +
        '<span>耗时：' + esc(fmtDuration(d.duration_ms)) + "</span>" +
        '<span>开始：' + esc(fmtTime(d.started_at)) + "</span>" +
        '<span>结束：' + esc(fmtTime(d.finished_at)) + "</span>" +
        (d.error ? '<span class="err-cell">错误：' + esc(d.error) + "</span>" : "");
      renderSteps(els.tabSteps, d.steps || []);
      // 日志
      try {
        var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId) + "/log");
        renderLogInto(els.tabLog, typeof log === "string" ? log : JSON.stringify(log, null, 2));
      } catch (e) {
        els.tabLog.textContent = "日志不存在：" + e.message;
      }
    } catch (e) {
      els.detailMeta.innerHTML = "加载失败：" + esc(e.message);
    }
  }

  function renderSteps(container, steps) {
    var byName = {};
    steps.forEach(function (s) { byName[s.name] = s; });
    container.innerHTML = "";

    var names = STEP_ORDER.slice();
    Object.keys(byName).forEach(function (n) { if (names.indexOf(n) < 0) names.push(n); });

    names.forEach(function (name) {
      var s = byName[name];
      var row = document.createElement("div");
      row.className = "step";
      var status = s ? s.status : "pending";
      var label = (s && s.summary) ? s.summary : "";
      // 没有执行记录的阶段不该显示「排队中」，直接用「未执行」
      var badgeHtml = s
        ? statusBadge(status)
        : '<span class="badge st-pending"><i class="st-dot"></i>未执行</span>';
      var timeText = s
        ? (fmtClock(s.started_at) || "—") + " → " + (fmtClock(s.finished_at) || "执行中")
        : "未执行";
      row.innerHTML =
        '<div class="step-head">' +
          '<span class="step-dot ' + esc(status) + '"></span>' +
          '<b>' + esc(name) + "</b>" +
          "<span>" + badgeHtml + "</span>" +
        "</div>" +
        (label ? '<div class="step-summary">' + esc(label) + "</div>" : "") +
        '<div class="step-time" title="' +
          (s ? esc(fmtTime(s.started_at)) + " → " + esc(fmtTime(s.finished_at)) : "") +
        '">' + esc(timeText) + "</div>";
      container.appendChild(row);
    });
  }

  // ---------- 事件绑定 ----------
  function bindEvents() {
    els.refreshServices.addEventListener("click", function () { loadServices(); });
    els.addService.addEventListener("click", function () { openServiceEditor(null); });
    els.serviceCancel.addEventListener("click", closeServiceModal);
    els.serviceSave.addEventListener("click", saveService);
    els.serviceDelete.addEventListener("click", deleteService);
    els.serviceModal.addEventListener("click", function (e) {
      if (e.target === els.serviceModal) closeServiceModal();
    });
    els.refreshHistory.addEventListener("click", function () { loadHistory(true); });
    els.historyFilter.addEventListener("change", function () { loadHistory(true); });
    els.historyMore.addEventListener("click", loadMoreHistory);

    els.tokenSave.addEventListener("click", function () {
      setToken(els.tokenInput.value.trim());
      toast("令牌已保存", "success");
      els.tokenFields.hidden = true;
      loadMeta(); loadServices(); loadHistory();
    });
    els.tokenToggle.addEventListener("click", function () {
      els.tokenFields.hidden = !els.tokenFields.hidden;
      if (!els.tokenFields.hidden) els.tokenInput.focus();
    });

    els.reasonCancel.addEventListener("click", closeReasonModal);
    els.reasonConfirm.addEventListener("click", confirmDeploy);
    els.reasonModal.addEventListener("click", function (e) {
      if (e.target === els.reasonModal) closeReasonModal();
    });

    els.closeActive.addEventListener("click", function () { closeActivePanel(true); });
    els.cancelDeploy.addEventListener("click", cancelActive);

    els.detailClose.addEventListener("click", function () { els.detailDrawer.hidden = true; });
    els.detailDrawer.addEventListener("click", function (e) {
      if (e.target === els.detailDrawer) els.detailDrawer.hidden = true;
    });

    document.querySelectorAll(".tab").forEach(function (btn) {
      btn.addEventListener("click", function () {
        document.querySelectorAll(".tab").forEach(function (b) { b.classList.remove("active"); });
        btn.classList.add("active");
        var tab = btn.dataset.tab;
        els.tabSteps.hidden = tab !== "steps";
        els.tabLog.hidden = tab !== "log";
      });
    });

    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        closeReasonModal();
        closeServiceModal();
        els.detailDrawer.hidden = true;
      }
    });
  }

  // ---------- 启动 ----------
  // 支持 /hub/?token=xxx 直接登录：写入 localStorage 后从地址栏抹掉，避免留在历史记录
  function applyTokenFromUrl() {
    try {
      var u = new URL(window.location.href);
      var t = u.searchParams.get("token");
      if (!t) return;
      setToken(t.trim());
      u.searchParams.delete("token");
      var q = u.searchParams.toString();
      window.history.replaceState(null, "", u.pathname + (q ? "?" + q : "") + u.hash);
    } catch (e) { /* 老浏览器忽略 */ }
  }

  async function init() {
    applyTokenFromUrl();
    bindEvents();
    await loadMeta();
    await loadServices();
    await loadHistory();
    // 若后端已有进行中的任务，自动展开实时面板
    if (state.meta && state.meta.current_deploy_id) {
      openActivePanel(state.meta.current_deploy_id, "");
    }
    // 顶部引擎状态每 5 秒刷新，避免停在旧页面时误判忙闲
    setInterval(function () { loadMeta(); }, 5000);
  }

  init();
})();
