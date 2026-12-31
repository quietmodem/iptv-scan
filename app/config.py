"""应用配置：路径、常量、默认配置项。

所有路径均可通过环境变量覆盖，便于 Docker 迁移。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

# ---- 根目录（容器内为 /app，本地为项目根） ----
# 本文件位于 <root>/app/config.py
APP_DIR = Path(__file__).resolve().parent
BASE_DIR = Path(os.environ.get("IPTV_BASE_DIR", APP_DIR.parent))

# 源数据（只读输入）
SOURCE_DIR = Path(os.environ.get("IPTV_SOURCE_DIR", BASE_DIR / "源数据"))
# 输出数据（交付产物）
OUTPUT_DIR = Path(os.environ.get("IPTV_OUTPUT_DIR", BASE_DIR / "输出数据"))
# 运行数据（挂载卷，可迁移）
DATA_DIR = Path(os.environ.get("IPTV_DATA_DIR", BASE_DIR / "data"))
# 前端静态文件
STATIC_DIR = Path(os.environ.get("IPTV_STATIC_DIR", BASE_DIR / "static"))

# 源文件名（支持在 config 中覆盖）
XLSX_FILE = "原始扫描数据.xlsx"
M3U_LIVE_FILE = "组播播放列表.m3u"
M3U_CATCHUP_FILE = "catchup.m3u"

DB_PATH = DATA_DIR / "iptv.db"
CONFIG_PATH = DATA_DIR / "config.json"
ALIAS_PATH = DATA_DIR / "别名映射.csv"
# 输出/订阅的组播 m3u（交付产物）
M3U_OUTPUT = OUTPUT_DIR / "multicast.m3u"

# 默认配置项（写入 config 表）
DEFAULT_CONFIG = {
    "tg_bot_token": "",
    "tg_chat_id": "",
    "scan_concurrency": "4",
    "scan_timeout": "8",
    "cron_expr": "0 3 * * *",          # 每日 03:00（定时扫描）
    "cron_enabled": "1",
    # 回放：完整地址直接取自回放来源（不再用 catchup_host 拼装），
    # 这里只保留「来源未声明回放天数时的默认天数」与「回放订阅定时更新」。
    "catchup_days": "7",
    "catchup_cron_expr": "0 4 * * *",   # 每日 04:00（回放订阅定时同步）
    "catchup_cron_enabled": "1",
    "auto_enable_new": "0",             # 扫描新增默认待确认
    "network_mode_note": "组播经 rtp2httpd 转为单播，容器走 bridge 网络",
    # 扫描目标：多个「前缀 + 网段 + 端口」三要素组合（JSON 数组，见 get_scan_targets）。
    # 端口从组合内取，不再全局统一（避免多端口场景）。
    # 例：[{"prefix":"http://192.168.1.254:4022/rtp/","cidr":"239.0.0.0/24","port":"4056"}, ...]
    "scan_targets": "[]",
    # 风险管控阈值：单次扫描相对基准的变动（新增+失效）超过任一阈值即告警
    "risk_change_ratio": "0.15",        # 变动占比阈值（15%）
    "risk_change_abs": "20",            # 变动绝对数量阈值
    # 基准固化
    "keep_baseline_versions": "10",     # 基准版本至少保留个数
    # ffprobe 采样参数：决定能否读到**全部**音轨。
    # probesize 过小（旧值 1MB）会让排在后面的音轨（如 AC3 5.1）根本不被解析出来，
    # 只看到第一条 MP2 → 误判。5MB 为 ffprobe 默认值，可稳妥读到多组音频。
    "probe_probesize": "5000000",       # 采样字节数（5MB）
    "probe_analyzeduration": "3000000", # 分析时长（微秒，3 秒）
    # 探测重试：组播/单播链路偶发抖动会让**实际在线**的频道被判成离线，
    # 多探几次就正常。只对**失败**的地址重试，一旦成功立即返回。
    "probe_retries": "2",               # 失败后额外重试次数（0=不重试）
    "probe_retry_delay": "1.5",         # 重试退避基数（秒，逐次 ×N + 抖动）
    "probe_throttle_ms": "0",           # 并发启动错峰上限（毫秒，0=关闭）
    # 多音轨保护：库里已记录 ≥2 条音轨，而本次只探到 1 条时，
    # 1=保留库中记录（大概率是本次采样漏轨，避免把 AC3 5.1 降级成 MP2 2.0）；
    # 0=一律以本次探测结果为准
    "keep_multi_audio_track": "1",
}

# 扫描目标默认值（兼容旧配置，前缀 + 网段 + 端口 三要素）
# 公开版不预置任何人的内网地址/组播网段：首次使用在后台「设置」里填自己的扫描目标。
DEFAULT_SCAN_TARGETS = []


def get_scan_targets(cfg: dict | None = None) -> list[dict]:
    """解析扫描目标列表（前缀 + 网段 + 端口 三要素一一对应）。

    优先读 `scan_targets`（JSON 数组）；为空时回退到旧配置
    `unicast_prefix` + `scan_cidr` + `scan_ports` 生成等价组合，保证平滑升级。
    返回 [{"prefix":..., "cidr":..., "port":...}, ...]。
    端口缺省时回退到旧 `scan_ports`（默认 4056）。
    """
    cfg = cfg or load_config()
    legacy_port = str(cfg.get("scan_ports") or "4056").strip() or "4056"
    raw = cfg.get("scan_targets")
    targets: list[dict] = []
    if raw:
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = []
        else:
            parsed = raw
        if isinstance(parsed, list):
            for t in parsed:
                if not isinstance(t, dict):
                    continue
                prefix = str(t.get("prefix") or "").strip()
                cidr = str(t.get("cidr") or "").strip()
                if prefix and cidr:
                    port = str(t.get("port") or "").strip() or legacy_port
                    targets.append({"prefix": prefix, "cidr": cidr, "port": port})
    if targets:
        return targets
    # 旧配置回退：unicast_prefix + scan_cidr
    prefix = (cfg.get("unicast_prefix") or "").strip()
    cidr_str = cfg.get("scan_cidr") or ""
    cidrs = [c.strip() for c in cidr_str.split(",") if c.strip()]
    if not cidrs or not prefix:
        return [dict(t) for t in DEFAULT_SCAN_TARGETS]
    return [{"prefix": prefix, "cidr": c, "port": legacy_port} for c in cidrs]

# 输出 m3u 文件名（用于 /m3u 下载头等）
M3U_OUTPUT_NAME = M3U_OUTPUT.name


def ensure_dirs() -> None:
    for d in (SOURCE_DIR, OUTPUT_DIR, DATA_DIR, STATIC_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    """合并 DEFAULT_CONFIG 与 config.json。"""
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
