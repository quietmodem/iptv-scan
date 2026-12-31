"""冒烟：回放参数批量注入 / 清除（一键 + 选择）。

覆盖：
  1) 一键清除全部 → 所有频道 support_catchup=0
  2) 一键注入全部 → 命中回放来源的频道 support_catchup=1（injected>0）
  3) 选择清除（指定 id）→ 仅该频道回放参数被清
  4) 选择注入（指定 id）→ 该频道重新注入成功
"""
import os
import sys
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_catchup_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402
from app.config import DB_PATH  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


with TestClient(app) as c:
    print("=== 1) 一键清除全部 ===")
    r = c.post("/api/catchup/clear", json={})
    check("clear 200", r.status_code == 200, r.text[:160])
    check("cleared > 0", r.json().get("cleared", 0) > 0, str(r.json()))
    with sqlite3.connect(str(DB_PATH)) as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM channel WHERE support_catchup=1").fetchone()[0]
    check("清除后无 support_catchup=1", n == 0, str(n))

    print("=== 2) 一键注入全部 ===")
    r = c.post("/api/catchup/inject", json={})
    check("inject 200", r.status_code == 200, r.text[:160])
    check("injected > 0（命中回放来源）", r.json().get("injected", 0) > 0, str(r.json()))
    with sqlite3.connect(str(DB_PATH)) as conn:
        row = conn.execute(
            "SELECT id FROM channel WHERE support_catchup=1 LIMIT 1").fetchone()
    check("注入后有 support_catchup=1", row is not None, str(row))
    cid = row[0] if row else None

    print("=== 3) 选择清除（指定 id）===")
    r = c.post("/api/catchup/clear", json={"ids": [cid]})
    check("clear(ids) 200", r.status_code == 200, r.text[:160])
    check("cleared == 1", r.json().get("cleared") == 1, str(r.json()))
    with sqlite3.connect(str(DB_PATH)) as conn:
        sup = conn.execute(
            "SELECT support_catchup FROM channel WHERE id=?", (cid,)).fetchone()[0]
    check("该频道已清除", sup == 0, str(sup))

    print("=== 4) 选择注入（指定 id）===")
    r = c.post("/api/catchup/inject", json={"ids": [cid]})
    check("inject(ids) 200", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        sup = conn.execute(
            "SELECT support_catchup FROM channel WHERE id=?", (cid,)).fetchone()[0]
    check("该频道重新注入（support_catchup=1）", sup == 1, str(sup))

    print("=== 5) 筛选：已注入 / 未注入 ===")
    j1 = c.get("/api/channels?m3u_only=1&size=5000&catchup=1").json()
    j0 = c.get("/api/channels?m3u_only=1&size=5000&catchup=0").json()
    jall = c.get("/api/channels?m3u_only=1&size=5000").json()
    check("catchup=1 全为已注入",
          all(it.get("support_catchup") for it in j1.get("items", [])),
          f"total={j1.get('total')}")
    check("catchup=0 全为未注入",
          all(not it.get("support_catchup") for it in j0.get("items", [])),
          f"total={j0.get('total')}")
    check("已注入+未注入 == 全部",
          j1.get("total", 0) + j0.get("total", 0) == jall.get("total", 0),
          f"{j1.get('total')}+{j0.get('total')} vs {jall.get('total')}")

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
