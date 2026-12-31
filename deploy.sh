#!/usr/bin/env bash
# ============================================================
# IPTV 扫源工具 · 一键部署脚本（NAS / Linux / macOS 通用）
#
# 用法：
#   首次部署：  bash deploy.sh
#   更新代码：  bash deploy.sh update
#   查看状态：  bash deploy.sh status
#   停止：      bash deploy.sh stop
#   查看日志：  bash deploy.sh logs
#   卸载(保留数据)： bash deploy.sh down
#
# 依赖：Docker + Docker Compose（群晖「容器管理器」、威联通「Container Station」
#      或任意 Linux 均已内置；无需单独安装 Python/ffmpeg）
# ============================================================
set -euo pipefail

cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACTION="${1:-install}"

# 颜色
G="\033[32m"; Y="\033[33m"; R="\033[31m"; B="\033[36m"; N="\033[0m"
info()  { echo -e "${B}[信息]${N} $*"; }
ok()    { echo -e "${G}[成功]${N} $*"; }
warn()  { echo -e "${Y}[警告]${N} $*"; }
err()   { echo -e "${R}[错误]${N} $*"; }

# ---------- 1. 环境检查 ----------
check_env() {
  if ! command -v docker >/dev/null 2>&1; then
    err "未检测到 docker，请先在 NAS 上安装 Docker / 容器管理器。"
    exit 1
  fi
  # docker compose（v2 插件）或 docker-compose（v1）
  if docker compose version >/dev/null 2>&1; then
    DC="docker compose"
  elif command -v docker-compose >/dev/null 2>&1; then
    DC="docker-compose"
  else
    err "未检测到 docker compose，请安装 Docker Compose 插件。"
    exit 1
  fi
  ok "环境检查通过（使用：$DC）"
}

# ---------- 2. 目录准备 ----------
prepare_dirs() {
  for d in runtime/data runtime/source runtime/output runtime/backup runtime/baseline; do
    if [ ! -d "$d" ]; then mkdir -p "$d"; info "创建目录：$d"; fi
  done
  # 源数据缺失时给出明确提示（否则无法导入基准清单）
  if [ ! -f "runtime/source/组播播放列表.m3u" ]; then
    warn "未找到 runtime/source/组播播放列表.m3u —— 这是基准清单，请先放入该文件（模板见 examples/）！"
  fi
}

# ---------- 3. 端口探测 + 占用检查 ----------
detect_port() {
  PORT="$(grep -oE '"[0-9]+:8912"' docker-compose.yml 2>/dev/null | head -1 | grep -oE '^"[0-9]+' | tr -d '"')"
  PORT="${PORT:-8912}"
}

check_port_free() {
  # 端口被占用时给出明确提示（群晖上 8912 一般空闲，但不排除冲突）
  if command -v ss >/dev/null 2>&1; then
    if ss -ltn 2>/dev/null | grep -qE ":${PORT}\b"; then
      warn "端口 ${PORT} 已被占用，容器将启动失败。"
      warn "请修改 docker-compose.yml 左侧端口（如 \"8913:8912\"）后重试。"
      return 1
    fi
  elif command -v netstat >/dev/null 2>&1; then
    if netstat -ltn 2>/dev/null | grep -qE ":${PORT}\b"; then
      warn "端口 ${PORT} 已被占用，容器将启动失败。"
      return 1
    fi
  fi
  return 0
}

# ---------- 3.1 Windows 拷贝导致的 CRLF 自愈 ----------
fix_crlf() {
  # 从 Windows 拷过来的 .sh 若变成 CRLF，bash 会报 "^M: command not found"
  local f
  for f in "$0" docker-compose.yml; do
    if [ -f "$f" ] && grep -qU $'\r' "$f" 2>/dev/null; then
      warn "$f 含 Windows 换行符(CRLF)，自动转换为 LF..."
      if command -v sed >/dev/null 2>&1; then
        sed -i 's/\r$//' "$f" && ok "已修复：$f"
      fi
    fi
  done
}

# ---------- 3.2 部署后自检 ----------
verify() {
  info "等待服务就绪..."
  local i url="http://127.0.0.1:${PORT}/api/version"
  for i in $(seq 1 30); do
    if command -v curl >/dev/null 2>&1; then
      if curl -fs --max-time 3 "$url" >/dev/null 2>&1; then break; fi
    fi
    sleep 2
  done
  echo
  if command -v curl >/dev/null 2>&1; then
    local body
    body="$(curl -fs --max-time 5 "$url" 2>/dev/null || true)"
    if [ -n "$body" ]; then
      ok "服务自检通过，/api/version 返回："
      echo "$body" | head -c 800; echo
      echo
      info "请重点核对 scan_list.total / included / excluded 是否与你预期一致。"
      info "若返回 404 说明镜像是旧的 —— 请执行： $DC pull && $DC up -d"
    else
      warn "未能通过 /api/version 自检，查看日志： $DC logs --tail=100 iptv-scan"
    fi
  fi
}

# ---------- 动作 ----------
do_install() {
  check_env; fix_crlf; prepare_dirs; detect_port; check_port_free || true
  info "拉取镜像并启动（首次需下载镜像，请耐心等待）..."
  $DC pull && $DC up -d
  echo
  ok "部署完成！"
  show_access
  verify
}

do_update() {
  check_env; fix_crlf; detect_port
  info "拉取最新镜像并重启容器..."
  $DC pull && $DC up -d
  ok "更新完成！"
  show_access
  verify
}

do_status() {
  check_env
  $DC ps
  detect_port
  show_access
}

do_stop()  { check_env; $DC stop;  ok "已停止。"; }
do_down()  { check_env; $DC down;  ok "容器已移除（数据目录保留）。"; }
do_logs()  { check_env; $DC logs -f --tail=200; }

show_access() {
  echo
  echo "  ┌──────────────────────────────────────────────┐"
  echo "  │  后台管理：http://<你的NAS_IP>:${PORT}/            "
  echo "  │  订阅地址：http://<你的NAS_IP>:${PORT}/multicast.m3u"
  echo "  └──────────────────────────────────────────────┘"
  echo
  info "提示："
  echo "   · 首次打开后台会自动导入基准清单并生成 multicast.m3u"
  echo "   · 同步回放参数需保证容器能访问「回放地址主机」(catchup_host)"
  echo "   · 扫描前请在「设置」确认：扫描网段、单播前缀、端口、并发数"
}

case "$ACTION" in
  install|"")       do_install ;;
  update)           do_update ;;
  status|ps)        do_status ;;
  stop)             do_stop ;;
  down)             do_down ;;
  logs)             do_logs ;;
  verify|check)     check_env; detect_port; verify ;;
  *)                err "未知动作：$ACTION"; echo "可用：install | update | status | stop | down | logs | verify"; exit 1 ;;
esac
