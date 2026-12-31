"""冒烟：回放模块重构（来源管理 + 统一频道库 + 优先级注入 + 按频道选注入）。

覆盖：
  1) 启动自动登记默认本地「回放来源」来源，kind=file
  2) 统一回放库 / 有回放参数的频道列表非空
  3) 新增第二个本地来源（绝对回放地址），同步入库
  4) 优先级重排：高优先级来源排前，默认注入取第一个
  5) 按频道手动选择回放来源（entry_id）注入
  6) 配置 scan_targets（前缀+网段）回退 + 保存往返
"""
import os
import sys
import json
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_cap2_")
SRC = os.path.join(TMP, "源数据")
shutil.copytree(os.path.join(ROOT, "源数据"), SRC)
DATA = os.path.join(TMP, "data")
os.makedirs(DATA, exist_ok=True)
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": SRC,
    "IPTV_DATA_DIR": DATA,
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


# 第二个回放来源（绝对回放地址，验证「直接取完整地址」）
SRC2_M3U = """#EXTM3U
#EXTINF:-1 tvg-id="CCTV1" tvg-name="CCTV-1 综合" group-title="央视" catchup="append" catchup-days="3" catchup-source="http://cdn.example.com/cctv1.m3u8?playseek=${(b)yyyyMMddHHmmss}-${(e)yyyyMMddHHmmss}",CCTV-1 综合
http://cdn.example.com/cctv1.m3u8
"""
SRC2_PATH = os.path.join(TMP, "订阅2.m3u")
with open(SRC2_PATH, "w", encoding="utf-8") as f:
    f.write(SRC2_M3U)

with TestClient(app) as c:
    print("=== 1) 默认来源登记 ===")
    r = c.get("/api/catchup/sources")
    items = r.json().get("items", [])
    check("默认来源 ≥1", len(items) >= 1, str(len(items)))
    check("默认来源为本地文件", any(s.get("kind") == "file" for s in items),
          json.dumps(items, ensure_ascii=False)[:200])

    print("=== 2) 统一回放库 / 有回放参数频道 ===")
    inj = c.get("/api/catchup/injectable").json().get("items", [])
    check("有回放参数的频道 > 0", len(inj) > 0, str(len(inj)))
    cctv1 = next((x for x in inj if (x.get("tvg_id") or "") == "CCTV1"), None)
    check("CCTV1 在回放频道列表", cctv1 is not None, str(cctv1 and cctv1["channel_id"]))

    print("=== 3) 新增第二个来源并同步 ===")
    r = c.post("/api/catchup/sources",
               json={"name": "订阅2", "kind": "file", "path": SRC2_PATH})
    check("新增来源 200", r.status_code == 200, r.text[:200])
    src2 = r.json().get("source") or {}
    check("来源2 同步 1 个频道", src2.get("entry_count") == 1,
          str(src2.get("entry_count")))
    check("来源2 同步状态=成功", (src2.get("last_status") or "") == "同步成功",
          str(src2.get("last_status")))
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        ent = conn.execute(
            "SELECT catchup_source FROM catchup_entry ce "
            "JOIN catchup_source cs ON cs.id=ce.source_id "
            "WHERE cs.name='订阅2'").fetchone()
    check("来源2 回放地址为完整绝对 URL",
          ent and ent["catchup_source"].startswith("http://cdn.example.com/"),
          str(dict(ent) if ent else None))

    print("=== 4) 优先级重排：订阅2 排前 → 默认注入取订阅2 ===")
    src1 = next((s for s in items if s.get("name") != "订阅2"), None)
    src2_id = src2.get("id")
    src1_id = src1.get("id")
    r = c.post("/api/catchup/sources/reorder", json={"ids": [src2_id, src1_id]})
    check("重排 200", r.status_code == 200, r.text[:120])
    inj = c.get("/api/catchup/injectable").json().get("items", [])
    cctv1 = next((x for x in inj if (x.get("tvg_id") or "") == "CCTV1"), None)
    check("CCTV1 默认来源=订阅2", cctv1 and cctv1["options"][0]["source_name"] == "订阅2",
          str(cctv1 and cctv1["options"][0]["source_name"]))

    print("=== 5) 按频道手动选择回放来源 ===")
    cid = cctv1["channel_id"]
    opt2 = cctv1["options"][0]  # 订阅2
    r = c.post(f"/api/catchup/channel/{cid}/inject",
               json={"entry_id": opt2["entry_id"]})
    check("手动选择注入 200", r.status_code == 200, r.text[:120])
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.row_factory = sqlite3.Row
        ch = conn.execute(
            "SELECT support_catchup, catchup_source, catchup_entry_id "
            "FROM channel WHERE id=?", (cid,)).fetchone()
    check("频道注入 = 订阅2 回放地址",
          ch and ch["catchup_source"].startswith("http://cdn.example.com/"),
          str(dict(ch) if ch else None))
    check("频道记录 catchup_entry_id",
          ch and ch["catchup_entry_id"] == opt2["entry_id"],
          str(ch["catchup_entry_id"] if ch else None))

    print("=== 6) 配置 scan_targets 往返 ===")
    cfg = c.get("/api/config").json()
    st = json.loads(cfg.get("scan_targets") or "[]")
    check("scan_targets 返回非空组合", isinstance(st, list) and len(st) >= 1,
          json.dumps(st, ensure_ascii=False)[:200])
    check("每条组合含 prefix+cidr",
          all("prefix" in t and "cidr" in t for t in st),
          json.dumps(st, ensure_ascii=False)[:200])
    new_st = json.dumps([{"prefix": "http://p1/", "cidr": "10.1.0.0/30"},
                         {"prefix": "http://p2/", "cidr": "10.2.0.0/30"}],
                        ensure_ascii=False)
    r = c.put("/api/config", json={"scan_targets": new_st})
    check("保存 scan_targets 200", r.status_code == 200, r.text[:120])
    cfg2 = c.get("/api/config").json()
    st2 = json.loads(cfg2.get("scan_targets") or "[]")
    check("保存后读回 2 组", len(st2) == 2 and st2[1]["prefix"] == "http://p2/",
          json.dumps(st2, ensure_ascii=False))

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
