"""冒烟：分组排序（整组聚合整理 + 组内顺序不变 + 新增/删除不搞乱顺序）。

用户约定：
  1) 分组排序 = 提交完整分组顺序，每个分组聚合成连续块，组内相对顺序不变。
  2) 交错分组会被「整理」为连续块。
  3) 新增频道落到该组末尾；删除频道不影响组内其它频道顺序。
  4) 恢复备份（重新导入）按文件顺序重建 sort_order，顺序不丢。

本测试驱动 reorder_groups 与 m3u 生成器，验证上述规则。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="iptv_gsort_")
os.environ.update({
    "IPTV_BASE_DIR": os.path.join(TMP, "base"),
    "IPTV_SOURCE_DIR": os.path.join(ROOT, "源数据"),
    "IPTV_DATA_DIR": os.path.join(TMP, "data"),
    "IPTV_OUTPUT_DIR": os.path.join(TMP, "out"),
})

from app.db import db, init_db  # noqa: E402
from app.api.routes import reorder_groups  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f" | {extra}" if extra else ""))
    if not cond:
        FAILS.append(name)


def seq():
    """返回 [(group, url)] 按 sort_order 顺序。"""
    with db() as conn:
        rs = conn.execute(
            "SELECT group_title g, url u, sort_order s FROM channel "
            "WHERE source='m3u' ORDER BY sort_order ASC, id ASC").fetchall()
    return [(r["g"], r["u"]) for r in rs]


def group_names(s):
    """返回分组序列（用于断言分组先后）。"""
    return [g for g, _ in s]


def inner(s, g):
    """返回某分组内的 url 顺序。"""
    return [u for gg, u in s if gg == g]


init_db()

# 造交错数据：A(0,1), B(2), A(3), C(4,5), B(6)
seed = [
    ("A", "u-a1"), ("A", "u-a2"),
    ("B", "u-b1"),
    ("A", "u-a3"),
    ("C", "u-c1"), ("C", "u-c2"),
    ("B", "u-b2"),
]
with db() as conn:
    for i, (g, u) in enumerate(seed):
        conn.execute(
            "INSERT INTO channel (group_title,norm_name,source,url,sort_order,enabled)"
            " VALUES (?,?,?,?,?,1)", (g, u, "m3u", u, i))

s0 = seq()
check("初始交错顺序",
      group_names(s0) == ["A", "A", "B", "A", "C", "C", "B"])

# 组内原始顺序快照
a_inner = inner(s0, "A")
b_inner = inner(s0, "B")
c_inner = inner(s0, "C")

# 分组排序：B, A, C（聚合整理）
reorder_groups({"groups": ["B", "A", "C"]})
s1 = seq()
check("分组顺序 B,A,C",
      group_names(s1) == ["B", "B", "A", "A", "A", "C", "C"],
      str(group_names(s1)))
check("B 组内顺序不变", inner(s1, "B") == b_inner, str(inner(s1, "B")))
check("A 组内顺序不变", inner(s1, "A") == a_inner, str(inner(s1, "A")))
check("C 组内顺序不变", inner(s1, "C") == c_inner, str(inner(s1, "C")))

# sort_order 连续 0..6
with db() as conn:
    sos = [r["sort_order"] for r in conn.execute(
        "SELECT sort_order FROM channel WHERE source='m3u' ORDER BY sort_order").fetchall()]
check("sort_order 连续 0..6", sos == list(range(7)), str(sos))

# 再排序：C, B, A
reorder_groups({"groups": ["C", "B", "A"]})
s2 = seq()
check("再次排序 C,B,A",
      group_names(s2) == ["C", "C", "B", "B", "A", "A", "A"],
      str(group_names(s2)))
check("B 组内顺序仍不变", inner(s2, "B") == b_inner)
check("A 组内顺序仍不变", inner(s2, "A") == a_inner)
check("C 组内顺序仍不变", inner(s2, "C") == c_inner)

# 新增频道落到组末尾：给 A 加 u-a4
from app.api.routes import _move_to_group_end  # noqa: E402
with db() as conn:
    cid = conn.execute(
        "INSERT INTO channel (group_title,norm_name,source,url,sort_order,enabled)"
        " VALUES ('A','a4','m3u','u-a4',999,1)").lastrowid
    _move_to_group_end(conn, cid, "A")
s3 = seq()
check("新增 u-a4 落到 A 组末尾",
      group_names(s3) == ["C", "C", "B", "B", "A", "A", "A", "A"]
      and inner(s3, "A") == a_inner + ["u-a4"],
      str(inner(s3, "A")))

# 删除频道不搞乱组内顺序：删除 B 组一条
with db() as conn:
    cid = conn.execute("SELECT id FROM channel WHERE url='u-b1'").fetchone()["id"]
    conn.execute("DELETE FROM channel WHERE id=?", (cid,))
s4 = seq()
check("删除 u-b1 后 B 组内顺序不变",
      inner(s4, "B") == ["u-b2"],
      str(inner(s4, "B")))

# m3u 生成顺序 == DB 排序顺序（固化不改变顺序）
from app.m3u.generator import generate_m3u  # noqa: E402
from app.config import M3U_OUTPUT  # noqa: E402
txt = generate_m3u(str(M3U_OUTPUT))
urls_out = [l.strip() for l in txt.splitlines()
            if l.strip() and not l.startswith("#")]
db_urls = [u for _, u in seq()]
check("m3u 输出顺序 == DB 排序顺序", urls_out == db_urls,
      f"{urls_out} vs {db_urls}")

print()
print("结果：" + ("全部通过" if not FAILS else f"{len(FAILS)} 项失败: {FAILS}"))
sys.exit(1 if FAILS else 0)
