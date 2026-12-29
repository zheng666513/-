#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# B 站音频提取器 - 服务器一键部署（Ubuntu 22.04 / 24.04，Debian 12 亦可）
#
# 用法（在项目根目录执行）：
#     bash deploy/deploy.sh
#
# 做四件事：
#   1) 没装 Docker 就装（官方脚本，自带 compose 插件）
#   2) 检查隧道凭据是否齐（cert.pem / config.yml / <隧道ID>.json）
#   3) 建目录、给权限
#   4) docker compose 构建并后台启动，等待健康检查通过
#
# 说明：脚本可重复执行（幂等），改完代码再跑一次就是"重新部署"。
# ---------------------------------------------------------------------------
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

BLUE='\033[0;34m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
step() { echo -e "\n${BLUE}==> $*${NC}"; }
ok()   { echo -e "${GREEN}    $*${NC}"; }
warn() { echo -e "${YELLOW}    $*${NC}"; }
die()  { echo -e "${RED}    $*${NC}"; exit 1; }

# ---------------------------------------------------------------- 1) Docker
step "检查 Docker"
if ! command -v docker >/dev/null 2>&1; then
    warn "未安装 Docker，开始安装（约 1~2 分钟）"
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update -qq
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ca-certificates curl >/dev/null
        curl -fsSL https://get.docker.com | sh
    else
        die "非 apt 系统，请手动安装 Docker 后重跑本脚本"
    fi
    systemctl enable --now docker
    ok "Docker 安装完成"
else
    ok "Docker 已存在：$(docker --version | cut -d, -f1)"
fi

# compose 插件（v2）
if docker compose version >/dev/null 2>&1; then
    ok "compose 插件可用：$(docker compose version --short 2>/dev/null || echo v2)"
elif command -v docker-compose >/dev/null 2>&1; then
    die "检测到旧版 docker-compose，请改用 docker compose（安装 docker-compose-plugin）"
else
    warn "缺少 compose 插件，尝试安装"
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-compose-plugin \
        || die "compose 插件安装失败，请手动安装 docker-compose-plugin"
fi

# ---------------------------------------------------------------- 2) 隧道凭据
step "检查 Cloudflare 隧道凭据"
CF_DIR="$PROJECT_DIR/deploy/cloudflared"
mkdir -p "$CF_DIR"
# 只需要隧道凭据 json（tunnel run 不依赖 cert.pem，那个只管管理类命令）
CRED_JSON="$(ls "$CF_DIR"/*.json 2>/dev/null | head -1 || true)"
TUNNEL_HOSTNAME="${TUNNEL_HOSTNAME:-api.example.com}"

if [ -z "$CRED_JSON" ]; then
    warn "缺少隧道凭据 <隧道ID>.json，本次只启动后端（外网暂不可用）"
    warn "在你自己电脑上执行（Windows 用 Git Bash）："
    warn "  scp ~/.cloudflared/*.json root@<服务器IP>:$CF_DIR/"
    TUNNEL_OK=0
else
    TUNNEL_ID="$(basename "$CRED_JSON" .json)"
    # 关键：config.yml 必须按"容器内视角"重新生成。
    # 直接拷 Windows 上那份是不行的——里面的 service 是 127.0.0.1:8000，
    # 在 compose 网络里回环地址指向隧道容器自己，必然连不到后端。
    cat > "$CF_DIR/config.yml" <<EOF
# 由 deploy.sh 自动生成（容器内路径）
tunnel: $TUNNEL_ID
credentials-file: /etc/cloudflared/$(basename "$CRED_JSON")
protocol: http2

ingress:
  - hostname: $TUNNEL_HOSTNAME
    service: http://app:8000
  - service: http_status:404
EOF
    chmod 644 "$CF_DIR"/*.json "$CF_DIR/config.yml" 2>/dev/null || true
    ok "隧道凭据就绪：$TUNNEL_ID -> $TUNNEL_HOSTNAME -> app:8000"
    TUNNEL_OK=1
fi

# ---------------------------------------------------------------- 3) 目录
step "准备数据目录"
mkdir -p downloads cookies logs
chmod 700 cookies 2>/dev/null || true
ok "downloads / cookies / logs 就绪"

# ---------------------------------------------------------------- 4) 启动
step "构建并启动容器"
if command -v systemctl >/dev/null 2>&1; then
    systemctl enable --now docker >/dev/null 2>&1 || true
fi

if [ "$TUNNEL_OK" = "1" ]; then
    docker compose -f docker-compose.server.yml up -d --build
else
    # 只起后端，避免隧道容器反复重启刷日志
    docker compose -f docker-compose.server.yml up -d --build app
fi

step "等待后端健康检查"
for i in $(seq 1 40); do
    sleep 3
    if docker exec bili-audio curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then
        ok "后端已就绪"
        break
    fi
    if [ "$i" = "40" ]; then
        warn "健康检查超时，最近日志："
        docker logs --tail 40 bili-audio || true
        die "启动失败，请把上面的日志发我"
    fi
done

step "自检结果"
docker exec bili-audio curl -fsS http://127.0.0.1:8000/api/health || true
echo
if [ "$TUNNEL_OK" = "1" ]; then
    echo -e "${GREEN}外网地址：https://api.example.com/api/health${NC}"
else
    echo -e "${YELLOW}当前仅本机可用；补齐隧道凭据后重跑本脚本即可对外。${NC}"
fi
echo -e "${GREEN}常用命令：${NC}"
echo "  看日志   docker logs -f bili-audio"
echo "  看隧道   docker logs -f bili-audio-tunnel"
echo "  重启     docker compose -f docker-compose.server.yml restart"
echo "  更新代码 git pull && bash deploy/deploy.sh"
