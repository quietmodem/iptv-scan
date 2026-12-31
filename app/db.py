"""SQLite 数据访问层：连接、建表、通用 CRUD。"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterable

from .config import DB_PATH, ensure_dirs

SCHEMA = """
CREATE TABLE IF NOT EXISTS channel (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_name       TEXT NOT NULL,
    display_name    TEXT,
    remark_name     TEXT,
    tvg_id          TEXT,
    tvg_name        TEXT,
    group_title     TEXT,
    resolution      TEXT,
    width           INTEGER,
    height          INTEGER,
    video_codec     TEXT,
    audio_codec     TEXT,
    audio_channels  TEXT,
    audio_tracks    TEXT,                 -- 全部音轨明细（JSON），多音轨频道用
    frame_rate      TEXT,
    hdr             TEXT,
    support_catchup INTEGER DEFAULT 0,
    catchup_mode    TEXT,
    catchup_days    INTEGER,
    catchup_source  TEXT,
    catchup_slug    TEXT,
    catchup_entry_id INTEGER,             -- 当前注入的回放明细（catchup_entry.id）
    enabled         INTEGER DEFAULT 1,
    is_new          INTEGER DEFAULT 0,
    abnormal        INTEGER DEFAULT 0,
    change_type     TEXT,
    handled         INTEGER DEFAULT 0,
    prev_resolution TEXT,
    prev_meta       TEXT,                 -- 技术参数变化的旧值 JSON（视频/帧率/动态范围/音频/声道）
    first_seen      TEXT,
    last_online     TEXT,
    source          TEXT,
    url             TEXT NOT NULL,
    unicast_url     TEXT,
    raw_extinf      TEXT,
    sort_order      INTEGER DEFAULT 0,
    created_at      TEXT,
    updated_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_channel_url ON channel(url);
CREATE INDEX IF NOT EXISTS idx_channel_tvgid ON channel(tvg_id);
CREATE INDEX IF NOT EXISTS idx_channel_group ON channel(group_title);
CREATE INDEX IF NOT EXISTS idx_channel_sort ON channel(sort_order);

CREATE TABLE IF NOT EXISTS baseline_version (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    version     INTEGER,
    created_at  TEXT,
    reason      TEXT,
    live_count  INTEGER DEFAULT 0,
    scan_count  INTEGER DEFAULT 0,
    live_file   TEXT,
    scan_file   TEXT,
    active      INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan_run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT,
    finished_at TEXT,
    scanned     INTEGER DEFAULT 0,
    online      INTEGER DEFAULT 0,
    offline     INTEGER DEFAULT 0,
    new_count   INTEGER DEFAULT 0,
    res_count   INTEGER DEFAULT 0,
    risk_level  TEXT,
    discarded   INTEGER DEFAULT 0,
    report_json TEXT
);

CREATE TABLE IF NOT EXISTS scan_item (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER,
    channel_id  INTEGER,
    url         TEXT,
    name        TEXT,
    result      TEXT,
    probed_resolution TEXT,
    probed_video TEXT,
    probed_audio TEXT,
    FOREIGN KEY(run_id) REFERENCES scan_run(id)
);
CREATE INDEX IF NOT EXISTS idx_scan_item_run ON scan_item(run_id);

CREATE TABLE IF NOT EXISTS config (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS tg_push (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    pushed_at TEXT,
    run_id    INTEGER,
    message   TEXT,
    ok        INTEGER,
    resp      TEXT
);

CREATE TABLE IF NOT EXISTS alias_map (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    yangshipin_id  TEXT NOT NULL,
    channel_tvg_id TEXT,
    norm_name      TEXT
);
CREATE INDEX IF NOT EXISTS idx_alias_ysp ON alias_map(yangshipin_id);

-- ==================== 回放（catchup）数据层 ====================
-- catchup_source：回放来源（本地文件 / 远程订阅），勾选启用、可调优先级。
CREATE TABLE IF NOT EXISTS catchup_source (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,        -- 来源名称
    kind         TEXT NOT NULL,        -- file=本地文件 / remote=远程订阅
    path         TEXT NOT NULL,        -- 本地路径 或 远程 URL
    enabled      INTEGER DEFAULT 1,    -- 是否启用（勾选）
    priority     INTEGER DEFAULT 0,    -- 优先级（越小越优先）
    last_sync_at TEXT,                 -- 最近一次同步时间
    last_status  TEXT,                 -- 最近同步状态
    entry_count  INTEGER DEFAULT 0,    -- 解析出的回放频道数
    created_at   TEXT,
    updated_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_cap_src_prio ON catchup_source(priority);

-- catchup_entry：统一回放频道明细（channel_key 归一化后按频道去重匹配）。
CREATE TABLE IF NOT EXISTS catchup_entry (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     INTEGER NOT NULL,    -- 所属来源 catchup_source.id
    channel_key   TEXT NOT NULL,       -- norm_key(tvg_id/tvg_name/名称)
    tvg_id        TEXT,
    tvg_name      TEXT,
    display_name  TEXT,
    group_title   TEXT,
    catchup_mode  TEXT,                -- append / default
    catchup_days  INTEGER,             -- 回放天数
    catchup_source TEXT,               -- 完整回放地址（绝对 URL）
    live_url      TEXT,                -- 源 m3u 直播地址
    slug          TEXT,                -- 回放标识
    created_at    TEXT,
    updated_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_cap_entry_key ON catchup_entry(channel_key);
CREATE INDEX IF NOT EXISTS idx_cap_entry_src ON catchup_entry(source_id);

-- ==================== 扫描清单（原始扫描数据）数据层 ====================
-- 说明：把「原始扫描清单（源数据/原始扫描数据.xlsx）」落库，作为所有
--       「扫描清单未入库 / 全量订阅 / 扫描清单分析」模块的数据源，
--       彻底解除对 xlsx 文件的死链依赖。
--
-- scan_list_baseline：固化的**扫描清单基准快照**（一次固化 = 一版）。
--                     首次扫描完成或首次固化时生成 v1；active=1 为当前基准。
CREATE TABLE IF NOT EXISTS scan_list_baseline (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    version       INTEGER,                 -- 基准版本号（递增）
    created_at    TEXT,                    -- 固化时间
    reason        TEXT,                    -- 固化原因
    source        TEXT DEFAULT 'xlsx',     -- 快照来源：xlsx(初始导入) / scan(扫描后固化)
    scan_run_id   INTEGER,                 -- 关联的扫描轮次（若有）
    total         INTEGER DEFAULT 0,       -- 清单总条数
    included      INTEGER DEFAULT 0,       -- 已入库条数
    excluded      INTEGER DEFAULT 0,       -- 未入库条数
    res_dist_json TEXT,                    -- 分辨率分布（JSON 字符串）
    active        INTEGER DEFAULT 0        -- 是否当前生效基准
);
CREATE INDEX IF NOT EXISTS idx_scan_base_active
    ON scan_list_baseline(active, version);

-- scan_list_channel：扫描清单频道明细（**始终保存最新状态**）。
--   「基准版本」与「最新扫描结果」通过 baseline_version 字段区分：
--     baseline_version > 0 → 该条已进入某版固化基准；
--     latest_scan_at      → 最近一次扫描命中时间（最新扫描结果）。
--   订阅状态（in_m3u）由**播放地址匹配在用清单**得到，可回写。
CREATE TABLE IF NOT EXISTS scan_list_channel (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    seq             INTEGER DEFAULT 0,     -- 原始清单序号
    url             TEXT NOT NULL,         -- 播放地址（唯一标识，用于匹配入库）
    unicast_url     TEXT,                  -- 对应单播地址（清单列）
    remark_name     TEXT,                  -- 备注名称（清单列）
    resolution      TEXT,                  -- 分辨率（基准，来自清单）
    -- 以下为**扫描结果**字段：清单不提供，扫描后回填（当前预留空）
    video_codec     TEXT,
    audio_codec     TEXT,
    audio_channels  TEXT,
    audio_tracks    TEXT,                  -- 全部音轨明细（JSON），多音轨频道用
    frame_rate      TEXT,
    hdr             TEXT,                  -- 动态范围：HLG / HDR / SDR
    status          TEXT,                  -- 状态：online/offline/unknown
    -- 订阅状态（是否已加入在用播放列表，按播放地址匹配）
    in_m3u          INTEGER DEFAULT 0,
    include_xlsx    INTEGER DEFAULT 0,     -- 原 xlsx「是否纳入m3u列表」标记
    -- 版本与时间
    baseline_version INTEGER DEFAULT 0,    -- 归属的固化基准版本（0=尚未进入基准）
    latest_scan_at  TEXT,                  -- 最近一次扫描命中时间
    last_online     TEXT,                  -- 最近一次在线时间
    created_at      TEXT,
    updated_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_scan_list_url ON scan_list_channel(url);
CREATE INDEX IF NOT EXISTS idx_scan_list_inc ON scan_list_channel(in_m3u);
CREATE INDEX IF NOT EXISTS idx_scan_list_base ON scan_list_channel(baseline_version);

-- scan_list_baseline_item：**基准扫描清单的明细快照**（一版一行一条）。
--   用途：后续每轮扫描拿「本次结果」与「上一版固化快照」比对，
--   得出 新增 / 失效 / 分辨率变化（而不是拿在用清单去比）。
CREATE TABLE IF NOT EXISTS scan_list_baseline_item (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    version        INTEGER NOT NULL,     -- 所属基准版本
    url            TEXT NOT NULL,        -- 播放地址（唯一标识）
    remark_name    TEXT,
    resolution     TEXT,
    video_codec    TEXT,
    audio_codec    TEXT,
    audio_channels TEXT,
    audio_tracks   TEXT,                 -- 全部音轨明细（JSON）
    frame_rate     TEXT,
    hdr            TEXT,                 -- 动态范围：HLG / HDR / SDR
    status         TEXT,                 -- 固化时的状态 online/offline/unknown
    in_m3u         INTEGER DEFAULT 0,    -- 固化时是否已在在用清单
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_slbi_ver ON scan_list_baseline_item(version);
CREATE UNIQUE INDEX IF NOT EXISTS idx_slbi_ver_url
    ON scan_list_baseline_item(version, url);

-- scan_list_change：扫描清单的**历史变更记录**（增量/变更追溯）。
CREATE TABLE IF NOT EXISTS scan_list_change (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    changed_at  TEXT,
    change_kind TEXT,                      -- add/del/res/status/included/baseline/import
    url         TEXT,
    name        TEXT,
    old_value   TEXT,
    new_value   TEXT,
    baseline_version INTEGER DEFAULT 0,    -- 变更时所属基准版本
    scan_run_id INTEGER,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_scan_chg_time ON scan_list_change(changed_at);
CREATE INDEX IF NOT EXISTS idx_scan_chg_url ON scan_list_change(url);
"""


def get_conn() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """轻量迁移：为老库补列（SQLite 无 IF NOT EXISTS 加列）。"""
    def cols(table: str) -> set[str]:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}

    try:
        sr = cols("scan_run")
        if "risk_level" not in sr:
            conn.execute("ALTER TABLE scan_run ADD COLUMN risk_level TEXT")
        if "res_count" not in sr:
            conn.execute("ALTER TABLE scan_run ADD COLUMN res_count INTEGER DEFAULT 0")
        if "discarded" not in sr:
            # 本轮扫描结果被用户「一键清空/忽略」：不参与数据固化判定
            conn.execute("ALTER TABLE scan_run ADD COLUMN discarded INTEGER DEFAULT 0")
    except Exception:
        pass

    try:
        ch = cols("channel")
        if "change_type" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN change_type TEXT")
        if "handled" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN handled INTEGER DEFAULT 0")
        if "prev_resolution" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN prev_resolution TEXT")
        if "prev_meta" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN prev_meta TEXT")
        # 索引在建列之后创建，兼容老库
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_change ON channel(change_type, handled)")
        # 多音轨明细（JSON）。老库补列，避免在已建表上漏掉
        if "audio_tracks" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN audio_tracks TEXT")
        # 回放明细关联（2026-10-12 回放模块重构）：记录当前注入的回放来源明细
        if "catchup_entry_id" not in ch:
            conn.execute("ALTER TABLE channel ADD COLUMN catchup_entry_id INTEGER")
    except Exception:
        pass

    try:
        slc = cols("scan_list_channel")
        if "audio_tracks" not in slc:
            conn.execute("ALTER TABLE scan_list_channel ADD COLUMN audio_tracks TEXT")
        if "hdr" not in slc:
            conn.execute("ALTER TABLE scan_list_channel ADD COLUMN hdr TEXT")
        # 基准快照明细补动态范围列（固化基准时完整存档技术参数，供下轮比对）
        slbi = cols("scan_list_baseline_item")
        if "hdr" not in slbi:
            conn.execute("ALTER TABLE scan_list_baseline_item ADD COLUMN hdr TEXT")
    except Exception:
        pass

    # 「扫描清单未入库」支持编辑分组（2026-10-12）：
    # 用户可在入库前预设分组，「加入候选清单 → 纳入清单」时自动带过去。
    try:
        slc2 = cols("scan_list_channel")
        if "group_title" not in slc2:
            conn.execute("ALTER TABLE scan_list_channel ADD COLUMN group_title TEXT")
    except Exception:
        pass

    # 回放模式归一（2026-10-12，幂等）：
    # catchup_source 库内存的是**完整回放地址**（见 catchup.build_catchup_url），
    # 而 append 模式会让播放器把该地址再拼一次直播地址 → 回看无法播放。
    # 因此凡 catchup_source 为绝对 http(s) 的条目，模式一律记为 default。
    for _t in ("channel", "catchup_entry"):
        try:
            conn.execute(
                f"UPDATE {_t} SET catchup_mode='default' "
                f"WHERE catchup_mode='append' AND catchup_source LIKE 'http%'")
        except Exception:
            pass


def query_all(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(sql, tuple(params)).fetchall()


def query_one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(sql, tuple(params)).fetchone()


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    with db() as conn:
        cur = conn.execute(sql, tuple(params))
        return cur.lastrowid


def executemany(sql: str, seq: Iterable[Iterable[Any]]) -> None:
    with db() as conn:
        conn.executemany(sql, [tuple(x) for x in seq])
