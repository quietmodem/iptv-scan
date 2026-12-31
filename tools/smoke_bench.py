"""冒烟：扫描清单相关接口在多种异常条件下**必须返回 200 且结构完整**，绝不 500。

覆盖：
  1) 正常态
  2) 明细表被清空（模拟容器未落库）
  3) 源 xlsx 缺失（模拟源文件不可用）→ 应降级到 channel 表
  4) 明细表缺列（模拟旧库）→ 应降级而非报错
  5) debug 接口应带 last_error / source_dir_listing
"""
import os
import sqlite3
import sys
import shutil
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 用临时数据目录隔离，避免污染真实 data/
TMP = tempfile.mkdtemp(prefix="iptv_smoke_")
# 把真实源数据**复制**到临时目录再跑：既能验证 xlsx 导入，又绝不碰用户原文件
REAL_SOURCE = os.path.join(ROOT, "源数据")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(REAL_SOURCE, SRC)
os.environ["IPTV_BASE_DIR"] = os.path.join(TMP, "base")
os.environ["IPTV_SOURCE_DIR"] = SRC
os.environ["IPTV_DATA_DIR"] = os.path.join(TMP, "data")
os.environ["IPTV_OUTPUT_DIR"] = os.path.join(TMP, "out")
os.environ["IPTV_BACKUP_DIR"] = os.path.join(TMP, "bk")
os.environ["IPTV_BASELINE_DIR"] = os.path.join(TMP, "bl")

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH, SOURCE_DIR  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def call(c, path):
    r = c.get(path)
    ok = r.status_code == 200
    try:
        j = r.json()
    except Exception:
        j = None
    return ok, j, r


with TestClient(app) as c:
    print("=== 1) 正常态 ===")
    ok, j, r = call(c, "/api/benchmark-scan")
    check("benchmark-scan 200", ok, str(r.status_code))
    check("items 为列表", isinstance((j or {}).get("items"), list),
          f"total={(j or {}).get('total')}")
    ok2, j2, _ = call(c, "/api/scan-list/stats")
    check("scan-list/stats 200", ok2, f"total={(j2 or {}).get('total')}")
    ok3, j3, _ = call(c, "/api/scan-list/debug")
    check("scan-list/debug 200", ok3, f"db_total={(j3 or {}).get('db_total')}")
    r4 = c.get("/all.m3u")
    n_ext = r4.text.count("#EXTINF")
    check("all.m3u 有频道", r4.status_code == 200 and n_ext > 0, f"EXTINF={n_ext}")
    r5 = c.get("/scan_list.txt")
    check("scan_list.txt 非空", r5.status_code == 200 and len(r5.text) > 100,
          f"len={len(r5.text)}")

    real_xlsx = SOURCE_DIR / "原始扫描数据.xlsx"
    bak = None
    if real_xlsx.exists():
        bak = str(real_xlsx) + ".smokebak"
        shutil.copy2(real_xlsx, bak)

    try:
        print("=== 2) 明细表清空 ===")
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.execute("DELETE FROM scan_list_channel")
        ok, j, r = call(c, "/api/benchmark-scan")
        check("benchmark-scan 仍 200", ok, str(r.status_code))
        check("自动回补后有数据", ((j or {}).get("stats", {}).get("total") or 0) > 0,
              f"total={(j or {}).get('stats', {}).get('total')}")

        print("=== 3) 源 xlsx 缺失 → 降级 channel 表 ===")
        if real_xlsx.exists():
            os.remove(real_xlsx)
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.execute("DELETE FROM scan_list_channel")
        ok, j, r = call(c, "/api/benchmark-scan")
        check("benchmark-scan 仍 200", ok, str(r.status_code))
        src = (j or {}).get("stats", {}).get("source")
        check("降级到 channel 表", src == "channel", f"source={src}")
        ok3, j3, _ = call(c, "/api/scan-list/debug")
        check("debug 暴露 last_error 字段", "last_error" in (j3 or {}),
              str((j3 or {}).get("last_error")))

        print("=== 4) 明细表缺列（模拟旧库）===")
        if bak and os.path.exists(bak):
            shutil.copy2(bak, real_xlsx)
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.execute("DROP TABLE IF EXISTS scan_list_channel")
            conn.execute("""CREATE TABLE scan_list_channel (
                id INTEGER PRIMARY KEY AUTOINCREMENT, seq INTEGER, url TEXT,
                remark_name TEXT, resolution TEXT, in_m3u INTEGER DEFAULT 0)""")
            conn.execute("INSERT INTO scan_list_channel (seq,url,remark_name,"
                         "resolution,in_m3u) VALUES (1,'http://x/1','A','1080P',0)")
        ok, j, r = call(c, "/api/benchmark-scan")
        check("缺列时仍 200", ok, str(r.status_code))
        check("缺列时有数据", ((j or {}).get("stats", {}).get("total") or 0) > 0,
              f"total={(j or {}).get('stats', {}).get('total')}")
        r4 = c.get("/all.m3u")
        check("缺列时 all.m3u 200", r4.status_code == 200,
              f"EXTINF={r4.text.count('#EXTINF')}")
    finally:
        if bak and os.path.exists(bak):
            shutil.copy2(bak, real_xlsx)
            os.remove(bak)
        shutil.rmtree(TMP, ignore_errors=True)

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
sys.exit(1 if FAILS else 0)
