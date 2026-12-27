#!/usr/bin/env bash
# 远程环境功能自测（在服务器上执行，只读为主，唯一写操作是 FAQ mock 验证码短信）
# 用法：bash selftest.sh [域名]   默认域名 http://www.nohub.site
# 退出码：0 全通过；1 有失败项

set -uo pipefail

BASE="${1:-http://www.nohub.site}"
# 凭据一律从环境变量注入，仓库里不留默认值：
#   HUB_TOKEN        deploy-hub 平台访问令牌（有发布权限，勿入库）
#   LOGS_USER/LOGS_PASS  日志平台 Basic Auth 账号
#   ERP_DEMO_USER/ERP_DEMO_PASSWORD  LiteERP 演示账号
HUB_TOKEN="${HUB_TOKEN:-}"
LOGS_USER="${LOGS_USER:-}"
LOGS_PASS="${LOGS_PASS:-}"

PASS=0
FAIL=0
declare -a FAILED

ok()   { PASS=$((PASS+1)); printf '  \033[32mPASS\033[0m %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); FAILED+=("$1"); printf '  \033[31mFAIL\033[0m %s — %s\n' "$1" "${2:-}"; }
skip() { printf '  \033[33mSKIP\033[0m %s\n' "$1"; }

# check <名称> <期望状态> <curl参数...>
check_code() {
  local name="$1"; local expect="$2"; shift 2
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 15 "$@")
  if [ "$code" = "$expect" ]; then ok "$name ($code)"; else bad "$name" "期望 $expect 实际 $code"; fi
}

# check_json <名称> <jq表达式> <期望值> <curl参数...>
check_json() {
  local name="$1"; local expr="$2"; local expect="$3"; shift 3
  local got
  got=$(curl -s -m 15 "$@" | jq -r "$expr" 2>/dev/null)
  if [ "$got" = "$expect" ]; then ok "$name ($got)"; else bad "$name" "期望 $expect 实际 ${got:-空}"; fi
}

echo "== 自测开始 $(date '+%F %T')  BASE=$BASE =="

echo
echo "[1/12] deploy-hub（发布平台 /hub/）"
check_code "平台首页可访问" 200 "$BASE/hub/"
if [ -n "$HUB_TOKEN" ]; then
check_json "服务清单数量=13" 'length' 13 -H "Authorization: Bearer $HUB_TOKEN" "$BASE/hub/api/services"
check_json "最近一次发布状态" '.[0].status' "success" -H "Authorization: Bearer $HUB_TOKEN" "$BASE/hub/api/deploys?limit=1"
else
skip "未配置 HUB_TOKEN，跳过发布平台接口检查"
fi

echo
echo "[2/12] faq-platform（8082 业务 / 8085 管理）"
check_json "管理端口健康" '.status' "UP" http://127.0.0.1:8085/actuator/health
check_code "运维管理台 /faq/admin/index.html" 200 "$BASE/faq/admin/index.html"
PHONE="13900000001"
SMS=$(curl -s -m 15 -X POST "$BASE/api/v1/console/auth/sms/send" -H 'Content-Type: application/json' -d "{\"phone\":\"$PHONE\",\"scene\":\"LOGIN\"}")
CODE=$(echo "$SMS" | jq -r '.data.devCode // empty')
if [ -z "$CODE" ] && echo "$SMS" | grep -q 'USR1005'; then
  sleep 65
  SMS=$(curl -s -m 15 -X POST "$BASE/api/v1/console/auth/sms/send" -H 'Content-Type: application/json' -d "{\"phone\":\"$PHONE\",\"scene\":\"LOGIN\"}")
  CODE=$(echo "$SMS" | jq -r '.data.devCode // empty')
fi
if [ -n "$CODE" ]; then ok "mock 短信返回 devCode ($PHONE / $CODE)"; else bad "mock 短信返回 devCode" "响应：$SMS"; fi
JAR=$(mktemp)
LOGIN=$(curl -s -m 15 -c "$JAR" -X POST "$BASE/api/v1/console/auth/login" -H 'Content-Type: application/json' -d "{\"phone\":\"$PHONE\",\"smsCode\":\"$CODE\"}")
if [ "$(echo "$LOGIN" | jq -r '.code')" = "OK" ]; then ok "验证码登录成功（会话 Cookie）"; else bad "验证码登录" "响应：$(echo "$LOGIN" | head -c 200)"; fi
check_json "登录态接口 /console/auth/me" '.data.userId | length > 0' "true" -b "$JAR" "$BASE/api/v1/console/auth/me"
rm -f "$JAR"
grep -aq "【开发短信】" /var/log/apps/faq.log && ok "faq.log 含【开发短信】记录" || bad "faq.log 含【开发短信】记录" "日志无 mock 记录"

echo
echo "[3/12] faq-console（控制台前端 /console/）"
check_code "控制台首页 /console/index.html" 200 "$BASE/console/index.html"
ASSET=$(curl -s -m 15 "$BASE/console/index.html" | grep -oE '/console/assets/[^"]+\.js' | head -1)
if [ -n "$ASSET" ]; then check_code "控制台静态资源 $ASSET" 200 "$BASE$ASSET"; else bad "控制台静态资源解析" "首页未解析到 assets"; fi

echo
echo "[4/12] lite-erp（8081 后端 + /erp/ 前端）"
check_code "后端健康 /actuator/health" 200 http://127.0.0.1:8081/actuator/health
ERP_USER=${ERP_DEMO_USER:-}
ERP_PASS=${ERP_DEMO_PASSWORD:-}
if [ -z "$ERP_USER" ] || [ -z "$ERP_PASS" ]; then
  skip "未配置 ERP_DEMO_USER / ERP_DEMO_PASSWORD，跳过登录检查"
  ET=""
else
  ERP=$(curl -s -m 15 -X POST "$BASE/api/auth/login" -H 'Content-Type: application/json' -d "{\"username\":\"$ERP_USER\",\"password\":\"$ERP_PASS\"}")
  ET=$(echo "$ERP" | jq -r '.data.token // empty')
  if [ -n "$ET" ]; then ok "ERP 演示账号登录成功"; else bad "ERP 登录" "响应：$(echo "$ERP" | head -c 200)"; fi
fi
if [ -n "${ET:-}" ]; then
check_json "物料主数据接口可用" '.code' 0 -H "Authorization: Bearer $ET" "$BASE/api/md/materials?page=1&size=5"
check_json "库存查询接口可用" '.code' 0 -H "Authorization: Bearer $ET" "$BASE/api/inv/stocks?page=1&size=5"
fi
check_code "前端首页 /erp/" 200 "$BASE/erp/"

echo
echo "[5/12] liteerp-web（移动端 P0 产物）"
MPAGE=$(curl -s -m 15 "$BASE/erp/")
echo "$MPAGE" | grep -q 'id="app"' && ok "前端骨架渲染" || bad "前端骨架渲染" "index.html 无 #app"
ls /var/www/liteerp-web/assets 2>/dev/null | grep -qi 'mobile' && ok "移动端 chunk 已随包发布" || bad "移动端 chunk 已随包发布" "assets 中无 Mobile* 产物"
check_code "移动端入口 /erp/#/mobile（同一 SPA）" 200 "$BASE/erp/"

echo
echo "[6/12] tcm-clinic（8084 后端 + /tcm/ 前端）"
TCM_USER=${TCM_DEMO_USER:-doctor}
TCM_PASS=${TCM_DEMO_PASSWORD:-123456}
TCM=$(curl -s -m 15 -X POST "$BASE/tcm/api/web/auth/login" -H 'Content-Type: application/json' -d "{\"username\":\"$TCM_USER\",\"password\":\"$TCM_PASS\"}")
TT=$(echo "$TCM" | jq -r '.data.token // empty')
if [ -n "$TT" ]; then ok "TCM 演示账号登录成功（$TCM_USER）"; else bad "TCM 登录" "响应：$(echo "$TCM" | head -c 200)"; fi
check_code "就诊列表未带 token 返回 401" 401 "$BASE/tcm/api/web/visits"
check_code "就诊列表带 token 返回 200" 200 -H "Authorization: Bearer $TT" "$BASE/tcm/api/web/visits"
check_code "前端首页 /tcm/" 200 "$BASE/tcm/"

echo
echo "[7/12] xiushenji-server（8083 后端 /xj/）"
check_json "健康检查 /xj/health" '.status' "UP" "$BASE/xj/health"
check_code "登录接口在线（错误口令应 401）" 401 -X POST "$BASE/xj/api/v1/auth/login" -H 'Content-Type: application/json' -d '{"username":"__selftest__","password":"__bad__"}'

echo
echo "[8/12] xiushenji-h5（/xiushenji/）"
check_code "H5 首页" 200 "$BASE/xiushenji/"
check_code "H5 静态资源目录" 200 "$BASE/xiushenji/index.html"

echo
echo "[9/12] reading-platform（8086 后端 + /reading/ 前端 + /reading/app/ 下载页）"
check_json "读书网后端健康" '.status' "UP" http://127.0.0.1:8086/actuator/health
check_code "读书网前台/后台首页 /reading/" 200 "$BASE/reading/"
RASSET=$(curl -s -m 15 "$BASE/reading/" | grep -oE '/reading/assets/[^"]+\.js' | head -1)
if [ -n "$RASSET" ]; then check_code "读书网前端静态资源 $RASSET" 200 "$BASE$RASSET"; else bad "读书网前端静态资源解析" "首页未解析到 assets"; fi
check_code "读书网下载页 /reading/app/" 200 "$BASE/reading/app/"

echo
echo "[10/12] student-time-manage-server（8087 后端 /smtm/api/）"
check_json "smtm 管理端口健康" '.status' "UP" http://127.0.0.1:8088/actuator/health
check_json "域名反代 ping" '.data.status' "up" "$BASE/smtm/api/v1/ping"
check_json "未鉴权受保护接口返回 1001" '.code' "1001" "$BASE/smtm/api/v1/points/account?studentId=1"

echo
echo "[11/12] 日志平台（/logs/）"
check_code "未授权访问返回 401" 401 "$BASE/logs/"
if [ -n "$LOGS_USER" ] && [ -n "$LOGS_PASS" ]; then
check_code "Basic Auth 后可访问" 200 -u "$LOGS_USER:$LOGS_PASS" "$BASE/logs/"
check_json "日志平台服务列表包含 faq-platform" '[.services[] | select(.name=="faq-platform")] | length' 1 -u "$LOGS_USER:$LOGS_PASS" "$BASE/logs/api/services"
else
skip "未配置 LOGS_USER / LOGS_PASS，跳过日志平台鉴权检查"
fi

echo
echo "[12/12] 端口与进程占用"
for p in 8081 8082 8083 8084 8085 8086 8087 8088 8090 9900; do
  if ss -lnt 2>/dev/null | grep -q ":$p "; then ok "端口 $p 监听中"; else bad "端口 $p 监听中" "未监听"; fi
done

echo
echo "== 结果：通过 $PASS 项，失败 $FAIL 项 =="
if [ "$FAIL" -gt 0 ]; then
  printf '失败项：\n'; printf ' - %s\n' "${FAILED[@]}"
  exit 1
fi
exit 0