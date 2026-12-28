/* deploy-hub 前端：原生 HTML + ES 普通脚本，无框架 / 无构建 / 无 CDN。 */
(function () {
  "use strict";

  // ---------- 常量与状态 ----------
  var TOKEN_KEY = "dh_token";
  var STATUS_META = {
    success:    { label: "成功",  cls: "st-success" },
    failed:     { label: "失败",  cls: "st-failed" },
    running:    { label: "进行中", cls: "st-running" },
    queued:     { label: "排队中", cls: "st-pending" },
    pending:    { label: "排队中", cls: "st-pending" },
    cancelled:  { label: "已取消", cls: "st-cancelled" }
  };
  var TYPE_META = {
    jar:    { label: "JAR",    cls: "type-jar" },
    docker: { label: "Docker", cls: "type-docker" },
    static: { label: "静态",   cls: "type-static" }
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
    queue: [],             // 队列明细（meta.queue），点顶栏「排队 N」看
    queueSig: "",          // 队列成员签名，成员不变时只刷新等待时间
    user: null,            // { name, role }，匿名时为 null
    loginEnabled: false,   // 后端库里有没有账号：决定主入口是登录卡片还是令牌框
    users: [],             // 用户管理弹窗的列表缓存
    active: null,          // { deployId, serviceName, esReader, pollTimer, done }
    detailTab: "steps",
    pendingService: null,
    editorName: null,      // 服务配置弹窗当前编辑的服务名，null 表示新增
    releasesService: null, // 版本列表弹窗当前服务名
    busy: false,
    tokenWarned: false,
    pwdPrompted: false,    // 初始密码提醒只弹一次，避免每 5 秒轮询都提示
    metaError: false,       // 轮询失败只提示一次，恢复后自动复位
    engineSig: null,        // 引擎状态签名：变化时顺带刷新卡片与历史（别人触发的发布）
    historyLimit: 20,      // 历史表分页：首屏 20 条，点「加载更多」每次 +20
    historyHasMore: false,
    historyRange: "",      // "" | "today" | "week"，对应工具栏两个时间 chip
    serviceFilter: "",     // 服务列表过滤词（名称 / 分组 / 描述）
    onlyBehind: false,     // 概览条「有更新」点开后只看落后远端的服务
    onlyUnhealthy: false,  // 只看健康状态异常（degraded）的服务
    summary: null,         // /api/summary：每个服务 vs 远端最新提交
    picked: {},            // 批量发布勾选的服务名 → true
    metrics: null,          // /api/metrics：近 7 天成功率与 P50/P95
    cmdItems: [],           // 命令面板当前候选
    cmdIndex: 0,
    summaryTimer: null,
    previewSeq: 0,         // 变更预览请求序号，避免旧响应回填新弹窗
    warnSig: "",           // 磁盘/内存提示签名：没变就不重绘顶栏横幅
    historyLoading: false,
    currentTab: "overview", // 当前分区：overview / projects / runs / releases
    releasesLoaded: false, // 版本与回滚是否已拉取过
    releases: null,         // 各服务历史成功版本缓存：{ name: releases[] }
    historyList: [],        // 最近一次拉到的记录（总览「最近发布」直接复用，不额外请求）
    relService: "",         // 版本视图的服务筛选
    relOnlyAvailable: false,// 只看可回滚
    relOnlyGone: false      // 只看产物已清理
  };

  var ROLE_ORDER = { viewer: 1, operator: 2, admin: 3 };
  // 角色中文展示映射：仅展示层中文化，权限判断仍走 ROLE_ORDER
  var ROLE_LABEL = { admin: "管理员", operator: "开发账户", viewer: "只读访客" };
  function roleLabel(role) { return ROLE_LABEL[role] || role || ""; }
  // 未登录（后端未开鉴权）当 admin 处理，保持本地自用时的完整性
  function role() { return state.user ? state.user.role : "admin"; }
  function canDo(need) { return (ROLE_ORDER[role()] || 0) >= (ROLE_ORDER[need] || 1); }

  // ---------- DOM 引用 ----------
  function $(id) { return document.getElementById(id); }
  var els = {
    version: $("meta-version"),
    engineDot: $("engine-dot"),
    engineText: $("engine-text"),
    currentDeployWrap: $("current-deploy-wrap"),
    currentDeployId: $("current-deploy-id"),
    queueChip: $("queue-chip"),
    queuePanel: $("queue-panel"),
    queueList: $("queue-list"),
    queuePanelMeta: $("queue-panel-meta"),
    logFilter: $("log-filter"),
    logOnlyErrors: $("log-only-errors"),
    logFilterCount: $("log-filter-count"),
    streamHint: $("stream-hint"),
    sysBanner: $("sys-banner"),
    menuToggle: $("menu-toggle"),
    ovRate: $("ov-rate"),
    ovRateNum: $("ov-rate-num"),
    metricsModal: $("metrics-modal"),
    metricsSum: $("metrics-sum"),
    metricsBody: $("metrics-body"),
    metricsClose: $("metrics-close"),
    cmdk: $("cmdk"),
    cmdkInput: $("cmdk-input"),
    cmdkList: $("cmdk-list"),
    bulkBar: $("bulk-bar"),
    bulkCount: $("bulk-count"),
    bulkClear: $("bulk-clear"),
    bulkDeploy: $("bulk-deploy"),
    topbarMore: $("topbar-more"),
    userChip: $("user-chip"),
    auditOpen: $("audit-open"),
    notifyOpen: $("notify-open"),
    notifyModal: $("notify-modal"),
    notifyList: $("notify-list"),
    notifySend: $("notify-send"),
    notifyClose: $("notify-close"),
    tokenBox: $("token-box"),
    tokenFields: $("token-fields"),
    tokenToggle: $("token-toggle"),
    tokenInput: $("token-input"),
    tokenSave: $("token-save"),

    loginGate: $("login-gate"),
    loginForm: $("login-form"),
    loginUser: $("login-user"),
    loginPass: $("login-pass"),
    loginErr: $("login-err"),
    loginSubmit: $("login-submit"),
    loginVersion: $("login-version"),
    loginTokenLink: $("login-token-link"),

    userMenu: $("user-menu"),
    userDrop: $("user-drop"),
    userAdmin: $("user-admin"),
    userPwd: $("user-pwd"),
    userLogout: $("user-logout"),

    usersModal: $("users-modal"),
    usersBody: $("users-body"),
    usersAddForm: $("users-add-form"),
    usersAddErr: $("users-add-err"),
    newUsername: $("new-username"),
    newDisplay: $("new-display"),
    newPassword: $("new-password"),
    newRole: $("new-role"),
    newUserSubmit: $("new-user-submit"),
    usersClose: $("users-close"),

    pwdModal: $("pwd-modal"),
    pwdOld: $("pwd-old"),
    pwdNew: $("pwd-new"),
    pwdConfirm: $("pwd-confirm"),
    pwdErr: $("pwd-err"),
    pwdSave: $("pwd-save"),
    pwdCancel: $("pwd-cancel"),

    servicesGrid: $("services-grid"),
    serviceQ: $("service-q"),
    serviceCount: $("service-count"),
    addService: $("add-service"),
    refreshServices: $("refresh-services"),
    projOnlyBehind: $("proj-only-behind"),
    projOnlyUnhealthy: $("proj-only-unhealthy"),
    overview: $("overview"),
    ovAttention: $("ov-attention"),
    ovAttentionNote: $("ov-attention-note"),
    ovRecent: $("ov-recent"),
    ovAllServices: $("ov-all-services"),
    ovAllRuns: $("ov-all-runs"),
    relServiceFilter: $("rel-service-filter"),
    relOnlyAvailable: $("rel-only-available"),
    relOnlyGone: $("rel-only-gone"),
    relCount: $("rel-count"),
    releasesNote: $("releases-note"),
    ovTotal: $("ov-total"),
    ovTotalNum: $("ov-total-num"),
    ovBehind: $("ov-behind"),
    ovBehindNum: $("ov-behind-num"),
    ovUnhealthy: $("ov-unhealthy"),
    ovUnhealthyNum: $("ov-unhealthy-num"),
    ovFail: $("ov-fail"),
    ovFailNum: $("ov-fail-num"),
    ovQueue: $("ov-queue"),
    ovQueueNum: $("ov-queue-num"),
    ovRefresh: $("ov-refresh"),

    serviceModal: $("service-modal"),
    serviceTitle: $("service-title"),
    serviceSub: $("service-sub"),
    serviceYaml: $("service-yaml"),
    serviceHint: $("service-hint"),
    serviceError: $("service-error"),
    serviceDelete: $("service-delete"),
    serviceCancel: $("service-cancel"),
    serviceSave: $("service-save"),
    serviceAdv: $("service-adv"),
    servicePrev: $("service-prev"),
    serviceNext: $("service-next"),
    svcSteps: $("svc-steps"),
    svcBasic: $("svc-basic"),
    svcPipeline: $("svc-pipeline"),
    svcYaml: $("svc-yaml"),
    svcTypes: $("svc-types"),
    svcName: $("svc-name"),
    svcGroup: $("svc-group"),
    svcPort: $("svc-port"),
    svcWeight: $("svc-weight"),
    svcGit: $("svc-git"),
    svcBranch: $("svc-branch"),
    svcArchived: $("svc-archived"),
    pipeLib: $("pipe-lib"),
    pipeSeq: $("pipe-seq"),
    pipeBanner: $("pipe-banner"),
    pipeYaml: $("pipe-yaml"),
    pipeChecks: $("pipe-checks"),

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
    historyStatus: $("history-status-filter"),
    historyQ: $("history-q"),
    historyFailedChip: $("history-failed-chip"),
    historyToday: $("history-today"),
    historyWeek: $("history-week"),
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
    previewBox: $("preview-box"),
    previewSum: $("preview-sum"),
    previewList: $("preview-list"),
    previewFiles: $("preview-files"),
    previewMeta: $("preview-meta"),
    reasonCancel: $("reason-cancel"),
    reasonConfirm: $("reason-confirm"),

    detailDrawer: $("detail-drawer"),
    detailClose: $("detail-close"),
    detailCopyLog: $("detail-copy-log"),
    detailTitle: $("detail-title"),
    detailMeta: $("detail-meta"),
    detailError: $("detail-error"),
    tabSteps: $("tab-steps"),
    tabLog: $("tab-log"),
    detailActions: $("detail-actions"),

    releasesModal: $("releases-modal"),
    releasesTitle: $("releases-title"),
    releasesSub: $("releases-sub"),
    releasesList: $("releases-list"),
    releasesClose: $("releases-close"),
    tabs: $("tabs"),
    releasesGroups: $("releases-groups"),
    refreshReleases: $("refresh-releases"),

    auditDrawer: $("audit-drawer"),
    auditList: $("audit-list"),
    auditMeta: $("audit-meta"),
    auditClose: $("audit-close"),

    confirmModal: $("confirm-modal"),
    confirmTitle: $("confirm-title"),
    confirmMessage: $("confirm-message"),
    confirmCancel: $("confirm-cancel"),
    confirmOk: $("confirm-ok"),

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

  function statusText(status) {
    return (STATUS_META[status] || {}).label || status || "未知";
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

  // 通用二次确认弹窗：返回 Promise<boolean>，取消/遮罩/Esc 为 false，确认按钮为 true。
  var confirmResolve = null;
  function closeConfirmModal(result) {
    if (!els.confirmModal.hidden) els.confirmModal.hidden = true;
    var pending = confirmResolve;
    confirmResolve = null;
    if (pending) pending(result);
  }
  function confirmDialog(opts) {
    return new Promise(function (resolve) {
      if (confirmResolve) { var old = confirmResolve; confirmResolve = null; old(false); }
      confirmResolve = resolve;
      els.confirmTitle.textContent = (opts && opts.title) || "确认操作";
      els.confirmMessage.textContent = (opts && opts.message) || "";
      els.confirmOk.textContent = (opts && opts.okText) || "确认";
      var danger = !(opts && opts.danger === false);
      els.confirmOk.className = "btn " + (danger ? "btn-danger" : "btn-primary");
      els.confirmModal.hidden = false;
      els.confirmOk.focus();
    });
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
    } catch (e) {
      throw new Error(friendlyError(e));
    } finally {
      clearTimeout(timer);
    }
    if (resp.status === 401) {
      if (state.loginEnabled) {
        // 账号密码通道：会话过期或被停用，直接把登录闸门亮出来
        var hadSession = !!getToken() || !!state.user;
        setToken("");
        state.user = null;
        // 打开页面就没登录时不该说"登录已失效"，那是误导
        showLogin(hadSession ? "登录已失效，请重新登录" : "");
        throw new Error(hadSession ? "登录已失效，请重新登录" : "请先登录");
      }
      // 纯令牌模式：自动露出输入框，避免用户无处输入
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

  // ---------- 登录与账号 ----------
  function showLogin(msg) {
    if (!els.loginGate) return;
    els.loginGate.hidden = false;
    document.body.classList.add("login-open");
    if (msg) {
      els.loginErr.textContent = msg;
      els.loginErr.hidden = false;
    }
    if (!els.loginUser.value) els.loginUser.focus();
    else els.loginPass.focus();
  }

  function hideLogin() {
    if (!els.loginGate) return;
    els.loginGate.hidden = true;
    els.loginErr.hidden = true;
    document.body.classList.remove("login-open");
  }

  function loginError(msg) {
    els.loginErr.textContent = msg || "登录失败";
    els.loginErr.hidden = false;
  }

  async function doLogin() {
    var name = (els.loginUser.value || "").trim();
    var pass = els.loginPass.value || "";
    if (!name || !pass) { loginError("请填写账号和密码"); return; }
    els.loginErr.hidden = true;
    els.loginSubmit.disabled = true;
    els.loginSubmit.textContent = "登录中…";
    try {
      // 登录本身不走 apiFetch：401 在这里是"账号或密码不对"，不能触发"登录已失效"分支
      var resp = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: name, password: pass })
      });
      var text = await resp.text();
      var data = null;
      if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
      if (!resp.ok) {
        throw new Error((data && data.detail) ? data.detail : ("登录失败（HTTP " + resp.status + "）"));
      }
      setToken(data.token || "");
      els.loginPass.value = "";
      hideLogin();
      await loadMeta();
      loadServices();
      loadHistory(true);
      loadSummary();
      toast("已登录：" + ((data.user && data.user.name) || name), "ok");
    } catch (e) {
      loginError(e.message || "登录失败");
      els.loginPass.value = "";
      els.loginPass.focus();
    } finally {
      els.loginSubmit.disabled = false;
      els.loginSubmit.textContent = "登录";
    }
  }

  async function doLogout() {
    els.userDrop.hidden = true;
    try {
      await apiFetch("POST", "/api/auth/logout");
    } catch (e) {
      // 令牌已失效时接口会 401，这里不挡退出
    }
    setToken("");
    state.user = null;
    els.userMenu.hidden = true;
    showLogin();
    toast("已退出登录", "ok");
  }

  function openPwdModal() {
    els.pwdOld.value = "";
    els.pwdNew.value = "";
    els.pwdConfirm.value = "";
    els.pwdErr.hidden = true;
    els.pwdModal.hidden = false;
    els.pwdOld.focus();
  }

  function pwdError(msg) {
    els.pwdErr.textContent = msg;
    els.pwdErr.hidden = false;
  }

  async function savePwd() {
    var oldP = els.pwdOld.value || "";
    var np = els.pwdNew.value || "";
    var cf = els.pwdConfirm.value || "";
    if (!oldP || !np) { pwdError("原密码和新密码都要填"); return; }
    if (np !== cf) { pwdError("两次输入的新密码不一致"); return; }
    if (np.length < 8) { pwdError("新密码至少 8 位"); return; }
    if (!/[A-Za-z]/.test(np) || !/\d/.test(np)) { pwdError("新密码需同时包含字母和数字"); return; }
    els.pwdSave.disabled = true;
    try {
      await apiFetch("POST", "/api/auth/password", { old_password: oldP, new_password: np });
      els.pwdModal.hidden = true;
      els.pwdErr.textContent = "";
      els.pwdErr.hidden = true;
      toast("密码已修改，其它设备上的登录已失效", "ok");
    } catch (e) {
      pwdError(e.message || "修改失败");
    } finally {
      els.pwdSave.disabled = false;
    }
  }

  async function openUsers() {
    els.userDrop.hidden = true;
    els.usersAddErr.hidden = true;
    els.usersModal.hidden = false;
    await loadUsers();
  }

  async function loadUsers() {
    try {
      var data = await apiFetch("GET", "/api/users");
      state.users = (data && data.users) || [];
      renderUsers();
    } catch (e) {
      els.usersBody.innerHTML = '<tr><td colspan="5" class="muted">加载失败：' +
        esc(e.message || "") + "</td></tr>";
    }
  }

  function renderUsers() {
    var me = state.user ? state.user.name : "";
    if (!state.users.length) {
      els.usersBody.innerHTML = '<tr><td colspan="5" class="muted">还没有账号</td></tr>';
      return;
    }
    els.usersBody.innerHTML = state.users.map(function (u) {
      var self = u.username === me;
      var status = u.enabled
        ? '<span class="badge st-success">启用</span>'
        : '<span class="badge st-failed">停用</span>';
      var must = u.must_change_password ? '<span class="users-note">还是初始密码</span>' : "";
      var acts;
      if (self) {
        acts = '<span class="muted">当前账号</span>';
      } else {
        acts = '<button type="button" class="btn btn-ghost btn-small" data-act="toggle" data-id="' +
          u.id + '" data-enabled="' + (u.enabled ? 1 : 0) + '" data-name="' + esc(u.username) + '">' +
          (u.enabled ? "停用" : "启用") +
          '</button> <button type="button" class="btn btn-ghost btn-small" data-act="reset" data-id="' +
          u.id + '" data-name="' + esc(u.username) + '">重置密码</button>' +
          ' <button type="button" class="btn btn-ghost btn-small" data-act="del" data-id="' +
          u.id + '" data-name="' + esc(u.username) + '">删除</button>';
      }
      return "<tr><td>" + esc(u.username) +
        (u.display_name ? '<span class="users-sub">' + esc(u.display_name) + "</span>" : "") +
        "</td><td>" + roleLabel(u.role) + "</td><td>" + status + must +
        "</td><td>" + (u.last_login_at ? fmtRelative(u.last_login_at) : "—") +
        '</td><td><div class="users-acts">' + acts + "</div></td></tr>";
    }).join("");
  }

  function randomPassword() {
    var chars = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    var out = "";
    for (var i = 0; i < 12; i++) out += chars.charAt(Math.floor(Math.random() * chars.length));
    return out;
  }

  async function handleUserAction(act, id, name, enabled) {
    if (act === "toggle") {
      var off = !!enabled;
      var ok = await confirmDialog({
        title: off ? "停用账号" : "启用账号",
        message: off
          ? "停用后 " + name + " 立即失去访问权限，已登录的会话也会失效。"
          : "重新启用 " + name + "，对方即可正常登录。",
        okText: off ? "确认停用" : "确认启用",
        danger: off
      });
      if (!ok) return;
      try {
        await apiFetch("PATCH", "/api/users/" + id, { enabled: !off });
        toast(off ? "已停用 " + name : "已启用 " + name, "ok");
        await loadUsers();
      } catch (e) {
        toast(e.message || "操作失败", "error");
      }
      return;
    }
    if (act === "reset") {
      var okReset = await confirmDialog({
        title: "重置密码",
        message: "给 " + name + " 生成一个新的随机密码，旧密码与其已登录会话立即失效。",
        okText: "生成并重置"
      });
      if (!okReset) return;
      var pwd = randomPassword();
      try {
        await apiFetch("PATCH", "/api/users/" + id, { password: pwd });
        els.usersAddErr.textContent = name + " 的新密码：" + pwd + "（只显示这一次，请立即转告）";
        els.usersAddErr.hidden = false;
        toast("已重置 " + name + " 的密码", "ok");
        await loadUsers();
      } catch (e) {
        toast(e.message || "重置失败", "error");
      }
      return;
    }
    if (act === "del") {
      var okDel = await confirmDialog({
        title: "删除账号",
        message: "删除后 " + name + " 无法再登录，账号不可恢复。",
        okText: "确认删除"
      });
      if (!okDel) return;
      try {
        await apiFetch("DELETE", "/api/users/" + id);
        toast("已删除 " + name, "ok");
        await loadUsers();
      } catch (e) {
        toast(e.message || "删除失败", "error");
      }
    }
  }

  async function createUser() {
    var username = (els.newUsername.value || "").trim();
    var password = els.newPassword.value || "";
    var role = els.newRole.value;
    var display = (els.newDisplay.value || "").trim();
    els.usersAddErr.hidden = true;
    if (!username || !password) {
      els.usersAddErr.textContent = "账号和初始密码都要填";
      els.usersAddErr.hidden = false;
      return;
    }
    els.newUserSubmit.disabled = true;
    try {
      await apiFetch("POST", "/api/users", {
        username: username, password: password, role: role, display_name: display
      });
      els.newUsername.value = "";
      els.newPassword.value = "";
      els.newDisplay.value = "";
      toast("已创建账号 " + username, "ok");
      await loadUsers();
    } catch (e) {
      els.usersAddErr.textContent = e.message || "创建失败";
      els.usersAddErr.hidden = false;
    } finally {
      els.newUserSubmit.disabled = false;
    }
  }

  // ---------- 顶部元信息 ----------
  async function loadMeta() {
    try {
      var meta = await apiFetch("GET", "/api/meta");
      state.metaError = false;
      state.meta = meta;
      els.version.textContent = "v" + (meta.version || "");
      renderWarnings(meta.warnings || []);
      var running = meta.engine_status === "running";
      var runCount = (meta.running || []).length || (running ? 1 : 0);
      els.engineDot.className = "dot " + (running ? "dot-running" : "dot-idle");
      if (running) {
        els.engineText.textContent = runCount > 1 ? "发布中 " + runCount + " 个" : "引擎运行中";
      } else if (meta.queue_len > 0) {
        els.engineText.textContent = "队列 " + meta.queue_len + " 个等待";
      } else {
        els.engineText.textContent = "引擎空闲";
      }
      if (meta.current_deploy_id) {
        els.currentDeployWrap.hidden = false;
        els.currentDeployId.textContent = meta.current_deploy_id;
      } else {
        els.currentDeployWrap.hidden = true;
      }
      if (meta.queue_len > 0) {
        els.queueChip.hidden = false;
        els.queueChip.textContent = "排队 " + meta.queue_len;
        els.queueChip.title = "点开查看队列明细（上限 " + (meta.queue_max || "-") + "）";
      } else {
        els.queueChip.hidden = true;
        els.queuePanel.hidden = true;
      }
      state.queue = meta.queue || [];
      if (!els.queuePanel.hidden) {
        // 队列成员没变就只刷新等待秒数，避免每 5 秒把面板整块重绘（会把正在点的按钮顶掉）
        var sig = state.queue.map(function (i) { return i.deploy_id + ":" + i.position; }).join("|");
        if (sig !== state.queueSig) {
          state.queueSig = sig;
          renderQueuePanel();
        } else {
          var rows = els.queueList.querySelectorAll(".queue-row");
          state.queue.forEach(function (item, idx) {
            var cell = rows[idx] && rows[idx].querySelector(".queue-wait");
            if (cell) cell.textContent = item.waited_sec + "s";
          });
        }
      }
      state.loginEnabled = !!meta.login_enabled;
      if (els.loginVersion) els.loginVersion.textContent = "v" + (meta.version || "");
      state.user = meta.user || null;
      if (state.user) {
        els.userMenu.hidden = false;
        els.userChip.textContent = state.user.name + " · " + roleLabel(state.user.role);
        els.userChip.className = "user-chip role-" + state.user.role;
        els.userChip.title = "当前身份：" + state.user.name + "（" + roleLabel(state.user.role) + "）";
        els.userAdmin.hidden = !canDo("admin");
        hideLogin();
        if (state.user.must_change_password && !state.pwdPrompted) {
          state.pwdPrompted = true;
          toast("当前账号还在用初始密码，请先改密码", "error");
          openPwdModal();
        }
      } else {
        els.userMenu.hidden = true;
        els.userDrop.hidden = true;
        if (state.loginEnabled) showLogin();
      }
      els.auditOpen.hidden = !canDo("admin");
      els.notifyOpen.hidden = !canDo("admin");
      // 新增/改服务是 admin 操作，其余角色点了也只会 403，直接不给入口
      els.addService.hidden = !canDo("admin");
      // 有账号通道时令牌框收起来，只在「改用访问令牌」时才出现
      els.tokenBox.hidden = !meta.auth_enabled || state.loginEnabled;
      if (meta.auth_enabled && !state.loginEnabled) {
        var saved = getToken();
        // 已存令牌时收起输入框，只留一个「令牌」按钮，避免顶栏常驻一个密码框
        els.tokenFields.hidden = !!saved;
        els.tokenInput.value = els.tokenInput.value || saved;
        // 存了令牌但后端不认：展开输入框并提示一次，避免一直看到空列表
        if (saved && !meta.user && !state.tokenWarned) {
          state.tokenWarned = true;
          els.tokenFields.hidden = false;
          toast("访问令牌无效或已更换，请重新输入", "error");
        }
      }
      // 引擎状态/队列变化就顺手刷新卡片和历史：别人手动触发或 webhook 自动发布时，
      // 停在旧页面的人也能看到"正在发布"，不用手动刷新。新任务开始时自动展开实时面板。
      var sig = [meta.engine_status, meta.current_deploy_id || "", meta.queue_len].join("|");
      if (state.engineSig === null) {
        state.engineSig = sig;
      } else if (state.engineSig !== sig) {
        state.engineSig = sig;
        state.busy = !!meta.current_deploy_id;
        loadServices();
        loadHistory(state.historyLimit === 20);
        if (meta.current_deploy_id &&
            (!state.active || state.active.deployId !== meta.current_deploy_id)) {
          openActivePanel(meta.current_deploy_id, "");
        }
      }
    } catch (e) {
      els.engineText.textContent = "无法连接";
      // 5 秒一轮的轮询，断网时不能每轮都弹一次提示：只报第一次，恢复后重置
      if (!state.metaError) {
        state.metaError = true;
        toast(friendlyError(e), "error");
      }
    }
  }

  // 浏览器网络层异常（断网、服务没起、反代 502）统一说人话，别把 Failed to fetch 直接抛给用户
  function friendlyError(e) {
    var msg = (e && e.message) || String(e || "");
    if (/abort/i.test(msg)) return "请求超时（30 秒没响应），检查网络或服务状态";
    if (/Failed to fetch|NetworkError|load failed|fetch failed/i.test(msg)) {
      return "连不上 deploy-hub：服务可能没启动，或网络/反向代理断了";
    }
    return msg;
  }

  // ---------- 队列面板 ----------
  function renderQueuePanel() {
    var q = state.queue || [];
    els.queuePanelMeta.textContent = q.length
      ? (q.length + " 个等待 · 上限 " + ((state.meta && state.meta.queue_max) || "—"))
      : "";
    els.queueList.innerHTML = "";
    if (!q.length) {
      els.queueList.innerHTML = '<p class="muted queue-empty">队列已空</p>';
      return;
    }
    q.forEach(function (item) {
      var row = document.createElement("div");
      row.className = "queue-row";
      row.innerHTML =
        '<span class="queue-pos">' + esc(item.position) + "</span>" +
        '<span class="queue-main"><b>' + esc(item.service) + "</b>" +
        '<code class="chip">' + esc(item.branch || "—") + "</code>" +
        '<span class="muted">' + esc(item.actor || item.trigger || "") + "</span></span>" +
        '<span class="muted queue-wait" title="已等待">' + esc(item.waited_sec) + "s</span>";
      if (canDo("operator")) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-ghost btn-small";
        btn.textContent = "撤销";
        btn.addEventListener("click", async function () {
          btn.disabled = true;
          try {
            await apiFetch("POST", "/api/deploys/" + encodeURIComponent(item.deploy_id) + "/cancel");
            toast("已撤销排队中的发布：" + item.service, "info");
            loadMeta(); loadServices(); loadHistory(true);
          } catch (e) {
            toast(e.message, "error");
            btn.disabled = false;
          }
        });
        row.appendChild(btn);
      }
      els.queueList.appendChild(row);
    });
  }

  function toggleQueuePanel() {
    if (els.queueChip.hidden) return;
    els.queuePanel.hidden = !els.queuePanel.hidden;
    if (!els.queuePanel.hidden) renderQueuePanel();
  }

  // ---------- 服务列表 ----------
  async function loadServices() {
    try {
      var list = await apiFetch("GET", "/api/services");
      state.services = list || [];
      // 服务被删掉后，勾选名单里不该再留着它
      Object.keys(state.picked).forEach(function (n) {
        if (!state.services.some(function (s) { return s.name === n; })) delete state.picked[n];
      });
      renderServices();
      renderBulkBar();
      renderFilter();
      // 服务列表可能比概览后到：概览里的「异常」数与「需要处理」表依赖它，
      // 这里补一次重绘，避免出现「异常 0」但下表列着一堆健康异常的矛盾画面
      if (state.summary) renderOverview();
      // 版本视图按服务分组，同样依赖服务清单；清单晚到时补一次重绘
      if (state.releases) renderReleases();
    } catch (e) {
      els.servicesGrid.innerHTML =
        '<tr><td colspan="9" class="empty-hint">加载失败：' + esc(e.message) + "</td></tr>";
    }
  }

  // ---------- 概览与同步状态 ----------
  function syncOf(name) {
    return (state.summary && state.summary.services && state.summary.services[name]) || null;
  }

  async function loadSummary() {
    try {
      state.summary = await apiFetch("GET", "/api/summary");
      renderOverview();
      renderServices();
    } catch (e) {
      // 概览拿不到就保持旧数字，不打断主流程（远端不可读时后端自己会降级成 unknown）
    }
  }

  // ---------- 近 7 天指标 ----------
  async function loadMetrics() {
    try {
      var m = await apiFetch("GET", "/api/metrics?days=7");
      state.metrics = m;
      if (els.ovRateNum) {
        els.ovRateNum.textContent = m.success_rate == null ? "—" : m.success_rate + "%";
      }
      if (els.ovRate) {
        els.ovRate.classList.toggle("is-hot",
          m.success_rate != null && m.success_rate < 90);
      }
    } catch (e) {
      if (els.ovRateNum) els.ovRateNum.textContent = "—";
    }
  }

  // ---------- 构建结果（按服务分组的线上版本与历史成功版本） ----------
  async function loadReleases() {
    if (!els.releasesGroups) return;
    els.releasesGroups.innerHTML = '<tr><td colspan="5" class="empty-hint">正在加载…</td></tr>';
    try {
      // 服务清单还没回来就先取一次，否则下面按服务拉版本会拉到空集合，页面停在空态
      if (!state.services.length) await loadServices();
      var names = state.services.map(function (s) { return s.name; });
      var results = await Promise.all(names.map(function (n) {
        return apiFetch("GET", "/api/services/" + encodeURIComponent(n) + "/releases")
          .then(function (d) { return { name: n, data: d }; })
          .catch(function () { return { name: n, data: null }; });
      }));
      state.releases = {};
      results.forEach(function (r) { state.releases[r.name] = r.data; });
      state.releasesLoaded = true;
      renderReleases();
    } catch (e) {
      els.releasesGroups.innerHTML =
        '<tr><td colspan="6" class="empty-hint">加载失败：' + esc(e.message) + "</td></tr>";
    }
  }

  function renderReleases() {
    if (!els.releasesGroups) return;
    if (!state.releases) {
      els.releasesGroups.innerHTML = '<tr><td colspan="5" class="empty-hint">暂无数据</td></tr>';
      return;
    }
    fillRelServiceFilter();
    syncRelChips();

    var names = state.services.map(function (s) { return s.name; });
    var groups = [];
    var notes = [];
    names.forEach(function (n) {
      if (state.relService && state.relService !== n) return;
      var d = state.releases[n];
      if (!d) {
        notes.push(n + " 版本信息读取失败");
        return;
      }
      if (!d.rollback_supported) {
        notes.push(n + "：" + (d.deploy_type || "该类型") + " 暂不支持回滚（仅 jar / static / docker）");
        return;
      }
      var items = d.releases || [];
      if (!items.length) return;
      // 当前版本置顶，其余按发布时间倒序
      var sorted = items.slice().sort(function (a, b) {
        if (a.is_current !== b.is_current) return a.is_current ? -1 : 1;
        return String(b.started_at || "").localeCompare(String(a.started_at || ""));
      });
      var rows = [];
      sorted.forEach(function (r) {
        var gone = r.available === false;
        if (state.relOnlyAvailable && gone) return;
        if (state.relOnlyGone && !gone) return;
        rows.push({ rel: r, gone: gone });
      });
      if (!rows.length) return;
      var current = null;
      items.forEach(function (r) { if (r.is_current) current = r; });
      groups.push({ name: n, deployType: d.deploy_type, rows: rows, current: current });
    });

    var total = groups.reduce(function (acc, g) { return acc + g.rows.length; }, 0);

    if (els.relCount) {
      els.relCount.textContent = total ? total + " 个版本 · " + groups.length + " 个服务" : "";
    }
    if (els.releasesNote) {
      els.releasesNote.textContent = notes.length ? notes.join("；") : "";
    }

    if (!total) {
      els.releasesGroups.innerHTML = '<tr><td colspan="5" class="empty-hint">' +
        (state.relOnlyAvailable || state.relOnlyGone
          ? "当前筛选下没有版本，再点一次筛选条件可取消"
          : "还没有成功发布版本") + "</td></tr>";
      return;
    }

    // 一个服务一组：组头写服务名、版本数与当前线上提交，版本行不再重复服务名
    els.releasesGroups.innerHTML = groups.map(function (g) {
      var head = '<tr class="group-row"><td colspan="5">' +
        '<span class="group-name">' + esc(g.name) + "</span>" +
        '<span class="group-stat">' + g.rows.length + " 个版本" +
        (g.deployType ? " · " + esc(g.deployType) : "") +
        (g.current ? ' · 当前线上 <code class="commit">' + esc(shortCommit(g.current.commit)) + "</code>" : "") +
        "</span></td></tr>";
      var body = g.rows.map(function (item) {
        var r = item.rel;
        var gone = item.gone;
        var disabled = r.is_current || gone || !canDo("operator");
        var stateHtml = r.is_current
          ? '<span class="badge st-success"><i class="st-dot"></i>当前线上</span>'
          : (gone ? '<span class="tag-warn">产物已清理</span>' : '<span class="badge st-pending">可回滚</span>');
        var modeTag = r.mode === "rollback" ? ' <span class="tag-auto">回滚产物</span>' : "";
        var btn = gone
          ? '<button type="button" class="btn btn-ghost btn-small" disabled title="产物已按保留策略清理，不可回滚">已清理</button>'
          : '<button type="button" class="btn btn-ghost btn-small" data-rollback="' + esc(g.name) +
            '" data-id="' + esc(r.id) + '"' + (disabled ? " disabled" : "") + ">回滚</button>";
        return '<tr class="' + (gone ? "rel-row--gone" : "") + '">' +
          '<td><code class="chip">' + esc(r.artifact || "—") + "</code></td>" +
          '<td class="col-commit"><code class="commit">' + esc(shortCommit(r.commit)) + "</code>" + modeTag + "</td>" +
          '<td class="col-time muted">' + esc(fmtTime(r.started_at)) + "</td>" +
          '<td class="col-state">' + stateHtml + "</td>" +
          '<td class="col-act">' + btn + "</td></tr>";
      }).join("");
      return head + body;
    }).join("");

    els.releasesGroups.querySelectorAll("[data-rollback]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        rollbackTo(btn.dataset.rollback, btn.dataset.id);
      });
    });
  }

  function fillRelServiceFilter() {
    if (!els.relServiceFilter) return;
    var cur = state.relService;
    els.relServiceFilter.innerHTML = '<option value="">全部服务</option>';
    state.services.forEach(function (s) {
      var opt = document.createElement("option");
      opt.value = s.name;
      opt.textContent = s.name;
      els.relServiceFilter.appendChild(opt);
    });
    els.relServiceFilter.value = cur || "";
  }

  function syncRelChips() {
    if (els.relOnlyAvailable) {
      els.relOnlyAvailable.classList.toggle("is-on", state.relOnlyAvailable);
      els.relOnlyAvailable.setAttribute("aria-pressed", state.relOnlyAvailable ? "true" : "false");
    }
    if (els.relOnlyGone) {
      els.relOnlyGone.classList.toggle("is-on", state.relOnlyGone);
      els.relOnlyGone.setAttribute("aria-pressed", state.relOnlyGone ? "true" : "false");
    }
  }

  // ---------- Tab 分区切换 ----------
  function switchTab(name) {
    var panes = ["overview", "projects", "runs", "releases"];
    if (panes.indexOf(name) < 0) name = "overview";
    state.currentTab = name;
    Array.prototype.forEach.call(document.querySelectorAll("#tabs .tab-link"), function (b) {
      var on = b.dataset.tab === name;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    panes.forEach(function (p) {
      var el = document.getElementById("pane-" + p);
      if (el) el.classList.toggle("active", p === name);
    });
    if (name === "releases" && !state.releasesLoaded) loadReleases();
    if (name === "overview") {
      renderOverview();
      renderRecentRuns();
    }
    window.scrollTo({ top: 0, behavior: "auto" });
  }

  function openMetrics() {
    var m = state.metrics;
    els.metricsModal.hidden = false;
    if (!m) {
      els.metricsSum.textContent = "指标还没加载出来，稍等再点一次";
      els.metricsBody.innerHTML = '<tr><td colspan="6" class="metrics-empty">暂无数据</td></tr>';
      return;
    }
    els.metricsSum.textContent = "范围：近 " + m.days + " 天 · 共 " + m.total + " 次发布，失败 " +
      m.failed + " 次" + (m.success_rate == null ? "" : " · 整体成功率 " + m.success_rate + "%") +
      (m.p50_ms ? " · P50 " + fmtDuration(m.p50_ms) + " / P95 " + fmtDuration(m.p95_ms) : "");
    var names = Object.keys(m.services || {}).sort(function (a, b) {
      return m.services[b].total - m.services[a].total;
    });
    if (!names.length) {
      els.metricsBody.innerHTML = '<tr><td colspan="6" class="metrics-empty">这段时间还没有跑完的发布</td></tr>';
      return;
    }
    els.metricsBody.innerHTML = names.map(function (n) {
      var s = m.services[n];
      var rate = s.success_rate == null ? "—" : s.success_rate + "%";
      var cls = s.success_rate == null ? "" : (s.success_rate < 90 ? "rate-bad" : "rate-ok");
      return "<tr><td>" + esc(n) + "</td>" +
        '<td class="num">' + s.total + "</td>" +
        '<td class="num">' + (s.failed ? '<span class="rate-bad">' + s.failed + "</span>" : "0") + "</td>" +
        '<td class="num ' + cls + '">' + rate + "</td>" +
        '<td class="num">' + (s.p50_ms ? esc(fmtDuration(s.p50_ms)) : "—") + "</td>" +
        '<td class="num">' + (s.p95_ms ? esc(fmtDuration(s.p95_ms)) : "—") + "</td></tr>";
    }).join("");
  }

  function closeMetrics() { els.metricsModal.hidden = true; }

  // ---------- 命令面板 ----------
  function buildCommands() {
    var items = [];
    state.services.forEach(function (svc) {
      items.push({
        label: "跳转 · " + svc.name,
        hint: svc.description || "定位到服务卡片",
        run: function () { jumpToService(svc.name); }
      });
      if (canDo("operator") && !svc.archived) {
        items.push({
          label: "发布 · " + svc.name,
          hint: "打开发布弹窗，确认分支与变更",
          run: function () { openReasonModal(svc); }
        });
      }
    });
    items.push({
      label: "刷新服务与历史", hint: "重新拉一次列表、概览与历史",
      run: function () { loadMeta(); loadServices(); loadHistory(); loadSummary(); loadMetrics(); toast("已刷新", "success"); }
    });
    items.push({
      label: state.onlyBehind ? "取消「只看有更新」" : "只看有更新",
      hint: "筛选与远端不一致的服务",
      run: function () { state.onlyBehind = !state.onlyBehind; renderServices(); }
    });
    items.push({
      label: "打开发布指标", hint: "近 7 天成功率与 P50/P95",
      run: openMetrics
    });
    items.push({
      label: "打开发布历史", hint: "跳到历史表并聚焦搜索框",
      run: function () {
        switchTab("runs");
        var sec = document.getElementById("history-section");
        if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
        if (els.historyQ) els.historyQ.focus();
      }
    });
    if (canDo("admin")) {
      items.push({
        label: "打开审计日志", hint: "谁在什么时候发了什么",
        run: function () { els.auditOpen.click(); }
      });
    }
    return items;
  }

  function jumpToService(name) {
    switchTab("projects");
    var row = document.querySelector('#services-grid tr[data-svc="' + name + '"]');
    if (!row) { toast("当前筛选下看不到 " + name + "，已清空筛选", "error"); state.serviceFilter = ""; if (els.serviceQ) els.serviceQ.value = ""; renderServices(); row = document.querySelector('#services-grid tr[data-svc="' + name + '"]'); }
    if (!row) return;
    row.scrollIntoView({ behavior: "smooth", block: "center" });
    row.classList.remove("card-flash");
    void row.offsetWidth;  // 重启动画
    row.classList.add("card-flash");
  }

  function renderCmdk(q) {
    var query = (q || "").trim().toLowerCase();
    var all = buildCommands();
    var items = query ? all.filter(function (it) {
      return (it.label + " " + (it.hint || "")).toLowerCase().indexOf(query) >= 0;
    }) : all;
    state.cmdItems = items;
    if (state.cmdIndex >= items.length) state.cmdIndex = 0;
    els.cmdkList.innerHTML = "";
    if (!items.length) {
      els.cmdkList.innerHTML = '<li class="cmdk-item"><span>没有匹配的命令</span></li>';
      return;
    }
    items.forEach(function (it, i) {
      var li = document.createElement("li");
      li.className = "cmdk-item" + (i === state.cmdIndex ? " is-active" : "");
      li.setAttribute("role", "option");
      li.innerHTML = "<span>" + esc(it.label) + '</span><span class="cmdk-hint">' +
        esc(it.hint || "") + "</span>";
      li.addEventListener("mouseenter", function () { state.cmdIndex = i; highlightCmdk(); });
      li.addEventListener("click", function () { runCmdk(i); });
      els.cmdkList.appendChild(li);
    });
    highlightCmdk();
  }

  function highlightCmdk() {
    var nodes = els.cmdkList.querySelectorAll(".cmdk-item");
    for (var i = 0; i < nodes.length; i++) {
      nodes[i].classList.toggle("is-active", i === state.cmdIndex);
    }
    var active = nodes[state.cmdIndex];
    if (active && active.scrollIntoView) active.scrollIntoView({ block: "nearest" });
  }

  function openCmdk() {
    els.cmdk.hidden = false;
    els.cmdkInput.value = "";
    state.cmdIndex = 0;
    renderCmdk("");
    els.cmdkInput.focus();
  }

  function closeCmdk() { els.cmdk.hidden = true; }

  function runCmdk(idx) {
    var items = state.cmdItems || [];
    var it = items[idx == null ? state.cmdIndex : idx];
    if (!it) return;
    closeCmdk();
    // 等面板收起再执行，避免弹窗和遮罩抢焦点
    setTimeout(function () { it.run(); }, 30);
  }

  function renderOverview() {
    if (!els.overview) return;
    els.overview.hidden = false;
    if (!state.summary) {
      // 概览数据未到时先占位，避免首屏出现一段空白
      els.ovTotalNum.textContent = "—";
      els.ovBehindNum.textContent = "—";
      els.ovFailNum.textContent = "—";
      els.ovQueueNum.textContent = "—";
      els.ovUnhealthyNum.textContent = "—";
      if (els.ovRateNum && !state.metrics) els.ovRateNum.textContent = "…";
      els.ovRefresh.textContent = "正在加载…";
      renderAttention();
      renderRecentRuns();
      return;
    }
    var c = state.summary.counts || {};
    els.overview.hidden = false;
    els.ovTotalNum.textContent = c.total || 0;
    els.ovBehindNum.textContent = c.behind || 0;
    els.ovFailNum.textContent = c.failures_24h || 0;
    els.ovQueueNum.textContent = (c.queue_len || 0) + "/" + (c.max_parallel || 1);
    // 成功率来自指标接口，概览重绘时一并补上，避免两边谁先回来谁说了算
    if (state.metrics && els.ovRateNum) {
      els.ovRateNum.textContent =
        state.metrics.success_rate == null ? "—" : state.metrics.success_rate + "%";
    }
    els.ovBehind.classList.toggle("is-on", state.onlyBehind);
    els.ovBehind.classList.toggle("is-hot", (c.behind || 0) > 0);
    var unhealthy = state.services.filter(function (s) {
      return s.health && s.health.state === "degraded";
    }).length;
    els.ovUnhealthyNum.textContent = unhealthy;
    els.ovUnhealthy.classList.toggle("is-on", state.onlyUnhealthy);
    els.ovUnhealthy.classList.toggle("is-hot", unhealthy > 0);
    els.ovFail.classList.toggle("is-hot", (c.failures_24h || 0) > 0);
    els.ovRefresh.textContent = "更新于 " + fmtRelative(state.summary.generated_at);
    renderAttention();
    renderRecentRuns();
  }

  // 「需要处理」：把「该动手」的服务按 异常 > 落后 > 上次失败 排序，最多 12 行
  function attentionOf(svc) {
    var h = svc.health && svc.health.state;
    var info = syncOf(svc.name);
    if (h === "degraded") {
      return { rank: 1, text: "健康异常" + (svc.health.detail ? " · " + svc.health.detail : "") };
    }
    if (svc.active) {
      return { rank: 2, text: svc.active.status === "queued" ? "排队中" : "正在发布" };
    }
    if (info && info.state === "behind") {
      return { rank: 3, text: info.behind == null ? "有新提交" : "落后 " + info.behind + " 个提交" };
    }
    if (svc.last_deploy && svc.last_deploy.status === "failed") {
      return { rank: 4, text: "上次发布失败" };
    }
    return null;
  }

  function renderAttention() {
    if (!els.ovAttention) return;
    if (!state.services.length) {
      els.ovAttention.innerHTML = '<tr><td colspan="5" class="empty-hint">正在加载…</td></tr>';
      if (els.ovAttentionNote) els.ovAttentionNote.textContent = "";
      return;
    }
    if (!state.summary) {
      // 与远端比对的同步信息还没回来，此时只能说「在核对」，不能替它下「都一致」的结论
      els.ovAttention.innerHTML = '<tr><td colspan="5" class="empty-hint">正在核对与远端的同步状态…</td></tr>';
      if (els.ovAttentionNote) els.ovAttentionNote.textContent = "";
      return;
    }
    var rows = [];
    state.services.forEach(function (svc) {
      if (svc.archived || svc.enabled === false) return;
      var a = attentionOf(svc);
      if (a) rows.push({ svc: svc, rank: a.rank, text: a.text });
    });
    rows.sort(function (x, y) { return x.rank - y.rank || x.svc.name.localeCompare(y.svc.name); });
    if (els.ovAttentionNote) {
      els.ovAttentionNote.textContent = rows.length ? "共 " + rows.length + " 项" : "";
    }
    if (!rows.length) {
      els.ovAttention.innerHTML =
        '<tr><td colspan="5" class="empty-hint">所有服务健康且与远端一致，没有待处理的项</td></tr>';
      return;
    }
    els.ovAttention.innerHTML = rows.slice(0, 12).map(function (r) {
      var svc = r.svc;
      var cur = svc.current;
      var last = svc.last_deploy;
      var curHtml = cur
        ? '<code class="commit">' + esc(shortCommit(cur.commit)) + "</code>" +
          ' <span class="muted">' + esc(fmtRelative(cur.finished_at)) + "</span>"
        : '<span class="muted">—</span>';
      var lastHtml = last
        ? statusBadge(last.status) + ' <span class="muted">' + esc(fmtRelative(last.finished_at)) + "</span>"
        : '<span class="muted">尚未发布</span>';
      var act = (canDo("operator") && !svc.archived)
        ? '<button type="button" class="btn btn-ghost btn-small" data-attn-deploy="' + esc(svc.name) + '">发布</button>'
        : "";
      return '<tr class="attn-row" data-svc="' + esc(svc.name) + '">' +
        '<td><span class="svc-name">' + esc(svc.name) + "</span></td>" +
        '<td>' + esc(r.text) + "</td>" +
        '<td class="col-cur">' + curHtml + "</td>" +
        "<td>" + lastHtml + "</td>" +
        '<td class="col-act">' + act + "</td></tr>";
    }).join("");

    els.ovAttention.querySelectorAll("[data-attn-deploy]").forEach(function (btn) {
      btn.addEventListener("click", function (e) {
        e.stopPropagation();
        var svc = state.services.filter(function (s) { return s.name === btn.dataset.attnDeploy; })[0];
        if (svc) openReasonModal(svc);
      });
    });
    els.ovAttention.querySelectorAll(".attn-row").forEach(function (tr) {
      tr.addEventListener("click", function () { jumpToService(tr.dataset.svc); });
    });
  }

  function renderRecentRuns() {
    if (!els.ovRecent) return;
    var list = (state.historyList || []).slice(0, 8);
    if (!list.length) {
      els.ovRecent.innerHTML = '<tr><td colspan="5" class="empty-hint">还没有发布记录</td></tr>';
      return;
    }
    els.ovRecent.innerHTML = list.map(function (d) {
      return '<tr class="recent-row" data-id="' + esc(d.id) + '">' +
        '<td class="muted">' + esc(fmtTime(d.started_at || d.queued_at)) + "</td>" +
        "<td>" + esc(d.service_name) + "</td>" +
        "<td>" + statusBadge(d.status) + "</td>" +
        '<td><code class="commit">' + esc(shortCommit(d.commit)) + "</code></td>" +
        '<td class="muted">' + esc(fmtDuration(d.duration_ms)) + "</td></tr>";
    }).join("");
    els.ovRecent.querySelectorAll(".recent-row").forEach(function (tr) {
      tr.addEventListener("click", function () { openDetail(tr.dataset.id); });
    });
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
    var all = state.services;
    if (!all.length) {
      if (els.serviceCount) els.serviceCount.textContent = "";
      els.servicesGrid.innerHTML =
        '<tr><td colspan="9" class="empty-hint">还没有配置任何服务，点右上角「新增服务」粘贴一条 YAML 即可热生效</td></tr>';
      return;
    }
    syncFilterChips();

    var kw = (state.serviceFilter || "").trim().toLowerCase();
    var list = all.filter(function (svc) {
      if (state.onlyBehind) {
        var info = syncOf(svc.name);
        if (!info || info.state !== "behind") return false;
      }
      if (state.onlyUnhealthy) {
        var hstate = svc.health && svc.health.state;
        if (hstate !== "degraded") return false;
      }
      return serviceMatches(svc, kw);
    });
    if (els.serviceCount) {
      var bits = [];
      if (kw) bits.push(list.length + " / " + all.length);
      if (state.onlyBehind) bits.push("只看有更新");
      if (state.onlyUnhealthy) bits.push("只看异常");
      els.serviceCount.textContent = bits.join(" · ");
    }

    els.servicesGrid.innerHTML = "";
    if (!list.length) {
      els.servicesGrid.innerHTML = state.onlyBehind
        ? '<tr><td colspan="9" class="empty-hint">所有服务都跟远端一致，没有待发布的提交。再点一次「有更新」可取消筛选。</td></tr>'
        : state.onlyUnhealthy
          ? '<tr><td colspan="9" class="empty-hint">当前没有健康探测异常的服务。再点一次「异常」可取消筛选。</td></tr>'
          : '<tr><td colspan="9" class="empty-hint">没有匹配「' + esc(kw) + '」的服务，换个关键字或清空过滤再看看</td></tr>';
      return;
    }

    // 只有配置里真的写了 group 才分组；否则平铺，不引入空标题
    var hasGroup = all.some(function (svc) { return (svc.group || "").trim(); });
    if (!hasGroup) {
      list.forEach(function (svc) { appendServiceRow(svc); });
      return;
    }
    var order = [];
    var buckets = {};
    list.forEach(function (svc) {
      var g = (svc.group || "").trim() || "未分组";
      if (!buckets[g]) { buckets[g] = []; order.push(g); }
      buckets[g].push(svc);
    });
    order.forEach(function (g) {
      var head = document.createElement("tr");
      head.className = "group-row";
      head.innerHTML = '<td colspan="9">' + esc(g) + " · " + buckets[g].length + " 个服务</td>";
      els.servicesGrid.appendChild(head);
      buckets[g].forEach(function (svc) { appendServiceRow(svc); });
    });
  }

  // 行 + 常驻的配置展开行一起插入，展开时插在自己下面，不打断表格结构
  function appendServiceRow(svc) {
    var tr = serviceRow(svc);
    els.servicesGrid.appendChild(tr);
    if (tr._cfgRow) els.servicesGrid.appendChild(tr._cfgRow);
  }

  function syncFilterChips() {
    if (els.projOnlyBehind) {
      els.projOnlyBehind.classList.toggle("is-on", state.onlyBehind);
      els.projOnlyBehind.setAttribute("aria-pressed", state.onlyBehind ? "true" : "false");
    }
    if (els.projOnlyUnhealthy) {
      els.projOnlyUnhealthy.classList.toggle("is-on", state.onlyUnhealthy);
      els.projOnlyUnhealthy.setAttribute("aria-pressed", state.onlyUnhealthy ? "true" : "false");
    }
  }

  function serviceMatches(svc, kw) {
    if (!kw) return true;
    var hay = [svc.name, svc.group || "", svc.description || ""].join(" ").toLowerCase();
    return hay.indexOf(kw) >= 0;
  }

  // 一行一个服务：字段即列，行尾动作。窄屏由 CSS 隐去次要列。
  function serviceRow(svc) {
    var archived = !!svc.archived;
    var tr = document.createElement("tr");
    tr.className = "svc-row" + ((svc.enabled === false || archived) ? " svc-row--off" : "");
    tr.dataset.svc = svc.name;

    var last = svc.last_deploy;
    // 行内只留「状态 + 多久前」，耗时和中位数放 title，列宽才收得住
    var lastTitle = last
      ? fmtTime(last.finished_at) +
        (last.duration_ms ? " · 耗时 " + fmtDuration(last.duration_ms) : "") +
        (svc.typical_ms ? " · 近 5 次中位 " + fmtDuration(svc.typical_ms) : "")
      : "";
    var lastHtml = last
      ? statusBadge(last.status) +
        ' <span class="muted" title="' + esc(lastTitle) + '">' +
        esc(fmtRelative(last.finished_at)) + "</span>"
      : '<span class="muted">尚未发布</span>';

    var cur = svc.current;
    var curHtml = cur
      ? '<code class="commit" title="' + esc(fmtTime(cur.finished_at)) + ' 上线">' +
        esc(shortCommit(cur.commit)) + "</code>" +
        (cur.mode === "rollback" ? ' <span class="tag-auto">回滚</span>' : "")
      : '<span class="muted">未知</span>';

    var act = svc.active;
    var syncHtml = "";
    var info = syncOf(svc.name);
    if (archived) {
      syncHtml = '<span class="muted">—</span>';
    } else if (act) {
      syncHtml = '<span class="sync-tag sync-tag--running"><i class="st-dot"></i>' +
        (act.status === "queued" ? "排队中" : "发布中") + "</span>";
    } else if (info && info.state === "behind") {
      var n = info.behind;
      syncHtml = '<button type="button" class="sync-tag sync-tag--behind btn-inline"' +
        ' title="远端 ' + esc(shortCommit(info.head)) + "，当前线上 " + esc(shortCommit(info.last_commit)) +
        '；点一下打开发布弹窗">' +
        (n == null ? "有新提交" : "落后 " + esc(n)) + "</button>";
    } else if (info && info.state === "unknown") {
      syncHtml = '<span class="sync-tag sync-tag--unknown" title="' + esc(info.reason || "读不到远端") + '">远端不可读</span>';
    } else if (last && last.status === "failed") {
      syncHtml = '<span class="sync-tag sync-tag--failed" title="最近一次发布失败，点开记录看原因">上次失败</span>';
    } else if (info && info.state === "current") {
      syncHtml = '<span class="sync-tag sync-tag--current">已最新</span>';
    } else if (info && info.state === "first") {
      syncHtml = '<span class="sync-tag sync-tag--unknown" title="还没有成功发布记录">未发布</span>';
    }
    if (!syncHtml) syncHtml = '<span class="muted">—</span>';

    var h = svc.health || {};
    var hLabel = { healthy: "在线", degraded: "异常", unknown: "未知", archived: "归档" }[h.state] || "未知";
    var hTitle = esc(h.state ? (hLabel + " · " + (h.detail || "")) : "未探测") +
      (h.checked_at ? " · " + esc(fmtRelative(h.checked_at)) : "");
    var healthHtml = archived
      ? '<span class="tag-auto tag-archive" title="该条目已归档，不走平台部署与健康探测">归档</span>'
      : '<span class="health-dot health--' + esc(h.state || "unknown") + '" title="' + hTitle +
        '" role="img" aria-label="健康状态：' + hLabel + '"></span>' +
        '<span class="muted">' + esc(hLabel) + "</span>";

    // 「自动」「重构建」这类标记不占列宽，收进类型格子的 title 里
    var tagNotes = [];
    if (svc.webhook && svc.webhook.enabled) {
      tagNotes.push("已开启自动发布" + (svc.webhook.provider ? "（" + svc.webhook.provider + "）" : ""));
    }
    if (svc.weight && svc.weight > 1) {
      tagNotes.push("占 " + svc.weight + " 个并发额度，同一时间只跑一个");
    }
    var typeTitle = tagNotes.join(" · ");

    var squaresHtml = "";
    if (svc.recent && svc.recent.length) {
      squaresHtml = '<div class="recent-squares" aria-label="最近发布结果">' + svc.recent.map(function (r) {
        var t = fmtTime(r.at) + " · " + statusText(r.status) +
          (r.duration_ms ? " · " + fmtDuration(r.duration_ms) : "") +
          (r.commit ? " · " + shortCommit(r.commit) : "");
        return '<i class="sq sq--' + esc(r.status) + '" title="' + esc(t) + '"></i>';
      }).join("") + "</div>";
    }

    var pickHtml = (canDo("operator") && svc.enabled !== false && !archived)
      ? '<input type="checkbox" class="card-pick-box" data-name="' + esc(svc.name) + '"' +
        (state.picked[svc.name] ? " checked" : "") + ' aria-label="选择 ' + esc(svc.name) + ' 用于批量发布">'
      : "";

    var acts = "";
    if (canDo("operator") && !archived) {
      acts += '<button type="button" class="btn btn-primary btn-deploy" data-name="' + esc(svc.name) + '">发布</button>';
    }
    if (canDo("operator")) {
      acts += '<button type="button" class="btn btn-ghost btn-versions" data-name="' + esc(svc.name) + '">版本</button>';
    }
    if (canDo("admin")) {
      acts += '<button type="button" class="btn btn-ghost btn-config" data-name="' + esc(svc.name) + '">配置</button>';
      acts += '<button type="button" class="btn btn-ghost btn-edit" data-name="' + esc(svc.name) + '">编辑</button>';
    }
    if (!acts) acts = '<span class="muted readonly-hint">只读</span>';

    tr.innerHTML =
      '<td class="col-pick">' + pickHtml + "</td>" +
      '<td><span class="svc-name" title="' + esc(svc.name) + '">' + esc(svc.name) + "</span>" +
        '<span class="svc-desc" title="' + esc(svc.description || "") + '">' +
        esc(svc.description || "无描述") + "</span></td>" +
      '<td class="col-type"><span class="svc-type"' +
        (typeTitle ? ' title="' + esc(typeTitle) + '"' : "") + ">" +
        (archived ? '<span class="tag-auto tag-archive">归档</span>' : typeBadge(svc.deploy_type)) +
        "</span></td>" +
      '<td><span class="svc-health">' + healthHtml + "</span></td>" +
      "<td>" + syncHtml + "</td>" +
      '<td class="col-cur">' + curHtml + "</td>" +
      '<td class="col-last">' + lastHtml + "</td>" +
      '<td class="col-squares">' + squaresHtml + "</td>" +
      '<td class="col-act"><span class="svc-acts">' + acts + "</span></td>";

    var cfgRow = document.createElement("tr");
    cfgRow.className = "cfg-row";
    cfgRow.hidden = true;
    cfgRow.innerHTML = '<td colspan="9"><div class="cfg-box"></div></td>';

    var deployBtn = tr.querySelector(".btn-deploy");
    if (deployBtn) deployBtn.addEventListener("click", function () { openReasonModal(svc); });
    var pickBox = tr.querySelector(".card-pick-box");
    if (pickBox) pickBox.addEventListener("change", function () {
      if (pickBox.checked) state.picked[svc.name] = true;
      else delete state.picked[svc.name];
      tr.classList.toggle("svc-row--picked", pickBox.checked);
      renderBulkBar();
    });
    if (state.picked[svc.name]) tr.classList.add("svc-row--picked");
    var syncBtn = tr.querySelector(".sync-tag--behind");
    if (syncBtn && canDo("operator")) syncBtn.addEventListener("click", function () { openReasonModal(svc); });
    var verBtn = tr.querySelector(".btn-versions");
    if (verBtn) verBtn.addEventListener("click", function () { openReleases(svc.name); });
    var cfgBtn = tr.querySelector(".btn-config");
    if (cfgBtn) cfgBtn.addEventListener("click", function () { toggleConfig(tr, svc.name); });
    var editBtn = tr.querySelector(".btn-edit");
    if (editBtn) editBtn.addEventListener("click", function () { openServiceEditor(svc.name); });

    // 行与配置行成对返回：调用处按「行 + 展开行」两行插入
    tr._cfgRow = cfgRow;
    return tr;
  }

  // ---------- 批量发布 ----------
  // 勾选只是收集名单，真正发布按名单逐个 POST，交给后端队列排队；
  // 单个失败不影响其它服务，最后汇总一条结果。
  function pickedNames() {
    return Object.keys(state.picked).filter(function (n) {
      return state.services.some(function (s) { return s.name === n; });
    });
  }

  function renderBulkBar() {
    if (!els.bulkBar) return;
    var names = pickedNames();
    els.bulkBar.hidden = !names.length;
    els.bulkCount.textContent = "已选 " + names.length + " 个";
    // 浮条会压住页面底部，留出等高的空隙，别挡住卡片按钮
    document.body.classList.toggle("has-bulk", names.length > 0);
  }

  async function bulkDeploy() {
    var names = pickedNames();
    if (!names.length) return;
    els.bulkDeploy.disabled = true;
    els.bulkDeploy.textContent = "提交中…";
    var ok = 0, dup = 0, bad = [], badNames = [];
    for (var i = 0; i < names.length; i++) {
      try {
        await apiFetch("POST", "/api/services/" + encodeURIComponent(names[i]) + "/deploy",
          { reason: "批量发布（共 " + names.length + " 个服务）" });
        ok++;
      } catch (e) {
        if (/duplicate|已在发布|正在发布/i.test(e.message)) dup++;
        else { bad.push(names[i] + "：" + e.message); badNames.push(names[i]); }
      }
    }
    els.bulkDeploy.disabled = false;
    els.bulkDeploy.textContent = "逐个发布";
    var msg = "已排入队列 " + ok + " 个";
    if (dup) msg += "，" + dup + " 个正在发布已跳过";
    if (bad.length) msg += "，失败 " + bad.length + " 个（" + bad[0] + "）";
    toast(msg, bad.length ? "error" : "success");
    if (!bad.length || ok) state.picked = {};
    // 只留没提交成功的，方便改完再点一次
    if (badNames.length) {
      state.picked = {};
      badNames.forEach(function (n) { state.picked[n] = true; });
    }
    renderBulkBar();
    await loadServices();
    await loadHistory();
  }

  async function toggleConfig(tr, name) {
    var cfgRow = tr._cfgRow;
    if (!cfgRow) return;
    var box = cfgRow.querySelector(".cfg-box");
    if (!cfgRow.hidden) { cfgRow.hidden = true; return; }
    cfgRow.hidden = false;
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
    renderPreviewMeta(svc);
    loadPreview(svc, def);
  }

  // 弹窗里的固定信息：判成功的标准（健康检查）与参考耗时，省得等的时候心里没底
  function renderPreviewMeta(svc) {
    if (!els.previewMeta) return;
    var hc = svc.healthcheck || {};
    var parts = [];
    if (hc.url) {
      parts.push("健康检查 " + hc.url + "（期望 " + (hc.expect_status || 200) +
        "，超时 " + (hc.timeout_sec || 60) + "s）");
    } else {
      parts.push("未配置健康检查，发布后不会自动回滚");
    }
    if (svc.typical_ms) {
      parts.push("参考耗时 " + fmtDuration(svc.typical_ms) + "（最近 5 次成功发布中位数）");
    }
    els.previewMeta.textContent = parts.join(" · ");
  }
  function closeReasonModal() {
    els.reasonModal.hidden = true;
    state.pendingService = null;
    state.previewSeq = (state.previewSeq || 0) + 1;  // 关掉后晚到的响应不再回填
  }

  // 发布前变更预览：说清「这次要发什么」，失败就说明原因，绝不挡发布
  async function loadPreview(svc, branch) {
    var seq = (state.previewSeq = (state.previewSeq || 0) + 1);
    els.previewList.hidden = true;
    els.previewList.innerHTML = "";
    els.previewFiles.hidden = true;
    els.previewFiles.innerHTML = "";
    els.previewSum.className = "preview-sum muted";
    els.previewSum.textContent = "正在计算本次变更…";
    var data;
    try {
      data = await apiFetch("GET", "/api/services/" + encodeURIComponent(svc.name) +
        "/preview?branch=" + encodeURIComponent(branch));
    } catch (e) {
      if (seq !== state.previewSeq) return;
      els.previewSum.textContent = "变更预览不可用：" + e.message;
      return;
    }
    if (seq !== state.previewSeq) return;

    if (data && data.branch && data.branch !== branch) return;
    if (!data || data.available === false) {
      els.previewSum.textContent = "变更预览不可用：" + ((data && data.reason) || "未知原因");
      return;
    }
    if (data.changed === false) {
      els.previewSum.textContent = "远端与上次发布同一提交（" + shortCommit(data.to_commit) +
        "），这次不会带进新代码";
      return;
    }
    var stat = data.files_changed
      ? "改 " + data.files_changed + " 个文件 (+" + data.insertions + "/-" + data.deletions + ")"
      : "改动统计不可用";
    els.previewSum.className = "preview-sum";
    els.previewSum.textContent = "本次变更：" + data.commit_count +
      (data.commit_count >= 20 ? "+ " : " ") + "个提交 · " + stat;
    if (data.commits && data.commits.length) {
      els.previewList.hidden = false;
      // 弹窗里只铺最近 3 条，多了会撑高弹窗；完整记录发布后在详情抽屉里看
      data.commits.slice(0, 3).forEach(function (c) {
        var li = document.createElement("li");
        li.innerHTML = '<code class="commit">' + esc(c.hash) + "</code> " +
          '<span class="preview-subj">' + esc(c.subject) + "</span>" +
          ' <span class="muted">· ' + esc(c.author) + " · " + esc(c.date) + "</span>";
        els.previewList.appendChild(li);
      });
      if (data.commit_count > 3) {
        var more = document.createElement("li");
        more.className = "preview-more muted";
        more.textContent = "还有 " + (data.commit_count - 3) + " 个提交，发布后在详情里看完整记录";
        els.previewList.appendChild(more);
      }
    }
    // 改了哪些文件：状态字母沿用 git 的 A/M/D/R，路径直接给全路径，方便对着代码看
    if (data.files && data.files.length) {
      var FILE_LABEL = { A: "新增", M: "修改", D: "删除", R: "改名", C: "复制", T: "换类型" };
      els.previewFiles.hidden = false;
      data.files.slice(0, 6).forEach(function (f) {
        var chip = document.createElement("span");
        chip.className = "file-chip file-chip--" + esc(f.status);
        // 深路径只留末尾两段，完整路径放 title，避免一个 chip 占掉半屏
        var full = f.path || "";
        var parts = full.split("/");
        var short = full.length > 46 && parts.length > 2
          ? "…/" + parts.slice(-2).join("/")
          : full;
        chip.title = full;
        chip.innerHTML = "<b>" + esc(FILE_LABEL[f.status] || f.status) + "</b>" + esc(short);
        els.previewFiles.appendChild(chip);
      });
      // 后端最多给 20 条，弹窗里只铺 6 条，其余用一句话带过，避免撑爆变更块
      var shown = data.files.length;
      if (data.files_truncated || data.files_changed > shown) {
        var rest = document.createElement("span");
        rest.className = "file-chip file-chip--more";
        rest.textContent = "共 " + data.files_changed + " 个文件，这里列前 " + Math.min(6, shown) + " 个";
        els.previewFiles.appendChild(rest);
      }
    }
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
      if (res && res.duplicate) {
        toast("同一提交已在队列中，未重复排队：" + res.deploy_id, "info");
      } else if (res && res.queued && (res.ahead || 0) > 0) {
        toast("已入队（第 " + res.position + " 位，前面还有 " + res.ahead + " 个）：" + res.deploy_id, "success");
      } else {
        toast("发布已开始：" + res.deploy_id + " · " + (res.branch || branch), "success");
      }
      // 排队中的任务还没日志，先不展开实时面板，等轮到它时再进
      if (res && (!res.queued || res.duplicate || (res.ahead || 0) === 0)) {
        openActivePanel(res.deploy_id, svc.name);
      }
      loadMeta();
      loadServices();
      loadHistory();
    } catch (e) {
      if (e.status === 429) {
        showReasonError("队列已满：" + e.message + "。等前面几个跑完再提交。");
      } else if (e.status === 409) {
        showReasonError("提交被拒绝：" + e.message);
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

  // ---------- 服务编辑：基本信息 + 发布流水线（节点编排） ----------

  var pipe = {
    name: null, type: "jar", stages: [], open: {}, step: "basic",
    mode: "form", base: {}, generated: false, catalog: null, defaults: null, p1: []
  };
  var pipePreviewSeq = 0;
  var pipePreviewTimer = null;

  async function ensurePipeCatalog() {
    if (pipe.catalog) return true;
    try {
      var data = await apiFetch("GET", "/api/pipeline/catalog");
      pipe.catalog = data.catalog || [];
      pipe.defaults = data.defaults || {};
      pipe.p1 = data.p1 || [];
      return true;
    } catch (e) {
      pipe.catalog = [];
      showServiceError("节点库读取失败，暂时只能走高级 YAML：" + e.message);
      return false;
    }
  }

  function pipeSpec(type) {
    var list = pipe.catalog || [];
    for (var i = 0; i < list.length; i++) if (list[i].type === type) return list[i];
    return null;
  }

  function pipeZone(type) {
    var spec = pipeSpec(type);
    return spec ? spec.zone : "post";
  }

  function pipeNewStage(type) {
    var spec = pipeSpec(type) || { params: [] };
    var params = {};
    (spec.params || []).forEach(function (f) { params[f.key] = f.default || ""; });
    return { type: type, params: params };
  }

  function pipeDefaultStages(type) {
    var list = (pipe.defaults || {})[type] || [];
    return list.map(function (t) { return pipeNewStage(t); });
  }

  function pipeInsert(type) {
    var zone = pipeZone(type);
    var idx = pipe.stages.length;
    function stopAt(zones) {
      return pipe.stages.findIndex(function (s) { return zones.indexOf(pipeZone(s.type)) >= 0; });
    }
    if (zone === "first") idx = 0;
    else if (zone === "pre") idx = stopAt(["build", "deploy", "post", "last"]);
    else if (zone === "build") idx = stopAt(["deploy", "post", "last"]);
    else if (zone === "deploy") idx = stopAt(["post", "last"]);
    else if (zone === "post") idx = stopAt(["last"]);
    if (idx < 0) idx = pipe.stages.length;
    pipe.stages.splice(idx, 0, pipeNewStage(type));
    pipe.generated = false;
  }

  // 基本信息 → 服务对象；base 保留从后端读到的其余字段（install_dir 等）
  function pipeBasic() {
    var out = {};
    var name = els.svcName.value.trim();
    if (name) out.name = name;
    var group = els.svcGroup.value.trim();
    if (group) out.group = group;
    var port = els.svcPort.value.trim();
    if (port) out.port = Number(port);
    var weight = els.svcWeight.value.trim();
    if (weight) out.weight = Number(weight);
    var git = els.svcGit.value.trim();
    if (git) {
      out.git = Object.assign({}, (pipe.base && pipe.base.git) || {}, {
        url: git, branch: els.svcBranch.value.trim() || "main"
      });
    }
    out.deploy_type = pipe.type;
    out.archived = !!els.svcArchived.checked;
    return out;
  }

  function pipeService() {
    var base = {};
    Object.keys(pipe.base || {}).forEach(function (k) {
      if (k !== "stages" && k !== "env" && k !== "effective_stages" && k !== "stages_generated") {
        base[k] = pipe.base[k];
      }
    });
    return Object.assign(base, pipeBasic());
  }

  // 服务名一改，部署节点的 unit / 产物路径 / 站点目录跟着走（只填空值或上一次自动填的值，
  // 用户手工改过的不覆盖）
  function pipeSyncName(name) {
    if (!name) return;
    var prev = pipe.auto || {};
    pipe.stages.forEach(function (s) {
      if (s.type === "deploy.jar") {
        if (!s.params.service_name || s.params.service_name === prev.service_name) {
          s.params.service_name = name;
        }
        if (!s.params.artifact || s.params.artifact === prev.artifact) {
          s.params.artifact = "target/" + name + ".jar";
        }
      } else if (s.type === "deploy.static") {
        if (!s.params.web_root || s.params.web_root === prev.web_root) {
          s.params.web_root = "/var/www/" + name;
        }
      }
    });
    var next = {};
    pipe.stages.forEach(function (s) {
      if (s.type === "deploy.jar") {
        next.service_name = s.params.service_name;
        next.artifact = s.params.artifact;
      } else if (s.type === "deploy.static") {
        next.web_root = s.params.web_root;
      }
    });
    pipe.auto = next;
  }

  function pipeRenderLib() {
    var used = {};
    pipe.stages.forEach(function (s) {
      var spec = pipeSpec(s.type);
      if (!spec || !spec.repeatable) used[s.type] = 1;
    });
    var order = [];
    var groups = {};
    (pipe.catalog || []).forEach(function (spec) {
      if (!groups[spec.cat]) { groups[spec.cat] = []; order.push(spec.cat); }
      groups[spec.cat].push(spec);
    });
    var html = order.map(function (cat) {
      var items = groups[cat].map(function (spec) {
        var isUsed = used[spec.type];
        return '<button type="button" class="lib-item' + (isUsed ? " is-used" : "") +
          '" data-add="' + esc(spec.type) + '"' + (isUsed ? " disabled" : "") + ">" +
          "<span>" + esc(spec.label) + "</span><small>" + esc(spec.type) + "</small></button>";
      }).join("");
      return '<div class="lib-group"><h5>' + esc(cat) + "</h5>" + items + "</div>";
    }).join("");
    if ((pipe.p1 || []).length) {
      html += '<div class="lib-group"><h5>即将支持</h5>' + pipe.p1.map(function (n) {
        return '<button type="button" class="lib-item is-soon" disabled><span>' +
          esc(n.label) + "</span><small>" + esc(n.type) + "</small></button>";
      }).join("") + "</div>";
    }
    els.pipeLib.innerHTML = html || '<p class="empty-hint">节点库为空</p>';
  }

  function pipeSummarize(stage) {
    var spec = pipeSpec(stage.type) || {};
    var parts = [];
    (spec.params || []).forEach(function (f) {
      var v = stage.params[f.key];
      if (v !== undefined && String(v).trim() !== "" && String(v) !== String(f.default || "")) {
        parts.push(f.label + " " + v);
      }
    });
    return parts.join(" · ") || spec.summary || "";
  }

  function pipeRenderSeq() {
    var html = pipe.stages.map(function (stage, i) {
      var spec = pipeSpec(stage.type) || { label: stage.type, params: [] };
      var open = !!pipe.open[i];
      var fields = (spec.params || []).map(function (f) {
        var v = stage.params[f.key];
        if (v === undefined || v === null) v = f.default || "";
        var input;
        if (f.enum && f.enum.length) {
          input = '<select data-i="' + i + '" data-k="' + esc(f.key) + '">' +
            f.enum.map(function (o) {
              var shown = (f.labels && f.labels[o]) || o;
              return '<option value="' + esc(o) + '"' + (o === v ? " selected" : "") + ">" +
                esc(shown) + "</option>";
            }).join("") + "</select>";
        } else {
          input = '<input data-i="' + i + '" data-k="' + esc(f.key) + '" value="' + esc(v) +
            '"' + (f.kind === "int" ? ' inputmode="numeric"' : "") +
            (f.kind === "str" && String(f.default || "").length === 0 ? ' class="mono-input"' : "") +
            ' autocomplete="off" spellcheck="false">';
        }
        return '<div class="field' + (f.wide ? " field-wide" : "") + '">' +
          '<label>' + esc(f.label) + (f.required ? " *" : "") + "</label>" + input +
          (f.help ? '<span class="field-help">' + esc(f.help) + "</span>" : "") + "</div>";
      }).join("");
      return '<div class="node-card">' +
        '<div class="node-head">' +
          '<span class="node-no">' + (i + 1) + "</span>" +
          '<span class="node-name">' + esc(spec.label) + "</span>" +
          '<span class="node-sum">' + esc(pipeSummarize(stage)) + "</span>" +
          '<span class="node-ops">' +
            '<button type="button" class="icon-btn" data-op="toggle" data-i="' + i + '" title="展开参数">' +
              (open ? "−" : "+") + "</button>" +
            '<button type="button" class="icon-btn" data-op="up" data-i="' + i + '" title="上移"' +
              (i === 0 ? " disabled" : "") + ">↑</button>" +
            '<button type="button" class="icon-btn" data-op="down" data-i="' + i + '" title="下移"' +
              (i === pipe.stages.length - 1 ? " disabled" : "") + ">↓</button>" +
            '<button type="button" class="icon-btn" data-op="del" data-i="' + i + '" title="删除">×</button>' +
          "</span>" +
        "</div>" +
        (open ? '<div class="node-params">' + (fields ||
          '<span class="muted">这个节点不需要参数</span>') + "</div>" : "") +
        "</div>";
    }).join("");
    els.pipeSeq.innerHTML = html || '<p class="empty-hint">还没有节点，从左侧节点库添加</p>';
    els.pipeBanner.hidden = !pipe.generated;
    if (pipe.generated) {
      els.pipeBanner.textContent = "默认流水线：按部署形态自动生成，改动节点即成为自定义流程";
    }
  }

  function pipeRenderChecks(problems) {
    var list = problems || [];
    if (!list.length) {
      els.pipeChecks.innerHTML = '<div class="check ok"><span>✓</span><span>顺序与参数校验通过</span></div>';
      return;
    }
    els.pipeChecks.innerHTML = list.map(function (p) {
      var ok = p.level !== "error";
      return '<div class="check ' + (ok ? "warn" : "bad") + '"><span>' + (ok ? "!" : "✗") +
        "</span><span>" + esc(p.message) + "</span></div>";
    }).join("");
  }

  function pipeSyncPreview() {
    var seq = ++pipePreviewSeq;
    var body = { service: pipeService(), stages: pipe.stages };
    apiFetch("POST", "/api/pipeline/preview", body).then(function (res) {
      if (seq !== pipePreviewSeq) return;
      pipe.ok = !!res.ok;
      els.pipeYaml.textContent = res.yaml || "# 修好下面的问题后这里会显示生成的配置";
      pipeRenderChecks(res.problems);
      pipeUpdateButtons();
    }).catch(function (e) {
      if (seq !== pipePreviewSeq) return;
      pipe.ok = false;
      els.pipeChecks.innerHTML = '<div class="check bad"><span>✗</span><span>校验服务不可用：' +
        esc(e.message) + "</span></div>";
      pipeUpdateButtons();
    });
  }

  function pipeSchedulePreview() {
    if (pipePreviewTimer) clearTimeout(pipePreviewTimer);
    pipePreviewTimer = setTimeout(pipeSyncPreview, 180);
  }

  function pipeUpdateButtons() {
    var onPipeline = pipe.step === "pipeline";
    els.servicePrev.hidden = !onPipeline;
    els.serviceNext.hidden = onPipeline;
    els.serviceSave.disabled = onPipeline ? !pipe.ok : false;
    els.serviceSave.title = onPipeline && !pipe.ok ? "流水线还有校验错误" : "";
  }

  function pipeSetStep(step) {
    pipe.step = step;
    els.svcBasic.hidden = step !== "basic";
    els.svcPipeline.hidden = step !== "pipeline";
    els.svcYaml.hidden = true;
    els.serviceAdv.textContent = "高级 YAML";
    pipe.mode = "form";
    Array.prototype.forEach.call(els.svcSteps.querySelectorAll(".svc-step"), function (b) {
      b.classList.toggle("is-on", b.dataset.step === step);
    });
    els.svcSteps.hidden = false;
    pipeUpdateButtons();
    if (step === "pipeline") {
      pipeRenderLib();
      pipeRenderSeq();
      pipeSyncPreview();
    }
  }

  function pipeRenderAll() {
    pipeRenderLib();
    pipeRenderSeq();
    pipeSyncPreview();
  }

  async function openServiceEditor(name) {
    state.editorName = name || null;
    hideServiceError();
    pipe = {
      name: name || null, type: "jar", stages: [], open: {}, step: "basic",
      mode: "form", base: {}, generated: false,
      catalog: pipe.catalog, defaults: pipe.defaults, p1: pipe.p1
    };
    els.serviceDelete.hidden = !name;
    els.serviceTitle.textContent = name ? "编辑服务 · " + name : "新增服务";
    els.serviceSub.textContent = name
      ? "改完节点保存即热生效；改名请先删再建（name 必须与 URL 一致）。"
      : "按节点配置发布流程，系统据此生成配置并写入 services.local.yaml，无需重启进程。";
    els.serviceHint.textContent =
      "env 段不在界面回显、保存时原样保留；新增 systemd 托管的 jar 服务，别忘了把 unit 加进 polkit 白名单，否则发布会在 restart 处失败。";
    els.serviceYaml.value = SERVICE_TEMPLATE;
    els.svcName.value = name || "";
    els.svcGroup.value = "";
    els.svcPort.value = "";
    els.svcWeight.value = "";
    els.svcGit.value = "";
    els.svcBranch.value = "main";
    els.svcArchived.checked = false;
    els.serviceModal.hidden = false;
    els.svcName.focus();
    pipeSetStep("basic");

    var ready = await ensurePipeCatalog();
    if (!ready) return;
    if (!name) {
      pipe.type = "jar";
      pipe.stages = pipeDefaultStages("jar");
      pipe.generated = true;
      pipeSyncName(els.svcName.value.trim());
      pipeMarkType("jar");
      pipeRenderAll();
      return;
    }
    try {
      var cfg = await apiFetch("GET", "/api/services/" + encodeURIComponent(name));
      pipe.base = cfg || {};
      pipe.type = cfg.deploy_type || "jar";
      pipe.generated = !!cfg.stages_generated;
      pipe.stages = (cfg.effective_stages || []).map(function (s) {
        return { type: s.type, params: Object.assign({}, s.params) };
      });
      els.svcName.value = cfg.name || name;
      els.svcGroup.value = cfg.group || "";
      els.svcPort.value = cfg.port === undefined || cfg.port === null ? "" : cfg.port;
      els.svcWeight.value = cfg.weight === undefined || cfg.weight === null ? "" : cfg.weight;
      els.svcGit.value = (cfg.git && cfg.git.url) || "";
      els.svcBranch.value = (cfg.git && cfg.git.branch) || "main";
      els.svcArchived.checked = !!cfg.archived;
      pipeMarkType(pipe.type);
      pipeSetStep("pipeline");
      pipeRenderAll();
    } catch (e) {
      showServiceError("读取配置失败：" + e.message);
    }
  }

  function pipeMarkType(type) {
    Array.prototype.forEach.call(els.svcTypes.querySelectorAll(".svc-type"), function (b) {
      b.classList.toggle("is-on", b.dataset.type === type);
    });
  }

  function closeServiceModal() {
    els.serviceModal.hidden = true;
    state.editorName = null;
  }

  async function saveService() {
    var name = state.editorName;
    hideServiceError();
    var payload;
    if (pipe.mode === "yaml") {
      payload = { yaml: els.serviceYaml.value };
    } else {
      var svc = pipeService();
      if (!svc.name) { showServiceError("服务名不能为空"); return; }
      if (!(svc.git && svc.git.url)) { showServiceError("Git 地址不能为空"); return; }
      if (pipe.step === "pipeline" && !pipe.ok) { showServiceError("流水线还有校验错误，先修好再保存"); return; }
      payload = { service: svc, stages: pipe.stages };
    }
    els.serviceSave.disabled = true;
    var label = els.serviceSave.textContent;
    els.serviceSave.textContent = "保存中…";
    try {
      var res = name
        ? await apiFetch("PUT", "/api/services/" + encodeURIComponent(name), payload)
        : await apiFetch("POST", "/api/services", payload);
      closeServiceModal();
      toast((name ? "已更新 " : "已新增 ") + res.name + "（当前 " + res.services_count + " 个服务）", "success");
      loadMeta();
      loadServices();
    } catch (e) {
      showServiceError(e.message);
    } finally {
      els.serviceSave.textContent = label;
      pipeUpdateButtons();
    }
  }

  async function toggleAdvYaml() {
    if (pipe.mode === "yaml") {
      // 从 YAML 切回表单：交给后端解析，解析不了就把错误留在 YAML 模式里
      els.serviceAdv.disabled = true;
      try {
        var parsed = await apiFetch("POST", "/api/pipeline/parse", { yaml: els.serviceYaml.value });
        pipe.base = parsed.service || {};
        pipe.type = pipe.base.deploy_type || "jar";
        pipe.stages = (parsed.stages || []).map(function (s) {
          return { type: s.type, params: Object.assign({}, s.params) };
        });
        pipe.generated = !(pipe.base.stages && pipe.base.stages.length);
        els.svcName.value = pipe.base.name || "";
        els.svcGroup.value = pipe.base.group || "";
        els.svcPort.value = pipe.base.port === undefined ? "" : pipe.base.port;
        els.svcWeight.value = pipe.base.weight === undefined ? "" : pipe.base.weight;
        els.svcGit.value = (pipe.base.git && pipe.base.git.url) || "";
        els.svcBranch.value = (pipe.base.git && pipe.base.git.branch) || "main";
        els.svcArchived.checked = !!pipe.base.archived;
        pipeMarkType(pipe.type);
        hideServiceError();
        pipeSetStep("pipeline");
        pipeRenderAll();
      } catch (e) {
        showServiceError("YAML 解析失败：" + e.message);
      } finally {
        els.serviceAdv.disabled = false;
      }
      return;
    }
    // 表单 → YAML：用服务端生成的配置文本，避免两边格式不一致
    els.svcBasic.hidden = true;
    els.svcPipeline.hidden = true;
    els.svcYaml.hidden = false;
    els.svcSteps.hidden = true;
    pipe.mode = "yaml";
    els.serviceAdv.textContent = "返回节点配置";
    els.servicePrev.hidden = true;
    els.serviceNext.hidden = true;
    els.serviceSave.disabled = false;
    els.serviceYaml.value = els.pipeYaml.textContent || SERVICE_TEMPLATE;
  }

  async function deleteService() {
    var name = state.editorName;
    if (!name) return;
    var ok = await confirmDialog({
      title: "删除服务配置",
      message: "删除服务 " + name + " 的配置？只删平台里的这条配置，不会卸载服务、不删已发布版本。",
      okText: "删除",
      danger: true
    });
    if (!ok) return;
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
    state.active = { deployId: deployId, serviceName: serviceName, done: false, lines: [] };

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
    var prefilled = 0;
    try {
      var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId) + "/log");
      appendLog(typeof log === "string" ? log : "");
      prefilled = (state.active.lines || []).length;
    } catch (e) { /* 日志可能尚未生成 */ }

    await refreshActiveDetail();

    // 轮询步骤与状态（步骤事件不落 SSE，靠详情接口刷新）
    state.active.pollTimer = setInterval(refreshActiveDetail, 3000);

    // 订阅 SSE（fetch + ReadableStream，便于携带 Authorization 头）；断线会自动重连
    followStream(deployId, prefilled);

    els.activeSection.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  // 平台自检提示：磁盘/内存水位。同一组提示不重复播报，变化时才重绘
  function renderWarnings(list) {
    if (!els.sysBanner) return;
    var sig = (list || []).map(function (w) { return w.level + "|" + w.text; }).join(";");
    if (sig === state.warnSig) return;
    state.warnSig = sig;
    if (!list || !list.length) {
      els.sysBanner.hidden = true;
      els.sysBanner.textContent = "";
      return;
    }
    var level = list.some(function (w) { return w.level === "error"; }) ? "error" : "warn";
    els.sysBanner.className = "sys-banner sys-banner--" + level;
    els.sysBanner.textContent = list.map(function (w) { return w.text; }).join(" · ");
    els.sysBanner.hidden = false;
  }

  // 实时日志断线重连：指数退避（1/2/4/8/8s，最多 5 次），仍连不上就降级为每 3 秒补拉
  async function followStream(deployId, startOffset) {
    var offset = startOffset || 0;
    var attempt = 0;
    while (state.active && state.active.deployId === deployId && !state.active.done) {
      try {
        await streamDeploy(deployId, {
          onLine: appendLog,
          onCommit: function (c) { if (c) appendLog("[commit] " + c); },
          onStep: function () { refreshActiveDetail(true); },
          onDone: function (info) { finishActive(info.status, info.commit, info.error); },
          onFailed: function (info) { finishActive(info.status || "failed", info.commit, info.error); }
        }, offset);
        return;
      } catch (e) {
        if (!state.active || state.active.deployId !== deployId || state.active.done) return;
        attempt += 1;
        if (attempt > 5) {
          startLogPolling(deployId);
          return;
        }
        var wait = Math.min(8000, 1000 * Math.pow(2, attempt - 1));
        appendLog("[stream] 日志流中断（" + e.message + "），" + (wait / 1000) +
                  "s 后第 " + attempt + " 次重连");
        setStreamHint("连接不稳定，正在重连…");
        await sleep(wait);
        // 重连从已渲染的行数继续，避免整段重复
        offset = (state.active.lines || []).length;
      }
    }
  }

  // 降级路径：不推流了，按行号增量补拉，最多延迟 3 秒
  function startLogPolling(deployId) {
    if (!state.active || state.active.done) return;
    if (state.active.logTimer) return;
    setStreamHint("实时日志已断开，改为每 3 秒补拉");
    appendLog("[stream] 重连失败，改为轮询补拉日志（不影响远端执行）");
    state.active.logTimer = setInterval(async function () {
      if (!state.active || state.active.done || state.active.deployId !== deployId) {
        clearInterval(state.active && state.active.logTimer);
        return;
      }
      try {
        var offset = (state.active.lines || []).length;
        var resp = await fetch("/api/deploys/" + encodeURIComponent(deployId) + "/log?offset=" + offset,
                               { headers: authHeaders() });
        if (resp.ok) {
          var text = await resp.text();
          if (text) appendLog(text);
        }
      } catch (e) { /* 下一轮再试 */ }
    }, 3000);
  }

  function setStreamHint(text) {
    if (!els.streamHint) return;
    els.streamHint.textContent = text || "";
    els.streamHint.hidden = !text;
  }

  // 任务结束后用完整日志重刷，避免订阅/回填竞态导致首尾缺行
  async function reloadActiveLog() {
    if (!state.active) return;
    try {
      var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(state.active.deployId) + "/log");
      els.activeLog.textContent = "";
      if (state.active) state.active.lines = [];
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
    if (state.active.logTimer) { clearInterval(state.active.logTimer); state.active.logTimer = null; }
    setStreamHint("");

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
      if (state.active.logTimer) clearInterval(state.active.logTimer);
      state.active = null;
    }
    els.activeSection.hidden = true;
    setStreamHint("");
    if (refresh !== false) { loadMeta(); loadServices(); loadHistory(); }
  }

  // 单行日志着色：阶段行/错误/stderr/阶段标签/普通输出
  function buildLogNode(ln, kw) {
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
    if (kw) highlightNode(div, kw);
    return div;
  }

  // 把命中的关键字包成 <mark>，不动原有着色（只在文本节点里切）
  function highlightNode(node, kw) {
    if (!kw) return;
    var walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT, null);
    var texts = [];
    while (walker.nextNode()) texts.push(walker.currentNode);
    texts.forEach(function (t) {
      var val = t.nodeValue || "";
      var lower = val.toLowerCase();
      var idx = lower.indexOf(kw);
      if (idx < 0) return;
      var frag = document.createDocumentFragment();
      var start = 0;
      while (idx >= 0) {
        if (idx > start) frag.appendChild(document.createTextNode(val.slice(start, idx)));
        var mk = document.createElement("mark");
        mk.textContent = val.slice(idx, idx + kw.length);
        frag.appendChild(mk);
        start = idx + kw.length;
        idx = lower.indexOf(kw, start);
      }
      if (start < val.length) frag.appendChild(document.createTextNode(val.slice(start)));
      t.parentNode.replaceChild(frag, t);
    });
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
    if (!state.active) return;
    if (!state.active.lines) state.active.lines = [];
    var f = logFilterState();
    var frag = document.createDocumentFragment();
    String(text).split("\n").forEach(function (ln) {
      if (ln === "") return;
      state.active.lines.push(ln);
      if (lineVisible(ln, f)) frag.appendChild(buildLogNode(ln, f.kw));
    });
    els.activeLog.appendChild(frag);
    updateLogFilterCount(f);
    autoScroll(els.activeLog);
  }

  // 日志筛选：只看错误 + 关键字（关键字命中会高亮）
  function logFilterState() {
    return {
      kw: (els.logFilter.value || "").trim().toLowerCase(),
      errorsOnly: !!els.logOnlyErrors.checked
    };
  }

  var LOG_ERROR_RE = /^\[error\]|Exception|Traceback|失败|ERROR|FATAL|command failed/i;
  function lineVisible(ln, f) {
    if (f.errorsOnly && !LOG_ERROR_RE.test(ln)) return false;
    if (f.kw && ln.toLowerCase().indexOf(f.kw) < 0) return false;
    return true;
  }

  function updateLogFilterCount(f) {
    var total = (state.active && state.active.lines && state.active.lines.length) || 0;
    if (!f.kw && !f.errorsOnly) {
      els.logFilterCount.textContent = "";
      return;
    }
    // 直接数面板里现存的可见行：流式追加时分批统计会算少
    els.logFilterCount.textContent = "命中 " + els.activeLog.children.length + " / " + total + " 行";
  }

  // 筛选条件变化时按原始行重刷一次（保留全部原始内容，不清空）
  function applyLogFilter() {
    if (!state.active) return;
    var lines = state.active.lines || [];
    var f = logFilterState();
    els.activeLog.innerHTML = "";
    var frag = document.createDocumentFragment();
    lines.forEach(function (ln) {
      if (lineVisible(ln, f)) frag.appendChild(buildLogNode(ln, f.kw));
    });
    els.activeLog.appendChild(frag);
    updateLogFilterCount(f);
    autoScroll(els.activeLog);
  }

  function autoScroll(panel) {
    if (!els.autoscrollToggle.checked) return;
    panel.scrollTop = panel.scrollHeight;
  }

  // SSE 解析（fetch 流式读取，兼容 Authorization 头）
  async function streamDeploy(deployId, handlers, offset) {
    var qs = offset > 0 ? "?offset=" + offset : "";
    var resp = await fetch("/api/deploys/" + encodeURIComponent(deployId) + "/stream" + qs, {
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
    var ok = await confirmDialog({
      title: "取消发布",
      message: "确定取消当前发布 " + state.active.deployId + " 吗？",
      okText: "取消发布",
      danger: true
    });
    if (!ok) return;
    try {
      await apiFetch("POST", "/api/deploys/" + encodeURIComponent(state.active.deployId) + "/cancel");
      toast("取消指令已发送", "success");
    } catch (e) {
      toast("取消失败：" + e.message, "error");
    }
  }

  // ---------- 历史记录 ----------
  // 时间快捷筛选：今天 / 近 7 天。后端存的是 UTC，这里统一按 UTC 边界传，
  // 否则东八区的"今天"会被错算成从前一天 16:00 开始
  function isoLocal(d) {
    return d.toISOString().slice(0, 19) + "Z";
  }

  function historyRange() {
    var r = state.historyRange;
    if (!r) return {};
    var now = new Date();
    var start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
    if (r === "week") start.setDate(start.getDate() - 6);
    return { since: isoLocal(start), until: r === "today" ? undefined : isoLocal(now) };
  }

  async function loadHistory(reset) {
    if (state.historyLoading) return;
    if (reset) state.historyLimit = 20;
    state.historyLoading = true;
    var svc = els.historyFilter.value;
    var status = els.historyStatus.value;
    var keyword = (els.historyQ.value || "").trim();
    var range = historyRange();
    // 多取一条：返回条数超出 limit 说明还有更早的记录，按钮才显示
    var url = "/api/deploys?limit=" + (state.historyLimit + 1) +
      (svc ? "&service=" + encodeURIComponent(svc) : "") +
      (status ? "&status=" + encodeURIComponent(status) : "") +
      (keyword ? "&q=" + encodeURIComponent(keyword) : "") +
      (range.since ? "&since=" + encodeURIComponent(range.since) : "") +
      (range.until ? "&until=" + encodeURIComponent(range.until) : "");
    try {
      var list = (await apiFetch("GET", url)) || [];
      state.historyHasMore = list.length > state.historyLimit;
      // 记下完整列表，总览「最近发布」直接取前 8 条，不再单独请求一次
      state.historyList = list.slice(0, state.historyLimit);
      renderHistory(state.historyList);
      renderRecentRuns();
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
      els.historyBody.innerHTML = '<tr><td colspan="8" class="empty-hint">还没有发布记录，点上面的「发布」试试</td></tr>';
      return;
    }
    els.historyBody.innerHTML = "";

    // 按天分组：同一天的记录放一起，组头给当天条数与成败，翻历史不用逐行看日期
    var today = fmtDate(new Date().toISOString());
    var yest = fmtDate(new Date(Date.now() - 86400000).toISOString());
    var groups = {};
    list.forEach(function (d) {
      var day = fmtDate(d.started_at || d.queued_at);
      if (!groups[day]) groups[day] = { total: 0, ok: 0, bad: 0 };
      groups[day].total += 1;
      if (d.status === "success") groups[day].ok += 1;
      if (d.status === "failed" || d.status === "cancelled") groups[day].bad += 1;
    });

    var lastDay = null;
    list.forEach(function (d) {
      var day = fmtDate(d.started_at || d.queued_at);
      if (day !== lastDay) {
        lastDay = day;
        var g = groups[day];
        var label = day === today ? "今天" : (day === yest ? "昨天" : day);
        var head = document.createElement("tr");
        head.className = "day-row";
        head.innerHTML = '<td colspan="8">' +
          '<span class="day-label">' + esc(label) + "</span>" +
          '<span class="day-stat">' + g.total + " 条" +
          (g.bad ? ' · <b class="day-bad">失败 ' + g.bad + "</b>" : "") +
          (g.ok ? " · 成功 " + g.ok : "") + "</span></td>";
        els.historyBody.appendChild(head);
      }
      var tr = document.createElement("tr");
      tr.className = "history-row";
      // 触发方式说清「谁/什么触发的」：自动发布、手动、回滚
      var triggerText = d.trigger_actor || "";
      if (triggerText.indexOf("webhook:") === 0) {
        triggerText = "自动 · " + triggerText.slice(8);
      }
      if (!triggerText) triggerText = d.trigger || "—";
      var modeTag = d.mode === "rollback" ? ' <span class="tag-auto">回滚</span>' : "";
      tr.innerHTML =
        '<td class="cell-time" data-label="时间" title="' + esc(fmtTime(d.started_at || d.queued_at)) + '">' +
          '<span class="t-clock">' + esc(fmtClock(d.started_at || d.queued_at)) + "</span>" +
        "</td>" +
        '<td class="cell-service" data-label="服务">' + esc(d.service_name) + "</td>" +
        '<td class="col-branch" data-label="分支"><code class="chip">' + esc(d.branch || "—") + "</code></td>" +
        '<td class="col-actor cell-muted" data-label="触发" title="' + esc(d.trigger || "") + '">' +
          esc(triggerText) + modeTag + "</td>" +
        "<td data-label=\"状态\">" + statusBadge(d.status) + "</td>" +
        '<td data-label="Commit"><code class="commit">' + esc(shortCommit(d.commit)) + "</code></td>" +
        '<td class="cell-duration" data-label="耗时" title="' + esc(fmtDuration(d.duration_ms)) + '">' +
          esc(fmtDuration(d.duration_ms)) + "</td>" +
        '<td class="err-cell" data-label="错误" title="' + esc(d.error || "") + '">' +
          '<span class="err-text">' + esc(d.error || "") + "</span>" +
          rowActions(d) +
        "</td>";
      tr.addEventListener("click", function () { openDetail(d.id); });
      // 键盘也能进详情：tab 到行上，回车/空格触发（读屏按 role=button 播报）
      tr.tabIndex = 0;
      tr.setAttribute("role", "button");
      tr.setAttribute("aria-label",
        "查看发布详情：" + d.service_name + " " + (d.branch || "") + " " + (d.status || ""));
      tr.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openDetail(d.id);
        }
      });
      // 行内按钮：重试只给失败行；复制错误给所有有错误摘要的行
      var retryBtn = tr.querySelector(".row-retry");
      if (retryBtn) retryBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        retryDeploy(d, retryBtn);
      });
      var copyBtn = tr.querySelector(".row-copy");
      if (copyBtn) copyBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        copyText(d.error || "", "错误摘要已复制");
      });
      els.historyBody.appendChild(tr);
    });
  }

  // 历史行尾的小按钮：只在需要时出现，不占额外一列（窄屏表格是卡片式，多一列会挤）
  function rowActions(d) {
    var html = "";
    if (d.error) {
      html += '<button type="button" class="row-act row-copy" title="复制错误摘要">复制</button>';
    }
    if (d.status === "failed" && canDo("operator")) {
      html += '<button type="button" class="row-act row-retry" title="同服务同分支同提交再发一次">重试</button>';
    }
    return html ? '<span class="row-acts">' + html + "</span>" : "";
  }

  async function retryDeploy(d, btn) {
    var label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "提交中…";
    try {
      var res = await apiFetch("POST", "/api/services/" + encodeURIComponent(d.service_name) + "/deploy",
        { reason: "重试 " + String(d.id).slice(0, 6), branch: d.branch || undefined });
      if (res.duplicate) {
        toast("同一提交已在队列或刚发布过，没有重复入队", "error");
      } else {
        toast((res.queued ? "重试已排队：" : "重试已提交：") + res.deploy_id, "success");
        loadMeta();
        loadServices();
        loadHistory(true);
        openActivePanel(res.deploy_id, d.service_name);
      }
    } catch (e) {
      toast("重试失败：" + e.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  function copyText(text, okMsg) {
    if (!text) return;
    var done = function () { toast(okMsg || "已复制", "success"); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, function () { fallbackCopy(text, done); });
    } else {
      fallbackCopy(text, done);
    }
  }

  // 内网 http 页面里 navigator.clipboard 可能不可用，回退到临时 textarea
  function fallbackCopy(text, done) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); done(); } catch (e) { toast("复制失败，请手动选中", "error"); }
    document.body.removeChild(ta);
  }

  // ---------- 详情抽屉 ----------
  function closeDetail() {
    els.detailDrawer.hidden = true;
    var back = state.detailReturnFocus;
    state.detailReturnFocus = null;
    if (back && back.focus) { try { back.focus(); } catch (e) { /* 行已被重绘 */ } }
  }

  async function openDetail(deployId) {
    els.detailDrawer.hidden = false;
    state.detailReturnFocus = document.activeElement;
    state.detailId = deployId;
    state.detailLog = "";
    els.detailClose.focus();
    els.detailTitle.textContent = "发布详情";
    els.detailMeta.innerHTML = "加载中…";
    if (els.detailError) {
      els.detailError.textContent = "";
      els.detailError.hidden = true;
    }
    els.tabSteps.innerHTML = "";
    els.tabLog.textContent = "";
    els.detailActions.hidden = true;
    els.detailActions.innerHTML = "";
    try {
      var d = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId));
      els.detailTitle.textContent = "发布 · " + d.service_name;
      els.detailMeta.innerHTML =
        "<span>" + statusBadge(d.status) + "</span>" +
        '<span>ID：<code>' + esc(d.id) + "</code></span>" +
        '<span>分支：<b>' + esc(d.branch || "—") + "</b></span>" +
        '<span>触发：' + esc(d.trigger || "—") + "</span>" +
        (d.trigger_actor ? "<span>操作人：<b>" + esc(d.trigger_actor) + "</b></span>" : "") +
        (d.mode === "rollback" ? '<span class="tag-auto">回滚</span>' : "") +
        '<span>Commit：<code>' + esc(shortCommit(d.commit)) + "</code></span>" +
        '<span>耗时：' + esc(fmtDuration(d.duration_ms)) + "</span>" +
        '<span>开始：' + esc(fmtTime(d.started_at || d.queued_at)) + "</span>" +
        '<span>结束：' + esc(fmtTime(d.finished_at)) + "</span>" +
        (d.artifact ? '<span>产物：<code>' + esc(d.artifact) + "</code></span>" : "");
      if (els.detailError) {
        els.detailError.textContent = d.error ? "错误：" + d.error : "";
        els.detailError.hidden = !d.error;
      }
      renderDetailActions(d);
      renderSteps(els.tabSteps, d.steps || []);
      // 日志
      try {
        var log = await apiFetch("GET", "/api/deploys/" + encodeURIComponent(deployId) + "/log");
        state.detailLog = typeof log === "string" ? log : JSON.stringify(log, null, 2);
        renderLogInto(els.tabLog, state.detailLog);
      } catch (e) {
        state.detailLog = "";
        els.tabLog.textContent = "日志不存在：" + e.message;
      }
    } catch (e) {
      els.detailMeta.innerHTML = "加载失败：" + esc(e.message);
    }
  }

  // ---------- 版本列表 / 手动回滚 ----------
function findService(name) {
    for (var i = 0; i < state.services.length; i++) {
      if (state.services[i].name === name) return state.services[i];
    }
    return null;
  }

  function renderDetailActions(d) {
    var svc = findService(d.service_name);
    var kindOk = svc && ["jar", "static", "docker"].indexOf(svc.deploy_type) >= 0;
    if (!(d.status === "success" && d.artifact && kindOk && canDo("operator"))) return;
    els.detailActions.hidden = false;
    els.detailActions.innerHTML =
      '<button type="button" class="btn btn-small btn-rollback" id="detail-rollback">回滚到此版本</button>' +
      '<span class="muted">产物 ' + esc(d.artifact) + "，回滚不重新构建</span>";
    var btn = document.getElementById("detail-rollback");
    if (btn) btn.addEventListener("click", function () { rollbackTo(d.service_name, d.id); });
  }

  async function openReleases(name) {
    state.releasesService = name;
    els.releasesTitle.textContent = "历史版本 · " + name;
    els.releasesList.innerHTML = '<p class="empty-hint">加载中…</p>';
    els.releasesModal.hidden = false;
    try {
      var data = await apiFetch("GET", "/api/services/" + encodeURIComponent(name) + "/releases");
      if (!data.rollback_supported) {
        els.releasesList.innerHTML =
          '<p class="empty-hint">' + esc(data.deploy_type || "该类型") + " 暂不支持回滚（仅 jar / static / docker）</p>";
        return;
      }
      if (!data.releases || !data.releases.length) {
        els.releasesList.innerHTML =
          '<p class="empty-hint">还没有可回滚的版本（需要至少一次成功发布且保留产物）</p>';
        return;
      }
      els.releasesList.innerHTML = "";
      data.releases.forEach(function (r) {
        var gone = r.available === false;
        var row = document.createElement("div");
        row.className = "release-row" + (gone ? " release-row--gone" : "");
        row.innerHTML =
          '<div class="release-main">' +
            '<code class="commit">' + esc(shortCommit(r.commit)) + "</code>" +
            '<span class="muted">' + esc(fmtTime(r.started_at)) + "</span>" +
            (r.mode === "rollback" ? '<span class="tag-auto">回滚产物</span>' : "") +
            (r.is_current ? '<span class="tag-cur">当前线上</span>' : "") +
            (gone ? '<span class="tag-warn">镜像已清理</span>' : "") +
          "</div>" +
          '<div class="release-side">' +
            '<code class="chip">' + esc(r.artifact) + "</code>" +
            '<button type="button" class="btn btn-ghost btn-small">回滚</button>' +
          "</div>";
        var btn = row.querySelector("button");
        if (r.is_current || gone || !canDo("operator")) btn.disabled = true;
        if (gone) btn.title = "该版本镜像已被轮转清理，无法回滚；请重新发布一次";
        btn.addEventListener("click", function () { rollbackTo(name, r.id); });
        els.releasesList.appendChild(row);
      });
      // 版本很多但镜像已被保留策略轮转清理时，整页按钮都是灰的，得说清楚为什么
      if (!els.releasesList.querySelector("button:not([disabled])")) {
        var hint = document.createElement("p");
        hint.className = "empty-hint";
        hint.textContent = data.releases.length +
          " 个版本都不可回滚（当前线上无需回滚，或镜像已按保留数清理）；重新发布一次即可恢复可回滚状态。";
        els.releasesList.appendChild(hint);
      }
    } catch (e) {
      els.releasesList.innerHTML = '<p class="empty-hint">加载失败：' + esc(e.message) + "</p>";
    }
  }

  async function rollbackTo(name, deployId) {
    var ok = await confirmDialog({
      title: "版本回滚",
      message: "把 " + name + " 回滚到版本 " + deployId + "？会直接还原该版本产物并重启，不重新构建；当前版本会先另存一份。",
      okText: "回滚",
      danger: true
    });
    if (!ok) return;
    try {
      var res = await apiFetch("POST", "/api/services/" + encodeURIComponent(name) + "/rollback",
        { target: deployId, reason: "手动回滚" });
      els.releasesModal.hidden = true;
      els.detailDrawer.hidden = true;
      toast((res.queued ? "回滚已排队：" : "回滚已提交：") + res.deploy_id, "success");
      loadMeta();
      loadServices();
      loadHistory();
      openActivePanel(res.deploy_id, name);
    } catch (e) {
      toast("回滚失败：" + e.message, "error");
    }
  }

  // ---------- 审计 ----------
  var AUDIT_ROLE_LABELS = { admin: "管理员", operator: "开发账户", viewer: "只读" };

  // 历史审计文案里角色写的是原值（admin / operator），渲染时统一换成中文，避免同一页两种叫法。
  function auditDetailText(text) {
    if (!text) return "";
    return String(text).replace(/角色\s*(admin|operator|viewer)/g, function (_, code) {
      return "角色 " + (AUDIT_ROLE_LABELS[code] || code);
    });
  }

  async function openAudit() {
    els.auditDrawer.hidden = false;
    els.auditList.innerHTML = '<p class="empty-hint">加载中…</p>';
    try {
      var rows = (await apiFetch("GET", "/api/audit?limit=50")) || [];
      if (!rows.length) {
        els.auditList.innerHTML = '<p class="empty-hint">还没有审计记录</p>';
        return;
      }
      els.auditList.innerHTML = "";
      rows.forEach(function (a) {
        var div = document.createElement("div");
        div.className = "audit-row";
        div.innerHTML =
          '<div class="audit-head">' +
            '<span class="audit-time">' + esc(fmtTime(a.at)) + "</span>" +
            "<b>" + esc(a.actor || "—") + "</b>" +
            '<span class="chip">' + esc(a.action || "") + "</span>" +
          "</div>" +
          '<div class="audit-detail">' + esc(a.target || "—") +
            (a.detail ? ' <span class="muted">· ' + esc(auditDetailText(a.detail)) + "</span>" : "") + "</div>" +
          (a.ip ? '<div class="audit-ip">' + esc(a.ip) + "</div>" : "");
        els.auditList.appendChild(div);
      });
    } catch (e) {
      els.auditList.innerHTML = '<p class="empty-hint">加载失败：' + esc(e.message) + "</p>";
    }
  }

  // ---------- 通知自检 ----------
  function renderNotifyResult(r) {
    var cls = r.ok ? "ok" : "fail";
    var status = r.status ? "HTTP " + r.status : "未连上";
    return '<div class="release-row notify-row ' + cls + '">' +
      '<span class="release-main"><b>' + esc(r.type) + "</b>" +
        '<span class="muted"> · ' + esc(r.url) + "</span></span>" +
      '<span class="notify-status">' + (r.ok ? "✓ 已送达" : "✗ 失败") +
        ' <span class="muted">' + esc(status) + " · " + esc(r.ms + "ms") + "</span></span>" +
      (r.detail ? '<div class="notify-detail muted">' + esc(r.detail) + "</div>" : "") +
    "</div>";
  }

  async function sendNotifyTest() {
    els.notifyList.innerHTML = '<p class="empty-hint">发送中…</p>';
    try {
      var res = await apiFetch("POST", "/api/notify/test", {});
      var rows = (res && res.results) || [];
      if (!rows.length) {
        els.notifyList.innerHTML = '<p class="empty-hint">还没有配置通知渠道：在服务端 YAML 的 server.notify_channels 里加一条</p>';
        return;
      }
      els.notifyList.innerHTML = rows.map(renderNotifyResult).join("") +
        '<p class="modal-hint">' + res.ok + "/" + res.total + " 条送达</p>";
      toast((res.ok === res.total ? "通知渠道全部正常" : "有渠道失败，见列表"), res.ok !== res.total);
    } catch (e) {
      if (e.status === 404) {
        els.notifyList.innerHTML = '<p class="empty-hint">还没有配置通知渠道：在服务端 YAML 的 server.notify_channels 里加一条，配完点「重新发送」</p>';
        return;
      }
      els.notifyList.innerHTML = '<p class="empty-hint">自检失败：' + esc(e.message) + "</p>";
      toast("通知自检失败：" + e.message, true);
    }
  }

  async function openNotify() {
    els.notifyModal.hidden = false;
    await sendNotifyTest();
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
    els.refreshServices.addEventListener("click", function () { loadServices(); loadSummary(); });

    // Tab 导航切换
    if (els.tabs) {
      els.tabs.addEventListener("click", function (e) {
        var b = e.target.closest(".tab-link");
        if (b) switchTab(b.dataset.tab);
      });
    }
    if (els.refreshReleases) {
      els.refreshReleases.addEventListener("click", function () { state.releasesLoaded = false; loadReleases(); });
    }

    // 概览条：数字即入口，跳转到对应分区并设好筛选
    els.ovBehind.addEventListener("click", function () {
      state.onlyBehind = !state.onlyBehind;
      // 两个只看筛选互斥：同时打开会得到空集，空态文案也会指错方向
      if (state.onlyBehind) state.onlyUnhealthy = false;
      renderOverview();
      switchTab("projects");
      renderServices();
    });
    els.ovUnhealthy.addEventListener("click", function () {
      state.onlyUnhealthy = !state.onlyUnhealthy;
      if (state.onlyUnhealthy) state.onlyBehind = false;
      renderOverview();
      switchTab("projects");
      renderServices();
    });
    els.ovTotal.addEventListener("click", function () {
      state.onlyBehind = false;
      state.onlyUnhealthy = false;
      state.serviceFilter = "";
      els.serviceQ.value = "";
      renderOverview();
      switchTab("projects");
      renderServices();
    });
    els.ovFail.addEventListener("click", function () {
      els.historyStatus.value = "failed";
      switchTab("runs");
      loadHistory(true);
    });
    els.ovQueue.addEventListener("click", function () { loadMeta(); });
    els.ovRefresh.addEventListener("click", function () { loadSummary(); });

    // 总览面板右下角的「查看全部」：跳到对应分区，不改变现有筛选
    if (els.ovAllServices) {
      els.ovAllServices.addEventListener("click", function () { switchTab("projects"); });
    }
    if (els.ovAllRuns) {
      els.ovAllRuns.addEventListener("click", function () { switchTab("runs"); });
    }

    // 服务页工具条上的「有更新 / 异常」：和总览的 KPI 是同一组筛选，互相反映
    if (els.projOnlyBehind) {
      els.projOnlyBehind.addEventListener("click", function () {
        state.onlyBehind = !state.onlyBehind;
        if (state.onlyBehind) state.onlyUnhealthy = false;
        renderServices();
        renderOverview();
      });
    }
    if (els.projOnlyUnhealthy) {
      els.projOnlyUnhealthy.addEventListener("click", function () {
        state.onlyUnhealthy = !state.onlyUnhealthy;
        if (state.onlyUnhealthy) state.onlyBehind = false;
        renderServices();
        renderOverview();
      });
    }

    // 版本与回滚：按服务筛选 + 「只看可回滚 / 只看已清理」两个互斥条件
    if (els.relServiceFilter) {
      els.relServiceFilter.addEventListener("change", function () {
        state.relService = els.relServiceFilter.value || "";
        renderReleases();
      });
    }
    if (els.relOnlyAvailable) {
      els.relOnlyAvailable.addEventListener("click", function () {
        state.relOnlyAvailable = !state.relOnlyAvailable;
        if (state.relOnlyAvailable) state.relOnlyGone = false;
        renderReleases();
      });
    }
    if (els.relOnlyGone) {
      els.relOnlyGone.addEventListener("click", function () {
        state.relOnlyGone = !state.relOnlyGone;
        if (state.relOnlyGone) state.relOnlyAvailable = false;
        renderReleases();
      });
    }
    els.ovRate.addEventListener("click", function () {
      openMetrics();
      if (!state.metrics) loadMetrics().then(function () { if (!els.metricsModal.hidden) openMetrics(); });
    });
    els.metricsClose.addEventListener("click", closeMetrics);
    els.metricsModal.addEventListener("click", function (e) {
      if (e.target === els.metricsModal) closeMetrics();
    });

    // 命令面板：Ctrl/⌘+K 唤起，↑↓ 选择，Enter 执行
    document.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) {
        e.preventDefault();
        if (els.cmdk.hidden) openCmdk(); else closeCmdk();
      }
    });
    els.cmdkInput.addEventListener("input", function () {
      state.cmdIndex = 0;
      renderCmdk(els.cmdkInput.value);
    });
    els.cmdkInput.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { e.preventDefault(); closeCmdk(); return; }
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (!state.cmdItems.length) return;
        state.cmdIndex = (state.cmdIndex + 1) % state.cmdItems.length;
        highlightCmdk();
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        if (!state.cmdItems.length) return;
        state.cmdIndex = (state.cmdIndex - 1 + state.cmdItems.length) % state.cmdItems.length;
        highlightCmdk();
        return;
      }
      if (e.key === "Enter") { e.preventDefault(); runCmdk(); }
    });
    els.cmdk.addEventListener("click", function (e) {
      if (e.target === els.cmdk) closeCmdk();
    });

    // 服务过滤：150ms 去抖，输入时只重绘卡片，不重新拉接口
    var svcTimer = null;
    els.serviceQ.addEventListener("input", function () {
      clearTimeout(svcTimer);
      svcTimer = setTimeout(function () {
        state.serviceFilter = els.serviceQ.value || "";
        renderServices();
      }, 150);
    });
    els.serviceQ.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { els.serviceQ.value = ""; state.serviceFilter = ""; renderServices(); }
    });
    els.addService.addEventListener("click", function () { openServiceEditor(null); });
    els.serviceCancel.addEventListener("click", closeServiceModal);
    els.serviceSave.addEventListener("click", saveService);
    els.serviceDelete.addEventListener("click", deleteService);
    els.serviceAdv.addEventListener("click", toggleAdvYaml);
    els.serviceNext.addEventListener("click", function () { pipeSetStep("pipeline"); });
    els.servicePrev.addEventListener("click", function () { pipeSetStep("basic"); });
    els.svcSteps.addEventListener("click", function (e) {
      var b = e.target.closest(".svc-step");
      if (b && pipe.mode === "form") pipeSetStep(b.dataset.step);
    });
    els.svcTypes.addEventListener("click", function (e) {
      var b = e.target.closest(".svc-type");
      if (!b) return;
      var type = b.dataset.type;
      if (type === pipe.type) return;
      pipe.type = type;
      pipeMarkType(type);
      pipe.stages = pipeDefaultStages(type);
      pipe.generated = true;
      pipeSyncName(els.svcName.value.trim());
      pipe.open = {};
      if (pipe.step === "pipeline") pipeRenderAll();
    });
    els.pipeLib.addEventListener("click", function (e) {
      var b = e.target.closest("[data-add]");
      if (!b || b.disabled) return;
      pipeInsert(b.dataset.add);
      pipeRenderLib();
      pipeRenderSeq();
      pipeSchedulePreview();
    });
    els.pipeSeq.addEventListener("click", function (e) {
      var b = e.target.closest("[data-op]");
      if (!b) return;
      var i = Number(b.dataset.i);
      var op = b.dataset.op;
      if (op === "toggle") pipe.open[i] = !pipe.open[i];
      else if (op === "del") { pipe.stages.splice(i, 1); pipe.generated = false; }
      else if (op === "up" && i > 0) {
        var up = pipe.stages[i - 1]; pipe.stages[i - 1] = pipe.stages[i]; pipe.stages[i] = up;
        pipe.generated = false;
      } else if (op === "down" && i < pipe.stages.length - 1) {
        var dn = pipe.stages[i + 1]; pipe.stages[i + 1] = pipe.stages[i]; pipe.stages[i] = dn;
        pipe.generated = false;
      }
      pipeRenderSeq();
      pipeSchedulePreview();
    });
    function pipeOnParam(e) {
      var el = e.target.closest("[data-k]");
      if (!el) return;
      var i = Number(el.dataset.i);
      if (!pipe.stages[i]) return;
      pipe.stages[i].params[el.dataset.k] = el.value;
      pipe.generated = false;
      pipeSchedulePreview();
      // 收起参数面板时用的摘要要跟着变，但重渲染会丢焦点，所以只更新摘要文本
      var card = el.closest(".node-card");
      if (card) {
        var sum = card.querySelector(".node-sum");
        if (sum) sum.textContent = pipeSummarize(pipe.stages[i]);
      }
    }
    els.pipeSeq.addEventListener("input", pipeOnParam);
    els.pipeSeq.addEventListener("change", pipeOnParam);
    els.svcName.addEventListener("input", function () {
      if (pipe.mode !== "form") return;
      pipeSyncName(els.svcName.value.trim());
      if (pipe.step === "pipeline") {
        pipeRenderSeq();
        pipeSchedulePreview();
      }
    });
    // 基本信息里的名称 / 端口变化也要刷新生成配置（预览里有 name 与端口相关字段）
    ["svc-group", "svc-port", "svc-weight", "svc-git", "svc-branch"].forEach(function (id) {
      var el = els[id] || document.getElementById(id);
      if (!el) return;
      el.addEventListener("input", function () {
        if (pipe.mode === "form" && pipe.step === "pipeline") pipeSchedulePreview();
      });
    });
    els.serviceModal.addEventListener("click", function (e) {
      if (e.target === els.serviceModal) closeServiceModal();
    });
    els.refreshHistory.addEventListener("click", function () { loadHistory(true); });
    els.historyFilter.addEventListener("change", function () { loadHistory(true); });
    els.historyStatus.addEventListener("change", function () { loadHistory(true); });

    // 「仅看失败」chip 和状态下拉是同一个条件，点 chip 时把下拉同步过去
    els.historyFailedChip.addEventListener("click", function () {
      var on = els.historyStatus.value !== "failed";
      els.historyStatus.value = on ? "failed" : "";
      els.historyFailedChip.classList.toggle("is-on", on);
      els.historyFailedChip.setAttribute("aria-pressed", on ? "true" : "false");
      loadHistory(true);
    });
    els.historyStatus.addEventListener("change", function () {
      els.historyFailedChip.classList.toggle("is-on", els.historyStatus.value === "failed");
    });

    // 时间 chip：今天 / 近 7 天，再点一次取消
    function setRange(range, btn) {
      state.historyRange = state.historyRange === range ? "" : range;
      [els.historyToday, els.historyWeek].forEach(function (b) {
        var on = b === btn && state.historyRange === range;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
      loadHistory(true);
    }
    els.historyToday.addEventListener("click", function () { setRange("today", els.historyToday); });
    els.historyWeek.addEventListener("click", function () { setRange("week", els.historyWeek); });
    // 输入框做 300ms 去抖，避免每敲一个字都打一次接口
    var qTimer = null;
    els.historyQ.addEventListener("input", function () {
      clearTimeout(qTimer);
      qTimer = setTimeout(function () { loadHistory(true); }, 300);
    });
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

    // ---------- 登录与账号 ----------
    els.loginForm.addEventListener("submit", function (e) {
      e.preventDefault();
      doLogin();
    });
    els.loginTokenLink.addEventListener("click", function () {
      // 脚本/CI 场景：收起登录卡片，露出令牌框，行为与改造前一致
      hideLogin();
      els.tokenBox.hidden = false;
      els.tokenFields.hidden = false;
      els.tokenInput.focus();
    });
    els.userChip.addEventListener("click", function () {
      var open = els.userDrop.hidden;
      els.userDrop.hidden = !open;
      els.userChip.setAttribute("aria-expanded", open ? "true" : "false");
    });
    document.addEventListener("click", function (e) {
      if (!els.userDrop || els.userDrop.hidden) return;
      if (els.userMenu.contains(e.target)) return;
      els.userDrop.hidden = true;
      els.userChip.setAttribute("aria-expanded", "false");
    });
    els.userLogout.addEventListener("click", doLogout);
    els.userPwd.addEventListener("click", function () {
      els.userDrop.hidden = true;
      openPwdModal();
    });
    els.userAdmin.addEventListener("click", openUsers);
    els.usersClose.addEventListener("click", function () { els.usersModal.hidden = true; });
    els.usersModal.addEventListener("click", function (e) {
      if (e.target === els.usersModal) els.usersModal.hidden = true;
    });
    els.usersAddForm.addEventListener("submit", function (e) {
      e.preventDefault();
      createUser();
    });
    els.usersBody.addEventListener("click", function (e) {
      var btn = e.target.closest ? e.target.closest("button[data-act]") : null;
      if (!btn) return;
      handleUserAction(btn.getAttribute("data-act"), Number(btn.getAttribute("data-id")),
        btn.getAttribute("data-name") || "该账号",
        btn.getAttribute("data-enabled") === "1");
    });
    els.pwdSave.addEventListener("click", savePwd);
    els.pwdCancel.addEventListener("click", function () { els.pwdModal.hidden = true; });
    els.pwdModal.addEventListener("click", function (e) {
      if (e.target === els.pwdModal) els.pwdModal.hidden = true;
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !els.pwdModal.hidden) els.pwdModal.hidden = true;
      else if (e.key === "Escape" && !els.usersModal.hidden) els.usersModal.hidden = true;
      else if (e.key === "Escape" && !els.userDrop.hidden) {
        els.userDrop.hidden = true;
        els.userChip.setAttribute("aria-expanded", "false");
      }
    });

    els.reasonCancel.addEventListener("click", closeReasonModal);
    els.reasonConfirm.addEventListener("click", confirmDeploy);

    els.confirmCancel.addEventListener("click", function () { closeConfirmModal(false); });
    els.confirmOk.addEventListener("click", function () { closeConfirmModal(true); });
    els.confirmModal.addEventListener("click", function (e) {
      if (e.target === els.confirmModal) closeConfirmModal(false);
    });

    // 改分支后重新算预览（去抖 300ms，避免每敲一个字母就发请求）
    var previewTimer = null;
    els.branchInput.addEventListener("input", function () {
      clearTimeout(previewTimer);
      previewTimer = setTimeout(function () {
        var svc = state.pendingService;
        var branch = (els.branchInput.value || "").trim() || (svc && svc.branch) || "main";
        if (svc) loadPreview(svc, branch);
      }, 300);
    });
    els.reasonModal.addEventListener("click", function (e) {
      if (e.target === els.reasonModal) closeReasonModal();
    });

    els.closeActive.addEventListener("click", function () { closeActivePanel(true); });
    els.cancelDeploy.addEventListener("click", cancelActive);

    els.queueChip.addEventListener("click", function (e) {
      e.stopPropagation();
      toggleQueuePanel();
    });
    els.queuePanel.addEventListener("click", function (e) { e.stopPropagation(); });
    document.addEventListener("click", function () {
      if (!els.queuePanel.hidden) els.queuePanel.hidden = true;
    });

    // 日志筛选：输入 250ms 去抖，勾选即时生效
    var logFilterTimer = null;
    els.logFilter.addEventListener("input", function () {
      if (logFilterTimer) clearTimeout(logFilterTimer);
      logFilterTimer = setTimeout(applyLogFilter, 250);
    });
    els.logOnlyErrors.addEventListener("change", applyLogFilter);

    els.detailClose.addEventListener("click", closeDetail);
    els.bulkClear.addEventListener("click", function () {
      state.picked = {};
      renderServices();
      renderBulkBar();
    });
    els.bulkDeploy.addEventListener("click", bulkDeploy);
    els.detailCopyLog.addEventListener("click", function () {
      var lines = (state.detailLog || "").split("\n").filter(function (l) { return l.trim(); });
      if (!lines.length) { toast("这个任务的日志还是空的", "error"); return; }
      var tail = lines.slice(-100).join("\n");
      copyText(tail, "已复制日志最后 " + Math.min(100, lines.length) + " 行");
    });
    els.detailDrawer.addEventListener("click", function (e) {
      if (e.target === els.detailDrawer) closeDetail();
    });
    // Esc 关闭抽屉，焦点回到进来时那一行
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !els.detailDrawer.hidden) closeDetail();
    });
    // 抽屉内 Tab 循环，焦点不跑到背后的页面上
    els.detailDrawer.addEventListener("keydown", function (e) {
      if (e.key !== "Tab") return;
      var nodes = els.detailDrawer.querySelectorAll(
        'button:not([disabled]), [href], input, select, textarea, [tabindex="0"]');
      if (!nodes.length) return;
      var first = nodes[0], last = nodes[nodes.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    });

    els.releasesClose.addEventListener("click", function () { els.releasesModal.hidden = true; });
    els.releasesModal.addEventListener("click", function (e) {
      if (e.target === els.releasesModal) els.releasesModal.hidden = true;
    });

    els.auditOpen.addEventListener("click", openAudit);
    els.notifyOpen.addEventListener("click", openNotify);
    els.notifySend.addEventListener("click", sendNotifyTest);
    els.notifyClose.addEventListener("click", function () { els.notifyModal.hidden = true; });
    els.notifyModal.addEventListener("click", function (e) {
      if (e.target === els.notifyModal) els.notifyModal.hidden = true;
    });
    els.auditClose.addEventListener("click", function () { els.auditDrawer.hidden = true; });
    els.auditDrawer.addEventListener("click", function (e) {
      if (e.target === els.auditDrawer) els.auditDrawer.hidden = true;
    });

    document.querySelectorAll("#detail-drawer .tab").forEach(function (btn) {
      btn.addEventListener("click", function () {
        document.querySelectorAll("#detail-drawer .tab").forEach(function (b) { b.classList.remove("active"); });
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
        els.releasesModal.hidden = true;
        els.auditDrawer.hidden = true;
        els.notifyModal.hidden = true;
        closeConfirmModal(false);
        closeTopbarMenu();
        closeCmdk();
        closeMetrics();
      }
    });
    els.menuToggle.addEventListener("click", function (e) {
      e.stopPropagation();
      var open = els.topbarMore.classList.toggle("open");
      els.menuToggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
    els.topbarMore.addEventListener("click", function (e) { e.stopPropagation(); });
    document.addEventListener("click", closeTopbarMenu);
  }

  function closeTopbarMenu() {
    if (!els.topbarMore.classList.contains("open")) return;
    els.topbarMore.classList.remove("open");
    els.menuToggle.setAttribute("aria-expanded", "false");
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
    // 服务与远端同步都要等接口，先把概览以占位形式铺出来，避免首屏一段空白
    renderOverview();
    await loadMeta();
    await loadServices();
    await loadHistory();
    switchTab("overview");
    // 若后端已有进行中的任务，自动展开实时面板
    if (state.meta && state.meta.current_deploy_id) {
      openActivePanel(state.meta.current_deploy_id, "");
    }
    // 顶部引擎状态每 5 秒刷新，避免停在旧页面时误判忙闲
    setInterval(function () { loadMeta(); }, 5000);
    // 同步状态要问远端，60 秒一轮足够；后端还有一层 60 秒缓存，不会打爆代码平台
    loadSummary();
    setInterval(function () { loadSummary(); }, 60000);
    // 指标变动慢，进页面拉一次即可，不用轮询
    loadMetrics();
  }

  init();
})();


