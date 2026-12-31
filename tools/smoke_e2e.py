"""端到端冒烟：模拟 Docker 环境 + 全量扫描 + 一键清空风险清除 + 扫描历史删除。

本机无 Docker / ffprobe，这里用「IPTV_* 环境变量 + 中文目录 + 假 ffprobe」的方式
**等价模拟容器运行环境**（与 Dockerfile 的 ENV 一致），验证：
  1) 全量扫描经 /api/scan/run 启动 → 轮询 /api/scan/status → 完成，
     产出 scan_run / scan_item / 报告 JSON / 频道变化
  2) 风险告警：低阈值触发 warn → 「一键清空」后 /api/stats 的 risk_level 恢复 ok
  3) 扫描历史删除：DELETE /api/scan/runs/{id} → 404 + scan_item 级联删除
  4) 基准固化快照复用 render_live_m3u（组播清单快照 EXTINF 条数正确）

退出码：0 = 全部通过；1 = 有失败项。
"""
import os
import sys
import json
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_e2e_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
DATA = os.path.join(TMP, "data")
os.makedirs(DATA, exist_ok=True)

# 模拟 Docker：UTF-8 + 中文目录（与 Dockerfile 的 ENV 一致）
os.environ.update({
    "PYTHONUTF8": "1",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": DATA,
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
    "IPTV_BACKUP_DIR": os.path.join(TMP, "bk"),
    "IPTV_BASELINE_DIR": os.path.join(TMP, "bl"),
})

# 可控扫描：极小网段(6 地址) + 低风险阈值(强制 warn) + 关闭重试(避免 sleep)
with open(os.path.join(DATA, "config.json"), "w", encoding="utf-8") as f:
    json.dump({
        "scan_concurrency": "2", "scan_timeout": "8",
        "unicast_prefix": "http://127.0.0.1/rtp/", "scan_ports": "4056",
        "scan_cidr": "10.0.0.0/29",
        "probe_retries": "0", "probe_retry_delay": "0", "probe_throttle_ms": "0",
        "risk_change_ratio": "0.01", "risk_change_abs": "0",
    }, f, ensure_ascii=False)

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH, OUTPUT_DIR  # noqa: E402
import app.scan.scanner as S  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


# 假 ffprobe：模拟容器内 ffprobe 存在（selftest ok）且能探到频道（probe ok）
class FakeRes:
    def __init__(self, ok=True):
        self.ok = ok
        self.resolution = "1080P"
        self.width, self.height = 1920, 1080
        self.video_codec = "H264"
        self.audio_codec = "AC3"
        self.audio_channels = "5.1"
        self.frame_rate = "25"
        self.error = None if ok else "fake offline"
        self.audio_tracks = []
        self.audio_track_count = 0
        self.attempts, self.retried = 1, False


S.selftest = lambda: {"ok": True, "ffprobe": "/usr/bin/ffprobe",
                      "version": "ffprobe version 6.0 (模拟)", "error": None}
S.probe = lambda url, timeout=8: FakeRes(True)


with TestClient(app) as c:
    print("=== 1) 启动自检（/api/version）===")
    r = c.get("/api/version")
    j = r.json()
    check("version 200", r.status_code == 200, r.text[:120])
    check("build 为最新", j.get("build") == "2026.10.12.13", str(j.get("build")))
    check("扫描清单已初始化", (j.get("scan_list") or {}).get("total", 0) > 0,
          str(j.get("scan_list", {}).get("total")))

    print("=== 2) 全量扫描（经 /api/scan/run 触发）===")
    r = c.post("/api/scan/run?force=1")
    check("scan/run 启动 200", r.status_code == 200, r.text[:160])
    # TestClient 的 BackgroundTask 在请求返回后同步执行，扫描此时应已完成
    st = c.get("/api/scan/status").json()
    last = st.get("last")
    check("扫描已完成（running=False）", st.get("running") is False, str(st.get("running")))
    check("产出报告（last 非空）", bool(last), str(last and list(last.keys())))
    check("扫描 6 个地址", (last or {}).get("scanned") == 6, str((last or {}).get("scanned")))
    check("新增 6 个（均不在基准）", (last or {}).get("new_count") == 6,
          str((last or {}).get("new_count")))
    check("探测健康 ok（模拟 ffprobe）", (last or {}).get("probe_health", {}).get("ok") is True)

    # 报告 JSON 落盘到 输出数据
    out_files = [q.name for q in OUTPUT_DIR.glob("扫描报告_*.json")] if OUTPUT_DIR.exists() else []
    check("报告 JSON 写入 输出数据", len(out_files) > 0, str(out_files))

    # scan_run / scan_item 落库
    with sqlite3.connect(str(DB_PATH)) as conn:
        n_run = conn.execute("SELECT COUNT(*) FROM scan_run").fetchone()[0]
        n_item = conn.execute("SELECT COUNT(*) FROM scan_item").fetchone()[0]
        n_chg = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE change_type='new' AND handled=0"
        ).fetchone()[0]
    check("scan_run 有记录", n_run >= 1, f"run={n_run}")
    check("scan_item 有明细", n_item >= 6, f"item={n_item}")
    check("频道变化=6 条新增", n_chg == 6, f"change_new={n_chg}")

    print("=== 3) 风险告警 → 一键清空 → 风险清除 ===")
    s = c.get("/api/stats").json()
    check("风险告警 = warn", s.get("risk_level") == "warn", str(s.get("risk_level")))
    check("待处理变化 > 0", s.get("pending", 0) > 0, str(s.get("pending")))
    r = c.post("/api/changes/clear")
    check("一键清空 200", r.status_code == 200, r.text[:160])
    s2 = c.get("/api/stats").json()
    check("清空后风险 = ok（告警已同步清除）", s2.get("risk_level") == "ok",
          str(s2.get("risk_level")))
    check("清空后待处理 = 0", s2.get("pending", 0) == 0, str(s2.get("pending")))
    rk = c.get("/api/risk/status").json()
    check("risk/status 同样清除", (rk.get("last_run") or {}).get("risk_level") == "ok",
          str((rk.get("last_run") or {}).get("risk_level")))

    print("=== 4) 扫描历史删除 ===")
    runs = c.get("/api/scan/runs").json().get("items", [])
    check("历史列表非空", len(runs) >= 1, str(len(runs)))
    rid = runs[0]["id"]
    r = c.delete(f"/api/scan/runs/{rid}")
    check("删除 200", r.status_code == 200, r.text[:160])
    r2 = c.get(f"/api/scan/runs/{rid}")
    check("删除后 404", r2.status_code == 404, str(r2.status_code))
    with sqlite3.connect(str(DB_PATH)) as conn:
        n_item_left = conn.execute(
            "SELECT COUNT(*) FROM scan_item WHERE run_id=?", (rid,)).fetchone()[0]
    check("scan_item 级联删除", n_item_left == 0, f"left={n_item_left}")
    r3 = c.delete(f"/api/scan/runs/{rid}")
    check("重复删除返回 404", r3.status_code == 404, str(r3.status_code))

    print("=== 5) 基准固化快照（复用 render_live_m3u）===")
    r = c.post("/api/baseline/freeze")
    j = r.json()
    check("固化 ok", r.status_code == 200 and j.get("ok"), r.text[:160])
    ver = j.get("version")
    # 基准数据目录由 BASE_DIR 派生（与 Dockerfile 的 IPTV_BASE_DIR 一致）
    live_file = os.path.join(TMP, "base", "基准数据", f"baseline_v{ver}", "组播播放列表.m3u")
    ok5 = os.path.exists(live_file)
    n_ext = 0
    if ok5:
        with open(live_file, encoding="utf-8") as f:
            n_ext = f.read().count("#EXTINF")
    with sqlite3.connect(str(DB_PATH)) as conn:
        n_live = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE source='m3u' AND enabled=1").fetchone()[0]
    check("固化快照文件存在", ok5, live_file)
    check("快照 EXTINF = 在用清单条数", ok5 and n_ext == n_live, f"EXTINF={n_ext} live={n_live}")

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
