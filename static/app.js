/* IPTV 后台前端逻辑（原生 JS） */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const state = { page: 1, size: 100, total: 0, groups: [], sortMode: false, rows: [], checked: new Set() };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    const txt = await res.text();
    let msg = txt;
    try {
      const j = JSON.parse(txt);
      msg = j.error || j.detail || j.msg || txt;
      // FastAPI 422 的 detail 是对象数组，必须序列化，否则显示成 [object Object]
      if (typeof msg !== "string") msg = JSON.stringify(msg);
      if (j.traceback) msg += "\n" + j.traceback;
    } catch (_) { /* 非 JSON，用原文 */ }
    const e = new Error(String(msg).slice(0, 3000));
    e.status = res.status;
    throw e;
  }
  return res.headers.get("content-type")?.includes("json") ? res.json() : res.text();
}

function toast(msg) {
  const d = document.createElement("div");
  d.className = "toastmsg";
  d.textContent = msg;
  $("#toast").appendChild(d);
  setTimeout(() => d.remove(), 2600);
}

/* 通用模态对话框。buttons: [{label, value, cls}]，返回被点击按钮的 value。
   html=true 时 body 按 HTML 渲染（用于详情面板）；wide 加宽容器。 */
function showModal({ title = "提示", body, buttons = [], html = false, wide = false }) {
  return new Promise(resolve => {
    const modal = $("#modal");
    const box = modal.querySelector(".modal-box");
    if (box) box.classList.toggle("wide", !!wide);
    $("#modal-title").textContent = title;
    const bodyEl = $("#modal-body");
    if (html) bodyEl.innerHTML = body; else bodyEl.textContent = body;
    // 详情面板内的复制按钮
    bodyEl.querySelectorAll(".copybtn").forEach(b => {
      b.onclick = () => copyText(b.dataset.copy, "已复制");
    });
    const act = $("#modal-actions");
    act.innerHTML = "";
    const close = value => {
      modal.style.display = "none";
      document.body.classList.remove("modal-open");
      document.body.style.paddingRight = "";
      resolve(value);
    };
    buttons.forEach(b => {
      const el = document.createElement("button");
      el.className = "btn " + (b.cls || "");
      el.textContent = b.label;
      el.onclick = () => close(b.value);
      act.appendChild(el);
    });
    // 背景滚动锁定：弹窗打开时页面不跟随滚动，补滚动条宽度防布局跳动
    const sbw = window.innerWidth - document.documentElement.clientWidth;
    if (sbw > 0) document.body.style.paddingRight = sbw + "px";
    document.body.classList.add("modal-open");
    modal.style.display = "flex";
  });
}

/* ---------- 概览 ---------- */
async function loadStats() {
  const s = await api("/api/stats");
  const cards = [
    ["频道总数", s.scan_total ?? 0],
    ["入库频道", s.total], ["支持回放", s.catchup],
    ["待处理变化", s.pending === 0 ? 0 : s.pending],
    ["新增/分辨率/失效/缺失",
      `${s.change_new ?? 0}/${s.change_res ?? 0}/${s.change_dead ?? 0}/${s.change_missing ?? 0}`],
  ];
  $("#overview").innerHTML = cards.map(([l, n]) =>
    `<div class="card"><div class="n">${n}</div><div class="l">${l}</div></div>`).join("");
  // 分组下拉
  const sel = $("#f-group"), cur = sel.value;
  sel.innerHTML = '<option value="">全部分组</option>' +
    s.groups.map(g => `<option value="${g.group}">${g.group} (${g.count})</option>`).join("");
  sel.value = cur;
  // Tab 徽标
  const badge = $("#tab-badge");
  if (s.pending > 0) { badge.style.display = "inline-block"; badge.textContent = s.pending; }
  else { badge.style.display = "none"; }
  // 风险告警横幅
  const banner = $("#risk-banner");
  if (s.risk_level === "warn") {
    const lr = s.last_scan || {};
    banner.style.display = "block";
    banner.innerHTML = `⚠️ <b>风险告警</b>：最近一次扫描相对基准清单变动过大
      （新增 ${lr.new_count ?? "?"} / 失效 ${lr.offline ?? "?"}，时间 ${esc(lr.finished_at || "—")}）。
      系统已暂停自动处理，请到「频道变化」核对后人工确认。`;
  } else {
    banner.style.display = "none";
  }
  // 固化状态
  if (s.freeze) updateFreezeUI(s.freeze);
}

function updateFreezeUI(fs) {
  const b = $("#freeze-banner");
  if (!b) return;
  if (fs.pending > 0) {
    b.style.display = "block";
    b.className = "banner warn";
    b.innerHTML = `⏳ 还有 <b>${fs.pending}</b> 条变化待处理。全部处理完成后将自动固化基准；
      若本次扫描结果不可信，可直接点「一键清空」放弃本轮（不固化）。`;
  } else if (fs.discarded) {
    b.style.display = "block";
    b.className = "banner";
    b.innerHTML = `🚮 本轮扫描结果已被「一键清空」，<b>不会固化</b>。等待下一次扫描。`;
  } else if (fs.ready_to_freeze) {
    b.style.display = "block";
    b.className = "banner ready";
    b.innerHTML = `✅ 变化已全部处理完成，可立即固化基准（也可留待系统自动固化）。`;
  } else if (fs.current_version > 0) {
    b.style.display = "block";
    b.className = "banner ok";
    b.innerHTML = `当前基准：<b>v${fs.current_version}</b>
      ${fs.active ? `（固化于 ${esc(fs.active.created_at || "")}，在用 ${fs.active.live_count} 条）` : ""}。
      无待处理变化。`;
  } else {
    b.style.display = "none";
  }
  const tip = $("#freeze-tip");
  if (tip) tip.textContent = fs.current_version
    ? `当前基准 v${fs.current_version} · 待处理 ${fs.pending}` : `尚无基准版本 · 待处理 ${fs.pending}`;
}

/* 一键清空：忽略本次扫描结果（不增删改、不回滚、不固化） */
async function clearChanges() {
  const v = await showModal({
    title: "⚠️ 一键清空变化清单",
    body: `将把当前「频道变化」清单<b>全部丢弃</b>，效果等于<b>忽略本次扫描结果</b>：\n\n`
      + `· 不纳入新增频道\n· 不删除失效频道\n· 不回滚分辨率变化\n`
      + `· <b>不进行数据固化</b>（等待下一次扫描）\n\n`
      + `确认要清空吗？`,
    html: true,
    buttons: [
      { label: "取消", value: "cancel" },
      { label: "确认清空", value: "ok", cls: "danger" },
    ],
  });
  if (v !== "ok") return;
  const r = await api("/api/changes/clear", { method: "POST" });
  toast(r.msg || "已清空");
  loadCandidates(); loadStats(); loadChannels(); loadFreeze();
}

function loadFreeze() {
  return api("/api/baseline/status").then(updateFreezeUI).catch(() => {});
}

/* ---------- 在用清单（基准 m3u）---------- */
async function loadChannels() {
  const p = new URLSearchParams();
  const q = $("#f-q").value.trim();
  if (q) p.set("q", q);
  if (q && $("#f-exact")?.checked) p.set("exact", "1");
  if ($("#f-group").value) p.set("group", $("#f-group").value);
  if ($("#f-res")?.value) p.set("res", $("#f-res").value);
  p.set("m3u_only", "1");
  if ($("#f-abn").checked) p.set("abnormal", "1");
  if ($("#f-disabled")?.checked) p.set("enabled", "0");
  p.set("page", state.page); p.set("size", state.size);

  const data = await api("/api/channels?" + p.toString());
  state.total = data.total;
  state.rows = data.items;
  const sorting = state.sortMode;
  const rows = data.items.map((c, i) => {
    const idx = (state.page - 1) * state.size + i + 1;
    const status = c.enabled
      ? '<span class="badge b-ok">启用</span>'
      : '<span class="badge b-off">禁用</span>';
    const abn = c.abnormal ? ' <span class="badge b-abn">异常</span>' : "";
    const cap = c.support_catchup ? '<span class="badge b-cap">7天</span>' : '<span class="muted">-</span>';
    const sortCell = sorting
      ? `<td class="col-sort"><span class="draghandle" title="拖动排序">⋮⋮</span></td>`
      : `<td class="col-sort" style="display:none"></td>`;
    const chkCell = `<td class="col-chk"><input type="checkbox" class="row-chk" value="${c.id}"${state.checked.has(c.id) ? " checked" : ""}></td>`;
    const ops = sorting
      ? '<span class="muted">拖动中…</span>'
      : `<button class="mini" onclick="showDetail(${c.id})">详情</button>
        <button class="mini" onclick="editChannel(${c.id})">修改</button>
        <button class="mini" onclick="healthScanOne(${c.id})" title="单独探测该频道：核查有效性并更新分辨率/音视频">体检</button>`;
    return `<tr data-id="${c.id}" draggable="${sorting ? "true" : "false"}">
      ${sortCell}
      ${chkCell}
      <td>${idx}</td>
      <td>${esc(c.tvg_name || c.norm_name || "")}</td>
      <td>${esc(c.display_name || "")}</td>
      <td>${esc(c.group_title || "")}</td>
      <td>${esc(c.resolution || "")}</td>
      <td>${esc(c.video_codec || "")}</td>
      <td>${esc(c.frame_rate || "")}</td>
      <td>${hdrCell(c)}</td>
      <td>${audioCell(c)}</td>
      <td>${chanCell(c)}</td>
      <td>${cap}</td>
      <td>${status}${abn}</td>
      <td>${esc(c.last_online || "")}</td>
      <td class="ops">${ops}</td>
    </tr>`;
  }).join("");
  $("#ch-tbody").innerHTML = rows || '<tr><td colspan="16" class="muted">无数据</td></tr>';
  const pages = Math.max(1, Math.ceil(state.total / state.size));
  $("#p-info").textContent = `第 ${state.page}/${pages} 页 · 共 ${state.total} 条`;
  initCheckboxes();
  if (sorting) initDragSort();
  updateSelCount();
}

function updateSelCount() {
  const el = $("#sel-count");
  if (!el) return;
  const n = state.checked.size;
  el.textContent = n ? `已选 ${n} 项` : "";
  el.style.display = n ? "" : "none";
}

/* ---------- 列表导出（CSV，带 BOM 兼容 Excel） ---------- */
function downloadCsv(filename, headers, rows) {
  const esc1 = v => {
    const s = (v === null || v === undefined) ? "" : String(v);
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const lines = [headers.map(esc1).join(",")]
    .concat(rows.map(r => r.map(esc1).join(",")));
  // \uFEFF = UTF-8 BOM，保证 Excel 直接打开中文不乱码
  const blob = new Blob(["\uFEFF" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
  toast(`已导出 ${rows.length} 条 → ${filename}`);
}

const _ts = () => new Date().toISOString().slice(0, 16).replace("T", "-").replace(":", "");

async function exportChannels() {
  const p = new URLSearchParams();
  const q = $("#f-q").value.trim();
  if (q) p.set("q", q);
  if (q && $("#f-exact")?.checked) p.set("exact", "1");
  if ($("#f-group").value) p.set("group", $("#f-group").value);
  if ($("#f-res")?.value) p.set("res", $("#f-res").value);
  p.set("m3u_only", "1");
  if ($("#f-abn").checked) p.set("abnormal", "1");
  if ($("#f-disabled")?.checked) p.set("enabled", "0");
  p.set("page", "1"); p.set("size", "5000");
  const data = await api("/api/channels?" + p.toString());
  downloadCsv(`在用清单-${_ts()}.csv`,
    ["#", "标准名称", "备注名称（显示名）", "内部备注", "分组", "分辨率", "视频编码", "音频编码", "声道", "帧率", "动态范围", "回放", "状态", "最后在线", "地址"],
    (data.items || []).map((c, i) => [
      i + 1, c.tvg_name || c.norm_name || "", c.display_name || "", c.remark_name || "",
      c.group_title || "", c.resolution || "", c.video_codec || "",
      c.audio_codec || "", c.audio_channels || "", c.frame_rate || "",
      c.hdr || "",
      c.support_catchup ? "是" : "",
      (c.enabled ? "启用" : "禁用") + (c.abnormal ? "(异常)" : ""),
      c.last_online || "", c.url,
    ]));
}

async function exportCandidates() {
  const data = await api("/api/channels?change=1&page=1&size=5000");
  downloadCsv(`扫描变化-${_ts()}.csv`,
    ["#", "类型", "频道名称", "分辨率", "视频编码", "音频编码", "声道", "帧率", "动态范围", "回放", "地址"],
    (data.items || []).map((c, i) => [
      i + 1,
      c.change_type === "new" ? "新增" : c.change_type === "res" ? "参数变化" : "失效",
      c.remark_name || c.norm_name || "", c.resolution || "", c.video_codec || "",
      c.audio_codec || "", c.audio_channels || "", c.frame_rate || "", c.hdr || "",
      c.support_catchup ? "是" : "", c.url,
    ]));
}

async function exportBenchmark() {
  const p = new URLSearchParams();
  const q = $("#b-q").value.trim();
  if (q) p.set("q", q);
  if (q && $("#b-exact")?.checked) p.set("exact", "1");
  if ($("#b-res").value) p.set("resolution", $("#b-res").value);
  p.set("page", "1"); p.set("size", "5000");
  const data = await api("/api/benchmark-scan?" + p.toString());
  downloadCsv(`扫描清单未入库-${_ts()}.csv`,
    ["#", "频道名称", "分辨率", "视频编码", "音频编码", "声道", "帧率", "动态范围", "状态", "地址"],
    (data.items || []).map((c, i) => [
      i + 1, c.remark_name || "", c.resolution || "", c.video_codec || "",
      c.audio_codec || "", c.audio_channels || "", c.frame_rate || "",
      c.hdr || "", c.status || "", c.url,
    ]));
}

/* ---------- 拖动排序 ---------- */
function enterSortMode() {
  state.sortMode = true;
  $$(".col-sort").forEach(e => (e.style.display = ""));
  $("#btn-sort-mode").style.display = "none";
  $("#btn-sort-save").style.display = "";
  $("#btn-sort-cancel").style.display = "";
  $("#sort-tip").style.display = "";
  loadChannels();
}

function exitSortMode() {
  state.sortMode = false;
  $$(".col-sort").forEach(e => (e.style.display = "none"));
  $("#btn-sort-mode").style.display = "";
  $("#btn-sort-save").style.display = "none";
  $("#btn-sort-cancel").style.display = "none";
  $("#sort-tip").style.display = "none";
  loadChannels();
}

function initDragSort() {
  const tbody = $("#ch-tbody");
  let dragSet = null;   // 本次拖动涉及的行集合（支持多选整块拖动）
  $$("tr", tbody).forEach(tr => {
    tr.ondragstart = (e) => {
      // 拖动排序支持多选：若拖动行已被勾选，则把**所有勾选行**作为整体一起拖动；
      // 否则只拖动这一行。这样既可单行拖动，也可勾选多个后整块拖动。
      const chk = tr.querySelector(".row-chk");
      const checkedIds = [...state.checked];
      if (chk && chk.checked && checkedIds.length > 1) {
        dragSet = $$("tr", tbody).filter(r =>
          checkedIds.includes(parseInt(r.dataset.id, 10)));
      } else {
        dragSet = [tr];
      }
      dragSet.forEach(r => r.classList.add("dragging"));
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", tr.dataset.id); } catch (_) {}
    };
    tr.ondragend = () => {
      $$("tr", tbody).forEach(r => r.classList.remove("dragging"));
      dragSet = null;
    };
    tr.ondragover = (e) => {
      e.preventDefault();
      if (!dragSet || dragSet.includes(tr)) return;
      const rect = tr.getBoundingClientRect();
      const after = (e.clientY - rect.top) > rect.height / 2;
      // 把整块（按当前 DOM 顺序）插入到目标行前后
      const block = [...dragSet].sort((a, b) =>
        [...tbody.children].indexOf(a) - [...tbody.children].indexOf(b));
      const anchor = after ? tr.nextSibling : tr;
      block.forEach(r => tbody.insertBefore(r, anchor));
    };
  });
}

/* 勾选状态：跨页保留 + 全选联动 + 视觉着色 */
function initCheckboxes() {
  $$(".row-chk").forEach(c => {
    const id = parseInt(c.value, 10);
    c.onchange = () => {
      if (c.checked) state.checked.add(id); else state.checked.delete(id);
      syncChkAll();
    };
    c.closest("tr")?.classList.toggle("row-selected", c.checked);
  });
  const chkAll = $("#chk-all");
  if (chkAll) {
    chkAll.onchange = () => {
      $$(".row-chk").forEach(c => {
        const id = parseInt(c.value, 10);
        c.checked = chkAll.checked;
        if (chkAll.checked) state.checked.add(id); else state.checked.delete(id);
        c.closest("tr")?.classList.toggle("row-selected", c.checked);
      });
    };
    syncChkAll();
  }
}

function syncChkAll() {
  const all = $$(".row-chk");
  const chkAll = $("#chk-all");
  if (!chkAll) return;
  const on = all.filter(c => c.checked).length;
  chkAll.checked = all.length > 0 && on === all.length;
  chkAll.indeterminate = on > 0 && on < all.length;
}

async function saveSort() {
  const items = $$("#ch-tbody tr").map((tr, i) => ({
    id: parseInt(tr.dataset.id, 10), sort_order: i,
  }));
  if (!items.length) { toast("没有可保存的顺序"); return; }
  const r = await api("/api/channels/sort", {
    method: "POST", body: JSON.stringify({ items }),
  });
  toast(`已保存排序（${r.count} 条）`);
  exitSortMode();
  loadStats();
}

async function batchGroup() {
  const ids = $$(".row-chk:checked").map(c => parseInt(c.value, 10));
  if (!ids.length) { toast("请先勾选要改分组的频道"); return; }
  const groups = await loadGroupOptions();
  const v = await showGroupPicker(ids.length, groups);
  if (v === null) return;
  const r = await api("/api/channels/group", {
    method: "POST", body: JSON.stringify({ ids, group_title: v }),
  });
  toast(`已把 ${r.count} 个频道改为「${v || "未分组"}」`);
  exitSortMode();
  loadGroups(); loadStats();
}

/* 批量禁用：勾选频道统一禁用（从订阅排除），提示逻辑与单个一致 */
async function batchDisable() {
  const ids = $$(".row-chk:checked").map(c => parseInt(c.value, 10));
  if (!ids.length) { toast("请先勾选要禁用的频道"); return; }
  const v = await showModal({
    title: "确认批量禁用",
    body: `确定禁用选中的 ${ids.length} 个频道吗？\n\n`
      + `· 禁用后这些频道会从订阅（m3u 输出）中排除\n`
      + `· 数据仍保留，可随时重新启用\n`
      + `· 如需要，可勾选下方选项先备份当前清单`,
    buttons: [
      { label: "取消", value: null },
      { label: "不备份，直接禁用", value: "nobk" },
      { label: "备份后禁用", value: "bk", cls: "primary" },
    ],
  });
  if (v !== "bk" && v !== "nobk") return;
  if (v === "bk") {
    await api("/api/backups/create", { method: "POST" });
  }
  let done = 0;
  for (const id of ids) {
    await api(`/api/channels/${id}/disable`, { method: "POST" });
    done++;
  }
  toast(`已禁用 ${done} 个频道${v === "bk" ? "（已备份）" : ""}`);
  state.checked.clear();
  loadChannels(); loadStats();
}

/* 批量启用：勾选频道统一启用（重新加入订阅） */
async function batchEnable() {
  const ids = $$(".row-chk:checked").map(c => parseInt(c.value, 10));
  if (!ids.length) { toast("请先勾选要启用的频道"); return; }
  const v = await showModal({
    title: "确认批量启用",
    body: `确定启用选中的 ${ids.length} 个频道吗？\n\n`
      + `· 启用后这些频道会重新加入订阅（m3u 输出）\n`
      + `· 如需要，可勾选下方选项先备份当前清单`,
    buttons: [
      { label: "取消", value: null },
      { label: "不备份，直接启用", value: "nobk" },
      { label: "备份后启用", value: "bk", cls: "primary" },
    ],
  });
  if (v !== "bk" && v !== "nobk") return;
  if (v === "bk") {
    await api("/api/backups/create", { method: "POST" });
  }
  let done = 0;
  for (const id of ids) {
    await api(`/api/channels/${id}/enable`, { method: "POST" });
    done++;
  }
  toast(`已启用 ${done} 个频道${v === "bk" ? "（已备份）" : ""}`);
  state.checked.clear();
  loadChannels(); loadStats();
}

/* 批量删除：勾选频道统一删除（失效彻底删除，其余退库到扫描清单），提示逻辑与单个一致 */
async function batchDelete() {
  const ids = $$(".row-chk:checked").map(c => parseInt(c.value, 10));
  if (!ids.length) { toast("请先勾选要删除的频道"); return; }
  const v = await showModal({
    title: "⚠️ 确认批量删除",
    body: `确定删除选中的 ${ids.length} 个频道吗？\n\n`
      + `· 失效频道会被彻底删除\n`
      + `· 其余频道会退库到「扫描清单未入库」（默认仍有效）\n`
      + `· 如需要，可勾选下方选项先备份当前清单`,
    buttons: [
      { label: "取消", value: null },
      { label: "不备份，直接删除", value: "nobk" },
      { label: "备份后删除", value: "bk", cls: "danger" },
    ],
  });
  if (v !== "bk" && v !== "nobk") return;
  const bk = v === "bk" ? 1 : 0;
  if (bk) {
    await api("/api/backups/create", { method: "POST" });
  }
  let done = 0, frozen = false;
  for (const id of ids) {
    const r = await api(`/api/channels/${id}?backup=${bk}`, { method: "DELETE" });
    done++;
    if (r && r.frozen) frozen = true;
  }
  toast(`已删除 ${done} 个频道${bk ? "（已备份）" : ""}`);
  state.checked.clear();
  loadChannels(); loadStats(); loadBenchmarkScan?.();
  if (frozen) { toast("频道变化已处理完成，已自动固化基准"); loadBaseline?.(); }
}

async function loadGroupOptions() {
  try {
    const d = await api("/api/groups");
    return d.items || [];
  } catch (e) { return []; }
}

/* ---------------------------------------------------------------
   分组选择控件（替代 input+datalist）
   背景：浏览器 <datalist> 在输入框**已有值**时只显示与该值匹配的选项，
        导致「修改频道」「纳入清单」里选着「地方卫视」时点三角箭头
        看不到其它分组，必须先清空才能选/填。
   方案：改成 <select>（列出全部已有分组）+「➕ 自定义分组…」选项，
        选中自定义时再展开输入框填新分组名。
   用法：HTML 用 groupFieldHTML(id, groups, value, placeholder)；
        弹窗渲染后调 groupFieldValue(id) 取值。
--------------------------------------------------------------- */
const GROUP_CUSTOM = "__custom__";

function groupFieldHTML(id, groups, value, placeholder) {
  const cur = String(value || "").trim();
  const list = (groups || []).map(g => String(g).trim()).filter(Boolean);
  const isKnown = !!cur && list.includes(cur);
  const useCustom = !!cur && !isKnown;      // 当前值不在已有分组里 → 走自定义态
  const opts = [`<option value="">${esc(placeholder || "— 请选择分组 —")}</option>`]
    .concat(list.map(g =>
      `<option value="${escAttr(g)}"${g === cur ? " selected" : ""}>${esc(g)}</option>`))
    .concat([`<option value="${GROUP_CUSTOM}">➕ 自定义分组…</option>`])
    .join("");
  return `<select id="${id}" class="group-sel" onchange="groupSelChange('${id}')">${opts}</select>
    <input id="${id}-custom" class="group-custom" placeholder="输入新分组名"
      style="display:${useCustom ? "" : "none"}"
      value="${useCustom ? escAttr(cur) : ""}">`;
}

/* 切换「自定义分组」输入框的显隐 */
function groupSelChange(id) {
  const sel = document.getElementById(id);
  const inp = document.getElementById(id + "-custom");
  if (!sel || !inp) return;
  const custom = sel.value === GROUP_CUSTOM;
  inp.style.display = custom ? "" : "none";
  if (custom) inp.focus();
}

/* 读取分组控件当前值（select 命中已有分组 → 直接返回；自定义态 → 取输入框） */
function groupFieldValue(id) {
  const sel = document.getElementById(id);
  if (!sel) return "";
  if (sel.value === GROUP_CUSTOM) {
    const inp = document.getElementById(id + "-custom");
    return String((inp && inp.value) || "").trim();
  }
  return String(sel.value || "").trim();
}


/* 刷新「分组」筛选下拉（同时缓存到 state.groups 供其它处使用） */
async function loadGroups() {
  const items = await loadGroupOptions();
  state.groups = items;
  const sel = $("#f-group");
  if (!sel) return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部分组</option>' +
    items.map(g => `<option value="${escAttr(g)}">${esc(g)}</option>`).join("");
  if (cur && items.includes(cur)) sel.value = cur;
  markSelect(sel);
}

/* 下拉有选中值时加 has-value 高亮，便于辨别是否已选 */
function markSelect(sel) {
  if (!sel) return;
  sel.classList.toggle("has-value", !!sel.value);
}

/* 分组选择对话框：下拉已有分组 + 可输入新分组 */
function showGroupPicker(n, groups) {
  return new Promise(resolve => {
    const modal = $("#modal");
    const box = modal.querySelector(".modal-box");
    if (box) box.classList.remove("wide");
    $("#modal-title").textContent = `修改分组（已选 ${n} 个频道）`;
    const opts = groups.map(g =>
      `<option value="${escAttr(g)}">${esc(g)}</option>`).join("");
    $("#modal-body").innerHTML =
      `<div class="fieldblock"><label>选择已有分组
        <select id="gp-sel"><option value="">— 选择 —</option>${opts}</select></label>
        <label style="margin-top:10px">或输入新分组名
        <input id="gp-new" placeholder="如：高清频道 / 地方频道 / 本地频道"></label>
        <p class="hint">留空表示归入「未分组」。</p></div>`;
    const act = $("#modal-actions");
    act.innerHTML = "";
    const mk = (label, cls, fn, val) => {
      const b = document.createElement("button");
      b.className = "btn " + (cls || "");
      b.textContent = label;
      b.onclick = () => { modal.style.display = "none"; fn(val); };
      act.appendChild(b);
      return b;
    };
    mk("取消", "", resolve, null);
    mk("确定", "primary", () => {
      const nv = ($("#gp-new").value || "").trim();
      const sv = ($("#gp-sel").value || "").trim();
      resolve(nv || sv);
    });
    $("#gp-sel").onchange = () => {
      if ($("#gp-sel").value) $("#gp-new").value = "";
    };
    modal.style.display = "flex";
  });
}

/* 分组排序：弹出按当前展示顺序的分组列表，拖动整组调整位置，组内顺序不变 */
async function openGroupSort() {
  let groups = [];
  try {
    const d = await api("/api/groups?ordered=1");
    groups = d.items || [];
  } catch (e) { groups = []; }
  if (!groups.length) { toast("没有可排序的分组"); return; }

  const modal = $("#modal");
  const box = modal.querySelector(".modal-box");
  if (box) box.classList.remove("wide");
  $("#modal-title").textContent = "分组排序（整组拖动，组内顺序不变）";

  const rowsHtml = groups.map((g, i) => `
    <div class="gsort-row" draggable="true" data-g="${escAttr(g)}">
      <span class="gsort-handle" title="拖动">⋮⋮</span>
      <span class="gsort-name">${esc(g)}</span>
      <span class="gsort-count" id="gs-cnt-${i}"></span>
    </div>`).join("");

  $("#modal-body").innerHTML = `
    <p class="hint">拖动下方分组调整整体顺序；每个分组内的频道保持原有先后，不会被打乱。</p>
    <div id="gsort-list" class="gsortlist">${rowsHtml}</div>`;

  // 回填每组频道数
  try {
    const d = await api("/api/channels?m3u_only=1&size=1000");
    const items = d.items || [];
    const cnt = {};
    items.forEach(c => {
      const g = c.group_title || "未分组";
      cnt[g] = (cnt[g] || 0) + 1;
    });
    groups.forEach((g, i) => {
      const el = $(`#gs-cnt-${i}`);
      if (el) el.textContent = `${cnt[g] ?? 0} 个频道`;
    });
  } catch (e) { /* 忽略计数失败 */ }

  // 拖动排序
  const list = $("#gsort-list");
  let dragRow = null;
  list.querySelectorAll(".gsort-row").forEach(row => {
    row.ondragstart = (e) => {
      dragRow = row;
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", row.dataset.g); } catch (_) {}
    };
    row.ondragend = () => { row.classList.remove("dragging"); dragRow = null; };
    row.ondragover = (e) => {
      e.preventDefault();
      if (!dragRow || dragRow === row) return;
      const rect = row.getBoundingClientRect();
      const after = (e.clientY - rect.top) > rect.height / 2;
      list.insertBefore(dragRow, after ? row.nextSibling : row);
    };
  });

  const act = $("#modal-actions");
  act.innerHTML = "";
  const mk = (label, cls, fn) => {
    const b = document.createElement("button");
    b.className = "btn " + (cls || "");
    b.textContent = label;
    b.onclick = () => { modal.style.display = "none"; fn(); };
    act.appendChild(b);
    return b;
  };
  mk("取消", "");
  mk("保存分组顺序", "primary", async () => {
    const order = [...list.querySelectorAll(".gsort-row")].map(r => r.dataset.g);
    try {
      const r = await api("/api/groups/order", {
        method: "POST", body: JSON.stringify({ groups: order }),
      });
      toast(`已保存分组顺序（${r.count} 个频道重排）`);
      loadChannels(); loadStats();
    } catch (e) { toast("保存失败：" + (e.message || e)); }
  });
  modal.style.display = "flex";
}

/* ---------- 频道变化 ---------- */
const cstate = { page: 1, size: 100, total: 0 };

/* 变化清单的比对基准提示：相对「扫描清单 vN」 */
async function refreshChangeBase() {
  const el = $("#chg-base");
  if (!el) return;
  try {
    const s = await api("/api/scan-list/stats");
    el.textContent = s.baseline_version ? `（v${s.baseline_version}）` : "（尚未固化，用当前明细）";
  } catch (e) { el.textContent = ""; }
}

async function loadCandidates() {
  refreshChangeBase();
  const p = new URLSearchParams();
  p.set("change", "1");
  p.set("page", cstate.page); p.set("size", cstate.size);
  const data = await api("/api/channels?" + p.toString());
  cstate.total = data.total;
  // 缓存本条数据，供「改名」按钮生成建议名（未知频道-分辨率-视频-音频）
  window.__candCache = {};
  data.items.forEach(c => { window.__candCache[String(c.id)] = c; });
  const rows = data.items.map((c, i) => {
    const idx = (cstate.page - 1) * cstate.size + i + 1;
    const isNew = c.change_type === "new";
    const isRes = c.change_type === "res";
    const isMissing = c.change_type === "missing";
    const typeBadge = isNew
      ? '<span class="badge b-new">新增</span>'
      : isRes
        ? '<span class="badge b-res">参数变化</span>'
        : isMissing
          ? '<span class="badge b-missing">缺失登记</span>'
          : '<span class="badge b-abn">失效</span>';
    const cap = c.support_catchup
      ? `<span class="badge b-cap">${esc(c.catchup_slug || "有")}</span>`
      : '<span class="muted">-</span>';
    // 分辨率列：参数变化类显式展示六项 旧 → 新（用 prev_meta / prev_resolution）
    const resCell = isRes
      ? `<td class="delta">${techDeltaCell(c)}</td>`
      : `<td>${esc(c.resolution || (isNew ? "待扫描" : ""))}</td>`;
    let actions;
    if (isNew) {
      actions = `<button class="mini" onclick="renameCand(${c.id},'${escAttr(c.remark_name || "")}')">改名</button>
         <button class="mini" onclick="setGroup(${c.id},'${escAttr(c.group_title || "待分组")}')">设分组</button>
         <button class="mini primary" onclick="adoptCand(${c.id})">纳入清单</button>
         <button class="mini danger" onclick="ignoreNewCand(${c.id})">忽略</button>`;
    } else if (isRes) {
      actions = `<button class="mini primary" onclick="adoptCand(${c.id})">保留新分辨率</button>
         <button class="mini" onclick="ignoreChange(${c.id})">忽略（回滚）</button>
         <button class="mini danger" onclick="deleteLive(${c.id},'res')">退库</button>`;
    } else if (isMissing) {
      actions = `<button class="mini primary" onclick="reconcileChannel(${c.id})">补登记</button>
         <button class="mini danger" onclick="deleteLive(${c.id},'missing')">退库</button>`;
    } else {
      actions = `<button class="mini danger" onclick="deleteLive(${c.id},'dead')">从清单删除</button>
         <button class="mini" onclick="ignoreChange(${c.id})">忽略</button>`;
    }
    return `<tr>
      <td>${idx}</td>
      <td>${typeBadge}</td>
      <td>${esc(c.remark_name || c.norm_name)}</td>
      ${resCell}
      <td>${esc(c.video_codec || "")}</td>
      <td>${audioCell(c)}</td>
      <td>${chanCell(c)}</td>
      <td>${esc(c.frame_rate || "")}</td>
      <td>${hdrCell(c, true)}</td>
      <td class="url">${esc(c.url)}</td>
      <td>${cap}</td>
      <td>${actions}</td>
    </tr>`;
  }).join("");
  $("#cand-tbody").innerHTML = rows ||
    '<tr><td colspan="12" class="muted">无频道变化（正常状态：扫描未发现清单外新增、失效或分辨率变化）</td></tr>';
  const pages = Math.max(1, Math.ceil(cstate.total / cstate.size));
  $("#cp-info").textContent = `第 ${cstate.page}/${pages} 页 · 共 ${cstate.total} 条`;
}

/* ---------- 候选频道：基准扫描未入库 ---------- */
const bstate = { page: 1, size: 100, total: 0, checked: new Set() };

function initSubtabs() {
  $$(".subtab").forEach(btn => {
    btn.onclick = () => {
      $$(".subtab").forEach(b => b.classList.toggle("active", b === btn));
      const sub = btn.dataset.sub;
      $("#sub-change").classList.toggle("active", sub === "change");
      $("#sub-bench").classList.toggle("active", sub === "bench");
      if (sub === "bench") loadBenchmarkScan();
    };
  });
}

async function loadBenchmarkScan() {
  const p = new URLSearchParams();
  const q = $("#b-q").value.trim();
  if (q) p.set("q", q);
  if (q && $("#b-exact")?.checked) p.set("exact", "1");
  if ($("#b-res").value) p.set("resolution", $("#b-res").value);
  if ($("#b-abn")?.checked) p.set("abnormal", "1");
  p.set("page", bstate.page); p.set("size", bstate.size);
  let data;
  try {
    data = await api("/api/benchmark-scan?" + p.toString());
  } catch (err) {
    // 关键：接口报错时必须**显示原因**，绝不留白（旧版静默失败导致整块空白）
    const msg = (err && err.message) ? String(err.message).slice(0, 600) : String(err);
    $("#bench-tbody").innerHTML =
      `<tr><td colspan="11" class="muted">加载失败：${esc(msg)}</td></tr>`;
    const bi = $("#b-info"); if (bi) bi.textContent = "加载失败";
    const dg = $("#bench-diag");
    if (dg) {
      dg.style.display = "";
      dg.innerHTML = "⚠️ 接口 /api/benchmark-scan 返回错误：<br><code>"
        + esc(msg) + "</code><br>可点「重新导入」从源清单重建后再重试。";
    }
    console.error("[bench] 加载失败", err);
    return;
  }
  if (data && data.error) {
    const dg = $("#bench-diag");
    if (dg) {
      dg.style.display = "";
      dg.innerHTML = "⚠️ 后端处理异常：" + esc(String(data.error));
      if (data.traceback) dg.innerHTML += "<br><pre class='errpre'>"
        + esc(String(data.traceback)) + "</pre>";
    }
  }
  bstate.total = data.total || 0;
  bstate.rows = data.items || [];          // 本页数据（健康扫描默认选中本页用）
  window.__benchCache = {};
  data.items.forEach(it => { window.__benchCache[it.url] = it; });
  const dash = '<span class="muted">-</span>';
  const rows = data.items.map((c, i) => {
    const idx = (bstate.page - 1) * bstate.size + i + 1;
    const isOff = (c.status || "") === "offline";
    // 视频/音频/声道/帧率/状态：暂为预留列，扫描后回填（当前为空显示 -）
    return `<tr data-url="${escAttr(c.url)}">
      <td class="col-chk"><input type="checkbox" class="bench-chk" value="${escAttr(c.url)}"${bstate.checked.has(c.url) ? " checked" : ""}></td>
      <td>${idx}</td>
      <td>${esc(c.remark_name || c.norm_name || "")}</td>
      <td>${esc(c.resolution || "")}</td>
      <td>${c.video_codec ? esc(c.video_codec) : dash}</td>
      <td>${audioCell(c, true)}</td>
      <td>${chanCell(c, true)}</td>
      <td>${c.frame_rate ? esc(c.frame_rate) : dash}</td>
      <td>${hdrCell(c, true)}</td>
      <td>${isOff ? '<span class="badge b-abn">不在线</span>'
                 : c.status ? esc(c.status) : dash}</td>
      <td class="url">${esc(c.url)}</td>
      <td>${c.include_xlsx ? '<span class="badge b-cap">xlsx标记是</span>' : '<span class="muted">未纳入</span>'}</td>
      <td class="ops"><button class="mini primary" onclick="promoteUrl('${escAttr(c.url)}')"
        title="把该频道加入候选清单">加入候选</button><button class="mini" onclick="editScanItem('${escAttr(c.url)}')"
        title="修改该频道的备注名称与预设分组">修改</button><button class="mini" onclick="healthScanUrl('${escAttr(c.url)}')"
        title="探测该地址：核查有效性并更新分辨率/音视频">体检</button>${
        isOff ? `<button class="mini danger" onclick="delScanUrl('${escAttr(c.url)}')"
          title="从扫描清单删除该频道">删除</button>` : ""
      }</td>
    </tr>`;
  }).join("");
  $("#bench-tbody").innerHTML = rows ||
    '<tr>  <td colspan="13" class="muted">扫描清单中已无未入库频道。'
    + '若预期应有数据，点「重新导入」从源清单重建后再比对。</td></tr>';
  const pages = Math.max(1, Math.ceil(bstate.total / bstate.size));
  $("#b-info").textContent = `第 ${bstate.page}/${pages} 页 · 共 ${bstate.total} 条`;
  renderBenchStats(data.stats);
  renderBenchDiag(data);
  // 分辨率下拉：用**全量统计**（分辨率分布）填充，而不是当前筛选后的本页数据
  // —— 否则选中 1080P 后本页全是 1080P，其它选项会"消失"。
  const resSel = $("#b-res"), curRes = resSel.value;
  const dist = (data.stats && data.stats.resolution_dist) || [];
  const resSet = dist.map(d => d.resolution).filter(r => r && r !== "未知");
  resSel.innerHTML = '<option value="">全部分辨率</option>' +
    resSet.map(r => `<option value="${escAttr(r)}"${r === curRes ? " selected" : ""}>${esc(r)}</option>`).join("");
  markSelect(resSel);
  initBenchCheckboxes();
  updateBenchSel();
}

/* 扫描清单统计条：总量 / 已入库 / 未入库 / 入库率 */
function renderBenchStats(stats) {
  const el = $("#bench-stats");
  if (!el) return;
  if (!stats) { el.innerHTML = ""; return; }
  const pct = stats.total ? (stats.included * 100 / stats.total).toFixed(1) : "0.0";
  el.innerHTML = `
    <div class="statcard"><div class="sv">${stats.total}</div><div class="sl">扫描频道总数</div></div>
    <div class="statcard ok"><div class="sv">${stats.included}</div><div class="sl">已入库</div></div>
    <div class="statcard warn"><div class="sv">${stats.excluded}</div><div class="sl">未入库</div></div>
    <div class="statcard"><div class="sv">${pct}%</div><div class="sl">入库率</div></div>`;
}

/* 扫描清单数据源诊断：为空/异常时给出明确原因，避免"只显示无数据"
   注意：后端 DAO 化后字段已改为 xlsx_exists / xlsx_readable / xlsx_readonly，
   此处用 ?? 兼容旧字段名，避免误报「未找到文件」。 */
function renderBenchDiag(data) {
  const el = $("#bench-diag");
  if (!el) return;
  const src = data.source || {};
  const exists   = src.xlsx_exists   ?? src.exists;
  const readable = src.xlsx_readable ?? src.readable;
  const readonly = src.xlsx_readonly ?? src.readonly;
  const dbTotal  = src.db_total ?? 0;
  const problems = [];
  if (!exists) {
    problems.push(`未找到扫描清单文件：<code>${esc(src.path || "")}</code>`);
  } else if (!readable) {
    problems.push(`扫描清单无法读取：${esc(src.read_error || "未知错误")}`);
  }
  if (readable && readonly) {
    problems.push("扫描清单文件为<b>只读</b>（Docker 挂载 <code>源数据:ro</code>）。"
      + "当前版本订阅状态已<b>落库管理</b>，此项不再影响入库标记；"
      + "建议改为可写挂载以便首次导入。");
  }
  if (!data.mark_synced) {
    problems.push(`订阅状态同步失败：${esc(data.sync_error || "")}`);
  }
  if (dbTotal === 0) {
    problems.push("扫描清单数据库为空，正尝试从源文件初始化…"
      + "若持续为空，请检查 <code>源数据/原始扫描数据.xlsx</code> 是否存在。");
  }
  if (data.total === 0 && dbTotal > 0) {
    problems.push(`扫描清单共 ${dbTotal} 条，<b>全部已入库</b>（无未入库频道）。`);
  }
  if (!problems.length) { el.style.display = "none"; el.innerHTML = ""; return; }
  el.style.display = "";
  el.innerHTML = "⚠️ 提示：" + problems.join("<br>");
}

function initBenchCheckboxes() {
  $$(".bench-chk", $("#bench-tbody")).forEach(chk => {
    chk.onchange = () => {
      const url = chk.value;
      if (chk.checked) bstate.checked.add(url); else bstate.checked.delete(url);
      chk.closest("tr").classList.toggle("row-selected", chk.checked);
      syncBenchAll();
      updateBenchSel();
    };
    chk.closest("tr").classList.toggle("row-selected", chk.checked);
  });
  const all = $("#b-chk-all");
  if (all) all.onchange = () => {
    $$(".bench-chk", $("#bench-tbody")).forEach(chk => {
      chk.checked = all.checked;
      const url = chk.value;
      if (all.checked) bstate.checked.add(url); else bstate.checked.delete(url);
      chk.closest("tr").classList.toggle("row-selected", chk.checked);
    });
    updateBenchSel();
  };
  syncBenchAll();
}

function syncBenchAll() {
  const all = $("#b-chk-all");
  if (!all) return;
  const chks = $$(".bench-chk", $("#bench-tbody"));
  const checked = chks.filter(c => c.checked).length;
  all.checked = chks.length > 0 && checked === chks.length;
  all.indeterminate = checked > 0 && checked < chks.length;
}

function updateBenchSel() {
  const el = $("#b-sel");
  if (!el) return;
  const n = bstate.checked.size;
  el.textContent = n ? `已选 ${n} 项` : "";
  el.style.display = n ? "" : "none";
}

/* ================= 健康扫描（单频道 / 多选 / 本页全选） =================
   对指定频道执行 ffprobe 探测：核查有效性 + 获取并更新 分辨率/视频/音频/声道/帧率。
   与「全量扫描」不同：不产生频道变化、不触发风险告警、不固化基准、不改名。 */
const HEALTH = { running: false, taskId: "" };

function healthProg(show, cur, total) {
  const box = $("#health-prog");
  if (!box) return;
  box.style.display = show ? "flex" : "none";
  if (!show) return;
  const pct = total ? Math.min(100, (cur / total * 100)) : 0;
  const bar = $("#hprog-bar"); if (bar) bar.style.width = pct.toFixed(1) + "%";
  const tx = $("#hprog-text"); if (tx) tx.textContent = `已完成 ${cur} / ${total}`;
  const stop = $("#hprog-stop");
  if (stop) stop.style.display = HEALTH.running ? "" : "none";
  const cl = $("#hprog-close"); if (cl) cl.style.display = "none";
}

async function healthScan({ ids = [], urls = [], scopeHint = "", reload = null }) {
  if (HEALTH.running) { toast("已有体检任务在进行中"); return; }
  const n = ids.length + urls.length;
  if (!n) { toast("请先选择要体检的频道"); return; }

  const v = await showModal({
    title: "健康扫描",
    body: `将对 ${n} 个频道${scopeHint ? `（${scopeHint}）` : ""}执行 ffprobe 探测：\n\n`
      + `· 核查频道是否有效 —— 探测失败的会标记为「异常」\n`
      + `· 获取并更新 分辨率 / 视频 / 音频 / 声道 / 帧率\n`
      + `· 不产生频道变化、不改动名称与 tvg-id、不固化基准\n\n`
      + `频道较多时需要几十秒到数分钟，期间可继续浏览其它页签。`,
    buttons: [{ label: "取消", value: null }, { label: "开始体检", value: "go", cls: "primary" }],
  });
  if (v !== "go") return;

  let st;
  try {
    st = await api("/api/probe/start", {
      method: "POST", body: JSON.stringify({ ids, urls }),
    });
  } catch (e) {
    toast("启动失败：" + (e.message || e));
    return;
  }
  if (st.warning) toast("探测环境告警：" + st.warning);

  HEALTH.running = true;
  HEALTH.taskId = st.task_id || "";
  healthProg(true, 0, st.total);
  let last = null;
  try {
    for (let i = 0; i < 900; i++) {          // 最多轮询 30 分钟
      await new Promise(r => setTimeout(r, 1000));
      let s;
      try { s = await api("/api/probe/status?task_id=" + st.task_id); }
      catch (e) { last = { ok: false, error: "查询进度失败：" + (e.message || e) }; break; }
      healthProg(true, s.finished || 0, s.total || 0);
      if (s.done || s.error || s.cancelled) { last = s; break; }
    }
  } finally {
    HEALTH.running = false;
  }
  const cl = $("#hprog-close"); if (cl) cl.style.display = "";
  const stop = $("#hprog-stop"); if (stop) stop.style.display = "none";
  if (!last) last = { ok: false, error: "体检超时" };
  if (last.cancelled && !last.error) {
    // 用户中途停止：只提示已停止，不弹完整结果窗
    const done = last.finished || 0, total = last.total || 0;
    toast(`健康扫描已停止：已探测 ${done}/${total}（在线 ${last.online || 0}，失败 ${last.offline || 0}）`);
  } else {
    showHealthResult(last);
  }
  if (reload) reload();
  loadStats();
}

function showHealthResult(s) {
  const items = s.items || [];
  const okN = items.filter(x => x.ok).length;
  const badN = items.length - okN;
  const chg = items.filter(x => (x.changed || []).length);
  const rows = items.map(x => `<tr>
      <td>${x.ok ? '<span class="badge b-ok">在线</span>'
                 : '<span class="badge b-abn">失败</span>'}</td>
      <td>${esc(x.name || "")}</td>
      <td>${esc(x.resolution || "-")}</td>
      <td>${esc(x.video_codec || "-")}</td>
      <td>${audioCell(x)}</td>
      <td>${chanCell(x)}</td>
      <td>${esc(x.frame_rate || "-")}</td>
      <td>${x.audio_protected
              ? '<span class="badge b-cap" title="本次只探到 1 条音轨，疑似采样漏轨，已保留原有多音轨记录">多音轨保护</span>'
              : ""}
          ${(x.changed || []).length
              ? '<span class="badge b-cap">已更新 ' + esc((x.changed || []).join("、")) + '</span>'
              : (x.ok ? (!x.audio_protected ? '<span class="muted">无变化</span>' : "")
                      : '<span class="muted">' + esc(String(x.error || "").slice(0, 60)) + '</span>')}</td>
    </tr>`).join("");
  const body = `
    <div class="statsrow">
      <div class="statcard"><div class="sv">${items.length}</div><div class="sl">体检总数</div></div>
      <div class="statcard ok"><div class="sv">${okN}</div><div class="sl">在线</div></div>
      <div class="statcard warn"><div class="sv">${badN}</div><div class="sl">探测失败</div></div>
      <div class="statcard"><div class="sv">${chg.length}</div><div class="sl">参数有更新</div></div>
      <div class="statcard"><div class="sv">${items.filter(x => normTracks(x.audio_tracks).length > 1).length}</div><div class="sl">多音轨频道</div></div>
    </div>
    ${s.error ? `<div class="banner warn">任务异常：${esc(s.error)}</div>` : ""}
    ${!s.items ? '<div class="banner warn">未拿到明细结果。</div>' : `
    <div class="tablewrap" style="max-height:360px;overflow:auto">
      <table><thead><tr><th>状态</th><th>名称</th><th>分辨率</th><th>视频</th>
        <th>音频</th><th>声道</th><th>帧率</th><th>结果</th></tr></thead>
      <tbody>${rows}</tbody></table>
    </div>`}`;
  showModal({ title: "健康扫描结果", body, html: true, wide: true,
              buttons: [{ label: "知道了", value: "ok", cls: "primary" }] });
}

/* 单个体检：在用清单（按主键） */
function healthScanOne(id) { healthScan({ ids: [id], reload: loadChannels }); }

/* 单个体检：候选频道（按地址） */
function healthScanUrl(url) {
  healthScan({ urls: [url], reload: () => { loadBenchmarkScan(); } });
}

/* 批量体检：在用清单（勾选优先，未勾选则默认本页全部） */
function healthScanLive() {
  const ids = state.checked.size
    ? [...state.checked]
    : (state.rows || []).map(r => r.id);
  healthScan({
    ids, scopeHint: state.checked.size ? "已勾选" : "本页全部",
    reload: () => { state.checked.clear(); loadChannels(); },
  });
}

/* 批量体检：候选频道（勾选优先，未勾选则默认本页全部） */
function healthScanBench() {
  const urls = bstate.checked.size
    ? [...bstate.checked]
    : (bstate.rows || []).map(r => r.url);
  healthScan({
    urls, scopeHint: bstate.checked.size ? "已勾选" : "本页全部",
    reload: () => { bstate.checked.clear(); loadBenchmarkScan(); },
  });
}

async function benchAdopt() {
  if (!bstate.checked.size) { toast("请先勾选要加入的频道"); return; }
  const urls = [...bstate.checked];
  const v = await showModal({
    title: "加入候选清单",
    body: `确定把选中的 ${urls.length} 个频道加入「候选清单」吗？\n\n`
      + `· 频道会先进入「候选清单」，在那里主动「纳入清单」后才进入在用清单\n`
      + `· 若在候选清单里点「忽略」，会回到本列表\n`,
    buttons: [{ label: "取消", value: null }, { label: "确认加入", value: "go", cls: "primary" }],
  });
  if (v !== "go") return;
  try {
    const r = await api("/api/scan-list/promote", {
      method: "POST", body: JSON.stringify({ urls }),
    });
    toast(r.msg || "已加入候选清单");
  } catch (e) {
    toast("加入失败：" + (e.message || e));
    return;
  }
  bstate.checked.clear();
  loadBenchmarkScan(); loadCandidates(); loadStats();
}

/* 单条加入候选清单（扫描清单未入库行内按钮） */
async function promoteUrl(url) {
  try {
    const r = await api("/api/scan-list/promote", {
      method: "POST", body: JSON.stringify({ urls: [url] }),
    });
    toast(r.msg || "已加入候选清单");
  } catch (e) {
    toast("加入失败：" + (e.message || e));
  }
  loadBenchmarkScan(); loadCandidates(); loadStats();
}

/* 修改「扫描清单未入库」频道：编辑备注名称 / 预设分组（**不含删除**，
   删除按钮只在频道失效时出现，见 loadBenchmarkScan 的 isOff 分支） */
async function editScanItem(url) {
  const c = (window.__benchCache || {})[url] || {};
  let groups = [];
  try { groups = await loadGroupOptions(); } catch (e) { groups = []; }
  const tech = [c.resolution, c.video_codec,
    c.audio_codec ? (c.audio_channels ? `${c.audio_codec}_${c.audio_channels}` : c.audio_codec) : ""]
    .filter(Boolean).join("-");
  const body = `
    <div class="fieldblock">
      <div class="adopt-tech">
        <span>地址</span><code>${esc(url)}</code>
        ${tech ? `<span>技术参数</span><code>${esc(tech)}</code>` : ""}
        <span>状态</span><code>${esc(c.status || "未探测")}</code>
      </div>
      <label>频道名称（remark_name）
        <input id="si-name" value="${escAttr(c.remark_name || "")}" placeholder="例如：示例频道"></label>
      <label>分组（group-title，入库前预设）
        ${groupFieldHTML("si-group", groups, c.group_title || "", "— 请选择分组 —")}</label>
      <p class="hint">这里只改「扫描清单未入库」的名称与分组，不动分辨率 / 音视频等扫描结果。
        点「加入候选」后，名称与分组会带入候选清单，并可在「纳入清单」弹窗里继续修改。</p>
    </div>`;
  const v = await showModal({
    title: "修改频道（扫描清单未入库）", body, html: true, wide: true,
    buttons: [
      { label: "取消", value: null },
      { label: "保存", value: "save", cls: "primary" },
    ],
  });
  if (v !== "save") return;
  try {
    const r = await api("/api/scan-list/item/edit", {
      method: "POST",
      body: JSON.stringify({
        url,
        remark_name: (($("#si-name") || {}).value || "").trim(),
        group_title: groupFieldValue("si-group"),
      }),
    });
    toast(r.msg || "已保存");
  } catch (e) {
    toast("保存失败：" + (e.message || e));
  }
  loadBenchmarkScan();
}

/* 从扫描清单删除单个未入库频道（异常频道）：弹确认，可选备份 */
async function delScanUrl(url) {
  const c = (window.__benchCache || {})[url] || {};
  const label = c.remark_name || c.norm_name || url;
  const v = await showModal({
    title: "⚠️ 删除扫描清单频道",
    body: `确定从「扫描清单未入库」中删除该频道吗？\n\n`
      + `<code>${esc(label)}</code>\n<code>${esc(url)}</code>\n\n`
      + `· 删除后该地址不再出现在扫描清单\n`
      + `· 如勾选「同时备份」，会先备份一份扫描清单`,
    buttons: [
      { label: "取消", value: null },
      { label: "删除（不备份）", value: "del", cls: "danger" },
      { label: "删除并备份", value: "delbk", cls: "primary" },
    ],
    html: true,
  });
  if (v !== "del" && v !== "delbk") return;
  try {
    const r = await api("/api/scan-list/delete", {
      method: "POST", body: JSON.stringify({ urls: [url], backup: v === "delbk" ? 1 : 0 }),
    });
    toast(r.msg || "已删除");
  } catch (e) {
    toast("删除失败：" + (e.message || e));
  }
  loadBenchmarkScan(); loadStats();
}

/* 纳入清单：先弹编辑框（频道名称 / 备注名称 / tvg-id / 标准名称 / 分组），
   提交后再进入在用清单。名称会同步 tvg-id 与 tvg-name，显示名留空则自动拼。 */
async function adoptCand(id) {
  let c = {};
  try { c = await api(`/api/channels/${id}`); }
  catch (e) {
    c = (window.__candCache || {})[String(id)] || {};
    if (!c.id) { toast("读取频道失败"); return; }
  }
  const isRes = c.change_type === "res";
  let groups = [];
  try { groups = await loadGroupOptions(); } catch (e) { groups = []; }

  const named = (c.remark_name || "").trim()
    && !String(c.remark_name).startsWith("未知频道");
  const sugName = named ? c.remark_name : suggestName(c);
  const tech = [c.resolution, c.video_codec,
    c.audio_codec ? (c.audio_channels ? `${c.audio_codec}_${c.audio_channels}` : c.audio_codec) : ""]
    .filter(Boolean).join("-");

  const body = `
    <div class="fieldblock">
      <div class="adopt-tech">
        <span>地址</span><code>${esc(c.url || "")}</code>
        ${tech ? `<span>技术参数</span><code>${esc(tech)}</code>` : ""}
        ${isRes ? `<span>参数变化</span><code>${techDiffs(c).map(d => `${d.label} ${d.old}→${d.new}`).join(" · ")}</code>` : ""}
      </div>
      <label>频道名称（remark_name）
        <input id="ad-name" value="${escAttr(sugName || "")}" placeholder="例如：示例频道"
          oninput="adoptPreview()"></label>
      <label>备注名称（显示名）留空 = 自动生成
        <input id="ad-display" value="${escAttr(c.display_name || "")}"
          placeholder="留空自动生成：名称-分辨率-视频-音频_声道"
          oninput="adoptPreview()"></label>
      <label>tvg-id（留空 = 与频道名称一致）
        <input id="ad-tvgid" value="${escAttr(c.tvg_id || "")}"></label>
      <label>标准名称（tvg-name，留空 = 与频道名称一致）
        <input id="ad-tvgname" value="${escAttr(c.tvg_name || "")}"></label>
      <label>分组（group-title）
        ${groupFieldHTML("ad-group", groups,
          c.group_title && c.group_title !== "待分组" ? c.group_title : "",
          "留空则归入「新增频道」")}</label>
      <div class="adopt-preview" id="ad-preview"></div>
      <p class="hint">只填**频道名称**即可：tvg-id 与 tvg-name 会自动同步为名称，
        显示名按「名称-分辨率(-帧率)-视频-音频_声道」自动拼装。
        回放来源有同名频道时会自动注入回放参数。</p>
    </div>`;

  window.__adoptCtx = c;      // 供实时预览用
  const pr = showModal({      // 先不 await：让弹窗渲染出来再初始化预览
    title: isRes ? `保留新分辨率并更新 #${id}` : `纳入清单 #${id}`,
    body, html: true, wide: true,
    buttons: [
      { label: "取消", value: null },
      { label: isRes ? "确认保留" : "纳入清单", value: "ok", cls: "primary" },
    ],
  });
  adoptPreview();
  const v = await pr;
  if (v !== "ok") { window.__adoptCtx = null; return; }

  const payload = {
    remark_name: ($("#ad-name") || {}).value || "",
    display_name: ($("#ad-display") || {}).value || "",
    tvg_id: ($("#ad-tvgid") || {}).value || "",
    tvg_name: ($("#ad-tvgname") || {}).value || "",
    group_title: groupFieldValue("ad-group"),
  };
  try {
    const r = await api(`/api/channels/${id}/enable`, {
      method: "POST", body: JSON.stringify(payload),
    });
    toast(r.msg || "已纳入清单");
    if (r.catchup_injected) toast(`已自动注入回放：${r.catchup_slug || ""}`);
    if (r.frozen) toast(`已自动固化基准 v${r.frozen.version}`);
  } catch (e) {
    toast("加入失败：" + (e.message || e));
  }
  loadCandidates(); loadStats(); loadChannels();
}

/* 纳入清单弹窗里的备注名称实时预览 */
function adoptPreview() {
  const c = window.__adoptCtx || {};
  const el = $("#ad-preview");
  if (!el) return;
  const n = (($("#ad-name") || {}).value || "").trim();
  const d = (($("#ad-display") || {}).value || "").trim();
  el.innerHTML = d
    ? `显示名：<code>${esc(d)}</code>`
    : (n ? `显示名（自动生成）：<code>${esc(buildDisplayName(n, c))}</code>`
         : '<span class="muted">填写频道名称后显示预览</span>');
}

/* 与后端 build_display 一致的前端拼名：名称-分辨率(-帧率，仅2160P)-视频-音频_声道 */
function buildDisplayName(name, c) {
  const res = (c.resolution || "").trim();
  const parts = [name];
  if (res) parts.push(res);
  if (res === "2160P" && c.frame_rate) parts.push(`${c.frame_rate}帧`);
  if (c.video_codec) parts.push(c.video_codec);
  if (c.audio_codec) {
    parts.push(c.audio_channels ? `${c.audio_codec}_${c.audio_channels}` : c.audio_codec);
  }
  return parts.join("-");
}

async function ignoreChange(id) {
  if (!confirm("忽略该条频道变化？（不会再出现在候选清单）")) return;
  const r = await api(`/api/channels/${id}/ignore`, { method: "POST" });
  toast(r.frozen ? `已忽略，并自动固化基准 v${r.frozen.version}` : "已忽略");
  loadCandidates(); loadStats(); loadChannels();
}

/* 忽略「新增」频道：先弹编辑框填频道信息（与「纳入清单」同一套），
   提交后频道转入扫描清单（出现在「扫描清单未入库」），而不是被丢弃。 */
async function ignoreNewCand(id) {
  let c = {};
  try { c = await api(`/api/channels/${id}`); }
  catch (e) {
    c = (window.__candCache || {})[String(id)] || {};
    if (!c.id) { toast("读取频道失败"); return; }
  }
  let groups = [];
  try { groups = await loadGroupOptions(); } catch (e) { groups = []; }
  const named = (c.remark_name || "").trim()
    && !String(c.remark_name).startsWith("未知频道");
  const sugName = named ? c.remark_name : suggestName(c);
  const tech = [c.resolution, c.video_codec,
    c.audio_codec ? (c.audio_channels ? `${c.audio_codec}_${c.audio_channels}` : c.audio_codec) : ""]
    .filter(Boolean).join("-");

  const body = `
    <div class="fieldblock">
      <div class="adopt-tech">
        <span>地址</span><code>${esc(c.url || "")}</code>
        ${tech ? `<span>技术参数</span><code>${esc(tech)}</code>` : ""}
      </div>
      <label>频道名称（remark_name）
        <input id="ad-name" value="${escAttr(sugName || "")}" placeholder="例如：示例频道"
          oninput="adoptPreview()"></label>
      <label>备注名称（显示名）留空 = 自动生成
        <input id="ad-display" value="${escAttr(c.display_name || "")}"
          placeholder="留空自动生成：名称-分辨率-视频-音频_声道"
          oninput="adoptPreview()"></label>
      <label>tvg-id（留空 = 与频道名称一致）
        <input id="ad-tvgid" value="${escAttr(c.tvg_id || "")}"></label>
      <label>标准名称（tvg-name，留空 = 与频道名称一致）
        <input id="ad-tvgname" value="${escAttr(c.tvg_name || "")}"></label>
      <label>分组（group-title）
        ${groupFieldHTML("ad-group", groups,
          c.group_title && c.group_title !== "待分组" ? c.group_title : "",
          "留空则不指定分组")}</label>
      <div class="adopt-preview" id="ad-preview"></div>
      <p class="hint">该频道不纳入清单，将**转入扫描清单**并出现在
        「扫描清单未入库」列表。填个名称方便后续识别即可。</p>
    </div>`;

  window.__adoptCtx = c;
  const pr = showModal({
    title: `忽略并存入扫描清单 #${id}`,
    body, html: true, wide: true,
    buttons: [
      { label: "取消", value: null },
      { label: "确认忽略", value: "ok", cls: "primary" },
    ],
  });
  adoptPreview();
  const v = await pr;
  if (v !== "ok") { window.__adoptCtx = null; return; }

  const payload = {
    remark_name: ($("#ad-name") || {}).value || "",
    display_name: ($("#ad-display") || {}).value || "",
    tvg_id: ($("#ad-tvgid") || {}).value || "",
    tvg_name: ($("#ad-tvgname") || {}).value || "",
    group_title: groupFieldValue("ad-group"),
  };
  try {
    const r = await api(`/api/channels/${id}/ignore`, {
      method: "POST", body: JSON.stringify(payload),
    });
    toast(r.frozen ? "已忽略并存入扫描清单，并自动固化基准" : "已忽略并存入扫描清单");
  } catch (e) {
    toast("忽略失败：" + (e.message || e));
  }
  loadCandidates(); loadStats(); loadChannels(); loadBenchmarkScan();
}

async function deleteLive(id, type) {
  const isDead = type === "dead";
  const tip = isDead
    ? "彻底删除该失效频道？\n\n· 将从「入库频道」「未入库频道」「扫描数据」全部移除\n· 该操作不可恢复，删除前会自动备份"
    : "从在用清单移除该频道？\n\n· 频道将迁移到「未入库频道」清单（默认仍有效）\n· 仍保留在「全量频道」里，之后可重新「加入候选」";
  if (!confirm(tip)) return;
  const r = await api(`/api/channels/${id}`, { method: "DELETE" });
  toast(r.frozen
    ? (isDead ? `已彻底删除，并自动固化基准 v${r.frozen.version}` : `已退库，并自动固化基准 v${r.frozen.version}`)
    : (isDead ? "已彻底删除" : "已退库（迁移到未入库频道）"));
  loadCandidates(); loadStats(); loadChannels();
}

/* 补登记：把「缺失登记」（已在入库、但扫描清单漏登记）的频道补进扫描清单 */
async function reconcileChannel(id) {
  const r = await api(`/api/channels/${id}/reconcile`, { method: "POST" });
  toast(r.msg || "已补登记进扫描清单");
  loadCandidates(); loadStats();
}

/* 生成「未知频道-分辨率-视频-音频」建议名（前端兜底，与后端 build_suggest_name 一致）。
   例：未知频道-1080P-H264-MP2 / 未知频道-2160P-50帧-HEVC-HLG-AC3_5.1
   你只需把开头的「未知频道」改成真实频道名即可。 */
function suggestName(c) {
  const res = (c.resolution || "").trim();
  const parts = ["未知频道"];
  if (res) parts.push(res);
  if (res === "2160P" && c.frame_rate) parts.push(`${c.frame_rate}帧`);
  if (c.video_codec) parts.push(c.video_codec);
  if (c.audio_codec) parts.push(c.audio_channels ? `${c.audio_codec}_${c.audio_channels}` : c.audio_codec);
  return parts.join("-");
}

async function renameCand(id, cur) {
  const row = (window.__candCache || {})[String(id)] || {};
  // 已命名过（当前名不含「未知频道」）→ 沿用；否则给「未知频道-分辨率-视频-音频」
  const named = cur && cur.trim() && !cur.startsWith("未知频道");
  const sug = named ? cur : suggestName(row);
  const v = prompt(
    "给这个新频道起个名字（把开头「未知频道」改成真实频道名即可；回放来源有同名回放将自动注入）：",
    sug);
  if (v === null) return;
  await api(`/api/channels/${id}`, {
    method: "PATCH", body: JSON.stringify({ remark_name: v }),
  });
  toast("已命名"); loadCandidates();
}

async function setGroup(id, cur) {
  const v = prompt("设置分组（如：央视高清 / 地方卫视 / 本地频道…）：", cur);
  if (v === null) return;
  await api(`/api/channels/${id}`, {
    method: "PATCH", body: JSON.stringify({ group_title: v }),
  });
  toast("已设置"); loadCandidates();
}

function esc(s) { return String(s ?? "").replace(/[&<>]/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[m])); }
function escAttr(s) { return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "\\'"); }
function escQ(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/"/g, "&quot;")
    .replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/* ---- 多音轨展示 ----------------------------------------------------------
   很多频道有 2 组以上音频（如 AC3 5.1 + MP2 2.0）。库里存全部音轨明细
   （audio_tracks），展示时主列显示"最优轨"，并带一个 N轨 徽标，
   鼠标悬停可看到全部音轨。                                                  */
function normTracks(v) {
  if (Array.isArray(v)) return v;
  if (typeof v === "string" && v) {
    try { const p = JSON.parse(v); return Array.isArray(p) ? p : []; }
    catch (e) { return []; }
  }
  return [];
}
function tracksText(c) {
  return normTracks(c.audio_tracks)
    .map(x => `${x.codec || "?"} ${x.channels || "?"}` +
              (x.language ? `(${x.language})` : ""))
    .join(" / ");
}
/* 音频列：单轨直接显示编码；多轨显示"最优编码 + N轨"徽标（悬停见全部音轨） */
function audioCell(c, dash) {
  const main = c.audio_codec || (dash ? "" : "-");
  const t = normTracks(c.audio_tracks);
  if (t.length > 1) {
    return `${esc(main)} <span class="badge b-cap mi-tracks" title="${escQ("全部音轨：" + tracksText(c))}">${t.length}轨</span>`;
  }
  return dash && !main ? '<span class="muted">-</span>' : esc(main);
}
/* 声道列：多轨时同样加提示 */
function chanCell(c, dash) {
  const main = c.audio_channels || "";
  const t = normTracks(c.audio_tracks);
  if (t.length > 1) {
    return `${esc(main)} <span class="muted mi-tracks" title="${escQ("全部音轨：" + tracksText(c))}">…</span>`;
  }
  return dash && !main ? '<span class="muted">-</span>' : esc(main);
}
/* 动态范围列：HLG / HDR / SDR，用不同颜色徽标区分；无法识别显示「-」 */
function hdrCell(c, dash) {
  const h = (c.hdr || "").trim();
  if (!h) return dash ? '<span class="muted">-</span>' : "";
  const cls = h === "HLG" ? "b-hlg" : h === "HDR" ? "b-hdr" : h === "SDR" ? "b-sdr" : "";
  return cls ? `<span class="badge ${cls}">${esc(h)}</span>` : esc(h);
}

/* 技术参数变化：解析 prev_meta，输出 [{label, old, new}] 六项 delta 列表。
   兼容旧数据（无 prev_meta 时仅用 prev_resolution → resolution 生成一条分辨率 delta）。 */
const TECH_LABELS = {
  resolution: "分辨率", video_codec: "视频", frame_rate: "帧率",
  hdr: "动态范围", audio_codec: "音频", audio_channels: "声道",
};
function techDiffs(c) {
  const out = [];
  const meta = c.prev_meta;
  if (meta && typeof meta === "object") {
    for (const field of ["resolution", "video_codec", "frame_rate", "hdr", "audio_codec", "audio_channels"]) {
      const v = meta[field];
      if (!v) continue;
      const old_v = (v && v.old != null) ? v.old : v;
      const new_v = (v && v.new != null) ? v.new : "";
      if (old_v && new_v && String(old_v) !== String(new_v)) {
        out.push({ label: TECH_LABELS[field] || field, old: old_v, new: new_v });
      }
    }
  }
  // 兼容旧数据：无 prev_meta 但 prev_resolution 有值 → 生成一条分辨率 delta
  if (!out.length && c.prev_resolution && c.resolution && c.prev_resolution !== c.resolution) {
    out.push({ label: "分辨率", old: c.prev_resolution, new: c.resolution });
  }
  return out;
}

/* 参数变化单元格：把六项 delta 渲染成「标签 旧 → 新」多行 */
function techDeltaCell(c) {
  const diffs = techDiffs(c);
  if (!diffs.length) return `<span class="muted">-</span>`;
  return diffs.map(d =>
    `<div class="tch-row"><span class="tch-label">${esc(d.label)}</span>` +
    `<span class="old">${esc(d.old)}</span><span class="arrow">→</span>` +
    `<span class="new">${esc(d.new)}</span></div>`
  ).join("");
}

/* 复制文本：优先 Clipboard API，失败回退 execCommand */
async function copyText(text, label = "已复制") {
  if (!text) { toast("没有可复制的内容"); return; }
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      document.execCommand("copy"); ta.remove();
    }
    toast(`${label} ✅`);
  } catch (e) {
    toast("复制失败，请手动选择复制");
  }
}
// 供详情弹窗里的按钮调用（HTML 内联需要全局可见）
window.copyText = copyText;

/* 频道详情：展示一级页面看不到的参数（播放地址/回放地址等），每项可复制 */
async function showDetail(id) {
  let c;
  try { c = await api(`/api/channels/${id}`); }
  catch (e) { toast("读取频道详情失败"); return; }

  const kv = (label, val, opts = {}) => {
    const v = val === null || val === undefined || val === "" ? "" : String(val);
    const empty = v === "";
    const text = empty ? (opts.placeholder || "—") : v;
    const cls = opts.mono ? "dv mono" : "dv";
    const btn = empty ? "" :
      `<button class="copybtn" data-copy="${escAttr(v)}" title="复制">复制</button>`;
    return `<div class="ditem">
      <div class="dk">${label}${opts.badge ? " " + opts.badge : ""}</div>
      <div class="dr"><span class="${cls}">${empty ? esc(text) : esc(text)}</span>${btn}</div>
    </div>`;
  };

  const playUrl = c.url || "";
  const uniUrl = c.unicast_url || "";
  const capOn = c.support_catchup ? true : false;
  const capBadge = capOn ? '<span class="badge b-cap">支持</span>' : '<span class="badge b-off">不支持</span>';

  const body = `
    <div class="dhead">
      <div class="dname">${esc(c.display_name || c.tvg_name || c.norm_name || "")}</div>
      <div class="dsub">${esc(c.group_title || "未分组")} · ${esc(c.resolution || "分辨率未知")}</div>
    </div>

    <div class="dsec">播放地址</div>
    ${kv("组播（播放）地址", playUrl, { mono: true })}
    ${kv("对应单播地址", uniUrl, { mono: true })}

    <div class="dsec">回放（catchup）</div>
    ${kv("支持回放", capOn ? "支持" : "不支持", { badge: "", placeholder: "" })}
    ${kv("回放模式（catchup）", c.catchup_mode, { mono: true })}
    ${kv("回放天数（catchup-days）", c.catchup_days ? c.catchup_days + " 天" : "")}
    ${kv("回放地址（catchup-source）", c.catchup_source, { mono: true })}
    ${kv("回放标识（slug）", c.catchup_slug, { mono: true })}

    <div class="dsec">识别信息</div>
    ${kv("标准名称（tvg-name）", c.tvg_name, { mono: true })}
    ${kv("备注名称（显示名）", c.display_name)}
    ${kv("tvg-id", c.tvg_id, { mono: true })}
    ${kv("分组（group-title）", c.group_title)}
    ${kv("规范化名称（内部匹配）", c.norm_name)}
    ${kv("内部备注", c.remark_name)}

    <div class="dsec">技术参数</div>
    ${kv("分辨率", c.resolution)}
    ${kv("视频编码", c.video_codec)}
    ${kv("音频编码", c.audio_codec,
         normTracks(c.audio_tracks).length > 1
           ? { badge: `<span class="badge b-cap">${normTracks(c.audio_tracks).length} 音轨 · 取最优</span>` }
           : {})}
    ${kv("声道", c.audio_channels)}
    ${kv("全部音轨", normTracks(c.audio_tracks).length ? tracksText(c) : "", { mono: true })}
    ${kv("帧率", c.frame_rate)}
    ${kv("动态范围", c.hdr)}

    <div class="dsec">状态与时间</div>
    ${kv("启用状态", c.enabled ? "启用" : "禁用")}
    ${kv("异常标记", c.abnormal ? "异常" : "正常")}
    ${kv("来源", c.source)}
    ${kv("首次发现", c.first_seen)}
    ${kv("最后在线", c.last_online)}
    ${kv("更新时间", c.updated_at)}

    <div class="dsec">原始 m3u 行</div>
    ${kv("raw_extinf", c.raw_extinf, { mono: true })}
  `;

  await showModal({
    title: "频道详情",
    body,
    html: true,
    wide: true,
    buttons: [
      { label: "关闭", value: "close" },
      { label: "复制播放地址", value: "copyurl", cls: "primary" },
    ],
  }).then(v => {
    if (v === "copyurl") copyText(playUrl, "播放地址已复制");
  });
}
window.showDetail = showDetail;
// 供表格内联 onclick 调用
Object.assign(window, {
  toggleCh, editChannel, delCh, showDetail,
  enterSortMode, exitSortMode, saveSort, batchGroup,
  restoreBk, delBackup, restoreBaseline, delBaseline,
  adoptCand, adoptPreview, buildDisplayName,
  delRun, stopScan,
  exportChannels, exportCandidates, exportBenchmark,
  ignoreNewCand, delScanUrl, promoteUrl,
  reconcileChannel,
});

async function toggleCh(id, on) {
  await api(`/api/channels/${id}/${on ? "enable" : "disable"}`, { method: "POST" });
  loadChannels(); loadStats();
}

/* 「修改」弹窗：标准名称(tvg_name) / 备注名称(display_name) / tvg-id / 分组 / 回放参数 */
async function editChannel(id) {
  let c;
  try { c = await api(`/api/channels/${id}`); }
  catch (e) { toast("读取频道失败"); return; }
  const groups = await loadGroupOptions();
  const capOn = c.support_catchup ? " checked" : "";
  const body = `
    <div class="fieldblock">
      <label>标准名称（tvg-name）
        <input id="ed-tvgname" value="${escAttr(c.tvg_name || c.norm_name || "")}"></label>
      <label>备注名称（显示名）
        <input id="ed-display" value="${escAttr(c.display_name || "")}"></label>
      <label>tvg-id
        <input id="ed-tvgid" value="${escAttr(c.tvg_id || "")}"></label>
      <label>分组（group-title）
        ${groupFieldHTML("ed-group", groups, c.group_title, "— 请选择分组 —")}</label>
      <p class="hint">标准名称写入 m3u 的 <code>tvg-name</code>；备注名称为 <code>#EXTINF</code>
        逗号后的显示名。分组改变后会移到新分组的最后一条。</p>
    </div>
    <div class="fieldblock">
      <label class="chk"><input type="checkbox" id="ed-cap"${capOn}
        onchange="document.getElementById('ed-cap-fields').style.display=this.checked?'':'none'"> 支持回放（catchup）</label>
      <div id="ed-cap-fields" style="${c.support_catchup ? "" : "display:none"}">
        <label>回放模式（catchup）
          <select id="ed-capmode">
            ${["default", "append", "shift"].map(m =>
              `<option value="${m}"${(c.catchup_mode || "default") === m ? " selected" : ""}>${m}</option>`)
              .join("")}
          </select></label>
        <label>回放天数（catchup-days）
          <input id="ed-capdays" type="number" min="0" value="${escAttr(c.catchup_days ?? 7)}"></label>
        <label>回放地址（catchup-source）
          <input id="ed-capsrc" value="${escAttr(c.catchup_source || "")}"></label>
        <p class="hint">留空表示不改；关闭「支持回放」会清空以上回放参数。</p>
      </div>
    </div>
    <div class="fieldblock">
      <div class="kvline"><span class="k">启用状态</span>
        <span class="v">${c.enabled
          ? '<span class="badge b-ok">启用</span>（在订阅中）'
          : '<span class="badge b-off">禁用</span>（已从订阅排除）'}</span></div>
      <p class="hint">「禁用」会把频道从订阅中排除（可随时再启用）；「删除」会把频道退库到「扫描清单未入库」（失效频道会彻底删除）。</p>
    </div>`;
  const v = await showModal({
    title: `修改频道 #${id}`,
    body, html: true,
    buttons: [
      { label: "取消", value: null },
      { label: c.enabled ? "禁用" : "启用", value: "toggle" },
      { label: "删除", value: "delete", cls: "danger" },
      { label: "保存", value: "save", cls: "primary" },
    ],
  });
  if (v === "toggle") {
    await toggleCh(id, c.enabled ? 0 : 1);
    return;
  }
  if (v === "delete") {
    await delCh(id);
    return;
  }
  if (v !== "save") return;
  const support = $("#ed-cap").checked ? 1 : 0;
  const payload = {
    tvg_name: $("#ed-tvgname").value.trim(),
    display_name: $("#ed-display").value.trim(),
    tvg_id: $("#ed-tvgid").value.trim(),
    group_title: groupFieldValue("ed-group"),
    support_catchup: support,
  };
  if (support) {
    payload.catchup_mode = $("#ed-capmode").value;
    payload.catchup_days = $("#ed-capdays").value === "" ? null : Number($("#ed-capdays").value);
    payload.catchup_source = $("#ed-capsrc").value.trim();
  }
  const r = await api(`/api/channels/${id}/edit`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
  toast(`已保存${r.group_changed ? "（已移到新分组末尾）" : ""}`);
  loadGroups(); loadChannels();
}

async function delCh(id) {
  const v = await showModal({
    title: "⚠️ 确认退库",
    body: "确定从「入库频道」移除该频道？\n\n"
      + "· 频道将迁移到「未入库频道」清单（默认仍有效）\n"
      + "· 仍保留在「全量频道」里，之后可重新「加入候选」\n"
      + "· 如需要，可勾选下方选项先备份当前清单",
    buttons: [
      { label: "取消", value: null },
      { label: "不备份，直接退库", value: "nobk" },
      { label: "备份后退库", value: "bk", cls: "danger" },
    ],
  });
  if (v !== "bk" && v !== "nobk") return;
  const bk = v === "bk" ? 1 : 0;
  const r = await api(`/api/channels/${id}?backup=${bk}`, { method: "DELETE" });
  toast(bk ? "已备份并退库" : "已退库（迁移到未入库频道）");
  loadChannels(); loadStats(); loadBenchmarkScan?.();
  if (r && r.frozen) { toast("频道变化已处理完成，已自动固化基准"); loadBaseline?.(); }
}

/* ---------- 扫描 ---------- */
let curRunId = null;   // 扫描历史中当前选中的批次（供「手动比对」用）

async function loadRuns() {
  const data = await api("/api/scan/runs");
  $("#runs-list").innerHTML = data.items.map(r =>
    `<div class="runitem" data-id="${r.id}">
      <div class="runmain" onclick="showDiff(${r.id})">
        <div class="t">#${r.id} ${esc(r.started_at || "")}</div>
        <div class="s">扫描${r.scanned} · 在线${r.online} · 失效${r.offline} · 新增${r.new_count}</div>
      </div>
      <button class="mini danger rundel" onclick="delRun(${r.id}, event)" title="删除该条扫描历史">删除</button>
    </div>`).join("") || '<div class="muted">暂无扫描记录</div>';
}

async function delRun(id, ev) {
  if (ev) ev.stopPropagation();
  const v = await showModal({
    title: "⚠️ 删除扫描历史",
    body: `确定删除扫描记录 #${id}？\n\n`
      + `· 仅移除该条扫描历史与差异明细\n`
      + `· 不影响已产生的频道变化 / 在用清单`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认删除", value: "del", cls: "danger" },
    ],
  });
  if (v !== "del") return;
  try {
    const r = await api(`/api/scan/runs/${id}`, { method: "DELETE" });
    toast(r.msg || "已删除");
  } catch (e) { toast("删除失败"); }
  loadRuns();
}

async function showDiff(id) {
  curRunId = id;
  $$(".runitem").forEach(e => e.classList.toggle("active", e.dataset.id == id));
  const d = await api(`/api/scan/runs/${id}/diff`);
  $("#diff-title").textContent = `#${id}`;
  const mk = (arr, cls, label, fmt) => `
    <div class="diffblock ${cls}">
      <h4>${label}（${arr.length}）</h4>
      <div class="difflist">${arr.map(x =>
        `<span class="difftag ${cls}">${esc(fmt ? fmt(x) : (x.name || x.url))}</span>`).join("") || '<span class="muted">无</span>'}</div>
    </div>`;
  $("#diff-content").innerHTML =
    mk(d.new, "new", "新增频道") +
    mk(d.res || [], "res", "参数变化",
       x => `${x.name || x.url}${x.probed_resolution ? " → " + x.probed_resolution : ""}`) +
    mk(d.offline, "off", "失效频道");
}

/* 手动比对：把当前选中的扫描历史的差异重新应用到候选清单 */
async function compareScan() {
  if (!curRunId) { toast("请先在左侧「扫描历史」点选一条记录"); return; }
  const v = await showModal({
    title: "手动比对",
    body: `确定用扫描历史 <b>#${curRunId}</b> 的差异重新比对吗？\n\n`
      + `· 会把该次扫描的「新增 / 失效 / 分辨率变化」重新应用到候选清单\n`
      + `· 当前候选清单里未处理的变化会先被清空（等同于重新比对一次）\n\n`
      + `提示：比对基准仍是「上一版扫描清单」，若基准已固化多版，结果可能与当初略有出入。`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认比对", value: "go", cls: "primary" },
    ],
    html: true,
  });
  if (v !== "go") return;
  try {
    const r = await api(`/api/scan/runs/${curRunId}/compare`, { method: "POST" });
    toast(r.msg || `比对完成：新增${r.new} · 失效${r.offline} · 分辨率${r.res}`);
  } catch (e) {
    toast("比对失败：" + (e.message || e));
  }
  loadCandidates(); loadStats();
}

async function doScan(force = false) {
  const url = "/api/scan/run" + (force ? "?force=1" : "");
  const r = await api(url, { method: "POST" });
  if (!r.ok && r.probe_error) {
    // 探测工具不可用 / 环境异常 → 弹出对话框让用户选择重试或取消
    const choice = await showModal({
      title: "⚠️ 无法探测分辨率",
      body: `扫描前的探测环境检查未通过：\n\n<b>${esc(r.msg || "未知错误")}</b>\n\n`
        + `· 请确认 NAS 上 ffmpeg（含 ffprobe）已安装\n`
        + `· 或扫描网段 / rtp2httpd 单播地址、端口是否正确\n\n`
        + `你可以「重试」（重新检查并启动），或「取消」本次扫描。`,
      buttons: [
        { label: "取消", value: "cancel" },
        { label: "仍要扫描", value: "force", cls: "primary" },
        { label: "重试", value: "retry", cls: "primary" },
      ],
    });
    if (choice === "retry") return doScan(false);
    if (choice === "force") return doScan(true);
    return;
  }
  if (!r.ok) { toast(r.msg || "启动失败"); return; }
  toast(r.msg || "已启动");
  pollScan();
}

/* 渲染扫描实时进度（轮询 /api/scan/status 的 progress） */
function renderScanProgress(s) {
  const box = $("#scan-prog");
  if (!box) return;
  const p = s.progress;
  if (!p || !p.total) { box.style.display = "none"; }
  else {
    const done = p.done || 0, total = p.total || 0;
    const pct = total ? Math.min(100, Math.round(done / total * 100)) : 0;
    const finished = !s.running || p.phase === "完成" || p.phase === "已取消";
    box.style.display = "";
    box.classList.toggle("done", finished);
    const bar = $("#scan-bar");
    if (bar) bar.style.width = (finished ? 100 : pct) + "%";
    const txt = $("#scan-prog-text");
    if (txt) {
      txt.innerHTML = p.phase === "已取消"
        ? `已停止 · 已探测 <b>${done}</b>/${total} 个（本轮结果未入库）`
        : finished
          ? `扫描完成 · 共扫 <b>${total}</b> 个地址，在线 <b>${p.online || 0}</b> 个`
          : `正在<b>${esc(p.phase || "探测")}</b>　<b>${done}</b>/${total} 个（${pct}%）`
            + `　已发现在线 <b>${p.online || 0}</b> 个`;
    }
    $("#scan-status").textContent = finished ? "空闲" : `扫描中… ${pct}%`;
  }
  // 停止按钮：仅扫描进行中显示
  const stop = $("#btn-scan-stop");
  if (stop) stop.style.display = s.running ? "" : "none";
  const run = $("#btn-scan");
  if (run) run.disabled = !!s.running;
}

async function stopScan() {
  const v = await showModal({
    title: "⚠️ 停止扫描",
    body: "确定停止本次扫描？\n\n· 已探测的地址**不会入库**（不产生频道变化、不触发告警）\n· 停止后可随时重新扫描",
    buttons: [
      { label: "继续扫描", value: null },
      { label: "确认停止", value: "stop", cls: "danger" },
    ],
  });
  if (v !== "stop") return;
  try {
    const r = await api("/api/scan/stop", { method: "POST" });
    toast(r.msg || "正在停止…");
  } catch (e) { toast("停止失败：" + (e.message || e)); }
}

function pollScan() {
  // 立即查一次（不要等第一个 interval 间隔），之后每 2 秒一次
  const tick = async () => {
    let s;
    try { s = await api("/api/scan/status"); }
    catch (e) { $("#scan-status").textContent = "扫描中…"; return false; }
    renderScanProgress(s);
    if (s.running) return false;
    $("#scan-status").textContent = "空闲";
    const last = s.last;
      if (last) {
        const ph = last.probe_health || {};
        if (last.cancelled) {
          toast(`扫描已停止：已探测 ${last.scanned || 0}/${last.cancelled_total || last.scanned || 0} 个，本轮结果未入库`);
        } else {
          toast(`扫描完成：在线${last.online} 失效${last.offline_count ?? (last.offline || []).length} 新增${last.new_count}`);
        }
        // 扫完了但一条都没探测成功 → 弹窗提示（可能是网络/配置问题）
        if (!last.cancelled && ph && ph.ok === false && ph.error) {
          showModal({
            title: "⚠️ 本次扫描未探测到任何频道",
            body: `${esc(ph.error)}\n\n`
              + `已扫描地址：${ph.scanned} 个，成功：${ph.online} 个。\n`
              + `ffprobe：<code>${esc(ph.ffprobe || "未知")}</code>\n`
              + `${ph.version ? esc(ph.version) + "\n" : ""}\n`
              + `建议检查：扫描网段、rtp2httpd 单播前缀/端口是否可达。`,
            buttons: [
              { label: "知道了", value: "ok" },
              { label: "重试扫描", value: "retry", cls: "primary" },
            ],
          }).then(v => { if (v === "retry") doScan(true); });
        }
      }
      loadRuns(); loadStats(); loadChannels(); loadCandidates();
      return true;
  };
  const loop = async () => {
    let finished = false;
    try { finished = await tick(); }
    catch (e) { /* 单次查询失败不中断轮询 */ }
    if (!finished) setTimeout(loop, 2000);
  };
  loop();
}

/* ---------- 回放（来源管理 + 统一频道库 + 注入） ---------- */

async function loadCatchup() {
  await Promise.all([loadCatchupSources(), loadCatchupInjectable()]);
}

async function loadCatchupSources() {
  let data;
  try {
    data = await api("/api/catchup/sources");
  } catch (e) {
    $("#cap-src-tbody").innerHTML = `<tr><td colspan="8" class="muted">加载失败：${esc(e.message)}</td></tr>`;
    return;
  }
  const items = data.items || [];
  $("#cap-src-tbody").innerHTML = items.map(s => {
    const kindTag = s.kind === "remote"
      ? '<span class="bktag bk-scan">远程订阅</span>'
      : '<span class="bktag bk-live">本地文件</span>';
    const fail = (s.last_status || "").startsWith("同步失败");
    return `
    <tr>
      <td><input type="checkbox" class="cap-src-en" data-id="${s.id}" ${s.enabled ? "checked" : ""}></td>
      <td>
        <button class="btn mini cap-up" data-id="${s.id}" title="优先级上移">↑</button>
        <button class="btn mini cap-down" data-id="${s.id}" title="优先级下移">↓</button>
      </td>
      <td>${esc(s.name)}</td>
      <td>${kindTag}</td>
      <td class="url" title="${escAttr(s.path)}">${esc(s.path)}</td>
      <td>${s.entry_count ?? 0}</td>
      <td class="cap-sync-cell" title="${escAttr((s.last_sync_at || "") + " " + (s.last_status || ""))}">${esc(s.last_sync_at || "")} <span class="${fail ? "muted" : ""}">${esc(s.last_status || "")}</span></td>
      <td class="ops">
        <button class="btn mini cap-sync" data-id="${s.id}">同步</button>
        <button class="btn mini cap-edit" data-id="${s.id}">编辑</button>
        <button class="btn mini danger cap-del" data-id="${s.id}">删除</button>
      </td>
    </tr>`;
  }).join("") || '<tr><td colspan="8" class="muted">暂无回放来源，点「添加来源 / 上传文件」新增。</td></tr>';

  $$("#cap-src-tbody .cap-src-en").forEach(chk => {
    chk.onchange = async () => {
      try {
        await api(`/api/catchup/sources/${chk.dataset.id}`,
          { method: "PATCH", body: JSON.stringify({ enabled: chk.checked ? 1 : 0 }) });
        toast(chk.checked ? "已启用来源" : "已停用来源");
        loadCatchupInjectable();
      } catch (e) { toast(e.message); }
    };
  });
  $$("#cap-src-tbody .cap-sync").forEach(b => b.onclick = () => syncSource(b.dataset.id));
  $$("#cap-src-tbody .cap-edit").forEach(b => b.onclick = () => openSourceDialog(b.dataset.id));
  $$("#cap-src-tbody .cap-del").forEach(b => b.onclick = async () => {
    const v = await showModal({
      title: "删除回放来源",
      body: "确定删除该来源吗？其已入库的回放明细也会一并删除。",
      buttons: [{ label: "取消", value: null }, { label: "删除", value: "go", cls: "danger" }],
    });
    if (v !== "go") return;
    try { await api(`/api/catchup/sources/${b.dataset.id}`, { method: "DELETE" }); toast("已删除来源"); loadCatchup(); }
    catch (e) { toast(e.message); }
  });
  $$("#cap-src-tbody .cap-up").forEach(b => b.onclick = () => moveSource(b.dataset.id, -1));
  $$("#cap-src-tbody .cap-down").forEach(b => b.onclick = () => moveSource(b.dataset.id, 1));
}

async function syncSource(sid) {
  try {
    const r = await api(`/api/catchup/sources/${sid}/sync`, { method: "POST" });
    toast(`已同步：${r.entries} 个回放频道`);
  } catch (e) { toast(e.message); }
  loadCatchup();
}

async function syncAllSources() {
  try {
    const r = await api("/api/catchup/sources/sync-all", { method: "POST" });
    toast(`同步完成：${r.synced}/${r.total} 成功`);
  } catch (e) { toast(e.message); }
  loadCatchup();
}

async function moveSource(sid, dir) {
  const d = await api("/api/catchup/sources");
  const ids = (d.items || []).map(s => s.id);
  const i = ids.indexOf(Number(sid));
  const j = i + dir;
  if (i < 0 || j < 0 || j >= ids.length) return;
  [ids[i], ids[j]] = [ids[j], ids[i]];
  await api("/api/catchup/sources/reorder", { method: "POST", body: JSON.stringify({ ids }) });
  loadCatchupSources();
  loadCatchupInjectable();
}

function _sourceFormHtml(name, kind, path) {
  return `
    <div class="form" style="margin:0">
      <label>来源名称 <input id="src-name" value="${escAttr(name)}" placeholder="如 回放订阅1"></label>
      <label>来源类型 <select id="src-kind">
        <option value="file" ${kind === "file" ? "selected" : ""}>本地文件</option>
        <option value="remote" ${kind === "remote" ? "selected" : ""}>远程订阅</option>
      </select></label>
      <label>地址 / 路径 <input id="src-path" value="${escAttr(path)}"
        placeholder="本地：容器内路径（如 /app/源数据/catchup.m3u）；远程：http(s)://…"></label>
      <p class="hint">本地文件需放在容器可访问的路径（默认挂载的 源数据/ 目录即可）。</p>
    </div>`;
}

async function openSourceDialog(sid) {
  const editing = sid != null;
  const cur = editing
    ? (await api("/api/catchup/sources")).items.find(s => s.id === Number(sid))
    : null;
  const body = _sourceFormHtml(cur?.name || "", cur?.kind || "file", cur?.path || "");
  const v = await showModal({
    title: editing ? "编辑回放来源" : "添加回放来源",
    body, html: true,
    buttons: [{ label: "取消", value: null }, { label: editing ? "保存" : "添加", value: "go", cls: "primary" }],
  });
  if (v !== "go") return;
  const payload = {
    name: $("#src-name").value.trim(),
    kind: $("#src-kind").value,
    path: $("#src-path").value.trim(),
  };
  if (!payload.path) { toast("地址/路径不能为空"); return; }
  try {
    if (editing) await api(`/api/catchup/sources/${sid}`, { method: "PATCH", body: JSON.stringify(payload) });
    else await api("/api/catchup/sources", { method: "POST", body: JSON.stringify(payload) });
    toast("已保存，并同步回放来源");
  } catch (e) { toast(e.message); }
  loadCatchup();
}

async function uploadSourceFile() {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".m3u,.m3u8,.txt";
  input.onchange = async () => {
    if (!input.files.length) return;
    const fd = new FormData();
    fd.append("file", input.files[0]);
    try {
      const r = await fetch("/api/catchup/sources/upload", { method: "POST", body: fd });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || j.msg || "上传失败");
      const name = (j.name || "回放").replace(/\.(m3u8?|txt)$/i, "");
      const body = _sourceFormHtml(name, "file", j.path);
      const v = await showModal({
        title: "添加回放来源（文件已上传）",
        body, html: true,
        buttons: [{ label: "取消", value: null }, { label: "添加", value: "go", cls: "primary" }],
      });
      if (v !== "go") return;
      const payload = { name: $("#src-name").value.trim() || name, kind: "file", path: $("#src-path").value.trim() };
      await api("/api/catchup/sources", { method: "POST", body: JSON.stringify(payload) });
      toast("已添加并同步");
      loadCatchup();
    } catch (e) { toast(e.message); }
  };
  input.click();
}

async function loadCatchupInjectable() {
  const q = ($("#cap-q")?.value || "").trim().toLowerCase();
  let data;
  try {
    data = await api("/api/catchup/injectable");
  } catch (e) {
    $("#catchup-preview").innerHTML = `<div class="banner banner-danger">加载失败：${esc(e.message)}</div>`;
    return;
  }
  let items = data.items || [];
  if (q) items = items.filter(it =>
    (it.name || "").toLowerCase().includes(q) || (it.tvg_id || "").toLowerCase().includes(q));
  const injected = items.filter(c => c.support_catchup);
  $("#catchup-preview").innerHTML = `
    <p>共 <b>${items.length}</b> 个有回放参数的频道，其中 <b>${injected.length}</b> 个已注入。</p>
    <table>
      <thead><tr><th>频道</th><th>tvg-id</th><th>来源数</th><th>默认来源（优先级最高）</th><th>当前注入</th><th>操作</th></tr></thead>
      <tbody>
      ${items.map(c => {
        const def = c.options[0];
        const cur = c.options.find(o => o.entry_id === c.current_entry_id);
        const curLabel = c.support_catchup
          ? (cur ? `${esc(cur.source_name)} <span class="url">${esc(c.catchup_slug || cur.slug || "")}</span>`
                 : '<span class="badge b-cap">已注入</span>')
          : '<span class="muted">未注入</span>';
        return `
        <tr>
          <td>${esc(c.name)}</td>
          <td>${esc(c.tvg_id || "")}</td>
          <td>${c.options.length}</td>
          <td>${esc(def.source_name)} <span class="url">${esc(def.slug || "")}</span></td>
          <td>${curLabel}</td>
          <td><button class="btn mini cap-choose" data-id="${c.channel_id}">选择注入</button></td>
        </tr>`;
      }).join("") || '<tr><td colspan="6" class="muted">暂无有回放参数的频道，请先添加并同步回放来源。</td></tr>'}
      </tbody>
    </table>`;
  $$(".cap-choose").forEach(b => b.onclick = () => chooseInject(Number(b.dataset.id)));
}

async function chooseInject(cid) {
  let data;
  try {
    data = await api(`/api/catchup/channel/${cid}/options`);
  } catch (e) { toast(e.message); return; }
  const opts = data.options || [];
  const cur = data.current_entry_id;
  let html = `<option value="auto">自动（默认优先级最高）</option>`;
  html += opts.map(o =>
    `<option value="${o.entry_id}" ${o.entry_id === cur ? "selected" : ""}>${esc(o.source_name)} — ${esc(o.slug || o.catchup_source)}</option>`).join("");
  html += `<option value="0">清除回放</option>`;
  const body = `<div class="form" style="margin:0"><label>选择回放注入来源<select id="cap-opt">${html}</select></label></div>`;
  const v = await showModal({
    title: "选择回放注入来源",
    body, html: true,
    buttons: [{ label: "取消", value: null }, { label: "确定", value: "go", cls: "primary" }],
  });
  if (v !== "go") return;
  const sel = $("#cap-opt").value;
  const payload = sel === "auto" ? { auto: true } : { entry_id: Number(sel) };
  try {
    await api(`/api/catchup/channel/${cid}/inject`, { method: "POST", body: JSON.stringify(payload) });
    toast("已更新回放注入");
  } catch (e) { toast(e.message); }
  loadCatchupInjectable(); loadStats();
}

/* 一键注入全部：按来源优先级自动注入 */
async function injectCatchup() {
  const v = await showModal({
    title: "注入回放参数",
    body: "对所有在用频道按回放来源优先级自动注入回放参数吗？\n\n"
      + "· 每个频道取优先级最高的来源的第一个回放参数\n"
      + "· 无匹配回放来源的频道自动跳过",
    buttons: [{ label: "取消", value: null }, { label: "确认注入", value: "go", cls: "primary" }],
  });
  if (v !== "go") return;
  const r = await api("/api/catchup/inject", { method: "POST", body: JSON.stringify({}) });
  toast(`已注入 ${r.injected} 个（共 ${r.total} 个）`);
  loadCatchupInjectable(); loadStats();
}

/* 一键清除全部 */
async function clearCatchup() {
  const v = await showModal({
    title: "⚠️ 清除回放参数",
    body: "确定清除所有频道的回放参数吗？\n\n"
      + "· 清除后这些频道不再带 catchup 回放参数\n"
      + "· m3u 输出会立即重新生成",
    buttons: [{ label: "取消", value: null }, { label: "确认清除", value: "go", cls: "danger" }],
  });
  if (v !== "go") return;
  const r = await api("/api/catchup/clear", { method: "POST", body: JSON.stringify({}) });
  toast(`已清除 ${r.cleared} 个频道的回放参数`);
  loadCatchupInjectable(); loadStats();
}

/* ---------- 备份 / 变更 ---------- */
async function loadBackups() {
  const [b, ch] = await Promise.all([api("/api/backups"), api("/api/changes")]);
  $("#backup-tbody").innerHTML = b.items.map((x, i) => {
    const kindCls = x.kind === "scan" ? "bk-scan" : "bk-live";
    const kindTag = `<span class="bktag ${kindCls}">${esc(x.kind_label || "组播清单")}</span>`;
    const ignTag = x.discarded ? '<span class="bktag bk-ign">忽略</span>' : "";
    const csvTag = x.has_csv ? '<span class="bktag bk-csv">含CSV</span>' : "";
    const canRestore = x.kind !== "scan";
    // 备份主文件名恒为 .m3u；同名 .csv 用于导出顺序与技术参数
    const stem = x.name.replace(/\.m3u$/i, "");
    const dlM3u = `<a class="mini" style="display:inline-block;text-decoration:none"
           href="/api/backups/${encodeURIComponent(x.name)}/download"
           download="${escAttr(x.name)}">下载m3u</a>`;
    const dlCsv = x.has_csv
      ? `<a class="mini" style="display:inline-block;text-decoration:none"
           href="/api/backups/${encodeURIComponent(stem + ".csv")}/download"
           download="${escAttr(stem + ".csv")}">下载CSV</a>`
      : "";
    return `
    <tr>
      <td>${i + 1}</td>
      <td>${kindTag}${ignTag}${csvTag} <span class="bkname">${esc(x.name)}</span></td>
      <td>${x.count}</td>
      <td>${(x.size / 1024).toFixed(1)} KB</td>
      <td>${esc(x.mtime)}</td>
      <td>${esc(x.reason || "—")}</td>
      <td class="ops">${canRestore
        ? `<button class="mini" onclick="restoreBk('${escAttr(x.name)}')">回退</button>`
        : '<span class="muted">仅存档</span>'}${dlM3u}${dlCsv}
        <button class="mini danger" onclick="delBackup('${escAttr(x.name)}')">删除</button></td>
    </tr>`;
  }).join("") ||
    '<tr><td colspan="7" class="muted">暂无备份</td></tr>';
  $("#change-log").innerHTML = (ch.items || []).map(l =>
    `<div class="logline">${esc(l)}</div>`).join("") ||
    '<div class="muted">暂无变更记录</div>';
  // 当天是否有待备份的在用清单调整
  try {
    const pd = await api("/api/backups/pending");
    const el = $("#backup-pending");
    if (el) {
      if (pd.pending) {
        el.style.display = "";
        el.innerHTML = `📌 今天有 <b>${pd.count}</b> 次在用清单调整（${esc((pd.actions || []).join("、"))}），`
          + `系统将在<b>下次扫描前</b>自动备份一份<b>组播清单</b>；也可点上方「立即备份」现在就备份。`;
      } else {
        el.style.display = "none";
      }
    }
  } catch (_) { /* ignore */ }
}

/* 在弹窗内直接显示 m3u 文本内容（不依赖浏览器跳转/关联，必定可见） */
async function showM3uText() {
  await showTextModal("/multicast.m3u", "multicast.m3u", "m3u 内容预览");
}

/* 显示扫描清单（含分析）文本 */
async function showScanListText() {
  await showTextModal("/scan_list.txt", "scan_list.txt", "扫描清单预览");
}

/* 显示 all.m3u 文本 */
async function showAllM3uText() {
  await showTextModal("/all.m3u", "all.m3u", "all.m3u 内容预览");
}

/* 通用：在弹窗内以纯文本形式展示某个文本接口的内容 */
async function showTextModal(path, filename, title) {
  let text = "";
  try {
    const res = await fetch(location.origin + path, { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    text = await res.text();
  } catch (e) {
    toast("读取失败：" + e.message);
    return;
  }
  const lines = text.split("\n");
  const count = lines.filter(l => l.startsWith("#EXTINF")).length;
  const meta = count
    ? `共 <b>${count}</b> 条频道 · <b>${lines.length}</b> 行 · ${esc(filename)}`
    : `共 <b>${lines.length}</b> 行 · ${esc(filename)}`;
  const body = `
    <div class="textview-bar">
      <span class="hint">${meta}</span>
      <span class="spacer"></span>
      <button class="btn mini" id="m3u-copy">复制全文</button>
    </div>
    <pre class="m3uview" id="m3u-pre">${esc(text)}</pre>`;
  showModal({
    title: title || "文本预览",
    body, html: true, wide: true,
    buttons: [{ label: "关闭", value: null, cls: "primary" }],
  });
  const cp = $("#m3u-copy");
  if (cp) cp.onclick = () => copyText(text, "已复制全文");
}

/* 渲染扫描清单分析块（分享页） */
async function renderScanAnalysis() {
  const el = $("#scan-analysis");
  if (!el) return;
  let s;
  try { s = await api("/api/scan-list/stats"); }
  catch (err) {
    const msg = (err && err.message) ? String(err.message).slice(0, 600) : String(err);
    el.innerHTML = `<div class="banner warn">扫描清单分析加载失败：${esc(msg)}</div>`;
    return;
  }
  if (s && s.error) {
    el.innerHTML = `<div class="banner warn">扫描清单统计异常：${esc(String(s.error))}</div>`;
    return;
  }
  if (!s || !s.total) {
    el.innerHTML = `<div class="banner warn">扫描清单为空。请到「候选频道 → 扫描清单未入库」
      点「重新导入」从 <code>源数据/原始扫描数据.xlsx</code> 重建。</div>`;
    return;
  }
  const rows = s.resolution_dist || [];
  const pct = s.total ? (s.included * 100 / s.total).toFixed(1) : "0.0";
  const maxc = Math.max(1, ...rows.map(r => r.count));
  const distHtml = rows.length ? rows.map(r => `
    <tr>
      <td><span class="res-tag">${esc(r.resolution)}</span></td>
      <td class="num">${r.count}</td>
      <td class="num">${r.included}</td>
      <td class="num">${r.excluded}</td>
      <td><div class="barwrap"><div class="bar inc" style="width:${(r.included / maxc * 100).toFixed(1)}%"></div></div></td>
    </tr>`).join("") : '<tr><td colspan="5" class="muted">暂无数据</td></tr>';
  el.innerHTML = `
    <div class="statsrow">
      <div class="statcard"><div class="sv">${s.total}</div><div class="sl">扫描频道总数</div></div>
      <div class="statcard ok"><div class="sv">${s.included}</div><div class="sl">已入库</div></div>
      <div class="statcard warn"><div class="sv">${s.excluded}</div><div class="sl">未入库</div></div>
      <div class="statcard"><div class="sv">${pct}%</div><div class="sl">入库率</div></div>
    </div>
    <table>
      <thead><tr><th>分辨率</th><th class="num">总数</th><th class="num">已入库</th>
        <th class="num">未入库</th><th>入库占比</th></tr></thead>
      <tbody>${distHtml}</tbody>
    </table>`;
}


async function backupNow() {
  const r = await api("/api/backups/create?kind=both", { method: "POST" });
  if (r.ok) {
    toast(`已备份 ${r.files.length} 个文件：${r.files.join("、")}`);
  } else {
    toast(r.msg || "备份失败");
  }
  loadBackups();
}

async function restoreBk(name) {
  const v = await showModal({
    title: "确认回退备份",
    body: `确定回退到「${name}」？\n\n· 将以该备份覆盖当前在用清单\n· 回退前会自动把当前列表再备份一次`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认回退", value: "go", cls: "primary" },
    ],
  });
  if (v !== "go") return;
  const r = await api(`/api/backups/${encodeURIComponent(name)}/restore`, { method: "POST" });
  toast(r.msg || "已回退");
  loadBackups(); loadStats(); loadChannels();
}

async function delBackup(name) {
  const v = await showModal({
    title: "⚠️ 确认删除备份",
    body: `确定删除「${name}」？\n\n`
      + `· 会同时删除该备份的 .m3u / .csv / .txt 三个文件\n`
      + `· 文件会移入 备份数据/.trash/ 兜底，误删可手工找回\n`
      + `· 此操作方便你人工清理冗余数据`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认删除", value: "del", cls: "danger" },
    ],
  });
  if (v !== "del") return;
  try {
    const r = await api(`/api/backups/${encodeURIComponent(name)}`, { method: "DELETE" });
    toast(r.msg || "已删除");
  } catch (e) {
    toast("删除失败");
  }
  loadBackups();
}

/* ---------- 基准版本 ---------- */
async function loadBaseline() {
  const [st, vs] = await Promise.all([
    api("/api/baseline/status"), api("/api/baseline/versions")]);
  $("#keep-num").textContent = st.keep || 10;
  const b = $("#baseline-status");
  if (st.current_version > 0) {
    b.style.display = "block";
    b.className = "freeze-banner ok";
    b.innerHTML = `当前生效基准：<b>v${st.current_version}</b>
      ${st.active ? `（固化于 ${esc(st.active.created_at || "")}，在用 ${st.active.live_count} 条 / 扫描 ${st.active.scan_count} 条）` : ""}
      · 待处理变化 ${st.pending} 条`;
  } else {
    b.style.display = "block";
    b.className = "freeze-banner warn";
    b.innerHTML = `尚无基准版本。待处理变化 ${st.pending} 条。`;
  }
  $("#baseline-tbody").innerHTML = vs.items.map((v, i) => `
    <tr>
      <td>${i + 1}</td>
      <td><b>v${v.version}</b></td>
      <td>${esc(v.created_at || "")}</td>
      <td>${v.live_count}</td>
      <td>${v.scan_count}</td>
      <td>${esc(v.reason || "—")}</td>
      <td>${v.active ? '<span class="badge b-ok">当前</span>' : '<span class="muted">历史</span>'}</td>
      <td class="ops">${v.active
        ? '<span class="muted">不可删</span>'
        : `<button class="mini" onclick="restoreBaseline(${v.version})">回退</button>
           <button class="mini danger" onclick="delBaseline(${v.version})">删除</button>`}</td>
    </tr>`).join("") || '<tr><td colspan="8" class="muted">暂无基准版本</td></tr>';
}

async function freezeNow() {
  const v = await showModal({
    title: "确认固化基准",
    body: "立即固化当前扫描 + 在用清单为下一轮基准？\n\n"
      + "· 请确认「频道变化」已全部处理完\n"
      + "· 固化后会自动备份扫描清单与组播清单",
    buttons: [
      { label: "取消", value: null },
      { label: "确认固化", value: "go", cls: "primary" },
    ],
  });
  if (v !== "go") return;
  const r = await api("/api/baseline/freeze", { method: "POST" });
  if (!r.ok) { toast(r.msg || "固化失败"); return; }
  toast(`已固化基准 v${r.version}（在用 ${r.live_count}）`);
  loadBaseline(); loadStats();
}

async function restoreBaseline(version) {
  const v = await showModal({
    title: "确认回退基准",
    body: `回退到基准 v${version}？\n\n将以此版本的在用清单重建（当前基准会先被备份）。`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认回退", value: "go", cls: "primary" },
    ],
  });
  if (v !== "go") return;
  const r = await api(`/api/baseline/versions/${version}/restore`, { method: "POST" });
  toast(r.msg || (r.ok ? "已回退" : "回退失败"));
  loadBaseline(); loadStats(); loadChannels(); loadCandidates();
}

async function delBaseline(version) {
  const v = await showModal({
    title: "⚠️ 确认删除基准版本",
    body: `确定删除基准 v${version}？\n\n`
      + `· 该版本的基准快照目录会被删除\n`
      + `· 目录会移入 基准数据/.trash/ 兜底，误删可手工找回\n`
      + `· 当前活动版本不可删除`,
    buttons: [
      { label: "取消", value: null },
      { label: "确认删除", value: "del", cls: "danger" },
    ],
  });
  if (v !== "del") return;
  try {
    const r = await api(`/api/baseline/versions/${version}`, { method: "DELETE" });
    toast(r.msg || "已删除");
  } catch (e) {
    toast("删除失败");
  }
  loadBaseline();
}

/* Telegram 测试通知 */
async function tgTest() {
  const v = await showModal({
    title: "发送 Telegram 测试通知",
    body: "将向已配置的 Telegram 推送三条示例消息（新增 / 失效 / 异常，均备注「测试」）。\n\n"
      + "请确认设置里的 Bot Token 与 Chat ID 已保存。",
    buttons: [
      { label: "取消", value: null },
      { label: "发送测试", value: "go", cls: "primary" },
    ],
  });
  if (v !== "go") return;
  try {
    const r = await api("/api/tg/test", { method: "POST" });
    toast(r.msg || (r.ok ? "已发送" : "发送失败"));
  } catch (e) {
    toast("发送失败，请检查 Token/ChatID");
  }
}

/* ---------- 设置 ---------- */
const CFG_KEYS = ["tg_bot_token", "tg_chat_id", "catchup_days",
  "catchup_cron_expr", "catchup_cron_enabled",
  "scan_concurrency", "scan_timeout", "cron_expr", "cron_enabled",
  "risk_change_ratio", "risk_change_abs",
  "keep_baseline_versions", "probe_probesize", "probe_analyzeduration",
  "probe_retries", "probe_retry_delay", "probe_throttle_ms",
  "keep_multi_audio_track"];

const DEFAULT_SCAN_TARGETS = [];  // 不预置内网地址，首次使用在设置里填自己的扫描目标

/* 扫描目标行：前缀 + 网段 + 端口 三要素一一对应 */
function addStargetRow(target = {}) {
  const row = document.createElement("div");
  row.className = "stargetrow";
  row.innerHTML = `
    <input class="st-prefix" placeholder="地址前缀，如 http://192.168.1.254:4022/rtp/" value="${escAttr(target.prefix || "")}">
    <input class="st-cidr" placeholder="网段，如 239.0.0.0/24" value="${escAttr(target.cidr || "")}">
    <input class="st-port" placeholder="端口，如 4056" value="${escAttr(target.port || "")}">
    <button class="delrow" type="button" title="删除该组合">删除</button>`;
  row.querySelector(".delrow").onclick = () => {
    const list = $("#starget-list");
    if (list.children.length <= 1) {
      row.querySelector(".st-prefix").value = "";
      row.querySelector(".st-cidr").value = "";
      row.querySelector(".st-port").value = "";
      return;
    }
    row.remove();
  };
  $("#starget-list").appendChild(row);
}

function renderStargets(jsonStr) {
  const list = $("#starget-list");
  list.innerHTML = "";
  let arr = [];
  try { arr = JSON.parse(jsonStr || "[]"); } catch (_) { arr = []; }
  if (!Array.isArray(arr) || !arr.length) arr = [{}];  // 空配置时给一行空白待填
  arr.forEach(t => addStargetRow(t || {}));
}

function collectStargets() {
  const out = [];
  $$("#starget-list .stargetrow").forEach(r => {
    const prefix = r.querySelector(".st-prefix").value.trim();
    const cidr = r.querySelector(".st-cidr").value.trim();
    const port = r.querySelector(".st-port").value.trim();
    if (prefix && cidr) out.push({ prefix, cidr, port });
  });
  return JSON.stringify(out);
}

async function loadConfig() {
  const c = await api("/api/config");
  CFG_KEYS.forEach(k => { const el = $("#cfg-" + k); if (el) el.value = c[k] ?? ""; });
  const tk = $("#cfg-tg_bot_token");
  if (tk) { tk.value = ""; tk.placeholder = c.tg_bot_token_set ? `已保存 ${c.tg_bot_token_masked}，留空不修改` : "123456:ABC..."; }
  $$("#tab-settings select").forEach(markSelect);
  renderStargets(c.scan_targets);
}

async function saveConfig() {
  const body = {};
  CFG_KEYS.forEach(k => { const el = $("#cfg-" + k); if (el) body[k] = el.value; });
  if (!body.tg_bot_token || !body.tg_bot_token.trim()) delete body.tg_bot_token;
  body.scan_targets = collectStargets();
  await api("/api/config", { method: "PUT", body: JSON.stringify(body) });
  $("#cfg-msg").textContent = "已保存 " + new Date().toLocaleTimeString();
  toast("设置已保存");
}

/* ---------- Tab ---------- */
function initTabs() {
  $$(".tab").forEach(b => b.onclick = () => {
    $$(".tab").forEach(x => x.classList.remove("active"));
    $$(".tabpane").forEach(x => x.classList.remove("active"));
    b.classList.add("active");
    $("#tab-" + b.dataset.tab).classList.add("active");
    if (b.dataset.tab === "scan") loadRuns();
    if (b.dataset.tab === "changes") loadCandidates();
    if (b.dataset.tab === "catchup") loadCatchup();
    if (b.dataset.tab === "backup") loadBackups();
    if (b.dataset.tab === "baseline") loadBaseline();
    if (b.dataset.tab === "settings") loadConfig();
    if (b.dataset.tab === "share") {
      const url = location.origin + "/multicast.m3u";
      $("#share-url").value = url;
      $("#share-hint").textContent = "提示：此地址返回当前启用的频道列表（含回放参数）。";
      const allUrl = $("#share-url-all");
      if (allUrl) allUrl.value = location.origin + "/all.m3u";
      renderScanAnalysis();
    }
  });
}

/* ---------- 初始化 ---------- */
window.addEventListener("DOMContentLoaded", () => {
  initTabs();
  initSubtabs();
  loadStats(); loadChannels(); loadGroups();

  $("#f-q").oninput = debounce(() => { state.page = 1; loadChannels(); }, 300);
  $("#f-exact").onchange = () => {
    state.page = 1;
    $("#f-exact").closest(".chk")?.classList.toggle("on", $("#f-exact").checked);
    loadChannels();
  };
  $("#f-exact").closest(".chk")?.classList.toggle("on", $("#f-exact").checked);
  $("#f-group").onchange = () => {
    state.page = 1; markSelect($("#f-group")); loadChannels();
  };
  markSelect($("#f-group"));
  // 分辨率筛选下拉（固定档位 + 未知）
  const fRes = $("#f-res");
  if (fRes) {
    fRes.innerHTML = '<option value="">全部分辨率</option>'
      + ["2160P", "1080P", "720P", "576P", "480P"]
        .map(r => `<option value="${r}">${r}</option>`).join("")
      + '<option value="unknown">未知（未扫描）</option>';
    fRes.onchange = () => { state.page = 1; markSelect(fRes); loadChannels(); };
    markSelect(fRes);
  }
  $("#f-abn").onchange = () => {
    state.page = 1;
    $("#f-abn").closest(".chk")?.classList.toggle("on", $("#f-abn").checked);
    loadChannels();
  };
  $("#f-abn").closest(".chk")?.classList.toggle("on", $("#f-abn").checked);
  const fDis = $("#f-disabled");
  if (fDis) {
    fDis.onchange = () => {
      state.page = 1;
      fDis.closest(".chk")?.classList.toggle("on", fDis.checked);
      loadChannels();
    };
    fDis.closest(".chk")?.classList.toggle("on", fDis.checked);
  }
  $("#p-prev").onclick = () => { if (state.page > 1) { state.page--; loadChannels(); } };
  $("#p-next").onclick = () => {
    if (state.page * state.size < state.total) { state.page++; loadChannels(); }
  };
  // 每页数量（在用清单）
  const pSize = $("#p-size");
  if (pSize) {
    pSize.value = String(state.size);
    pSize.onchange = () => {
      state.size = parseInt(pSize.value, 10) || 100;
      state.page = 1; loadChannels();
    };
  }
  $("#cp-prev").onclick = () => { if (cstate.page > 1) { cstate.page--; loadCandidates(); } };
  $("#cp-next").onclick = () => {
    if (cstate.page * cstate.size < cstate.total) { cstate.page++; loadCandidates(); }
  };
  // 每页数量（候选频道 - 扫描变化）
  const cpSize = $("#cp-size");
  if (cpSize) {
    cpSize.value = String(cstate.size);
    cpSize.onchange = () => {
      cstate.size = parseInt(cpSize.value, 10) || 100;
      cstate.page = 1; loadCandidates();
    };
  }
  // 导出列表
  const chExp = $("#btn-ch-export");
  if (chExp) chExp.onclick = () => exportChannels().catch(e => toast("导出失败：" + (e.message || e)));
  const candExp = $("#btn-cand-export");
  if (candExp) candExp.onclick = () => exportCandidates().catch(e => toast("导出失败：" + (e.message || e)));
  const benchExp = $("#btn-bench-export");
  if (benchExp) benchExp.onclick = () => exportBenchmark().catch(e => toast("导出失败：" + (e.message || e)));
  const reloadAll = async () => {
    if (!confirm("重新导入源数据？\n将以在用组播清单为基准重建，导入前会自动备份当前列表。")) return;
    const r = await api("/api/ingest/reload", { method: "POST" });
    toast("导入完成：" + JSON.stringify(r.stats));
    loadStats(); loadChannels(); loadCandidates();
  };
  $("#btn-reload").onclick = reloadAll;
  $("#btn-load-cand").onclick = loadCandidates;
  // 候选频道 - 基准扫描未入库
  const bRefresh = $("#btn-bench-refresh");
  if (bRefresh) bRefresh.onclick = loadBenchmarkScan;

  // 「重新导入」：强制清空并从源清单重建扫描清单（自愈：空数据/换源清单时用）
  const bReimport = $("#btn-bench-reimport");
  if (bReimport) bReimport.onclick = async () => {
    const ok = await showModal({
      title: "重新导入扫描清单",
      body: "将清空当前扫描清单明细，并从源清单文件重新导入后重新比对。确定继续？",
      buttons: [{ label: "取消", value: false }, { label: "确定导入", value: true, cls: "primary" }],
    });
    if (!ok) return;
    bReimport.disabled = true;
    try {
      const r = await api("/api/scan-list/reimport", { method: "POST" });
      if (r && r.error) throw new Error(r.error);
      toast(`已重新导入 ${r.imported ?? 0} 条`);
      bstate.page = 1;
      loadBenchmarkScan(); loadStats();
    } catch (e) {
      toast("重新导入失败：" + (e.message || e));
    } finally {
      bReimport.disabled = false;
    }
  };
  const bAdopt = $("#btn-bench-adopt");
  if (bAdopt) bAdopt.onclick = benchAdopt;

  // 健康扫描：候选频道（勾选优先，未勾选则本页全部）
  const bBenchHealth = $("#btn-bench-health");
  if (bBenchHealth) bBenchHealth.onclick = healthScanBench;
  const bq = $("#b-q");
  if (bq) bq.oninput = debounce(() => { bstate.page = 1; loadBenchmarkScan(); }, 300);
  const bex = $("#b-exact");
  if (bex) bex.onchange = () => {
    bstate.page = 1;
    bex.closest(".chk")?.classList.toggle("on", bex.checked);
    loadBenchmarkScan();
  };
  if (bex) bex.closest(".chk")?.classList.toggle("on", bex.checked);
  const bres = $("#b-res");
  if (bres) bres.onchange = () => { bstate.page = 1; markSelect(bres); loadBenchmarkScan(); };
  const babn = $("#b-abn");
  if (babn) babn.onchange = () => {
    bstate.page = 1;
    babn.closest(".chk")?.classList.toggle("on", babn.checked);
    loadBenchmarkScan();
  };
  const bprev = $("#b-prev");
  if (bprev) bprev.onclick = () => { if (bstate.page > 1) { bstate.page--; loadBenchmarkScan(); } };
  const bnext = $("#b-next");
  if (bnext) bnext.onclick = () => {
    if (bstate.page * bstate.size < bstate.total) { bstate.page++; loadBenchmarkScan(); }
  };
  // 每页数量（候选频道 - 扫描清单未入库）
  const bSize = $("#b-size");
  if (bSize) {
    bSize.value = String(bstate.size);
    bSize.onchange = () => {
      bstate.size = parseInt(bSize.value, 10) || 100;
      bstate.page = 1; loadBenchmarkScan();
    };
  }
  const bc1 = $("#btn-clear-changes");
  if (bc1) bc1.onclick = clearChanges;
  const bc2 = $("#btn-clear-changes2");
  if (bc2) bc2.onclick = clearChanges;
  $("#btn-backup-now").onclick = backupNow;
  $("#btn-refresh-backup").onclick = loadBackups;
  $("#btn-freeze").onclick = freezeNow;
  $("#btn-refresh-baseline").onclick = loadBaseline;
  $("#btn-regen").onclick = async () => {
    const r = await api("/api/m3u/regenerate?backup=1", { method: "POST" });
    toast(`已生成，共 ${r.count} 条`);
  };
  $("#btn-scan").onclick = () => doScan();
  const bScanStop = $("#btn-scan-stop");
  if (bScanStop) bScanStop.onclick = stopScan;
  const bScanCompare = $("#btn-scan-compare");
  if (bScanCompare) bScanCompare.onclick = compareScan;
  // 回放页：来源管理 + 统一频道库 + 注入
  $("#btn-cap-src-add").onclick = () => openSourceDialog(null);
  const bCapUpload = $("#btn-cap-src-upload");
  if (bCapUpload) bCapUpload.onclick = uploadSourceFile;
  $("#btn-cap-src-syncall").onclick = syncAllSources;
  const capQ = $("#cap-q");
  if (capQ) capQ.oninput = debounce(loadCatchupInjectable, 300);
  $("#btn-catchup-inject").onclick = injectCatchup;
  $("#btn-catchup-clear").onclick = clearCatchup;
  $("#btn-regen2").onclick = async () => {
    const r = await api("/api/m3u/regenerate", { method: "POST" });
    toast(`已生成，共 ${r.count} 条`); loadCatchupInjectable();
  };
  $("#btn-save-cfg").onclick = saveConfig;
  const btg = $("#btn-tg-test");
  if (btg) btg.onclick = tgTest;
  const bsMode = $("#btn-sort-mode");
  if (bsMode) bsMode.onclick = enterSortMode;
  const bgSort = $("#btn-group-sort");
  if (bgSort) bgSort.onclick = openGroupSort;
  const bsSave = $("#btn-sort-save");
  if (bsSave) bsSave.onclick = saveSort;
  const bsCancel = $("#btn-sort-cancel");
  if (bsCancel) bsCancel.onclick = exitSortMode;
  const bBatch = $("#btn-batch-group");
  if (bBatch) bBatch.onclick = batchGroup;
  const bBatchDisable = $("#btn-batch-disable");
  if (bBatchDisable) bBatchDisable.onclick = batchDisable;
  const bBatchEnable = $("#btn-batch-enable");
  if (bBatchEnable) bBatchEnable.onclick = batchEnable;
  const bBatchDelete = $("#btn-batch-delete");
  if (bBatchDelete) bBatchDelete.onclick = batchDelete;
  // 健康扫描：在用清单（勾选优先，未勾选则本页全部）
  const bHealth = $("#btn-health");
  if (bHealth) bHealth.onclick = healthScanLive;
  // 进度浮层关闭按钮
  const hpClose = $("#hprog-close");
  if (hpClose) hpClose.onclick = () => { $("#health-prog").style.display = "none"; };
  // 健康扫描停止按钮
  const hpStop = $("#hprog-stop");
  if (hpStop) hpStop.onclick = async () => {
    if (!HEALTH.taskId) return;
    try {
      await api("/api/probe/stop", { method: "POST", body: JSON.stringify({ task_id: HEALTH.taskId }) });
      hpStop.disabled = true;
      toast("正在停止健康扫描…");
      setTimeout(() => { hpStop.disabled = false; }, 3000);
    } catch (e) { toast("停止失败：" + (e.message || e)); }
  };
  $("#btn-add-starget").onclick = () => addStargetRow({});
  // 复制统一走 copyText：http 环境下 navigator.clipboard 不可用，它会自动降级 execCommand
  $("#btn-copy").onclick = () => copyText($("#share-url").value, "已复制订阅地址");
  const bCopyAll = $("#btn-copy-all");
  if (bCopyAll) bCopyAll.onclick = () => copyText($("#share-url-all").value, "已复制 all.m3u 订阅地址");

  // 输出数据：下载 / 显示（multicast.m3u）
  const bDl = $("#btn-out-download");
  if (bDl) bDl.onclick = () => {
    const a = document.createElement("a");
    a.href = location.origin + "/multicast.m3u?dl=1";
    a.download = "multicast.m3u";
    document.body.appendChild(a); a.click(); a.remove();
    toast("正在下载 multicast.m3u");
  };
  const bView = $("#btn-out-view");
  if (bView) bView.onclick = showM3uText;

  // 扫描清单：下载 / 显示 + 分析
  const bScanDl = $("#btn-scan-download");
  if (bScanDl) bScanDl.onclick = () => {
    const a = document.createElement("a");
    a.href = location.origin + "/scan_list.txt?dl=1";
    a.download = "scan_list.txt";
    document.body.appendChild(a); a.click(); a.remove();
    toast("正在下载 scan_list.txt");
  };
  const bScanView = $("#btn-scan-view");
  if (bScanView) bScanView.onclick = showScanListText;
  const bAllView = $("#btn-all-view");
  if (bAllView) bAllView.onclick = showAllM3uText;
  const bShareView = $("#btn-share-view");
  if (bShareView) bShareView.onclick = showM3uText;

  api("/api/scan/status").then(s => {
    if (s.running) pollScan();
  });
});

function debounce(fn, ms) {
  let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
