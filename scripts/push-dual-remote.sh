#!/usr/bin/env bash
# deploy-hub 双仓推送：origin(GitHub) + gitee(Gitee)。
# 不内置任何 token；凭据走本机 git credential helper / SSH key，或推送时交互输入。
#
# 用法：
#   bash scripts/push-dual-remote.sh                # 推送当前分支到 GitHub 与 Gitee
#   bash scripts/push-dual-remote.sh main           # 指定分支
#
# 前置：
#   1. 已在 GitHub 建好空仓 smallanorak/deploy-hub，在 Gitee 建好空仓 cxb-work/deploy-hub。
#   2. origin 指向 GitHub；脚本会自动补 gitee remote（若不存在）。
#   3. 服务器上已有 github/gitee 登录态时，优先直接在服务器执行本脚本，免本地 token。
set -euo pipefail

BRANCH="${1:-$(git rev-parse --abbrev-ref HEAD)}"
GH_URL="https://github.com/smallanorak/deploy-hub.git"
GITEE_URL="https://gitee.com/cxb-work/deploy-hub.git"

cd "$(dirname "$0")/.."

# 确保 origin 指向 GitHub
if ! git remote get-url origin >/dev/null 2>&1; then
  git remote add origin "$GH_URL"
elif [ "$(git remote get-url origin)" != "$GH_URL" ]; then
  echo "[warn] origin 不是 $GH_URL，当前为 $(git remote get-url origin)"
fi

# 补 gitee remote
if ! git remote get-url gitee >/dev/null 2>&1; then
  git remote add gitee "$GITEE_URL"
fi

echo "==> 推送到 GitHub (origin/$BRANCH)"
git push -u origin "$BRANCH"

echo "==> 推送到 Gitee (gitee/$BRANCH)"
git push -u gitee "$BRANCH"

echo "==> 双仓推送完成"
