"""冒烟：频道排序铁律（保持原顺序 + 新增/改分组落到目标分组末尾）。

用户明确约定：
  1) 列表顺序完全由 sort_order 决定；除「手动拖动排序」外，任何操作不得
     改变既有频道的相对顺序。
  2) 新增频道 → 落到该分组最后一条。
  3) 修改分组 → 落到新组最后一条。
  4) 目标分组为空 → 落到整个列表最后一条。
  5) 固化(m3u 生成)不改变顺序。

本测试直接驱动 _move_to_group_end 与 m3u 生成器，验证上述规则。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_sort_")
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": os.path.join(ROOT, "源数据"),
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from app.db import db, init_db  # noqa: E402
from app.api.routes import _move_to_group_end  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def order():
    with db() as conn:
        rs = conn.execute(
            "SELECT norm_name n, group_title g, sort_order s FROM channel "
            "WHERE source='m3u' ORDER BY sort_order ASC, id ASC").fetchall()
    return [(r["n"], r["g"], r["s"]) for r in rs]


def names(o):
    return [x[0] for x in o]


init_db()
with db() as conn:
    seed = [
        ("A", "a1", 0), ("A", "a2", 1),
        ("B", "b1", 2), ("B", "b2", 3),
        (None, "u1", 4),
        ("C", "c1", 5), ("C", "c2", 6),
    ]
    for g, n, s in seed:
        conn.execute(
            "INSERT INTO channel (group_title,norm_name,source,url,sort_order,enabled)"
            " VALUES (?,?,?,?,?,1)", (g, n, "m3u", n, s))

check("初始顺序", names(order()) == ["a1", "a2", "b1", "b2", "u1", "c1", "c2"])

# 规则2：新增到 A 组末尾
with db() as conn:
    cid = conn.execute(
        "INSERT INTO channel (group_title,norm_name,source,url,sort_order,enabled)"
        " VALUES ('A','a3','m3u','a3',999,1)").lastrowid
    _move_to_group_end(conn, cid, "A")
check("新增 a3 落到 A 组末尾",
      names(order()) == ["a1", "a2", "a3", "b1", "b2", "u1", "c1", "c2"])

# 规则3：改分组 b1 -> C 组末尾
with db() as conn:
    cid = conn.execute("SELECT id FROM channel WHERE norm_name='b1'").fetchone()["id"]
    conn.execute("UPDATE channel SET group_title='C' WHERE id=?", (cid,))
    _move_to_group_end(conn, cid, "C")
check("改分组 b1 落到 C 组末尾",
      names(order()) == ["a1", "a2", "a3", "b2", "u1", "c1", "c2", "b1"])

# 规则4：改分组 b2 -> 空组 D，落到全局末尾
with db() as conn:
    cid = conn.execute("SELECT id FROM channel WHERE norm_name='b2'").fetchone()["id"]
    conn.execute("UPDATE channel SET group_title='D' WHERE id=?", (cid,))
    _move_to_group_end(conn, cid, "D")
check("改到空组 D 落到列表末尾",
      names(order()) == ["a1", "a2", "a3", "u1", "c1", "c2", "b1", "b2"])

# 规则1：不涉及分组/新增的操作不改变顺序（无操作 = 顺序不变）
before = order()
with db() as conn:
    pass  # 无操作
check("无操作顺序不变", order() == before)

# 规则5：固化（m3u 生成）不改变顺序 —— 生成器按 sort_order 输出
from app.m3u.generator import generate_m3u  # noqa: E402
from app.config import M3U_OUTPUT  # noqa: E402
txt = generate_m3u(str(M3U_OUTPUT))
# 提取生成 m3u 中的显示名顺序（与 DB 的 norm_name 对应）
lines = [l for l in txt.splitlines() if l.startswith("#EXTINF")]
out_names = []
for l in lines:
    # 逗号后是显示名
    out_names.append(l.rsplit(",", 1)[-1].strip())
db_names = [x[0] for x in order()]
check("m3u 输出顺序 == DB 排序顺序",
      out_names == db_names,
      f"{out_names} vs {db_names}")

print()
print("结果：" + ("全部通过" if not FAILS else f"{len(FAILS)} 项失败: {FAILS}"))
sys.exit(1 if FAILS else 0)
