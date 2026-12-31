"""冒烟：候选清单重构（忽略转入扫描清单 / 加入候选清单 / 异常筛选 / 删除）。

覆盖：
  1) 忽略「新增」频道 → 频道转入 scan_list_channel（出现在「扫描清单未入库」），
     channel 表该候选记录被删除
  2) 加入候选清单（/api/scan-list/promote）→ channel 表生成 source='scan'、
     change_type='new' 的候选条目，且不直接进在用清单
  3) 「扫描清单未入库」异常筛选（abnormal=1）只返回 status='offline' 的频道
  4) 删除扫描清单频道（/api/scan-list/delete）→ scan_list_channel 记录移除
"""
import os
import sys
import shutil
import tempfile
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_cand_")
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


FAKE_URL = "http://127.0.0.1/rtp/10.9.9.9:4056"

with TestClient(app) as c:
    print("=== 1) 忽略「新增」频道 → 转入扫描清单 ===")
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO channel
               (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                resolution, video_codec, audio_codec, audio_channels, frame_rate,
                enabled, is_new, abnormal, change_type, handled, source, url,
                first_seen, last_online, created_at, updated_at)
               VALUES ('未知频道','未知频道-1080P-H264-AC3','未知频道','','未知频道','待分组',
                       '1080P','H264','AC3','5.1','25',
                       0,1,0,'new',0,'scan',?,
                       '2026-01-01 00:00:00','2026-01-01 00:00:00','2026-01-01 00:00:00','2026-01-01 00:00:00')""",
            (FAKE_URL,))
        cid = conn.execute("SELECT id FROM channel WHERE url=?", (FAKE_URL,)).fetchone()[0]

    r = c.post(f"/api/channels/{cid}/ignore",
               json={"remark_name": "测试频道", "group_title": "测试分组"})
    check("忽略接口 200", r.status_code == 200, r.text[:160])
    r2 = c.get(f"/api/channels/{cid}")
    check("channel 候选记录已删除", r2.status_code == 404, str(r2.status_code))
    with sqlite3.connect(str(DB_PATH)) as conn:
        row = conn.execute(
            "SELECT url, remark_name, in_m3u, status FROM scan_list_channel WHERE url=?",
            (FAKE_URL,)).fetchone()
    check("已写入扫描清单明细", row is not None, str(row))
    check("备注名已写入", row and row[1] == "测试频道", str(row and row[1]))
    check("未入库（in_m3u=0）", row and row[2] == 0, str(row and row[2]))
    # 该 url 现在应出现在「扫描清单未入库」列表
    items = c.get("/api/benchmark-scan?size=5000").json().get("items", [])
    urls = [it.get("url") for it in items]
    check("出现在「扫描清单未入库」列表", FAKE_URL in urls, "找到" if FAKE_URL in urls else "未找到")

    print("=== 2) 加入候选清单（promote）===")
    # 取一个真实未入库的 url
    with sqlite3.connect(str(DB_PATH)) as conn:
        cand = conn.execute(
            "SELECT url FROM scan_list_channel WHERE in_m3u=0 AND url!=? LIMIT 1",
            (FAKE_URL,)).fetchone()
    url2 = cand[0]
    r = c.post("/api/scan-list/promote", json={"urls": [url2]})
    check("promote 200", r.status_code == 200, r.text[:160])
    check("promoted=1", r.json().get("promoted") == 1, str(r.json().get("promoted")))
    with sqlite3.connect(str(DB_PATH)) as conn:
        ch = conn.execute(
            "SELECT source, change_type, handled, is_new, enabled FROM channel WHERE url=?",
            (url2,)).fetchone()
    check("channel 变为候选（source=scan, change_type=new, handled=0）",
          ch and ch[0] == "scan" and ch[1] == "new" and ch[2] == 0,
          str(ch))
    check("未直接进在用清单（enabled=0）", ch and ch[4] == 0, str(ch))
    # 候选清单列表应包含它
    cands = c.get("/api/channels?change=1&size=5000").json().get("items", [])
    cand_urls = [it.get("url") for it in cands]
    check("出现在候选清单", url2 in cand_urls, "找到" if url2 in cand_urls else "未找到")

    print("=== 3) 异常筛选（abnormal=1）===")
    # 造一条 status='offline' 的明细
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO scan_list_channel
               (url, remark_name, status, in_m3u, baseline_version, created_at, updated_at)
               VALUES (?,?,?,0,0,?,?)""",
            ("http://127.0.0.1/rtp/10.9.9.8:4056", "离线频道", "offline",
             "2026-01-01 00:00:00", "2026-01-01 00:00:00"))
    abn = c.get("/api/benchmark-scan?abnormal=1&size=5000").json().get("items", [])
    check("abnormal=1 只返回 offline", all((it.get("status") or "") == "offline" for it in abn),
          f"共 {len(abn)} 条，含 {sorted(set(it.get('status') for it in abn))}")
    check("包含离线频道", any(it.get("url") == "http://127.0.0.1/rtp/10.9.9.8:4056" for it in abn),
          "找到" if any(it.get("url") == "http://127.0.0.1/rtp/10.9.9.8:4056" for it in abn) else "未找到")

    print("=== 4) 删除扫描清单频道 ===")
    r = c.post("/api/scan-list/delete",
               json={"urls": ["http://127.0.0.1/rtp/10.9.9.8:4056"], "backup": 0})
    check("删除 200", r.status_code == 200, r.text[:160])
    check("deleted=1", r.json().get("deleted") == 1, str(r.json().get("deleted")))
    with sqlite3.connect(str(DB_PATH)) as conn:
        gone = conn.execute(
            "SELECT COUNT(*) FROM scan_list_channel WHERE url=?",
            ("http://127.0.0.1/rtp/10.9.9.8:4056",)).fetchone()[0]
    check("记录已删除", gone == 0, str(gone))

    print("=== 5) 纳入清单（enable）→ 同步写入扫描清单 + 固化进基准快照 ===")
    # 模拟「扫描发现新频道」：channel 表 source='scan', change_type='new'
    ENABLE_URL = "http://127.0.0.1/rtp/10.9.9.7:4056"
    with sqlite3.connect(str(DB_PATH)) as conn:
        conn.execute(
            """INSERT INTO channel
               (norm_name, display_name, remark_name, tvg_id, tvg_name, group_title,
                resolution, video_codec, audio_codec, audio_channels, frame_rate,
                enabled, is_new, abnormal, change_type, handled, source, url,
                first_seen, last_online, created_at, updated_at)
               VALUES ('新频道','新频道-1080P-H264-AC3','新频道','','新频道','待分组',
                       '1080P','H264','AC3','5.1','25',
                       0,1,0,'new',0,'scan',?,
                       '2026-01-01 00:00:00','2026-01-01 00:00:00',
                       '2026-01-01 00:00:00','2026-01-01 00:00:00')""",
            (ENABLE_URL,))
        eid = conn.execute("SELECT id FROM channel WHERE url=?", (ENABLE_URL,)).fetchone()[0]

    r = c.post(f"/api/channels/{eid}/enable",
               json={"remark_name": "新频道", "group_title": "新闻"})
    check("enable 200", r.status_code == 200, r.text[:160])
    with sqlite3.connect(str(DB_PATH)) as conn:
        src = conn.execute("SELECT source FROM channel WHERE id=?", (eid,)).fetchone()[0]
        row = conn.execute(
            "SELECT url FROM scan_list_channel WHERE url=?", (ENABLE_URL,)).fetchone()
    check("channel 转为在用清单 source='m3u'", src == "m3u", str(src))
    check("已同步写入扫描清单明细", row is not None, "在" if row else "不在")

    # 固化扫描清单基准 → 验证下一轮比对基准（快照明细）确实包含该频道
    from app.scanlist import freeze_baseline, baseline_items, current_baseline_version  # noqa: E402
    fr = freeze_baseline(reason="测试固化", source="scan")
    check("固化成功", fr.get("ok") is True, str(fr)[:120])
    ver = current_baseline_version()
    items = baseline_items(ver)
    check("基准快照明细包含纳入频道（下轮不再重复报新增）",
          ENABLE_URL in items, "在" if ENABLE_URL in items else "不在")

print("\n结果：" + ("全部通过" if not FAILS else f"失败 {len(FAILS)} 项 -> {FAILS}"))
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAILS else 0)
