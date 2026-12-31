# IPTV 扫源工具

自托管的 IPTV 频道扫描与播放列表管理工具。定期扫描同网段频道、汇报新增与失效、
把回放参数注入组播 m3u、并提供后台管理与播放器可直接订阅的 m3u 链接。

> **数据定位**：以「在用的组播播放列表.m3u」为**唯一权威基准**。
> 后台展示、回放注入、m3u 输出全部以它为准。
> 「原始扫描数据.xlsx」**仅作为扫描目标参考**（提示哪些地址可能存在频道），
> **不产生候选、不进入后台展示**。
> 「catchup.m3u」仅用于给**在用清单**的频道注入回放参数。
>
> **候选新增只来自实际扫描**：只有扫描相对基准清单发现"清单里没有的新地址"或
> "清单里频道失效"时，才会出现在**频道变化**清单里。正常情况下变化应为 **0**。

## 功能

- **定期扫描**：ffprobe 探测你在设置里配置的 rtp2httpd 前缀下的频道地址，输出原始扫描结果
- **新增/失效汇报**：比对差异，Telegram 推送汇总消息
- **入库频道**（在用清单/基准）：展示标准名称 / 备注名称 / 分组 / 分辨率 / 视频编码 /
  帧率 / 动态范围 / 音频编码 / 声道 / 回放 / 状态 / 最后在线，
  支持搜索过滤、启用/禁用（软禁用可恢复）、详情、修改、删除、行内「体检」与批量「健康扫描」
- **频道变化**：实际扫描发现的变化，逐条标注 **新增 / 分辨率变化 / 失效**，可人工处理：
  - 新增 → **纳入清单**（回放来源有回放则**自动注入回放参数**）/ 忽略
  - 分辨率变化（标清↔高清↔4K）→ **保留新分辨率** / 忽略（回滚原分辨率）/ 从清单删除
  - 失效 → **从清单删除** / 忽略
- **处理完自动固化**：频道变化全部处理完成后，自动把当前**扫描结果**与**在用组播列表**
  固化为下一轮扫描的**比对基准**，并备份上一版（历史基准至少保留 10 个版本）
- **自动备份**：固化后（有变化时）自动备份扫描清单与组播清单两类，异常时可回退
- **风险管控**：单次扫描相对基准的变动超阈值时告警（后台横幅 + Telegram 推送）
- **回放来源管理**：本地文件 / 远程订阅两种来源，可添加、编辑、删除、勾选启用、
  优先级排序、手动/定时同步；同一频道命中多个来源时取优先级最高者
- **回放注入**：按启用的回放来源为**在用清单**中**真正支持回放**的频道注入 `catchup` 三参数
  （仅当回放条目声明了 `catchup` 属性才注入；纯直播频道**不注入**），
  支持一键注入全部 / 一键清除全部 / 重新生成 m3u
- **回放可取消**：`catchup` 以数据库状态为准，关闭后重新生成即剥离原行中残留的回放参数
- **保序输出**：原清单顺序保持不变，新增频道按分组插入到对应分组末尾
- **共享 m3u**：`/m3u` 端点返回当前启用频道，播放器直接订阅

## 字段命名（列表 / 详情 / 修改统一）

| 名称 | 含义 |
|---|---|
| **标准名称** | m3u 的 `tvg-name` |
| **备注名称** | 显示名，即 `#EXTINF` 逗号后的频道名 |
| **tvg-id** | 频道标识，用于匹配回放与节目单 |
| **分组** | m3u 的 `group-title` |
| 规范化名称 | 内部匹配用的归一化频道名（仅详情页展示） |
| 内部备注 | 历史兼容字段（仅详情页展示，不写入 m3u） |
| **入库频道 / 在用清单** | 已纳入订阅的频道及其清单（基准），「入库频道」是页面名 |
| **候选清单** | 扫描比对出的待处理变化（新增 / 分辨率变化 / 失效） |
| **扫描清单** | 扫描发现的全部频道（含未入库），「扫描清单未入库」是其中未纳入订阅的部分 |
| **纳入清单 / 加入候选清单** | 候选→入库 / 未入库→候选 两个动作的统一叫法 |
| **退库** | 从在用清单移除但保留在扫描清单（失效频道则彻底删除） |
| **回放** | catchup 回放参数（不用「回看」一词） |

> ⚠️ **安全提示**：后台管理页**没有登录密码**，8912 端口只应在内网访问，
> **不要做公网端口映射**。Telegram Token 在后台只以掩码显示，留空保存表示不修改。

## 快速开始（Docker / NAS 一键部署）

```bash
# 1) 确认三个源文件放在 ./runtime/source/（模板见 examples/）
#    组播播放列表.m3u（基准清单，必需）
#    原始扫描数据.xlsx（扫描目标参考）   catchup.m3u（本地回放来源，可选；
#    也可在后台「回放」页添加远程订阅来源。旧版回放文件名会被自动发现兼容）

# 2) 一键部署（NAS / Linux / macOS）
bash deploy.sh
#   Windows： deploy.bat

# 3) 访问后台（先 Ctrl+F5 强刷）
#    http://<NAS_IP>:8912                 后台管理
#    http://<NAS_IP>:8912/multicast.m3u   播放器订阅地址
#    http://<NAS_IP>:8912/all.m3u         全量订阅（含未入库）

# 4) 一行验收（看 build 与 scan_list 计数）
curl -s http://<NAS_IP>:8912/api/version
```

脚本会自动：环境检查 → CRLF 自愈 → 创建数据目录 → 端口占用检查 →
拉取 GHCR 镜像（**amd64 / arm64 多架构**，自动匹配本机）→ 启动容器 → 打印访问地址 → **`/api/version` 自检**。
**NAS 上无需安装 Python / ffmpeg**（镜像内已含 ffprobe）。

> `/api/version` 返回 **404** = 跑的是旧镜像，执行 `bash deploy.sh update` 拉取最新镜像。

> 迁移到新机器：把整个项目目录（运行数据都在 `runtime/` 下）拷过去，
> 再 `docker compose up -d` 即可。

其他命令：

```bash
bash deploy.sh update   # 拉取最新镜像并重启
bash deploy.sh status   # 查看状态与访问地址
bash deploy.sh logs     # 实时日志
bash deploy.sh stop     # 停止
```

首次启动会自动导入三个源文件、生成 `runtime/output/multicast.m3u` 并启动定时器。

## 目录说明

| 目录 | 用途 | 迁移 |
|---|---|---|
| `runtime/source/` | 用户提供的原始文件（容器内为 `源数据/`） | ✅ 需带走 |
| `runtime/output/` | 生成的 m3u、扫描报告（容器内为 `输出数据/`） | ✅ 需带走 |
| `runtime/data/` | `iptv.db` 数据库、`config.json` 配置 | ✅ **必须带走** |
| `runtime/backup/` | 扫描清单/组播清单备份（.m3u+.csv+.txt）、变更日志 | ✅ 建议带走 |
| `runtime/baseline/` | 固化基准的历史版本快照（保留≥10） | ✅ 建议带走 |
| `examples/` | 源文件模板（假数据，照着填自己的） | 随仓库 |
| `app/` | 后端代码 | 随镜像 |
| `static/` | 前端页面 | 随镜像 |

## 播放器订阅地址

```
http://<NAS_IP>:8912/m3u
```

直接填入支持 m3u 订阅的播放器（Kodi / TiviMate / PotPlayer 等）。

## 后台页面

1. **入库频道** — 在用清单（基准），搜索/过滤、启用禁用、详情、修改、删除、行内「体检」/批量「健康扫描」
2. **候选频道** — 含「候选清单」（相对**上一版扫描清单**的新增 / 分辨率变化 / 失效，逐条纳入 / 保留 / 删除 / 忽略，全部处理完自动固化）与「扫描清单未入库」（手动加入候选）
3. **扫描** — 手动触发（**实时进度条**：已完成/总数/在线数 + 当前阶段）、查看历史批次与差异、风险等级
4. **回放** — 回放来源管理（添加 / 编辑 / 删除 / 启用 / 优先级 / 同步，本地文件或远程订阅）、回放频道列表、一键注入全部 / 一键清除全部 / 重新生成 m3u
5. **备份** — 备份列表、一键回退、变更日志
6. **基准** — 固化状态、历史基准版本、一键回退
7. **分享** — 复制订阅地址（输出文件 `runtime/output/multicast.m3u`）
8. **设置** — Telegram Token/Chat ID、扫描并发/超时、**扫描目标（前缀+网段+端口，可增删）**、定时 cron、风险阈值、基准保留数、**探测重试/退避/错峰、ffprobe 采样参数**

## 频道变化 → 固化基准（核心工作流）

> **比对基准 = 上一版「扫描清单」快照（表 `scan_list_baseline_item`）**，
> 而不是当前的「在用清单/组播清单」。
> 这样**尚未入库**的频道一旦失效或分辨率变化，也能被报出来；
> 已在用的频道只要还在扫描清单里，就不会被误报成「新增」。

1. 扫描后，「频道变化」页列出相对上一版扫描清单的所有变化，逐条标注 **新增 / 分辨率变化 / 失效**
2. 人工处理每一条：
   - **新增**：点「改名」→ 输入框预填 **`未知频道-分辨率-视频-音频`**（如 `未知频道-1080P-H264-MP2`，
     帧率仅 4K/2160P 显示），只需把开头「未知频道」替换成真实频道名；
     再点「纳入清单」（若回放来源有同名回放，**自动注入回放参数**）或「忽略」
   - **分辨率变化**：分辨率列显示 `旧 → 新`，可「保留新分辨率」或「忽略（回滚）」或「从清单删除」
   - **失效**：点「从清单删除」或「忽略」
3. **全部处理完成后**，系统自动把当前扫描结果 + 在用组播列表**固化为下一轮比对基准**，
   并备份上一版（同时也会在变化清单页顶部提示「可立即固化」，可手动固化）
4. 固化历史在「基准版本」页查看，任意版本可一键回退（回退前自动备份当前基准）

固化快照存于 `runtime/baseline/baseline_v{N}/`（容器内 `基准数据/`）：
- `组播播放列表.m3u`（当轮在用清单）
- `扫描原始数据.json`（当轮扫描发现）
- `meta.json`（版本、时间、条数、原因）

> 历史基准至少保留 **10** 个版本（`keep_baseline_versions` 可调，最小 2）。

## 扫描清单数据层（v2：落库 + 基准固化）

「全量频道订阅（`all.m3u`）」与「扫描清单输出 + 分析」两个模块的数据源，
已从**直接读取 `runtime/source/原始扫描数据.xlsx`** 重构为**统一走数据库访问层**，
彻底解除对 xlsx 文件的死链依赖。

### 数据库选型

**继续使用项目既有的 SQLite**（`runtime/data/iptv.db`，WAL 模式），不引入新引擎：

| 候选 | 结论 | 理由 |
|---|---|---|
| **SQLite** | ✅ 采用 | 项目已用它存 `channel`/`baseline_version`/`scan_run`；单文件随数据卷迁移；WAL + 事务保证并发安全；单机 NAS 量级（百级频道、日级扫描）完全够用；零额外运维 |
| PostgreSQL / MySQL | ❌ | 需额外容器与运维，收益为零 |
| 新增 JSON/CSV 文件 | ❌ | 只是把「死链依赖」从 xlsx 换成另一个文件，无事务与查询能力 |

### 表结构（`app/db.py` SCHEMA）

| 表 | 作用 | 关键字段 |
|---|---|---|
| **`scan_list_channel`** | 扫描清单**频道明细**，始终保存最新状态 | `url`(唯一标识，用于地址匹配入库)、`seq`、`unicast_url`、`remark_name`、`resolution`；**扫描结果预留列**：`video_codec`/`audio_codec`/`audio_channels`/`frame_rate`/`status`；订阅状态 `in_m3u`；版本 `baseline_version`；时间 `latest_scan_at`/`last_online` |
| **`scan_list_baseline`** | **固化的基准扫描清单快照**（一次固化 = 一版） | `version`、`created_at`、`reason`、`source`(xlsx/scan)、`scan_run_id`、`total`/`included`/`excluded`、`res_dist_json`、`active` |
| **`scan_list_change`** | **历史变更记录**（增量/变更追溯） | `change_kind`(add/del/res/status/included/baseline/import)、`url`、`old_value`→`new_value`、`baseline_version`、`scan_run_id`、`note` |
| **`scan_list_baseline_item`** | **基准快照的频照明细**（每版一张全量明细表，扫描变化的**比对基准**） | `version`+`url`（联合唯一）、`remark_name`、`resolution`、`status`、`created_at`；最近 5 版循环保留 |

> 首次部署或老库升级时，应用启动会自动为当前生效版本**补一次明细快照**
> （`scanlist.ensure_baseline_snapshot()`，日志行：`扫描清单基准快照：{...}`），
> 无需手工操作；补快照前扫描会退回「当前扫描清单明细」作基准。

### 读取优先级与平滑回退

`app/scanlist.py` 是唯一数据访问层（DAO），读取顺序为：

1. **DB 基准快照**（已固化 → 以 `active` 基准为准，分析结果稳定可追溯）
2. **DB 最新明细**（有明细但未固化 → 取最新并实时刷新订阅状态）
3. **首次自动导入**（DB 为空 → 从 xlsx 导入后读）
4. **xlsx 直接兜底**（表缺失/不可读 → 直接读源文件，保证不空、不抛异常）

因此**数据库为空或尚未固化前可平滑回退到源数据**，且 `README` 所述旧流程不受影响。

### 初始导入脚本思路

`scanlist.import_from_xlsx(force=False)`：读 xlsx → 按 `url` 幂等 upsert：
- 新地址 → INSERT（同时按地址匹配写入初始 `in_m3u`）
- 已存在 → 只补齐清单侧字段（`seq`/`unicast_url`/`remark_name`），
  **绝不覆盖**已由扫描填写的扫描结果与订阅状态

应用启动（`app/main.py` lifespan）自动执行一次（已存在则跳过），并 `ensure_first_baseline()`
在无基准时生成 `v1`。

### 后续扫描更新的同步路径

```
扫描完成 (app/scan/scanner.py)
   └─→ scanlist.apply_scan_results(probe_map, scan_run_id)
         ├─ 命中且成功 → 回填 video/audio/channels/frame_rate/resolution，
         │               status='online'，更新 latest_scan_at/last_online
         ├─ 命中但失败 → status='offline'
         └─ 未命中     → status='offline'（本轮未探测到）
         └─→ 变更写入 scan_list_change（kind=status/res，可追溯与差异分析）

基准固化 (app/baseline.py::freeze_baseline)
   └─→ scanlist.freeze_baseline(reason, source='scan')
         └─ 版本 +1、旧版 active=0、明细标记 baseline_version=新版本、记录 baseline 变更
```

**「基准版本」与「最新扫描结果」的区分**：`baseline_version > 0` 表示该条已进入某版固化基准；
`latest_scan_at` 表示最近一次扫描命中时间。两者并存，互不覆盖。

### 相关接口

| 接口 | 说明 |
|---|---|
| `GET /api/scan-list/stats` | 扫描清单分析（总量/入库/未入库/分辨率分布），走 DAO |
| `GET /scan_list.txt` | 扫描清单文本（含分析头）；`?dl=1` 下载 `?view=1` 内联 |
| `GET /all.m3u` | 全量频道订阅（含扫描到的所有频道，`group-title` 区分已入库/未入库） |
| `GET /api/benchmark-scan` | 未入库候选频道（含统计与数据源诊断） |
| `POST /api/benchmark-scan/adopt` | 候选批量加入在用清单（订阅状态按地址自动刷新） |

## 备份与风险管控

系统备份**两类清单**，规则一致：**有变化才备份，无变化自动跳过**（避免堆积冗余快照）。

| 清单类型 | 内容 | 命名 |
|---|---|---|
| **扫描清单** | 原始扫描数据（`source='scan'` 全部发现，含分辨率/编码等参数） | `扫描清单-YYYYmmddHHMM` |
| **组播清单** | 在用组播列表（`source='m3u'` 启用条目） | `组播清单-YYYYmmddHHMM` |

每个备份同时产出三种文件：`.m3u`（可直接比对/恢复）、`.csv`（便于人工用 Excel 查看参数）、
`.txt`（时间/原因/条目数说明）。被「一键清空」忽略的轮次同样备份，文件名追加 `-忽略` 区分。

**备份时机**：

- **基准固化后**（扫描清单 + 组播清单）
- **一键清空（忽略本轮）后**（两类清单，带 `-忽略` 标记）
- 重新导入源数据前 / 纳入清单前 / 删除在用频道前（组播清单）
- 手动备份（后台「备份/变更」页按钮，可用 `kind=scan|live|both` 指定）

所有变更写入 `runtime/backup/变更日志.log`，后台「备份/变更」页可查看备份列表、类型标签、
一键回退（仅组播清单可回退为当前输出）。

> 旧命名 `m3u_YYYYmmdd_HHMMSS.m3u` 可经 `POST /api/backups/migrate` 自动重命名为
> `组播清单-YYYYmmddHHMM.m3u`，内容保持不变。

**风险管控**：每次扫描会计算相对基准清单的变动量（新增 + 失效），
超过任一阈值即判定为「异常变动」，后台顶部显示红色告警横幅、Telegram 推送带 ⚠️ 告警，
并提示人工核实（系统不自动改写清单，需人工确认）。阈值可在设置页调整：

| 键 | 说明 | 默认 |
|---|---|---|
| `risk_change_ratio` | 变动占比阈值（0.15 = 15%） | `0.15` |
| `risk_change_abs` | 变动绝对数量阈值（个） | `20` |
| `keep_baseline_versions` | 基准版本至少保留个数 | `10` |

## 配置项（后台设置页 / `runtime/data/config.json`）

| 键 | 说明 | 默认 |
|---|---|---|
| `tg_bot_token` | Telegram Bot Token | 空（不推送） |
| `tg_chat_id` | Telegram Chat ID | 空 |
| `catchup_days` | 回放天数（**仅兜底**：来源未写天数时使用） | `7` |
| `catchup_cron_expr` | 回放订阅定时更新规则（分 时 日 月 周） | `0 4 * * *` |
| `catchup_cron_enabled` | 启用回放订阅定时更新 | `1` |
| `scan_concurrency` | 扫描并发（线程） | `4` |
| `scan_timeout` | 单地址超时(秒) | `8` |
| `scan_targets` | 扫描目标（**多个「前缀+网段+端口」组合**，JSON 数组） | 空（在设置页填写，不预置） |
| `scan_ports` | 端口（全局，追加到每个探测地址末尾） | `4056` |
| `cron_expr` | 定时扫描规则（分 时 日 月 周） | `0 3 * * *` |
| `cron_enabled` | 启用定时扫描 | `1` |
| `probe_retries` | 探测**失败后**额外重试次数（0=不重试；在线即立即返回，不浪费） | `2` |
| `probe_retry_delay` | 重试退避基数(秒)，第 N 次等待 `delay×N + 随机抖动` | `1.5` |
| `probe_throttle_ms` | 并发启动错峰上限(毫秒)，0=关闭 | `0` |
| `probe_probesize` | ffprobe 采样字节数（**过小会漏掉后排列的音轨**） | `5000000` |
| `probe_analyzeduration` | ffprobe 分析时长(微秒) | `3000000` |
| `keep_multi_audio_track` | 库中已有 ≥2 轨而本次只探到 1 轨时，1=保留库中记录（防 AC3 5.1 被降级成 MP2） | `1` |

## 探测稳定性（重试 / 退避 / 错峰）

组播/单播链路偶发抖动会让**实际在线**的频道被误判成离线（手动再探几次又正常）。
处理方式（全程只对**失败**的地址生效，一旦成功立即返回）：

```
probe(url) → probe_once()
   ├─ 成功 → 立即返回（attempts=N, retried=True/False）
   └─ 失败 → sleep(delay × 第N次 + 随机抖动) → 再探，最多 retries 次
```

- 生效范围：全量扫描（`scanner`）、健康扫描（`health`）—— 三处统一走 `prober.probe()`
- 并发启动时按 `probe_throttle_ms` 随机错峰，避免一批请求同时打在同一转发器上
- 结果带 `attempts`（尝试次数）与 `retried`（是否靠重试救回来），体检结果页可看出哪些频道是靠重试才通的

## 容器资源限制

`docker-compose.yml` 已限制，扫描时不会把 NAS 拖垮：

| 项 | 值 | 说明 |
|---|---|---|
| `deploy.resources.limits.cpus` | `1.0` | 最多 1 核（v2 compose 语法） |
| `deploy.resources.limits.memory` | `512M` | 硬上限，超出会被内核 OOM kill |
| `deploy.resources.reservations.memory` | `128M` | 软预留 |
| `pids_limit` | `256` | 防止 ffprobe 进程泄漏拖垮宿主 |
| `logging` | `json-file` 10m × 3 | 日志最多 30MB 滚动 |

> 老版 `docker-compose`（v1）不认 `deploy.resources`，文件里已注释对应写法
> （`mem_limit: 512m` / `cpus: 1.0`），取消注释并删掉 `deploy:` 段即可。
>
> 若扫描依旧偏重，优先把「设置」页 `scan_concurrency`（默认 4）调到 2。

## 网络说明

组播已由 **rtp2httpd** 转换为内网单播地址，因此容器使用普通 bridge 网络即可，
**无需 host 网络**。只需保证容器能访问「扫描目标」里各前缀（`scan_targets[].prefix`）
所在的地址（同网段或可路由）。

## 扫描范围

扫描网段在后台「设置」里配置（不预置任何网段），前缀 + 网段**一一对应**，
可在「设置 → 扫描目标」增删多个「前缀 + 网段」组合（配置 `scan_targets`）。

## 升级与兼容

更新镜像（`docker compose pull && docker compose up -d`）不会动你的数据，兼容承诺：

- **目录布局不变**：`runtime/{data,source,output,backup,baseline}` 挂载路径长期稳定，
  升级不要求挪目录、改 compose
- **配置与数据库向后兼容**：`runtime/data/config.json`（含扫描目标、Telegram 设置）
  与 `iptv.db` 只做增量迁移（加表/加列），旧数据原样保留；新配置项都有默认值
- **源文件名兼容**：`组播播放列表.m3u`、`原始扫描数据.xlsx` 约定不变；
  本地回放文件新名 `catchup.m3u`，旧版文件名会被自动发现，已登记的回放来源路径不受影响
- **订阅地址不变**：`/multicast.m3u`、`/all.m3u`、`/m3u` 端点与 8912 端口保持稳定
- 每次更新后可用 `curl -s http://<NAS_IP>:8912/api/version` 核对 build 号与频道计数

## 迁移与恢复

迁移时把整个 `runtime/` 目录拷到新机器即可。

## 本地开发（不使用 Docker）

```bash
python -m venv venv
venv/Scripts/pip install -r requirements.txt
venv/Scripts/python -m uvicorn app.main:app --reload --port 8912
```

注意：本地需自行安装 ffmpeg（含 ffprobe）才能扫描。
