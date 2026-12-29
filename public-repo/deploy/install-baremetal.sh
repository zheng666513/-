#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# B 站音频提取器 - Linux 裸机部署（不用 Docker）
#
# 适用：Ubuntu 22.04/24.04、Debian 12；也适用于大多数装了 apt 的发行版
# 用法：sudo bash deploy/install-baremetal.sh
#
# 做六件事：
#   1) 装 python3 / venv / ffmpeg / curl
#   2) 建一个专用系统用户（不用 root 跑业务进程）
#   3) 建 venv 并装依赖
#   4) 写 systemd 服务并设为开机自启 + 崩溃自动重启
#   5) 等健康检查通过
#   6) 如果 deploy/cloudflared/ 里有隧道凭据，顺手把 cloudflared 也装成服务
#
# 幂等：可以重复执行，相当于"重新部署"。
# ---------------------------------------------------------------------------
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

SERVICE_NAME="bili-audio"
RUN_USER="${RUN_USER:-biliaudio}"
APP_PORT="${PORT:-8000}"
TUNNEL_HOSTNAME="${TUNNEL_HOSTNAME:-api.example.com}"

BLUE='\033[0;34m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
step() { echo -e "\n${BLUE}==> $*${NC}"; }
ok()   { echo -e "${GREEN}    $*${NC}"; }
warn() { echo -e "${YELLOW}    $*${NC}"; }
die()  { echo -e "${RED}    $*${NC}"; exit 1; }

# ---------------------------------------------------------------- 0) 前置检查
[ "$(id -u)" = "0" ] || die "请用 root 运行：sudo bash deploy/install-baremetal.sh"
command -v apt-get >/dev/null 2>&1 || die "本脚本针对 apt 系统；其他发行版请用 Docker 方式"

# ---------------------------------------------------------------- 1) 系统依赖
step "安装系统依赖"
if ! command -v python3 >/dev/null 2>&1 || ! command -v ffmpeg >/dev/null 2>&1; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
        python3 python3-venv python3-pip ffmpeg curl ca-certificates
    ok "依赖安装完成"
else
    ok "python3 / ffmpeg 已存在"
fi

PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 10) else 0)')"
[ "$PY_OK" = "1" ] || die "需要 Python 3.10+，当前：$(python3 -V)"
ok "$(python3 -V) / $(ffmpeg -version | head -1 | cut -d' ' -f1-3)"

# ---------------------------------------------------------------- 2) 运行用户
step "准备运行用户"
if id -u "$RUN_USER" >/dev/null 2>&1; then
    ok "用户 $RUN_USER 已存在"
else
    useradd --system --create-home --shell /usr/sbin/nologin "$RUN_USER"
    ok "已创建系统用户 $RUN_USER"
fi

# ---------------------------------------------------------------- 3) 虚拟环境
step "安装 Python 依赖（venv）"
if [ ! -x "$PROJECT_DIR/.venv/bin/python" ]; then
    python3 -m venv "$PROJECT_DIR/.venv"
fi
"$PROJECT_DIR/.venv/bin/pip" install -q --upgrade pip
"$PROJECT_DIR/.venv/bin/pip" install -q -r requirements.txt
ok "依赖就绪"

# ---------------------------------------------------------------- 4) 目录权限
step "准备数据目录"
mkdir -p downloads cookies logs
chown -R "$RUN_USER":"$RUN_USER" "$PROJECT_DIR"
chmod 700 cookies
ok "downloads / cookies / logs 就绪，属主 $RUN_USER"

# ---------------------------------------------------------------- 5) systemd
step "写入 systemd 服务"
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=BiliBili Audio Extractor (local web tool)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
Environment=NO_BROWSER=1
Environment=HOST=127.0.0.1
Environment=PORT=${APP_PORT}
Environment=PYTHONUNBUFFERED=1
Environment=TZ=Asia/Shanghai
# 海外机器被 B 站 412 拦住时，在这里填国内代理
# Environment=BILI_PROXY=http://user:pass@host:port
ExecStart=${PROJECT_DIR}/.venv/bin/python app.py
Restart=always
RestartSec=5
TimeoutStopSec=20
LimitNOFILE=65535

# 基础加固：系统目录只读，只允许写项目目录
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=${PROJECT_DIR}

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1
systemctl restart "$SERVICE_NAME"
ok "服务 ${SERVICE_NAME} 已启动并设为开机自启"

# ---------------------------------------------------------------- 6) 健康检查
step "等待后端就绪"
for i in $(seq 1 30); do
    sleep 2
    if curl -fsS "http://127.0.0.1:${APP_PORT}/api/health" >/dev/null 2>&1; then
        ok "后端正常：http://127.0.0.1:${APP_PORT}/api/health"
        break
    fi
    if [ "$i" = "30" ]; then
        warn "启动超时，最近日志："
        journalctl -u "$SERVICE_NAME" -n 40 --no-pager || true
        die "启动失败"
    fi
done

# ---------------------------------------------------------------- 7) cloudflared
CF_DIR="$PROJECT_DIR/deploy/cloudflared"
CRED_JSON="$(ls "$CF_DIR"/*.json 2>/dev/null | head -1 || true)"
if [ -z "$CRED_JSON" ]; then
    warn "没有隧道凭据，跳过 cloudflared（外网暂不可用）"
    warn "把电脑上的凭据传过来再重跑：scp ~/.cloudflared/*.json root@<IP>:$CF_DIR/"
else
    step "安装并配置 cloudflared"
    if ! command -v cloudflared >/dev/null 2>&1; then
        curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
        echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
            > /etc/apt/sources.list.d/cloudflared.list
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cloudflared
    fi
    TUNNEL_ID="$(basename "$CRED_JSON" .json)"
    mkdir -p /etc/cloudflared
    cp "$CRED_JSON" "/etc/cloudflared/$(basename "$CRED_JSON")"
    chmod 600 "/etc/cloudflared/$(basename "$CRED_JSON")"
    # 裸机场景用回环地址即可（隧道和后端同机）
    cat > /etc/cloudflared/config.yml <<EOF
tunnel: ${TUNNEL_ID}
credentials-file: /etc/cloudflared/$(basename "$CRED_JSON")
protocol: http2

ingress:
  - hostname: ${TUNNEL_HOSTNAME}
    service: http://127.0.0.1:${APP_PORT}
  - service: http_status:404
EOF
    cloudflared --config /etc/cloudflared/config.yml service install >/dev/null 2>&1 || true
    systemctl enable --now cloudflared >/dev/null 2>&1 || true
    systemctl restart cloudflared
    sleep 5
    ok "隧道服务已启动 -> https://${TUNNEL_HOSTNAME}"
fi

# ---------------------------------------------------------------- 8) 汇总
step "部署完成"
echo -e "${GREEN}本机自检：${NC}$(curl -fsS http://127.0.0.1:${APP_PORT}/api/health | head -c 120)"
echo -e "${GREEN}常用命令：${NC}"
echo "  状态   systemctl status ${SERVICE_NAME}"
echo "  日志   journalctl -u ${SERVICE_NAME} -f"
echo "  重启   systemctl restart ${SERVICE_NAME}"
echo "  更新   git pull && sudo bash deploy/install-baremetal.sh"
echo
echo -e "${YELLOW}第一次用记得验证出口能不能下 B 站：${NC}"
echo "  curl -s http://127.0.0.1:${APP_PORT}/api/diag/net | python3 -m json.tool"
echo "  看 verdict：ok=可用 / blocked=机房 IP 被风控（加 BILI_PROXY 或换国内机器）"
