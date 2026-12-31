"""ffprobe 探测封装：探测单播/组播地址，返回分辨率/编码/声道等。"""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional

FFPROBE = shutil.which("ffprobe") or "ffprobe"

# 多音轨时的**优选顺序**（分数越高越优先）。
# 排序规则：声道数 × 10 + 编码档次分 —— 即「先比声道数，再比编码」。
# 例：AC3 5.1(6声道,6分)=66  >  MP2 2.0(2声道,2分)=22 → 选 AC3 5.1
_AUDIO_CODEC_RANK = {
    "TRUEHD": 10, "MLP": 10, "DTS-HD": 9, "DTS": 7,
    "EAC3": 8, "AC3": 6, "FLAC": 5, "AAC": 5, "AAC_LATM": 4,
    "MP3": 3, "MP2": 2, "PCM": 4,
}


def _audio_score(codec: str, channel_count: int) -> int:
    return (channel_count or 0) * 10 + _AUDIO_CODEC_RANK.get((codec or "").upper(), 1)


@dataclass
class ProbeResult:
    ok: bool
    resolution: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    video_codec: Optional[str] = None
    audio_codec: Optional[str] = None      # **最优**音轨的编码（多音轨时取最优）
    audio_channels: Optional[str] = None   # **最优**音轨的声道标签
    frame_rate: Optional[str] = None
    hdr: Optional[str] = None              # 动态范围：HLG / HDR / SDR / 空(无法识别)
    error: Optional[str] = None
    audio_tracks: list = field(default_factory=list)   # 全部音轨明细（可能为空）
    audio_track_count: int = 0
    attempts: int = 1                  # 实际尝试次数（含重试）
    retried: bool = False              # 是否靠重试才成功（用于诊断误判）


def _map_resolution(w: int | None, h: int | None) -> Optional[str]:
    if not w or not h:
        return None
    if h >= 2000 or w >= 3840:
        return "2160P"
    if h >= 1000 or w >= 1900:
        return "1080P"
    if h >= 700 or w >= 1200:
        return "720P"
    if h >= 500:
        return "576P"
    return f"{w}x{h}"


def _map_channels(n: int | None) -> Optional[str]:
    if not n:
        return None
    if n >= 6:
        return "5.1"
    if n >= 3:
        return "2.1"
    if n >= 2:
        return "2.0"
    return "1.0"


def _map_hdr(stream: dict) -> Optional[str]:
    """从视频流元数据判断动态范围：HLG / HDR / SDR / None（无法识别）。

    判断依据（ffprobe 返回的 color 相关字段，优先级从高到低）：
      1. side_data 带 mastering display / content light level → HDR（HDR10 明确）
      2. color_transfer = smpte2084 → HDR（PQ 曲线，HDR10，常见于国外频道）
      3. color_transfer = arib-std-b67 → HLG（ARIB STD-B67，HLG 的 EOTF）
      4. color_transfer 为标准 SDR 曲线（bt709/bt601/bt470bg 等）→ SDR
      5. transfer 缺失或 reserved，但 color_primaries = bt2020 → HLG
         （对齐 APTV 的宽松推断：国内 4K 频道转码后 transfer 常丢失/写 reserved，
          但 bt2020 原色仍在，实际是 HLG 源）
      6. 以上都无结论 → 按分辨率兜底：非 4K（height<2000）视为 SDR。
      7. 4K 但完全无 color 元数据 → 按 bit depth 兜底（对齐 APTV）：
         8bit（yuv420p / Main profile）→ SDR；10bit（yuv420p10le / Main 10）→ HLG。
         仍无法判断 bit depth 才返回 None。
    """
    # 1) side_data 兜底优先：带 mastering display / content light level → 明确 HDR
    for sd in stream.get("side_data_list") or []:
        if not isinstance(sd, dict):
            continue
        if any(k in sd for k in ("mastering_display_color_volume",
                                  "content_light_level")):
            return "HDR"

    ct = (stream.get("color_transfer") or "").strip().lower()
    cp = (stream.get("color_primaries") or "").strip().lower()

    # 2) 明确 transfer 值优先（不受 primaries 影响）
    if ct == "smpte2084":
        return "HDR"
    if ct == "arib-std-b67":
        return "HLG"
    if ct in ("bt709", "bt601", "bt470m", "bt470bg", "smpte170m",
              "smpte240m", "iec61966-2-1", "iec61966-2-4", "gamma22",
              "gamma28", "linear"):
        return "SDR"

    # 3) transfer 缺失 / reserved / 其它非标准值 → 退看 color_primaries
    if cp == "bt2020" or cp == "bt2020nc":
        # bt2020 原色：国内 4K 频道多为 HLG 源（转码后 transfer 丢失或写 reserved）
        return "HLG"
    if cp in ("bt709", "bt470bg", "smpte170m", "smpte240m"):
        return "SDR"

    # 4) 完全没有 color 元数据 → 分辨率 + bit depth 兜底
    h = stream.get("height")
    if isinstance(h, int) and h > 0:
        if h < 2000:
            # 非 4K：国内组播 HDR/HLG 只存在于 4K，非 4K 一律视为 SDR
            return "SDR"
        # 4K 且无 color 信息 → 按 bit depth 兜底（对齐 APTV）
        return _hdr_by_bit_depth(stream)
    return None


def _hdr_by_bit_depth(stream: dict) -> Optional[str]:
    """4K 但完全没有 color 元数据时，按 bit depth 兜底判断动态范围。

    对齐 APTV 的做法：真实 HLG 源被转码降 bit 后，transfer/primaries 全丢，
    只剩 pix_fmt / profile 能反映 bit depth：
      - 8bit（yuv420p / Main / High profile）→ 已退化，实际是 SDR 内容
      - 10bit（yuv420p10le / Main 10 profile）→ 真 HDR 转码，标 HLG
      - 都无法判断 → 返回 None
    """
    pix_fmt = (stream.get("pix_fmt") or "").strip().lower()
    profile = (stream.get("profile") or "").strip().lower()

    # 10bit 判定：pix_fmt 带 10le/10be/p10，或 profile 为 Main 10 / High 10
    if "10le" in pix_fmt or "10be" in pix_fmt or "p10" in pix_fmt:
        return "HLG"
    if profile in ("main 10", "main10", "high 10", "high10"):
        return "HLG"

    # 8bit 判定：pix_fmt 为标准 8bit 格式，或 profile 为 8bit 常规 profile
    if pix_fmt in ("yuv420p", "yuvj420p", "nv12", "nv21", "yuv422p", "yuv444p"):
        return "SDR"
    if profile in ("main", "high", "baseline", "main 4:4:4"):
        return "SDR"

    return None


def _cfg_int(key: str, default: int) -> int:
    """读取配置里的整数（失败回落默认值，绝不抛异常）。"""
    try:
        from ..config import load_config
        v = int(load_config().get(key, default) or default)
        return v if v > 0 else default
    except Exception:  # noqa: BLE001
        return default


def _cfg_float(key: str, default: float) -> float:
    """读取配置里的浮点数（失败回落默认值，绝不抛异常）。"""
    try:
        from ..config import load_config
        v = float(load_config().get(key, default) or default)
        return v if v >= 0 else default
    except Exception:  # noqa: BLE001
        return default


def probe_once(url: str, timeout: int = 8,
               probesize: Optional[int] = None,
               analyzeduration: Optional[int] = None) -> ProbeResult:
    """单次 ffprobe 探测（不重试）。timeout 为子进程硬超时（秒）。

    probesize / analyzeduration 为 None 时读取后台配置
    （probe_probesize / probe_analyzeduration）。**采样量必须够大**，
    否则多音轨频道排在后面的音轨（AC3 5.1 常在 MP2 之后）不会被解析出来，
    导致只看到 MP2 而误判。
    """
    ps = probesize if probesize else _cfg_int("probe_probesize", 5000000)
    ad = analyzeduration if analyzeduration else _cfg_int(
        "probe_analyzeduration", 3000000)
    cmd = [
        FFPROBE, "-v", "quiet", "-print_format", "json",
        "-show_streams", "-show_format",
        "-probesize", str(ps), "-analyzeduration", str(ad),
        "-rw_timeout", str(timeout * 1000 * 1000),
        "-timeout", str(timeout * 1000 * 1000),
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 2)
    except subprocess.TimeoutExpired:
        return ProbeResult(ok=False, error="timeout")
    except Exception as e:  # noqa: BLE001
        return ProbeResult(ok=False, error=str(e))

    if proc.returncode != 0:
        return ProbeResult(ok=False, error=(proc.stderr or b"").decode(
            "utf-8", "replace")[:200])

    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except Exception as e:  # noqa: BLE001
        return ProbeResult(ok=False, error=f"json: {e}")

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)

    if not video or not video.get("width"):
        return ProbeResult(ok=False, error="no video stream")

    # ---- 收集**全部**音轨：很多频道有多组音频（如 AC3 5.1 + MP2 2.0）----
    # 旧实现只取第一条，导致 5.1 声道被误报成 MP2。这里全部收集后按「最优轨」选取。
    tracks: list[dict] = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        try:
            n = int(s.get("channels") or 0)
        except (TypeError, ValueError):
            n = 0
        codec = (s.get("codec_name") or "").upper() or None
        tags = s.get("tags") or {}
        tracks.append({
            "codec": codec,
            "channels": _map_channels(n) or "",
            "channel_count": n,
            "language": (tags.get("language") if isinstance(tags, dict) else None),
            "score": _audio_score(codec or "", n),
        })
    best = max(tracks, key=lambda t: t["score"], default=None)

    w, h = video.get("width"), video.get("height")
    fr = video.get("avg_frame_rate") or video.get("r_frame_rate") or ""
    frame = None
    if "/" in fr:
        num, den = fr.split("/")
        try:
            if float(den) != 0:
                frame = str(round(float(num) / float(den)))
        except Exception:
            pass
    elif fr:
        frame = fr

    return ProbeResult(
        ok=True,
        resolution=_map_resolution(w, h),
        width=w, height=h,
        video_codec=(video.get("codec_name") or "").upper() or None,
        audio_codec=best["codec"] if best else None,
        audio_channels=(best["channels"] or None) if best else None,
        frame_rate=frame,
        hdr=_map_hdr(video),
        audio_tracks=tracks,
        audio_track_count=len(tracks),
    )


def probe(url: str, timeout: int = 8,
          retries: Optional[int] = None,
          retry_delay: Optional[float] = None,
          probesize: Optional[int] = None,
          analyzeduration: Optional[int] = None) -> ProbeResult:
    """带**重试 + 退避**的探测（对外的统一入口）。

    为什么要重试：组播/单播链路偶发抖动（首个 UDP 包丢失、rtp2httpd 缓冲未就绪、
    并发瞬间打满）会让**实际在线**的频道被判成离线——多探几次就好了。
    只重试**失败**的地址：一旦成功立即返回，不会拖慢正常频道。

    retries=None     → 读配置 probe_retries（默认 2，即最多尝试 3 次）
    retry_delay=None → 读配置 probe_retry_delay（默认 1.5 秒，逐次 × 递增退避）
    """
    if retries is None:
        retries = _cfg_int("probe_retries", 2)
    if retry_delay is None:
        retry_delay = _cfg_float("probe_retry_delay", 1.5)
    retries = max(0, min(int(retries), 5))

    last: Optional[ProbeResult] = None
    for attempt in range(retries + 1):
        if attempt > 0:
            # 递增退避：第 1 次重试等 1×delay，第 2 次等 2×delay，并加少量抖动
            # 避免多个失败地址同时重试又形成新的瞬时高峰。
            time.sleep(retry_delay * attempt + random.uniform(0, 0.3))
        last = probe_once(url, timeout=timeout, probesize=probesize,
                          analyzeduration=analyzeduration)
        if last.ok:
            last.attempts = attempt + 1
            last.retried = attempt > 0
            return last
    if last is not None:
        last.attempts = retries + 1
        last.retried = retries > 0
    return last or ProbeResult(ok=False, error="未执行探测")


def throttle() -> None:
    """并发探测前的**启动错峰**（毫秒，0=关闭）。

    多个 ffprobe 同时启动会瞬时打满 rtp2httpd / 网卡，导致本来在线的频道
    首包超时被误判。配置 probe_throttle_ms 打开后可让各线程随机错开启动。
    """
    ms = _cfg_int("probe_throttle_ms", 0)
    if ms > 0:
        time.sleep(random.uniform(0, min(ms, 3000)) / 1000.0)


def selftest() -> dict:
    """探测能力自检：确认 ffprobe 可执行且能返回版本。

    返回 {"ok": bool, "ffprobe": 路径, "version": 版本号, "error": 错误}。
    用于扫描前的环境检查 —— NAS 上 ffmpeg 未装或权限不足时可提前拦截。
    """
    exe = shutil.which("ffprobe") or FFPROBE
    if not exe or not os.path.exists(exe):
        return {"ok": False, "ffprobe": exe, "version": None,
                "error": "未找到 ffprobe（ffmpeg 未安装或不在 PATH）"}
    try:
        p = subprocess.run([exe, "-version"], capture_output=True, timeout=10)
        if p.returncode != 0:
            return {"ok": False, "ffprobe": exe, "version": None,
                    "error": (p.stderr or b"").decode("utf-8", "replace")[:200]}
        first = (p.stdout or b"").decode("utf-8", "replace").splitlines()
        ver = first[0] if first else ""
        return {"ok": True, "ffprobe": exe, "version": ver, "error": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "ffprobe": exe, "version": None, "error": str(e)}
