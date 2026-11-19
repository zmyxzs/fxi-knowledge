#!/usr/bin/env bash
# 部署 kg.zmteams.site 到 41fae46，并配好鉴权与 LLM 变量
# 用法：在远端服务器上以部署用户执行  bash deploy-kg-zmteams.sh
set -euo pipefail

REPO="${REPO:-$HOME/fxi-knowledge}"          # 仓库路径，按实际改
BRANCH="${BRANCH:-master}"
SERVICE="${SERVICE:-fxi-kb}"                  # systemd 服务名；不用 systemd 就设 SERVICE=skip
PORT="${PORT:-8766}"
DB="${DB:-$REPO/data/kb/fxi_kb_prod.sqlite3}"

# ── 需要填的三类密钥（只填一次，脚本不会回显）──────────────────────────
: "${FXI_KB_API_KEY:?请先 export FXI_KB_API_KEY=<写作台 Secrets 里同一个值>}"
: "${FXI_KB_LLM_BASE_URL:?请 export FXI_KB_LLM_BASE_URL=https://wd.zmteams.site/v1}"
: "${FXI_KB_LLM_API_KEY:?请 export FXI_KB_LLM_API_KEY=<网关 token>}"
: "${FXI_KB_LLM_MODEL:?请 export FXI_KB_LLM_MODEL=cn:deepseek-v4.1-flash}"

echo "== 1/4 拉取代码 =="
cd "$REPO"
git fetch origin "$BRANCH"
git checkout "$BRANCH"
git reset --hard "origin/$BRANCH"
test "$(git rev-parse --short HEAD)" = "41fae46" || \
  echo "警告：当前 HEAD=$(git rev-parse --short HEAD)，预期 41fae46"

echo "== 2/4 写入环境变量（systemd）=="
if [ "$SERVICE" != "skip" ]; then
  sudo mkdir -p "/etc/systemd/system/${SERVICE}.service.d"
  sudo tee "/etc/systemd/system/${SERVICE}.service.d/99-kb-env.conf" >/dev/null <<EOF
[Service]
Environment=FXI_KB_API_KEY=${FXI_KB_API_KEY}
Environment=FXI_KB_LLM_BASE_URL=${FXI_KB_LLM_BASE_URL}
Environment=FXI_KB_LLM_API_KEY=${FXI_KB_LLM_API_KEY}
Environment=FXI_KB_LLM_MODEL=${FXI_KB_LLM_MODEL}
EOF
  echo "== 3/4 重启服务 =="
  sudo systemctl daemon-reload
  sudo systemctl restart "$SERVICE"
  sudo systemctl --no-pager --lines=8 status "$SERVICE" || true
else
  echo "已跳过 systemd（SERVICE=skip）。请自行以如下环境启动："
  echo "  FXI_KB_API_KEY=*** FXI_KB_LLM_BASE_URL=$FXI_KB_LLM_BASE_URL \\"
  echo "  FXI_KB_LLM_API_KEY=*** FXI_KB_LLM_MODEL=$FXI_KB_LLM_MODEL \\"
  echo "  python scripts/kb_server.py --database $DB --port $PORT"
fi

echo "== 4/4 验收 =="
sleep 3
curl -s "http://127.0.0.1:${PORT}/health" | python3 -m json.tool | tee /tmp/kg-health.json
python3 - <<'PY'
import json, sys
data = json.load(open("/tmp/kg-health.json"))
auth = data.get("auth") or {}
llm = data.get("llm") or {}
print("write_enabled =", auth.get("write_enabled"),
      "| accepted_keys =", auth.get("accepted_keys"),
      "| llm.configured =", llm.get("configured"))
if not auth.get("write_enabled"):
    sys.exit("失败：服务端未接受任何密钥")
if not llm.get("configured"):
    sys.exit("失败：LLM 变量不完整，解析/线网将不可用")
print("OK：鉴权与 LLM 均已就绪")
PY

echo "== 写接口连通性（用刚配置的密钥）=="
curl -s -o /dev/null -w "POST /api/works -> HTTP %{http_code}\n" \
  -X POST "http://127.0.0.1:${PORT}/api/works" \
  -H "X-API-Key: ${FXI_KB_API_KEY}" -H 'Content-Type: application/json' \
  -d '{"title":"deploy-selftest"}'
