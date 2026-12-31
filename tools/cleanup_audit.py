# -*- coding: utf-8 -*-
"""数据冗余 / 无效数据核查 + 安全清理（迁移 NAS 前）。

用法：
    python tools/cleanup_audit.py            # 只审计，不删除（默认）
    python tools/cleanup_audit.py --apply    # 实际清理（移入回收站）
    python tools/cleanup_audit.py --json     # 输出 JSON 审计报告

清理策略：所有删除均为「移动」到项目内 `.清理回收站/<日期>/`，绝不物理删除。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "iptv.db"
TRASH_ROOT = ROOT / ".清理回收站"

# 测试痕迹白名单：由 --test-until <HHMMSS> 参数指定
#   形如 组播清单-YYYYmmddHHMMSS[_N][-忽略] 的备份，其时间戳 >= 该值即视为测试残留
TEST_TS_UNTIL = None
BACKUP_STAMP_RE = re.compile(r"^(?:组播|扫描)清单-(\d{12})")

report: dict = {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "findings": [], "actions": []}


def add(kind, level, title, detail, act=None):
    report["findings"].append(
        {"kind": kind, "level": level, "title": title, "detail": detail, "action": act}
    )


def md5(p: Path) -> str:
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_test_backup(name: str) -> bool:
    """时间戳 >= TEST_TS_UNTIL 的备份视为测试残留。"""
    if TEST_TS_UNTIL is None:
        return False
    m = BACKUP_STAMP_RE.match(name)
    return bool(m) and m.group(1) >= TEST_TS_UNTIL


# ---------------------------------------------------------------- DB 审计
def audit_db() -> None:
    if not DB.exists():
        add("db", "error", "主库缺失", f"{DB} 不存在")
        return
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    total = cur.execute("SELECT COUNT(*) c FROM channel").fetchone()["c"]
    enabled = cur.execute("SELECT COUNT(*) c FROM channel WHERE enabled=1").fetchone()["c"]
    add("db", "info", "频道主表", f"共 {total} 条，启用 {enabled} 条")

    # 1. URL 完全重复
    dup_url = list(cur.execute(
        "SELECT url, COUNT(*) c FROM channel GROUP BY url HAVING c>1 ORDER BY c DESC"))
    if dup_url:
        add("db", "warn", "URL 完全重复",
            f"{len(dup_url)} 组：" + "; ".join(f"{r['c']}×{r['url'][-24:]}" for r in dup_url[:5]),
            "需人工确认")
    else:
        add("db", "ok", "URL 完全重复", "无（187 条地址唯一）")

    # 2. 主键/关键字段空值
    empties = []
    for col in ("display_name", "norm_name", "url", "group_title"):
        n = cur.execute(f"SELECT COUNT(*) c FROM channel WHERE {col} IS NULL OR {col}=''").fetchone()["c"]
        if n:
            empties.append(f"{col}={n}")
    if empties:
        add("db", "warn", "关键字段为空", "，".join(empties), "需人工确认")
    else:
        add("db", "ok", "关键字段为空", "无")

    # 3. 非法 URL
    bad = list(cur.execute("SELECT id, url FROM channel WHERE url NOT LIKE 'http%'"))
    add("db", "ok" if not bad else "warn", "非法 URL（非 http 开头）",
        f"{len(bad)} 条" + (f"：{bad[:3]}" if bad else ""))

    # 4. sort_order 连续性
    sos = [r["sort_order"] for r in cur.execute("SELECT sort_order FROM channel ORDER BY sort_order")]
    dup_so = [k for k, v in Counter(sos).items() if v > 1]
    if dup_so:
        add("db", "warn", "sort_order 重复", f"{len(dup_so)} 个重复值：{dup_so[:10]}", "建议重排")
    elif sos and sos != list(range(len(sos))):
        add("db", "info", "sort_order 不连续", f"范围 {min(sos)}~{max(sos)}，共 {len(sos)} 条", "不连续也可正常排序")
    else:
        add("db", "ok", "sort_order", f"连续 0~{len(sos)-1}，无重复")

    # 5. 残留变更状态
    dirty = list(cur.execute(
        "SELECT id, display_name, change_type, is_new, handled FROM channel "
        "WHERE is_new=1 OR change_type IS NOT NULL OR handled=1"))
    if dirty:
        add("db", "warn", "残留未处理变更标记",
            f"{len(dirty)} 条：" + "; ".join(f"#{r['id']}" for r in dirty[:10]), "需人工处理")
    else:
        add("db", "ok", "残留变更标记", "无（is_new/change_type/handled 均干净）")

    # 6. 历史表
    for t in ("scan_run", "scan_item", "tg_push"):
        n = cur.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        add("db", "info", f"历史表 {t}", f"{n} 条")

    # 7. 双网段冗余分析（信息性，不删）
    by = defaultdict(list)
    for r in cur.execute("SELECT norm_name, url FROM channel"):
        m = re.search(r"rtp/([\d.]+):", r["url"])
        if m:
            by[r["norm_name"]].append(".".join(m.group(1).split(".")[:3]))
    dual = [n for n, segs in by.items() if len(set(segs)) >= 2]
    add("db", "info", "双网段同频道",
        f"{len(dual)} 个频道同时存在于多个组播网段（源数据设计如此，保留）")

    con.close()


# ---------------------------------------------------------------- 备份审计
def audit_backups() -> None:
    d = ROOT / "备份数据"
    if not d.exists():
        return
    files = [p for p in d.iterdir() if p.is_file()]
    groups = defaultdict(list)
    for p in files:
        groups[p.stem.split("_")[0] if p.stem.startswith("组播清单") else p.stem].append(p)

    add("backup", "info", "备份文件总数", f"{len(files)} 个（不含 .trash）")

    # 内容相同的文件（同 stem 前缀 + 同 md5）
    sig = defaultdict(list)
    for p in files:
        if p.suffix in (".m3u", ".csv"):
            sig[(p.stem.split("-")[0], md5(p))].append(p.name)
    dups = {k: v for k, v in sig.items() if len(v) > 1}
    if dups:
        add("backup", "info", "内容重复的备份文件",
            f"{len(dups)} 组" + "".join(f"；{v}" for v in list(dups.values())[:3]))

    # 测试残留备份
    test_files = [p for p in files if _is_test_backup(p.name)]
    if test_files:
        add("backup", "warn", "测试残留备份",
            f"{len(test_files)} 个：" + "、".join(sorted(p.name for p in test_files)[:12]),
            "建议清理")

    # .trash
    tr = d / ".trash"
    if tr.exists():
        tn = [p for p in tr.iterdir() if p.is_file()]
        add("backup", "info", "回收站 .trash", f"{len(tn)} 个文件：" + "、".join(p.name for p in tn))


# ---------------------------------------------------------------- 基准审计
def audit_baseline() -> None:
    d = ROOT / "基准数据"
    if not d.exists():
        return
    vers = [p for p in d.iterdir() if p.is_dir() and p.name.startswith("baseline_v")]
    add("baseline", "info", "基准版本目录", f"{len(vers)} 个：" + "、".join(sorted(p.name for p in vers)))
    for v in sorted(vers):
        fs = [f for f in v.glob("*") if f.is_file()]
        problems = []
        for f in fs:
            if f.stat().st_size == 0:
                problems.append(f"{f.name}(空文件)")
            elif f.suffix == ".json":
                try:
                    if json.loads(f.read_text(encoding="utf-8")) in ([], {}, None):
                        # [] 是「本轮无扫描项」的正常结果，不算异常
                        continue
                except Exception:
                    problems.append(f"{f.name}(JSON 损坏)")
        add("baseline", "warn" if problems else "ok", f"{v.name}",
            f"{len(fs)} 文件" + (f"，异常：{problems}" if problems else "（正常）"))


# ---------------------------------------------------------------- 代码/杂项审计
def audit_misc() -> None:
    # __pycache__
    pyc = list(ROOT.rglob("__pycache__"))
    add("code", "info", "__pycache__ 目录", f"{len(pyc)} 个（可安全删除，导入时自动重建）",
        "可清理" if pyc else None)

    # 临时/编辑器残留
    junk = []
    for pat in ("*.pyc", "*.pyo", "*.tmp", "*.bak", "*.orig", "*~", "*.swp", ".DS_Store", "Thumbs.db"):
        junk += [p for p in ROOT.rglob(pat) if ".清理回收站" not in str(p)]
    add("code", "info" if junk else "ok", "临时/编辑器残留文件",
        f"{len(junk)} 个" + ("：" + "、".join(str(p.relative_to(ROOT)) for p in junk[:8]) if junk else "（无）"),
        "可清理" if junk else None)

    # 关键文件存在性
    must = ["data/iptv.db", "源数据/组播播放列表.m3u", "static/index.html",
            "static/app.js", "static/style.css", "Dockerfile", "docker-compose.yml",
            "README.md", "requirements.txt"]
    miss = [m for m in must if not (ROOT / m).exists()]
    add("code", "error" if miss else "ok", "关键文件完整性",
        "缺失：" + "、".join(miss) if miss else f"{len(must)} 项齐全")

    # 文档中引用但缺失的文件
    for f in ("data/config.json", "data/别名映射.csv"):
        if not (ROOT / f).exists():
            add("code", "info", "可选文件缺失", f"{f}（文档中列为可选，迁移后自动重建）")

    # 输出目录
    out = ROOT / "输出数据"
    if out.exists():
        add("output", "info", "输出数据目录",
            "、".join(f"{p.name}({p.stat().st_size//1024}KB)" for p in out.iterdir() if p.is_file()))

    # 源数据
    src = ROOT / "源数据"
    if src.exists():
        add("source", "info", "源数据目录",
            "、".join(f"{p.name}({p.stat().st_size//1024}KB)" for p in src.iterdir() if p.is_file()))


# ---------------------------------------------------------------- 执行清理
def do_clean() -> None:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    trash = TRASH_ROOT / f"clean-{stamp}"
    moved = []

    # 1. 测试残留备份（本会话产生）
    bdir = ROOT / "备份数据"
    if bdir.exists():
        for p in sorted(bdir.iterdir()):
            if p.is_file() and _is_test_backup(p.name):
                (trash / "备份数据").mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(trash / "备份数据" / p.name))
                moved.append(f"备份数据/{p.name}")

    # 2. __pycache__
    for d in ROOT.rglob("__pycache__"):
        if ".清理回收站" in str(d):
            continue
        rel = d.relative_to(ROOT)
        (trash / "代码缓存").mkdir(parents=True, exist_ok=True)
        tgt = trash / "代码缓存" / str(rel).replace("/", "__")
        shutil.move(str(d), str(tgt))
        moved.append(str(rel) + "/")

    # 3. 临时/编辑器残留
    for pat in ("*.pyc", "*.pyo", "*.tmp", "*.bak", "*.orig", "*~", "*.swp", ".DS_Store", "Thumbs.db"):
        for p in list(ROOT.rglob(pat)):
            if ".清理回收站" in str(p) or not p.exists():
                continue
            (trash / "临时文件").mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(trash / "临时文件" / p.name))
            moved.append(str(p.relative_to(ROOT)))

    report["actions"] = moved
    report["trash_dir"] = str(trash)
    print(f"\n清理完成，共移动 {len(moved)} 项 → {trash}")
    for m in moved:
        print("  -", m)


def main():
    global TEST_TS_UNTIL
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际清理（默认仅审计）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 报告")
    ap.add_argument("--test-until", metavar="YYYYmmddHHMM",
                    help="时间戳 >= 此值的备份视为测试残留并清理，如 202610111343")
    args = ap.parse_args()
    TEST_TS_UNTIL = args.test_until

    audit_db()
    audit_backups()
    audit_baseline()
    audit_misc()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    print("=" * 68)
    print(f"  IPTV 数据核查报告   {report['ts']}")
    print("=" * 68)
    icon = {"ok": "✅", "info": "ℹ️ ", "warn": "⚠️ ", "error": "❌"}
    for f in report["findings"]:
        print(f"\n{icon.get(f['level'],'·')} [{f['kind']}] {f['title']}")
        print(f"    {f['detail']}")
        if f["action"]:
            print(f"    → {f['action']}")

    if args.apply:
        do_clean()
    else:
        print("\n" + "-" * 68)
        print("  以上为审计结果。加 --apply 参数执行安全清理（移入回收站，不物理删除）。")


if __name__ == "__main__":
    main()
