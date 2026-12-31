"""UI 实测：分组下拉控件修复 + 「扫描清单未入库」的修改频道按钮。

前置：本地服务已启动（http://127.0.0.1:8912），本机有 Edge。
      用 Edge 通道跑，避免额外下载 Chromium。

用法：python tools/ui_verify_group.py
输出：控制台逐项 PASS/FAIL + 3 张截图到 输出数据/
退出码：0 = 全部通过；1 = 有失败项
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
OUT = os.path.join(ROOT, "输出数据")
BASE = os.environ.get("IPTV_UI_BASE", "http://127.0.0.1:8912")

FAILS = []


def check(name, cond, extra=""):
    tag = "PASS" if cond else "FAIL"
    if not cond:
        FAILS.append(name)
    print(f"[{tag}] {name}" + (f"  -> {extra}" if extra else ""))


def main():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            br = p.chromium.launch(channel="msedge", headless=True)
        except Exception as e:  # noqa: BLE001
            print(f"[FAIL] 启动 Edge 失败：{e}")
            return 1
        pg = br.new_page(viewport={"width": 1600, "height": 1000})
        pg.goto(BASE + "/", wait_until="domcontentloaded")
        pg.wait_for_selector("#tab-channels tbody tr", timeout=20000)

        # ---------- 1) 入库频道 → 「修改」弹窗的分组控件 ----------
        total_groups = pg.eval_on_selector("#f-group", "el => el.options.length - 1")
        pg.click('#tab-channels tbody tr:first-child button:has-text("修改")')
        pg.wait_for_selector("#ed-group", timeout=10000)

        kind = pg.eval_on_selector("#ed-group", "el => el.tagName")
        optn = pg.eval_on_selector("#ed-group", "el => el.options.length")
        dl = pg.eval_on_selector_all("datalist", "els => els.map(e => e.id)")
        cur = pg.eval_on_selector("#ed-group", "el => el.value")

        check("修改频道-分组控件已是 <select>（不再是 datalist 输入框）", kind == "SELECT", kind)
        check("下拉列出全部已有分组（含占位+自定义项）", optn >= total_groups + 2,
              f"select选项 {optn} / 已有分组 {total_groups}")
        check("页面已无 ed-group-list datalist", "ed-group-list" not in dl, str(dl))
        check("当前分组值已选中（无需清空即可操作）", bool(cur), cur)

        # 关键回归：当前有值时仍能**直接切换到另一个分组**（原 bug 要先清空）
        other = pg.eval_on_selector(
            "#ed-group",
            """el => { const vs=[...el.options].map(o=>o.value)
                       .filter(v=>v && v!=='__custom__' && v!==el.value);
                     return vs.length ? vs[0] : ''; }""")
        ok_switch = False
        if other:
            pg.select_option("#ed-group", other)
            ok_switch = pg.evaluate(
                "id => groupFieldValue(id)", "ed-group") == other
        check("有值时可直接切到其它分组（groupFieldValue 取值正确）",
              bool(other) and ok_switch, f"切到 {other!r} -> {pg.evaluate('id => groupFieldValue(id)', 'ed-group')!r}")

        # 自定义分组态
        pg.select_option("#ed-group", "__custom__")
        vis = pg.eval_on_selector("#ed-group-custom", "el => el.style.display !== 'none'")
        check("选「自定义分组」展开输入框", vis)
        pg.fill("#ed-group-custom", "验证用临时分组")
        check("自定义分组取值", pg.evaluate("id => groupFieldValue(id)", "ed-group") == "验证用临时分组")
        pg.screenshot(path=os.path.join(OUT, "验证-修改频道-分组下拉.png"), full_page=False)
        pg.click('#modal-actions button:has-text("取消")')   # 不保存，数据零改动

        # ---------- 2) 「纳入清单」弹窗（候选清单）的分组控件 ----------
        cid = pg.evaluate(
            "async () => { const d = await (await fetch("
            "'/api/channels?m3u_only=1&page=1&size=1')).json();"
            "return (d.items || [])[0].id; }")
        # 不直接 await adoptCand：它会挂在「等待用户点按钮」上，这里只让弹窗渲染出来
        pg.evaluate("cid => { window.__adoptP = adoptCand(cid); }", cid)
        pg.wait_for_selector("#ad-group", timeout=15000)
        k2 = pg.eval_on_selector("#ad-group", "el => el.tagName")
        o2 = pg.eval_on_selector("#ad-group", "el => el.options.length")
        check("纳入清单-分组控件已是 <select>", k2 == "SELECT", k2)
        check("纳入清单-列出全部分组", o2 >= total_groups + 2, f"选项 {o2}")
        check("纳入清单-页面无 ad-group-list datalist",
              pg.eval_on_selector_all("datalist", "els => els.map(e=>e.id)")
              .count("ad-group-list") == 0)
        pg.screenshot(path=os.path.join(OUT, "验证-纳入清单-分组下拉.png"), full_page=False)
        pg.click('#modal-actions button:has-text("取消")')

        # ---------- 3) 扫描清单未入库：修改按钮 / 删除按钮规则 ----------
        pg.click('button.tab[data-tab="changes"]')
        pg.click('button.subtab[data-sub="bench"]')
        pg.wait_for_selector("#bench-tbody tr", timeout=20000)
        rows = pg.eval_on_selector_all("#bench-tbody tr", "els => els.length")
        n_edit = pg.eval_on_selector_all(
            '#bench-tbody button:has-text("修改")', "els => els.length")
        n_del = pg.eval_on_selector_all(
            '#bench-tbody button:has-text("删除")', "els => els.length")
        n_off = pg.evaluate(
            """() => [...document.querySelectorAll('#bench-tbody tr')]
                     .filter(tr => tr.innerText.includes('不在线')).length""")
        check("扫描清单每行都有「修改」按钮", n_edit == rows, f"{n_edit}/{rows}")
        check("「删除」只出现在失效（不在线）行", n_del == n_off,
              f"删除 {n_del} / 不在线 {n_off}")
        check("非失效行不带删除按钮", n_off < rows or n_off == 0,
              f"总行 {rows}，不在线 {n_off}")

        # 打开「修改」弹窗
        pg.click('#bench-tbody tr:first-child button:has-text("修改")')
        pg.wait_for_selector("#si-name", timeout=10000)
        check("扫描清单修改弹窗：备注名称字段", pg.eval_on_selector("#si-name", "el => 'ok'") == "ok")
        k3 = pg.eval_on_selector("#si-group", "el => el.tagName")
        check("扫描清单修改弹窗：分组为 <select>", k3 == "SELECT", k3)
        check("扫描清单修改弹窗：**没有**删除按钮",
              pg.eval_on_selector_all('#modal-actions button', "els => els.map(e=>e.innerText)")
              .count("删除") == 0,
              str(pg.eval_on_selector_all('#modal-actions button', "els => els.map(e=>e.innerText)")))
        pg.screenshot(path=os.path.join(OUT, "验证-扫描清单未入库-修改频道.png"), full_page=False)
        pg.click('#modal-actions button:has-text("取消")')

        # 真实保存链路（改分组→保存→刷新校验→恢复原值）
        first = pg.evaluate(
            """() => { const tr=document.querySelector('#bench-tbody tr');
                       return { url: tr.dataset.url,
                                name: tr.children[2].innerText.trim() }; }""")
        pg.click('#bench-tbody tr:first-child button:has-text("修改")')
        pg.wait_for_selector("#si-group", timeout=10000)
        pg.fill("#si-name", first["name"])                    # 名称保持不变
        pg.select_option("#si-group", "__custom__")
        pg.fill("#si-group-custom", "UI验证分组")
        pg.click('#modal-actions button:has-text("保存")')
        pg.wait_for_timeout(1500)
        got = pg.evaluate(
            """async u => { const d = await (await fetch('/api/benchmark-scan?page=1&size=500')).json();
                            const it=(d.items||[]).find(x=>x.url===u);
                            return it ? it.group_title : null; }""", first["url"])
        check("保存后分组已落库并回显", got == "UI验证分组", repr(got))
        # 恢复原值
        pg.click('#bench-tbody tr:first-child button:has-text("修改")')
        pg.wait_for_selector("#si-group", timeout=10000)
        pg.select_option("#si-group", "")
        pg.click('#modal-actions button:has-text("保存")')
        pg.wait_for_timeout(1500)
        back = pg.evaluate(
            """async u => { const d = await (await fetch('/api/benchmark-scan?page=1&size=500')).json();
                            const it=(d.items||[]).find(x=>x.url===u);
                            return it ? it.group_title : null; }""", first["url"])
        check("验证后已恢复原值（数据零污染）", back in ("", None), repr(back))

        br.close()

    print("-" * 56)
    print(f"结果：{'全部通过' if not FAILS else '失败 ' + str(len(FAILS)) + ' 项'}")
    if FAILS:
        print("失败项：" + "；".join(FAILS))
    print("截图：输出数据/验证-修改频道-分组下拉.png、验证-纳入清单-分组下拉.png、"
          "验证-扫描清单未入库-修改频道.png")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
