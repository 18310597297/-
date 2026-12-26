"""按 docx 流程把视频回传到「计划素材」。

路径：千川 uni-prom 投放管理 → 推商品 → 搜索计划ID → 计划行「素材」
      → 添加视频 → 上传视频 → 选择本地 mp4 → 上传 → 勾选 → 确定。

不使用视频库（video-library），也不写 ad_id 为空的历史路径。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

_LOG = logging.getLogger("juliang")

QC_UNI_PROM = "https://qianchuan.jinritemai.com/uni-prom?aavid={aavid}&ct=1"
QC_PAGE_SETTLE = 6.0
UPLOAD_WAIT = 120.0
UPLOAD_WAIT_PER_FILE = 90.0  # 批量上传文件越多，等待上传完成的超时按文件数放宽
VERIFY_WAIT = 60.0
# 千川添加视频弹窗一次最多同时勾选 10 个文件（超过会提示只上传前 10 个）
MAX_FILES_PER_BATCH = 10

# 低清素材是否自动放大到千川规格后再上传（方案A）。
# 罗盘只给 540x960 转码片的视频，千川要求竖版 ≥720x1280，只能本地等比例放大。
UPSCALE_ENABLED = os.environ.get("JULIANG_UPLOAD_UPSCALE", "1").strip().lower() not in (
    "0", "false", "no", "off", "")

# 千川素材规格（页面「点击上传」处的说明）：
#   竖版 720*1280 ≤ 分辨率 ≤ 1440*2560（宽高比 9:16）
#   横版 1280*720 ≤ 分辨率 ≤ 2560*1440（宽高比 16:9）
SPEC_VERTICAL = (720, 1280, 1440, 2560)
SPEC_HORIZONTAL = (1280, 720, 2560, 1440)
# 千川视频时长 4s~300s：超长会被平台以「不符合规范」拒绝，需本地上传前裁剪；
# 不足 4s 的同样会被拒绝，需本地补够时长（克隆末帧延长）后再上传。
SPEC_MAX_SECONDS = 300.0
SPEC_MIN_SECONDS = 4.0
SPEC_TRIM_MARGIN = 2.0  # 裁剪到 298s，给容器/音轨留余量
SPEC_PAD_MARGIN = 1.0   # 不足 4s 补到 5s，避免临界值被判不合规
# 千川要求视频码率 ≥516kbps、大小 ≤1000M：不达标时本地重编码为 1500kbps CBR
# （CBR + HRD 填充保证实际视频流码率稳定高于下限，同时 300s 体积仅约 60MB 远小于上限）。
SPEC_MIN_KBPS = 516
# 平台实测/取整口径可能低于 ffmpeg 显示值，且视频流码率与整体码率都可能被校验；
# 低于安全阈值或读不到视频流码率时统一重编码，避免临界值被平台判「码率不符合规范」。
SPEC_SAFE_MIN_KBPS = 800
SPEC_TARGET_KBPS = 1500
SPEC_MAX_BYTES = 1000 * 1024 * 1024


def _mp4_duration(path: str) -> float:
    """解析 mp4 的 mvhd 读取时长（秒），不依赖 ffmpeg；失败返回 0。"""
    try:
        with open(path, "rb") as f:
            import os
            total = os.fstat(f.fileno()).st_size
            pos = 0
            while pos + 8 <= total:
                f.seek(pos)
                head = f.read(32)
                if len(head) < 8:
                    break
                size = struct.unpack(">I", head[:4])[0]
                typ = head[4:8].decode("latin-1", "ignore")
                hdr = 8
                if size == 1:
                    if len(head) < 16:
                        break
                    size = struct.unpack(">Q", head[8:16])[0]
                    hdr = 16
                elif size == 0:
                    size = total - pos
                if size < hdr:
                    break
                if typ == "moov":
                    mp, mend = pos + hdr, pos + size
                    while mp + 8 <= mend:
                        f.seek(mp)
                        h = f.read(32)
                        if len(h) < 8:
                            break
                        s2 = struct.unpack(">I", h[:4])[0]
                        t2 = h[4:8].decode("latin-1", "ignore")
                        h2 = 8
                        if s2 == 1:
                            if len(h) < 16:
                                break
                            s2 = struct.unpack(">Q", h[8:16])[0]
                            h2 = 16
                        if s2 < h2:
                            break
                        if t2 == "mvhd":
                            payload = h[h2:]
                            if len(payload) >= 20:
                                ver = payload[0]
                                if ver == 1 and len(payload) >= 32:
                                    ts = struct.unpack(">I", payload[20:24])[0]
                                    dur = struct.unpack(">Q", payload[24:32])[0]
                                else:
                                    ts = struct.unpack(">I", payload[12:16])[0]
                                    dur = struct.unpack(">I", payload[16:20])[0]
                                return (dur / ts) if ts else 0.0
                            return 0.0
                        mp += s2
                    return 0.0
                pos += size
    except Exception:  # noqa: BLE001
        return 0.0
    return 0.0


def _cache_dir_for(src: Path) -> Path:
    """上传预处理缓存目录：按源文件绝对路径+大小+mtime 隔离，避免不同任务同名文件互相覆盖。

    产物仍沿用原文件名（平台侧素材名不变），只把存放目录按源文件指纹分桶。
    """
    try:
        from app import config
        base = Path(config.DATA_DIR) / "upload_cache"
    except Exception:  # noqa: BLE001
        base = src.parent / ".upload_cache"
    try:
        st = src.stat()
        key = f"{os.path.abspath(str(src))}|{st.st_size}|{int(st.st_mtime)}"
    except Exception:  # noqa: BLE001
        key = str(src)
    bucket = hashlib.sha1(key.encode("utf-8", "ignore")).hexdigest()[:16]
    cache = base / bucket
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def _trimmed_copy(src: Path, max_secs: float) -> tuple:
    """本地上传前把超时长视频裁到限定时长以内，返回 (新路径, 错误信息)。

    与放大共用 upload_cache（按源文件指纹分桶），文件名带 _trimN s 后缀避免与放大产物冲突。
    """
    cache = _cache_dir_for(src)
    out = cache / f"{src.stem}_trim{int(round(max_secs))}s.mp4"
    try:
        if (out.exists() and out.stat().st_size > 0 and
                out.stat().st_mtime >= src.stat().st_mtime and
                _mp4_duration(str(out)) <= max_secs + 0.8 and
                _mp4_frame_size(str(out)) == _mp4_frame_size(str(src))):
            return out, ""
    except Exception:  # noqa: BLE001
        pass
    exe = _ffmpeg_exe()
    if not exe:
        return None, _ffmpeg_missing_msg()
    cmd = [
        exe, "-y", "-i", str(src), "-t", f"{max_secs:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-b:v", "2000k",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(out),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception as e:  # noqa: BLE001
        return None, f"裁剪失败：{str(e)[:120]}"
    if r.returncode != 0 or not out.exists() or out.stat().st_size <= 0:
        tail = (r.stderr or b"").decode("utf-8", "ignore")[-200:]
        return None, f"裁剪失败(rc={r.returncode})：{tail}"
    dur_out = _mp4_duration(str(out))
    if dur_out > max_secs + 1.0:
        return None, f"裁剪产物时长仍超限（{dur_out:.1f}s > {max_secs:.1f}s）"
    return out, ""


def _probe_media_meta(path) -> dict:
    """用 ffmpeg -i 读取实际时长/视频流码率/是否含音轨（不自动安装 ffmpeg）。

    平台按实际媒体时长校验（可能与本机 mvhd 解析值不一致，或音轨短于时长），
    因此上传前用 ffmpeg 实测结果做判断最可靠。
    """
    meta = {"duration": 0.0, "video_kbps": None, "has_audio": False}
    exe = _ffmpeg_lookup()
    if not exe:
        return meta
    try:
        r = subprocess.run([exe, "-hide_banner", "-i", str(path)],
                           capture_output=True, timeout=30)
        txt = (r.stderr or b"").decode("utf-8", "ignore")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
        if m:
            meta["duration"] = (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                                + float(m.group(3)))
        mv = re.search(r"Video:[^\n]*?(\d+)\s*kb/s", txt)
        if mv:
            meta["video_kbps"] = int(mv.group(1))
        meta["has_audio"] = bool(re.search(r"Stream[^\n]*Audio:", txt))
    except Exception:  # noqa: BLE001
        pass
    return meta


def _probe_video_bitrate_kbps(path) -> int | None:
    """视频流实际码率（kbps）；读不到返回 None（不触发安装）。"""
    return _probe_media_meta(path).get("video_kbps")


def _effective_bitrate_kbps(path: Path, dur: float, meta: dict | None = None) -> float:
    """视频流码率优先；ffmpeg 探测不到时用 文件大小/时长 估算整体码率。"""
    vp = (meta.get("video_kbps") if meta else _probe_video_bitrate_kbps(path))
    if vp is not None:
        return float(vp)
    try:
        size = path.stat().st_size
    except Exception:  # noqa: BLE001
        return 0.0
    return (size * 8.0 / dur / 1000.0) if dur > 0 else 0.0


def _normalized_copy(src: Path, *, width: int | None = None, height: int | None = None,
                     pad_to: float | None = None, max_secs: float | None = None) -> tuple:
    """一次 ffmpeg 转码同时修分辨率/比例、时长不足或超长、码率不足、体积超限。

    返回 (新路径, 错误信息)。产物按源文件指纹缓存，避免重复转码。
    """
    cache = _cache_dir_for(src)
    # 产物沿用原文件名（平台侧素材名保持一致），缓存目录已按源文件指纹分桶
    out = cache / src.name
    src_meta = _probe_media_meta(src)
    src_audio = bool(src_meta.get("has_audio"))

    def _cache_ok(p: Path) -> bool:
        try:
            if not (p.exists() and p.stat().st_size > 0):
                return False
            if p.stat().st_mtime < src.stat().st_mtime:
                return False
            if p.stat().st_size > SPEC_MAX_BYTES:
                return False
            if width and height:
                fs = _mp4_frame_size(str(p)) or (0, 0)
                if fs != (int(width), int(height)) or _spec_problem(fs[0], fs[1]):
                    return False
            pmeta = _probe_media_meta(p)
            pdur = float(pmeta.get("duration") or 0) or _mp4_duration(str(p))
            if pdur and pdur < SPEC_MIN_SECONDS - 0.05:
                return False
            if max_secs and pdur and pdur > max_secs + 0.8:
                return False
            if pdur and pmeta.get("has_audio") != src_audio:
                return False
            if pdur:
                pv = pmeta.get("video_kbps")
                if not pv or float(pv) < SPEC_SAFE_MIN_KBPS:
                    return False
                if _effective_bitrate_kbps(p, pdur, pmeta) < SPEC_SAFE_MIN_KBPS:
                    return False
            return True
        except Exception:  # noqa: BLE001
            return False

    if _cache_ok(out):
        return out, ""
    exe = _ffmpeg_exe()
    if not exe:
        return None, _ffmpeg_missing_msg()
    dur = float(src_meta.get("duration") or 0) or _mp4_duration(str(src)) or 0.0
    filters = []
    if width and height:
        # force_original_aspect_ratio=increase + crop 保证精确目标宽高与 1:1 采样比
        filters.append(
            f"scale={int(width)}:{int(height)}:flags=lanczos:"
            f"force_original_aspect_ratio=increase,crop={int(width)}:{int(height)},setsar=1"
        )
    audio_filter = ""
    if pad_to and dur > 0 and dur < pad_to:
        pad_dur = max(0.2, pad_to - dur + 0.2)
        filters.append(f"tpad=stop_mode=clone:stop_duration={pad_dur:.3f}")
        # 音轨也补静音到同样时长，避免平台按时长校验时因音轨过短判不合规
        if src_audio:
            audio_filter = f"apad=whole_dur={pad_to + 0.2:.3f}"
    cmd = [exe, "-y", "-i", str(src)]
    if max_secs:
        cmd += ["-t", f"{max_secs:.3f}"]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    if audio_filter:
        cmd += ["-af", audio_filter]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-b:v", f"{SPEC_TARGET_KBPS}k", "-minrate", f"{SPEC_TARGET_KBPS}k",
        "-maxrate", f"{SPEC_TARGET_KBPS}k", "-bufsize", f"{SPEC_TARGET_KBPS * 2}k",
        "-x264-params", "nal-hrd=cbr",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(out),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=900)
    except Exception as e:  # noqa: BLE001
        return None, f"转码失败：{str(e)[:120]}"
    if r.returncode != 0 or not out.exists() or out.stat().st_size <= 0:
        tail = (r.stderr or b"").decode("utf-8", "ignore")[-240:]
        return None, f"转码失败(rc={r.returncode})：{tail}"
    if not _cache_ok(out):
        fs = _mp4_frame_size(str(out)) or (0, 0)
        od = _mp4_duration(str(out))
        okbps = _effective_bitrate_kbps(out, od)
        msg = (f"转码产物仍不合规（{fs[0]}x{fs[1]}，{od:.1f}s，"
               f"{okbps:.0f}kbps，{out.stat().st_size / 1048576:.1f}MB）")
        if dur > 0 and od > 0 and od < max(4.0, dur * 0.5):
            msg += (f"；源视频文件不完整：标称 {dur:.1f}s，实际仅能解码 {od:.1f}s，"
                    f"需重新下载该视频（可点「异常自愈重跑」自动备份坏片并补下）")
        return None, msg
    return out, ""


def _prepare_upload_source(path: Path, task_id: str = ""):
    """上传前统一本地兼容处理：

    - 分辨率/比例不符 → 按竖版 9:16 / 横版 16:9 与分辨率范围转码；
    - 时长 >300s → 裁剪；时长 <4s → 克隆末帧补足到 4s 以上；
    - 视频码率 <516kbps 或大小 >1000MB → 重编码为 1500kbps CBR。

    返回 (可上传路径, 处理说明, 错误信息)。错误信息非空表示本地处理失败，不应上传。
    """
    path = Path(path)
    if not path.exists():
        _LOG.warning("[素材预处理] task=%s file=%s action=error err=本地视频不存在",
                     task_id, path)
        return None, "", f"本地视频不存在：{path}"
    notes: list[str] = []
    size = _mp4_frame_size(str(path)) or (0, 0)
    width, height = size[0], size[1]
    tw = th = None
    problem = _spec_problem(width, height)
    if problem:
        if not UPSCALE_ENABLED:
            _LOG.warning("[素材预处理] task=%s file=%s action=reject res=%dx%d problem=%s",
                         task_id, path.name, width, height, problem)
            return None, "", f"本地素材不合规，未上传：{path.name}（{problem}）"
        if width >= height:  # 横版
            tw, th = SPEC_HORIZONTAL[0], SPEC_HORIZONTAL[1]
            if width > SPEC_HORIZONTAL[2] or height > SPEC_HORIZONTAL[3]:
                tw, th = SPEC_HORIZONTAL[2], SPEC_HORIZONTAL[3]
        else:  # 竖版
            tw, th = SPEC_VERTICAL[0], SPEC_VERTICAL[1]
            if width > SPEC_VERTICAL[2] or height > SPEC_VERTICAL[3]:
                tw, th = SPEC_VERTICAL[2], SPEC_VERTICAL[3]
        notes.append(f"分辨率/比例 {width}x{height}→{tw}x{th}")

    meta = _probe_media_meta(path)
    dur = float(meta.get("duration") or 0) or _mp4_duration(str(path)) or 0.0
    max_secs = None
    if dur and dur > SPEC_MAX_SECONDS:
        max_secs = max(1.0, SPEC_MAX_SECONDS - SPEC_TRIM_MARGIN)
        notes.append(f"时长 {dur:.1f}s 超出 {int(SPEC_MAX_SECONDS)}s→裁剪到 {max_secs:.0f}s")
    pad_to = None
    if dur and dur < SPEC_MIN_SECONDS:
        pad_to = SPEC_MIN_SECONDS + SPEC_PAD_MARGIN
        notes.append(f"时长 {dur:.1f}s 不足 {int(SPEC_MIN_SECONDS)}s→补到 {pad_to:.1f}s")

    try:
        file_bytes = path.stat().st_size
    except Exception:  # noqa: BLE001
        file_bytes = 0
    video_kbps = meta.get("video_kbps")
    overall_kbps = (file_bytes * 8.0 / dur / 1000.0) if dur > 0 else 0.0
    low_bitrate = False
    if dur <= 0:
        low_bitrate = True
        notes.append("时长/码率无法识别→重编码规范化")
    elif ((not video_kbps) or float(video_kbps) < SPEC_SAFE_MIN_KBPS
          or overall_kbps < SPEC_SAFE_MIN_KBPS):
        low_bitrate = True
        shown = int(video_kbps) if video_kbps else int(overall_kbps)
        notes.append(f"码率 {shown}kbps 低于安全阈值 {SPEC_SAFE_MIN_KBPS}kbps→重编码")
    oversize = bool(file_bytes > SPEC_MAX_BYTES)
    if oversize:
        notes.append(f"大小 {file_bytes / 1048576:.0f}MB 超过 1000MB→重编码")

    brief = (f"size={file_bytes / 1048576:.1f}MB dur={dur:.1f}s res={width}x{height} "
             f"video_kbps={video_kbps if video_kbps is not None else '未知'} "
             f"overall_kbps={overall_kbps:.0f}")
    if not (tw or th or max_secs or pad_to or low_bitrate or oversize):
        _LOG.info("[素材预处理] task=%s file=%s %s action=keep（无需处理，原片上传）",
                  task_id, path.name, brief)
        return path, "", ""

    out, err = _normalized_copy(path, width=tw, height=th, pad_to=pad_to, max_secs=max_secs)
    if out is None:
        _LOG.warning("[素材预处理] task=%s file=%s %s action=transcode_failed notes=%s err=%s",
                     task_id, path.name, brief, "；".join(notes), err)
        return None, "", f"本地素材处理失败：{path.name}（{'；'.join(notes)}；{err}）"
    out_size = _mp4_frame_size(str(out)) or (0, 0)
    if _spec_problem(out_size[0], out_size[1]):
        _LOG.warning("[素材预处理] task=%s file=%s %s action=still_invalid out_res=%dx%d notes=%s",
                     task_id, path.name, brief, out_size[0], out_size[1], "；".join(notes))
        return None, "", f"处理后仍不合规：{path.name}（{out_size[0]}x{out_size[1]}）"
    out_meta = _probe_media_meta(out)
    out_dur = float(out_meta.get("duration") or 0) or _mp4_duration(str(out))
    if out_dur and out_dur < SPEC_MIN_SECONDS - 0.05:
        _LOG.warning("[素材预处理] task=%s file=%s %s action=still_invalid out_dur=%.2fs notes=%s",
                     task_id, path.name, brief, out_dur, "；".join(notes))
        return None, "", f"处理后时长仍不足 {int(SPEC_MIN_SECONDS)}s：{path.name}（{out_dur:.1f}s）"
    if out_dur and out_dur > SPEC_MAX_SECONDS + 0.05:
        _LOG.warning("[素材预处理] task=%s file=%s %s action=still_invalid out_dur=%.2fs notes=%s",
                     task_id, path.name, brief, out_dur, "；".join(notes))
        return None, "", f"处理后时长仍超限：{path.name}（{out_dur:.1f}s）"
    out_vk = out_meta.get("video_kbps")
    if not out_vk or float(out_vk) < SPEC_SAFE_MIN_KBPS:
        _LOG.warning("[素材预处理] task=%s file=%s %s action=still_invalid out_kbps=%s notes=%s",
                     task_id, path.name, brief, out_vk, "；".join(notes))
        return None, "", (f"处理后码率仍偏低：{path.name}"
                          f"（{(out_vk or 0)}kbps < 安全阈值 {SPEC_SAFE_MIN_KBPS}kbps）")
    _LOG.info("[素材预处理] task=%s file=%s %s action=transcode notes=%s output=%s "
              "out_size=%.1fMB out_dur=%.1fs out_kbps=%s out_res=%dx%d",
              task_id, path.name, brief, "；".join(notes), out,
              (out.stat().st_size / 1048576.0 if out.exists() else 0.0),
              out_dur or 0.0, out_vk, out_size[0], out_size[1])
    return out, f"（{'；'.join(notes)} 后上传）", ""


def _mp4_frame_size(path: str):
    """解析 mp4 的 moov/tkhd 取显示宽高（不依赖 ffmpeg）。取不到返回 None。"""
    try:
        data = Path(path).read_bytes()
    except Exception:  # noqa: BLE001
        return None

    def _boxes(start: int, end: int):
        pos = start
        while pos + 8 <= end:
            size = struct.unpack(">I", data[pos:pos + 4])[0]
            typ = data[pos + 4:pos + 8].decode("latin-1", "ignore")
            head = 8
            if size == 1:
                if pos + 16 > end:
                    break
                size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
                head = 16
            if size <= 0:
                break
            yield typ, pos + head, pos + size
            pos += size

    try:
        for typ, body_start, body_end in _boxes(0, len(data)):
            if typ != "moov":
                continue
            for t2, s2, e2 in _boxes(body_start, body_end):
                if t2 != "trak":
                    continue
                for t3, s3, e3 in _boxes(s2, e2):
                    if t3 != "tkhd" or e3 - s3 < 8:
                        continue
                    w, h = struct.unpack(">II", data[e3 - 8:e3])
                    w, h = w >> 16, h >> 16
                    if w and h:
                        return w, h
    except Exception:  # noqa: BLE001
        return None
    return None


# 画面比例容差：千川要求竖版精确 9:16 / 横版精确 16:9。
# 例如 722x1280 虽在分辨率范围内，但比例偏差 0.156% 会被平台判「不符合规范」，
# 必须统一规范到标准比例尺寸后再上传。
_ASPECT_TOL = 0.001


def _spec_problem(width: int, height: int) -> str:
    """返回不合规原因；合规返回空串。"""
    if not width or not height:
        return ""
    if height >= width:  # 竖版
        lo_w, lo_h, hi_w, hi_h = SPEC_VERTICAL
        expect = 9 / 16
        label = "竖版 9:16"
    else:  # 横版
        lo_w, lo_h, hi_w, hi_h = SPEC_HORIZONTAL
        expect = 16 / 9
        label = "横版 16:9"
    if not (lo_w <= width <= hi_w and lo_h <= height <= hi_h):
        return (f"分辨率 {width}x{height} 超出千川范围：竖版需 720x1280~1440x2560，"
                f"横版需 1280x720~2560x1440")
    ratio = width / height
    if abs(ratio - expect) > _ASPECT_TOL:
        return f"画面比例 {width}x{height} 不符合千川{label}要求"
    return ""


_FFMPEG_INSTALL_LOCK = threading.Lock()
_FFMPEG_INSTALL_AT = 0.0
_FFMPEG_LAST_ERROR = ""
_FFMPEG_RETRY_SECONDS = 300.0
_FFMPEG_PIP_INDEXES = [
    "",  # 默认源
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/",
]


def _ffmpeg_lookup() -> str:
    env = os.environ.get("JULIANG_FFMPEG", "").strip()
    if env and Path(env).exists():
        return env
    # 支持把 ffmpeg.exe 放到项目 tools/ 或 data/tools/ 目录，离线机器也能直接用
    try:
        root = Path(__file__).resolve().parents[2]
        for cand in (
            root / "tools" / "ffmpeg.exe",
            root / "tools" / "ffmpeg",
            root / "bin" / "ffmpeg.exe",
            root / "data" / "tools" / "ffmpeg.exe",
        ):
            if cand.exists():
                return str(cand)
    except Exception:  # noqa: BLE001
        pass
    try:
        import imageio_ffmpeg  # type: ignore
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:  # noqa: BLE001
        pass
    found = shutil.which("ffmpeg") or ""
    if found:
        return found
    for p in (
        r"C:\ffmpeg\bin\ffmpeg.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
        os.path.expandvars(r"%ProgramData%\chocolatey\bin\ffmpeg.exe"),
    ):
        try:
            if Path(p).exists():
                return p
        except Exception:  # noqa: BLE001
            continue
    return ""


def _pip_install_imageio_ffmpeg() -> str:
    """尝试从默认源及国内 PyPI 镜像安装 imageio-ffmpeg；成功返回空串，失败返回错误摘要。"""
    env_idx = os.environ.get("JULIANG_PIP_INDEX", "").strip()
    indexes = list(_FFMPEG_PIP_INDEXES)
    if env_idx:
        indexes = [env_idx] + [x for x in indexes if x != env_idx]
    last_err = ""
    for idx in indexes:
        cmd = [sys.executable, "-m", "pip", "install", "--quiet",
               "--disable-pip-version-check", "--timeout", "20", "--retries", "1",
               "imageio-ffmpeg>=0.4.9"]
        if idx:
            cmd += ["-i", idx]
        source = idx or "默认源"
        try:
            cp = subprocess.run(cmd, timeout=120, capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
            if cp.returncode == 0 and _ffmpeg_lookup():
                return ""
            tail = ((cp.stderr or cp.stdout or "").strip().splitlines() or [""])[-1][:180]
            last_err = f"{source}: {tail}"
        except Exception as e:  # noqa: BLE001
            last_err = f"{source}: {str(e).splitlines()[0][:160]}"
        _LOG.info("imageio-ffmpeg 安装源 %s 失败：%s", source, last_err)
    return last_err or "未知错误"


def _ffmpeg_exe() -> str:
    """定位 ffmpeg：环境变量/项目内置 > imageio-ffmpeg > PATH；缺失时自动 pip 安装（含国内镜像）。"""
    exe = _ffmpeg_lookup()
    if exe:
        return exe
    global _FFMPEG_INSTALL_AT, _FFMPEG_LAST_ERROR
    with _FFMPEG_INSTALL_LOCK:
        exe = _ffmpeg_lookup()
        if exe:
            return exe
        now = time.time()
        if _FFMPEG_LAST_ERROR and now - _FFMPEG_INSTALL_AT < _FFMPEG_RETRY_SECONDS:
            return ""
        _FFMPEG_INSTALL_AT = now
        _LOG.info("未检测到 ffmpeg，尝试自动安装 imageio-ffmpeg（自带 ffmpeg 二进制）…")
        err = _pip_install_imageio_ffmpeg()
        exe = _ffmpeg_lookup()
        if exe:
            _FFMPEG_LAST_ERROR = ""
            _LOG.info("ffmpeg 已就绪：%s", exe)
            return exe
        _FFMPEG_LAST_ERROR = err[:220]
        _LOG.warning("自动安装 imageio-ffmpeg 失败：%s", _FFMPEG_LAST_ERROR)
        return ""


def _ffmpeg_missing_msg() -> str:
    if _FFMPEG_LAST_ERROR:
        return (f"未找到 ffmpeg；自动安装 imageio-ffmpeg 失败：{_FFMPEG_LAST_ERROR}；"
                "可设 JULIANG_FFMPEG 指向已有 ffmpeg.exe，或手动 pip install imageio-ffmpeg")
    return "未找到 ffmpeg（可设 JULIANG_FFMPEG，或安装 imageio-ffmpeg）"


def _upscaled_copy(src: Path, width: int, height: int) -> tuple:
    """把低清视频放大到指定宽高，返回 (新路径, 错误信息)。

    产物放 data/upload_cache/<源文件指纹>/<原文件名>（与原名保持一致，平台侧素材名不变），
    已存在则直接复用，避免重复转码。画质不会真的变好，只是为了通过规格校验。
    """
    cache = _cache_dir_for(src)
    out = cache / src.name

    def _cache_ok(p: Path) -> bool:
        """缓存必须同时满足：比源文件新、尺寸精确等于目标且比例合规（兼容旧错误缓存）。"""
        try:
            if not (p.exists() and p.stat().st_size > 0):
                return False
            if p.stat().st_mtime < src.stat().st_mtime:
                return False
            fs = _mp4_frame_size(str(p)) or (0, 0)
            return fs == (int(width), int(height)) and not _spec_problem(fs[0], fs[1])
        except Exception:  # noqa: BLE001
            return False

    if _cache_ok(out):
        return out, ""
    exe = _ffmpeg_exe()
    if not exe:
        return None, _ffmpeg_missing_msg()
    # force_original_aspect_ratio=increase + crop 保证输出精确目标宽高（如 720x1276→720x1280），
    # setsar=1 清除原片的非 1:1 采样比，避免 ffmpeg 为保持显示比例把宽度改成 722 导致平台拒绝。
    vf = (f"scale={width}:{height}:flags=lanczos:force_original_aspect_ratio=increase,"
          f"crop={width}:{height},setsar=1")
    cmd = [
        exe, "-y", "-i", str(src),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-b:v", "2000k",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", str(out),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception as e:  # noqa: BLE001
        return None, f"转码失败：{str(e)[:120]}"
    if r.returncode != 0 or not out.exists() or out.stat().st_size <= 0:
        tail = (r.stderr or b"").decode("utf-8", "ignore")[-200:]
        return None, f"转码失败(rc={r.returncode})：{tail}"
    if not _cache_ok(out):
        fs = _mp4_frame_size(str(out)) or (0, 0)
        return None, f"转码产物尺寸异常（{fs[0]}x{fs[1]}，目标 {width}x{height}）"
    return out, ""


def _js_click_text(tab, text: str, tags=("BUTTON", "SPAN", "DIV", "A"), timeout: float = 10.0) -> bool:
    import json
    tag_list = ",".join(tags)
    end = time.time() + max(1.0, timeout)
    while time.time() < end:
        js = """
return (function(tags, text){
  var list=document.querySelectorAll(tags);
  for(var i=0;i<list.length;i++){
    var e=list[i];
    var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(t!==text) continue;
    var r=e.getBoundingClientRect();
    var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden') continue;
    e.scrollIntoView({block:'center'});
    e.click();
    return true;
  }
  return false;
})(%s, %s)
""" % (json.dumps(tag_list), json.dumps(text, ensure_ascii=False))
        try:
            if tab.run_js(js, timeout=8):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return False


def _click_text_real(tab, text: str) -> bool:
    """用 CDP 真实鼠标点击文字（文件选择需要可信事件）。"""
    import json
    js = """
return (function(text){
  var els=document.querySelectorAll('span,div,button,a');
  for(var i=0;i<els.length;i++){
    var e=els[i];
    var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(t!==text) continue;
    var r=e.getBoundingClientRect();
    var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden') continue;
    return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});
  }
  return '';
})(%s)
""" % json.dumps(text, ensure_ascii=False)
    try:
        raw = tab.run_js(js, timeout=8)
        if not raw:
            return False
        p = json.loads(raw)
        tab.actions.move_to((p["x"], p["y"]))
        tab.actions.click()
        return True
    except Exception:  # noqa: BLE001
        return False


def _plan_material_open(tab) -> bool:
    """素材抽屉是否已打开（抽屉里有「添加视频」按钮或「共N个视频」统计）。"""
    try:
        body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
    except Exception:  # noqa: BLE001
        return False
    return "添加视频" in body or bool(re.search(r"共\d+个视频", body))


def _visible_text_center(tab, text: str):
    """返回页面上可见且文本完全匹配的元素的屏幕中心坐标 (x, y)；找不到返回 None。"""
    import json
    js = """
return (function(text){
  var els=document.querySelectorAll('button,a,span,div,li,p,label');
  for(var i=0;i<els.length;i++){
    var e=els[i];
    var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(t!==text) continue;
    var r=e.getBoundingClientRect();
    var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') continue;
    var hx=r.x+r.width/2, hy=r.y+r.height/2;
    if(hx<0||hy<0||hx>window.innerWidth||hy>window.innerHeight) continue;
    var hit=document.elementFromPoint(hx,hy);
    if(hit && !(e===hit||e.contains(hit)||hit.contains(e))) continue;
    return JSON.stringify({x:Math.round(hx), y:Math.round(hy)});
  }
  return '';
})(%s)
""" % json.dumps(text, ensure_ascii=False)
    try:
        raw = tab.run_js(js, timeout=8)
        if not raw:
            return None
        p = json.loads(raw)
        return (int(p["x"]), int(p["y"]))
    except Exception:  # noqa: BLE001
        return None


def _close_upgrade_modal(tab) -> bool:
    """关闭「千川乘方重磅升级」等引导弹窗（只点关闭 X，不点『立即投放』）。"""
    js = """
return (function(){
  var sels=[
    '.tools-wak-plugin-modal__wrap .talent-guide .close',
    '.tools-wak-plugin-modal__wrap .talent-guide button.close',
    '.tools-wak-plugin-modal__wrap button[aria-label="关闭"]',
    '.tools-wak-plugin-modal__wrap button.close',
    '.tools-wak-plugin-modal__body .close',
    '.talent-guide button.close',
    '.talent-guide button[aria-label="关闭"]'
  ];
  function visible(e){
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    return r.width>0 && r.height>0 && st.display!=='none' && st.visibility!=='hidden' && st.opacity!=='0';
  }
  for(var i=0;i<sels.length;i++){
    var els=document.querySelectorAll(sels[i]);
    for(var j=0;j<els.length;j++){
      if(!visible(els[j])) continue;
      els[j].click();
      return true;
    }
  }
  // 兜底：包含升级文案的弹窗容器里找关闭按钮（aria-label=关闭 / class 含 close / 文案 ×）
  var wraps=document.querySelectorAll('.tools-wak-plugin-modal__wrap,[role=dialog],.ovui-modal__wrap');
  for(var k=0;k<wraps.length;k++){
    var w=wraps[k]; var t=(w.innerText||'');
    if(t.indexOf('千川乘方重磅升级')<0 && t.indexOf('原计划无缝升级')<0 && t.indexOf('乘方重磅升级')<0) continue;
    var bs=w.querySelectorAll('button,[aria-label="关闭"],.close');
    for(var b=0;b<bs.length;b++){
      var x=bs[b]; if(!visible(x)) continue;
      var label=(x.getAttribute('aria-label')||'')+' '+((x.className||'').toString());
      var txt=(x.innerText||'').trim();
      if(label.indexOf('关闭')>=0 || label.indexOf('close')>=0 || txt==='×' || txt==='✕'){
        x.click();
        return true;
      }
    }
  }
  return false;
})()
"""
    try:
        hit = bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        hit = False
    if hit:
        _LOG.info("已关闭千川乘方升级引导弹窗，继续后续操作")
        time.sleep(0.8)
        return True
    # 「我知道了」提示弹窗/引导气泡：真实坐标点击优先，JS 兜底
    for txt in ("我知道了", "知道了"):
        try:
            pos = _visible_text_center(tab, txt)
            if pos:
                tab.actions.move_to(pos)
                tab.actions.click()
                _LOG.info("已关闭提示弹窗（点击『%s』 %s），继续后续操作", txt, pos)
                time.sleep(0.8)
                return True
        except Exception:  # noqa: BLE001
            pass
    js_known = """
return (function(){
  function norm(s){return (s||'').replace(/\\s+/g,' ').trim();}
  function vis(e){
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') return false;
    var cx=r.x+r.width/2, cy=r.y+r.height/2;
    if(cx<0||cy<0||cx>window.innerWidth||cy>window.innerHeight) return false;
    var hit=document.elementFromPoint(cx,cy);
    return !hit || e===hit || e.contains(hit) || hit.contains(e);
  }
  function dep(e){var d=0; while(e){d++; e=e.parentElement;} return d;}
  var els=document.querySelectorAll('button,a,span,div,p');
  var cand=[];
  for(var i=0;i<els.length;i++){
    var e=els[i]; var t=norm(e.innerText);
    if(t!=='我知道了' && t!=='知道了') continue;
    if(!vis(e)) continue;
    cand.push(e);
  }
  cand.sort(function(a,b){return dep(b)-dep(a);});
  for(var k=0;k<cand.length;k++){
    var x=cand[k];
    var target=x.closest('button,a,[role="button"]')||x;
    try{
      ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(ev){
        target.dispatchEvent(new MouseEvent(ev,{bubbles:true,cancelable:true,view:window}));
      });
    }catch(err){}
    try{ target.click(); }catch(err){}
    return true;
  }
  return false;
})()
"""
    try:
        if bool(tab.run_js(js_known, timeout=8)):
            _LOG.info("已关闭提示弹窗（点击『我知道了』JS），继续后续操作")
            time.sleep(0.8)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


_POPUP_DANGER_RE = "删除|退出|投放|提交|保存|授权|支付|发布|启用|停用|重新登录|取消上传|放弃"


def _find_popup_close_target(tab):
    """通用定位遮挡弹窗的安全关闭控件（支持大叉图标、点击关闭、我知道了等）。

    只在可见弹窗/浮层容器内查找，跳过素材抽屉与确认业务弹窗；返回
    {"x","y","kind","text","title"} 或 {"unknown": True, "title", "buttons"}；
    没有遮挡弹窗返回 None。
    """
    js = """
return (function(){
  var DANGER=new RegExp('""" + _POPUP_DANGER_RE + """');
  function norm(s){return (s||'').replace(/\\s+/g,' ').trim();}
  function vis(e){
    if(!e) return false;
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0) return false;
    if(st.display==='none'||st.visibility==='hidden'||st.opacity==='0') return false;
    var cx=r.x+r.width/2, cy=r.y+r.height/2;
    if(cx<0||cy<0||cx>window.innerWidth||cy>window.innerHeight) return false;
    return true;
  }
  function hitOk(e){
    var r=e.getBoundingClientRect();
    var cx=r.x+r.width/2, cy=r.y+r.height/2;
    var hit=document.elementFromPoint(cx,cy);
    return !hit || e===hit || e.contains(hit) || hit.contains(e);
  }
  function mark(ele, kind, text, wrap){
    var target=ele.closest('button,a,[role="button"]')||ele;
    if(!vis(target)) target=ele;
    var r=target.getBoundingClientRect();
    var old=document.querySelectorAll('[data-jl-popup-close],[data-jl-popup-close-hit],[data-jl-popup-wrap]');
    for(var i=0;i<old.length;i++){
      old[i].removeAttribute('data-jl-popup-close');
      old[i].removeAttribute('data-jl-popup-close-hit');
      old[i].removeAttribute('data-jl-popup-wrap');
    }
    target.setAttribute('data-jl-popup-close','1');
    ele.setAttribute('data-jl-popup-close-hit','1');
    wrap.setAttribute('data-jl-popup-wrap','1');
    return {
      x:Math.round(r.x+r.width/2), y:Math.round(r.y+r.height/2),
      kind:kind, text:text, title:norm(wrap.innerText).slice(0,100)
    };
  }
  function panelRect(ie, wrap){
    // 全屏遮罩弹窗：往上找真正的弹窗内容面板作为右上角判断基准
    var ref=wrap.getBoundingClientRect();
    var p=ie.parentElement;
    while(p && p!==wrap){
      var r=p.getBoundingClientRect();
      if(r.width>=150 && r.height>=60 && (r.width<ref.width*0.92 || r.height<ref.height*0.92)){
        ref=r; break;
      }
      p=p.parentElement;
    }
    return ref;
  }
  // 1) 收集可见的弹窗/引导浮层（排除素材抽屉）
  var wrapSels=['.tools-wak-plugin-modal__wrap','[role="dialog"]','.ovui-modal__wrap',
                '.ovui-modal','[class*="modal"]','[class*="dialog"]','[class*="popup"]',
                '[class*="guide"]','[class*="tour"]'];
  var wraps=[]; var seen=[];
  for(var s=0;s<wrapSels.length;s++){
    var ws=document.querySelectorAll(wrapSels[s]);
    for(var w=0;w<ws.length;w++){
      var el=ws[w];
      if(seen.indexOf(el)>=0) continue; seen.push(el);
      if(!vis(el)) continue;
      if(el.closest('.oc-drawer,.ovui-drawer,[class*="drawer"]')) continue;
      var txt=norm(el.innerText);
      if(txt.indexOf('确认添加并开始投放')>=0 || txt.indexOf('确认添加')>=0) continue;
      var st=getComputedStyle(el);
      var cls=(el.className||'').toString().toLowerCase();
      if(st.position!=='fixed' && st.position!=='absolute' &&
         cls.indexOf('modal')<0 && cls.indexOf('dialog')<0 &&
         cls.indexOf('popup')<0 && cls.indexOf('guide')<0 && cls.indexOf('tools-wak')<0) continue;
      wraps.push(el);
    }
  }
  for(var wi=wraps.length-1; wi>=0; wi--){
    var wrap=wraps[wi];
    var wtext=norm(wrap.innerText);
    if(DANGER.test(wtext) && wtext.indexOf('我知道了')<0 && wtext.indexOf('知道了')<0 &&
       wtext.indexOf('关闭')<0) continue;
    // 1.1 结构化关闭属性/class
    var structSel='[aria-label*="关闭"],[title*="关闭"],[class*="close"],[class*="dismiss"],[data-testid*="close"]';
    var cs=wrap.querySelectorAll(structSel);
    for(var c=0;c<cs.length;c++){
      var e=cs[c];
      if(!vis(e) || !hitOk(e)) continue;
      var et=norm(e.innerText);
      if(DANGER.test(et)) continue;
      var ec=((e.className||'')+' '+(e.getAttribute('aria-label')||'')+' '+(e.getAttribute('title')||'')).toString().toLowerCase();
      if(ec.indexOf('hide')>=0 && ec.indexOf('close')>=0 && et==='' &&
         !e.getAttribute('aria-label') && !e.getAttribute('title')) continue;
      if(e.tagName==='IMG' || e.querySelector('img')) continue;
      return mark(e,'struct',et||ec.slice(0,30),wrap);
    }
    // 1.2 安全文案（短文本受控匹配）
    var safeRe=/^(点击)?关闭(弹窗)?$|^(我)?知道了(，?不再提示|,?不再提示)?$|^我已知晓$|^明白了$|^稍后再说$|^不再提示$|^点此关闭$/;
    var ts=wrap.querySelectorAll('button,a,span,div,p');
    for(var t=0;t<ts.length;t++){
      var te=ts[t]; var tt=norm(te.innerText);
      if(!tt || tt.length>12 || !safeRe.test(tt)) continue;
      if(DANGER.test(tt) || !vis(te) || !hitOk(te)) continue;
      return mark(te,'text:'+tt,tt,wrap);
    }
    // 1.3 大叉图标（×/✕ 或只含 svg 的小按钮），优先弹窗右上角
    var icons=wrap.querySelectorAll('button,i,span,div,a,svg');
    var best=null, bestScore=-1e9;
    for(var g=0;g<icons.length;g++){
      var ie=icons[g];
      if(!vis(ie) || !hitOk(ie)) continue;
      var ir=ie.getBoundingClientRect();
      if(ir.width>80 || ir.height>80) continue;
      var it=norm(ie.innerText);
      var isGlyph=['×','✕','✖','╳','⨯','X','x'].indexOf(it)>=0;
      var tag=ie.tagName.toLowerCase();
      var hasSvg=tag==='svg' || (!!ie.querySelector && !!ie.querySelector('svg'));
      if(!isGlyph && !(hasSvg && it==='')) continue;
      if(DANGER.test(it)) continue;
      // 评分：以弹窗内容面板为基准，越靠右上角越像大叉关闭
      var pr=panelRect(ie, wrap);
      var cx=ir.x+ir.width/2, cy=ir.y+ir.height/2;
      var relX=(cx-pr.x)/Math.max(1,pr.width), relY=(cy-pr.y)/Math.max(1,pr.height);
      if(relX<0.5 || relY>0.45) continue;
      var score=relX + 1.2*(1-relY);
      if(score>bestScore){bestScore=score; best=ie;}
    }
    if(best){
      return mark(best,'icon-x',norm(best.innerText)||'svg',wrap);
    }
    // 1.4 有遮挡弹窗但找不到安全关闭控件：上报，不盲点
    var btns=wrap.querySelectorAll('button,a,[role="button"]');
    var labels=[];
    for(var b=0;b<btns.length && labels.length<6;b++){
      var bt=norm(btns[b].innerText);
      if(bt) labels.push(bt.slice(0,20));
    }
    return {unknown:true, title:wtext.slice(0,100), buttons:labels};
  }
  return null;
})()
"""
    try:
        raw = tab.run_js(js, timeout=8)
        if not raw:
            return None
        return json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return None


def _popup_wrap_gone(tab) -> bool:
    """被标记的目标弹窗容器是否已消失/不可见。"""
    js = """
return (function(){
  var w=document.querySelector('[data-jl-popup-wrap]');
  if(!w) return true;
  var r=w.getBoundingClientRect(); var st=getComputedStyle(w);
  return r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0';
})()
"""
    try:
        return bool(tab.run_js(js, timeout=6))
    except Exception:  # noqa: BLE001
        return False


def _click_popup_close_target(tab, info: dict) -> bool:
    """先坐标点击安全关闭控件；未消失时再对标记元素派发鼠标事件+click。"""
    try:
        pos = (int(info.get("x")), int(info.get("y")))
    except Exception:  # noqa: BLE001
        pos = None
    if pos:
        try:
            tab.actions.move_to(pos)
            time.sleep(0.1)
            tab.actions.click()
            time.sleep(0.8)
            if _popup_wrap_gone(tab):
                return True
        except Exception:  # noqa: BLE001
            pass
    try:
        ok = bool(tab.run_js("""
return (function(){
  var e=document.querySelector('[data-jl-popup-close-hit]')||document.querySelector('[data-jl-popup-close]');
  if(!e) return false;
  var t=e.closest('button,a,[role="button"]')||e;
  try{
    ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(ev){
      t.dispatchEvent(new MouseEvent(ev,{bubbles:true,cancelable:true,view:window}));
    });
  }catch(err){}
  try{ t.click(); }catch(err){}
  return true;
})()
""", timeout=6))
        if ok:
            time.sleep(0.8)
            return _popup_wrap_gone(tab)
    except Exception:  # noqa: BLE001
        pass
    return False


_AUTH_EXPIRED_MARK = "_jl_auth_expired_skip"
_AUTH_EXPIRED_TABS: set = set()  # 已命中授权失效弹窗的标签 id（兼容标签对象不可 setattr 的情况）
_AUTH_EXPIRED_TABS_LOCK = threading.Lock()
_AUTH_EXPIRED_SKIP_MSG = (
    "页面提示「以下全域投放授权已失效，相关全域投放不可用」：已自动跳过该计划素材上传，"
    "按正常结束处理（不计入未完成上传，无需重试）"
)


def _clear_auth_expired(tab) -> None:
    """清掉标签上的授权失效跳过标记（新一次上传/复查开始前调用）。"""
    try:
        with _AUTH_EXPIRED_TABS_LOCK:
            _AUTH_EXPIRED_TABS.discard(id(tab))
    except Exception:  # noqa: BLE001
        pass
    try:
        setattr(tab, _AUTH_EXPIRED_MARK, False)
    except Exception:  # noqa: BLE001
        pass


def _mark_auth_expired(tab) -> None:
    """标记标签已命中授权失效弹窗。"""
    try:
        with _AUTH_EXPIRED_TABS_LOCK:
            _AUTH_EXPIRED_TABS.add(id(tab))
    except Exception:  # noqa: BLE001
        pass
    try:
        setattr(tab, _AUTH_EXPIRED_MARK, True)
    except Exception:  # noqa: BLE001
        pass


def _body_auth_expired(body: str) -> bool:
    """页面文本是否出现「全域投放授权已失效/相关全域投放不可用」提示。"""
    t = str(body or "")
    return (
        "全域投放授权已失效" in t
        or ("全域投放" in t and "授权已失效" in t)
        or "相关全域投放不可用" in t
    )


def _auth_expired_popup(tab) -> bool:
    """检测并关闭「以下全域投放授权已失效，相关全域投放不可用」弹窗。

    业务约定：出现该弹窗说明该广告户全域投放授权已失效，相关计划素材无需再传；
    调用方应立即跳过该计划（全部视频按正常结束 skipped_already_present 落账，
    不计入未完成/失败，也不冻结重试）。返回 True 表示弹窗出现（已尝试点『我知道了』）。
    """
    js = """
return (function(){
  function norm(s){return (s||'').replace(/\\s+/g,' ').trim();}
  function vis(e){
    if(!e) return false;
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0) return false;
    if(st.display==='none'||st.visibility==='hidden'||st.opacity==='0') return false;
    return true;
  }
  function hitAny(t){
    return t.indexOf('全域投放授权已失效')>=0
        || (t.indexOf('全域投放')>=0 && t.indexOf('授权已失效')>=0)
        || t.indexOf('相关全域投放不可用')>=0;
  }
  // 1) 优先按真实弹窗结构识别：.tools-vmok-plugin-modal__body 内的标题
  var modal=document.querySelector('.tools-vmok-plugin-modal__body');
  var hit=false;
  if(modal && vis(modal) && hitAny(norm(modal.innerText))) hit=true;
  // 2) 兜底：页面可见文本命中（innerText 不含隐藏元素）
  if(!hit){
    var bt=norm(document.body?document.body.innerText:'');
    hit=hitAny(bt);
  }
  if(!hit) return false;
  // 关闭弹窗：该弹窗按钮是 div.operate-button『我知道了』（不是 button 标签）
  var cands=[];
  var sels=['.tools-vmok-plugin-modal__body .operate-button',
            '.tools-vmok-plugin-modal__body .operate div'];
  for(var s=0;s<sels.length;s++){
    var ns=document.querySelectorAll(sels[s]);
    for(var j=0;j<ns.length;j++){
      var t=norm(ns[j].innerText);
      if((t==='我知道了' || t==='知道了') && vis(ns[j])) cands.push(ns[j]);
    }
  }
  if(!cands.length){
    var els=document.querySelectorAll('button,a,[role="button"],span,div');
    for(var i=0;i<els.length;i++){
      var e=els[i]; var et=norm(e.innerText);
      if(et!=='我知道了' && et!=='知道了') continue;
      if(!vis(e)) continue;
      cands.push(e);
    }
  }
  cands.sort(function(a,b){return (a.innerText||'').length-(b.innerText||'').length;});
  for(var k=0;k<cands.length && k<2;k++){
    var x=cands[k];
    try{ x.click(); }catch(err){}
    try{
      ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(ev){
        x.dispatchEvent(new MouseEvent(ev,{bubbles:true,cancelable:true,view:window}));
      });
    }catch(err){}
  }
  return true;
})()
"""
    try:
        hit = bool(tab.run_js(js, timeout=6))
    except Exception:  # noqa: BLE001
        hit = False
    if hit:
        _mark_auth_expired(tab)
        _LOG.warning("[上传跳过-全域投放授权失效] %s", _AUTH_EXPIRED_SKIP_MSG)
        time.sleep(0.5)
    return hit


def _auth_expired_skip_hit(tab) -> bool:
    """当前上传标签是否已命中「全域投放授权失效」弹窗（命中即跳过并按正常结束）。"""
    try:
        with _AUTH_EXPIRED_TABS_LOCK:
            if id(tab) in _AUTH_EXPIRED_TABS:
                return True
    except Exception:  # noqa: BLE001
        pass
    try:
        return bool(getattr(tab, _AUTH_EXPIRED_MARK, False))
    except Exception:  # noqa: BLE001
        return False


def _auth_expired_result(plan_id: str, vid_id: str = "") -> dict:
    """构造“全域投放授权失效 → 跳过、正常结束”的单条回传结果。

    使用 skipped_already_present 终态：与其他成功态一样计入已回传/跳过，不进入
    待回传、未完成或异常清单，也不触发重试/冻结。
    """
    _LOG.warning("[上传跳过-全域投放授权失效] ad=%s video=%s: %s",
                 plan_id, vid_id, _AUTH_EXPIRED_SKIP_MSG)
    return {
        "status": "skipped_already_present",
        "ad_id": str(plan_id),
        "video_id": vid_id or None,
        "material_id": "",
        "message": _AUTH_EXPIRED_SKIP_MSG,
    }


def _dismiss_blocking_popups(tab, max_rounds: int = 4) -> bool:
    """关闭遮挡弹窗：乘方升级/我知道了，以及通用大叉图标、点击关闭等。"""
    hit_any = False
    for _ in range(max(1, int(max_rounds))):
        try:
            # 先识别业务跳过弹窗（全域投放授权失效）：记录标记供调用方正常结束，不误当普通失败
            if _auth_expired_popup(tab):
                hit_any = True
                continue
            if _close_upgrade_modal(tab):
                hit_any = True
                continue
            info = _find_popup_close_target(tab)
            if not info:
                break
            if info.get("unknown"):
                _LOG.warning(
                    "检测到未识别遮挡弹窗（未自动点击业务按钮）：title=%s buttons=%s",
                    str(info.get("title") or "")[:120],
                    info.get("buttons") or [],
                )
                break
            if _click_popup_close_target(tab, info):
                _LOG.info("已关闭遮挡弹窗（kind=%s text=%s pos=(%s,%s)）",
                          info.get("kind"), str(info.get("text") or "")[:30],
                          info.get("x"), info.get("y"))
                hit_any = True
                continue
            _LOG.warning("检测到遮挡弹窗但关闭控件未生效：kind=%s text=%s",
                         info.get("kind"), str(info.get("text") or "")[:30])
            break
        except Exception:  # noqa: BLE001
            break
    return hit_any


def _upload_tab_active(tab) -> bool:
    """素材抽屉当前激活页签是否是「上传视频」（没有页签结构的老版返回 True）。"""
    js = """
return (function(){
  // 必须限定在素材抽屉的页签栏内，页面主区域也有 ovui-tabs__tab--active（如「素材」）
  var sels=['.oc-drawer-header .ovui-tabs__tab--active','.ovui-drawer__header .ovui-tabs__tab--active','.oc-drawer .ovui-tabs__tab--active'];
  var act=null;
  for(var i=0;i<sels.length;i++){
    var parts=document.querySelectorAll(sels[i]);
    if(parts.length){ act=parts[parts.length-1]; break; }
  }
  if(!act) return true;
  var t=(act.innerText||'').replace(/\\s+/g,'').trim();
  return t.indexOf('上传视频')>=0;
})()
"""
    try:
        return bool(tab.run_js(js, timeout=6))
    except Exception:  # noqa: BLE001
        return False


def _upload_tab_center(tab):
    """只在素材抽屉页签容器内定位「上传视频」页签中心坐标（带可见性/命中测试）。"""
    js = """
return (function(){
  var sels=['.oc-drawer-header .ovui-tabs__tab','.oc-drawer .ovui-tabs__tab','.ovui-tabs__tab','[role=tab]'];
  for(var s=0;s<sels.length;s++){
    var els=document.querySelectorAll(sels[s]);
    for(var i=0;i<els.length;i++){
      var e=els[i];
      var t=(e.innerText||'').replace(/\\s+/g,'').trim();
      if(t.indexOf('上传视频')<0) continue;
      var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
      if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') continue;
      var hx=r.x+r.width/2, hy=r.y+r.height/2;
      if(hx<0||hy<0||hx>window.innerWidth||hy>window.innerHeight) continue;
      var hit=document.elementFromPoint(hx,hy);
      if(hit && !(e===hit||e.contains(hit)||hit.contains(e))) continue;
      return JSON.stringify({x:Math.round(hx), y:Math.round(hy)});
    }
  }
  return '';
})()
"""
    try:
        raw = tab.run_js(js, timeout=8)
        if not raw:
            return None
        p = json.loads(raw)
        return (int(p["x"]), int(p["y"]))
    except Exception:  # noqa: BLE001
        return None


def _click_upload_tab_js(tab) -> bool:
    """在抽屉页签容器内对「上传视频」页签派发真实鼠标事件并 click（坐标点击失败时兜底）。"""
    js = """
return (function(){
  var sels=['.oc-drawer-header .ovui-tabs__tab','.oc-drawer .ovui-tabs__tab','.ovui-tabs__tab','[role=tab]'];
  for(var s=0;s<sels.length;s++){
    var els=document.querySelectorAll(sels[s]);
    for(var i=0;i<els.length;i++){
      var e=els[i];
      var t=(e.innerText||'').replace(/\\s+/g,'').trim();
      if(t.indexOf('上传视频')<0) continue;
      var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
      if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden') continue;
      var target=e.querySelector('.ovui-tabs__tab-btn')||e;
      try{
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(ev){
          target.dispatchEvent(new MouseEvent(ev,{bubbles:true,cancelable:true,view:window}));
        });
      }catch(err){}
      e.click();
      return true;
    }
  }
  return false;
})()
"""
    try:
        return bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _upload_panel_ready(tab) -> bool:
    """判断是否真的进入了「上传视频」上传面板（可见的『点击上传』/拖拽区域，带命中测试防隐藏/遮挡误判）。"""
    try:
        if _visible_text_center(tab, "点击上传") is not None:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        ready = tab.run_js("""
return (function(){
  function hitOk(e){
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') return false;
    var cx=r.x+r.width/2, cy=r.y+r.height/2;
    if(cx<0||cy<0||cx>window.innerWidth||cy>window.innerHeight) return false;
    var hit=document.elementFromPoint(cx,cy);
    if(hit && !(e===hit||e.contains(hit)||hit.contains(e))) return false;
    return true;
  }
  var els=document.querySelectorAll('span,div,p,button,a,label');
  for(var i=0;i<els.length;i++){
    var e=els[i];
    var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(t!=='点击上传' && t.indexOf('将文件拖拽到此处')<0) continue;
    if(hitOk(e)) return true;
  }
  return false;
})()
""", timeout=6)
        return bool(ready)
    except Exception:  # noqa: BLE001
        return False


def _upload_page_ready(tab) -> bool:
    """必须当前激活页签为『上传视频』且上传面板可见，才算真正进入上传页。"""
    return _upload_tab_active(tab) and _upload_panel_ready(tab)


def _wait_upload_chooser(tab, timeout: float = 3.0) -> bool:
    """等待 DrissionPage 捕获到文件选择器并注入文件（_upload_list 被清空即成功）。"""
    end = time.time() + max(0.2, float(timeout))
    while time.time() < end:
        if not getattr(tab, "_upload_list", None):
            return True
        time.sleep(0.1)
    return not getattr(tab, "_upload_list", None)


def _click_upload_link_js(tab) -> bool:
    """在可见的“点击上传”叶子元素及其可点击祖先上派发真实鼠标事件并 click（兜底）。"""
    js = """
return (function(){
  function norm(s){return (s||'').replace(/\\s+/g,' ').trim();}
  function vis(e){
    var r=e.getBoundingClientRect(); var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') return false;
    var cx=r.x+r.width/2, cy=r.y+r.height/2;
    if(cx<0||cy<0||cx>window.innerWidth||cy>window.innerHeight) return false;
    var hit=document.elementFromPoint(cx,cy);
    return !hit || e===hit || e.contains(hit) || hit.contains(e);
  }
  function dep(e){var d=0; while(e){d++; e=e.parentElement;} return d;}
  var all=document.querySelectorAll('a,span,div,p,button,label');
  var cand=[];
  for(var i=0;i<all.length;i++){
    var e=all[i];
    if(norm(e.innerText)!=='点击上传') continue;
    if(!vis(e)) continue;
    cand.push(e);
  }
  cand.sort(function(a,b){return dep(b)-dep(a);});
  for(var k=0;k<cand.length;k++){
    var el=cand[k];
    var targets=[el, el.closest('a,button,label,[role="button"]')];
    for(var t=0;t<targets.length;t++){
      var x=targets[t]; if(!x||!vis(x)) continue;
      try{
        ['pointerdown','mousedown','pointerup','mouseup','click'].forEach(function(ev){
          x.dispatchEvent(new MouseEvent(ev,{bubbles:true,cancelable:true,view:window}));
        });
      }catch(err){}
      try{ x.click(); }catch(err){}
      return true;
    }
  }
  return false;
})()
"""
    try:
        return bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _click_upload_entry(tab, files: list[str], attempts: int = 3):
    """可靠触发「点击上传」：每次点击后检查文件选择器是否真的被拦截/注入，失败则换点击方式重试。

    之前 coordinate click 无论是否命中都直接当作成功，导致页面上视频一直没开始上传，
    必须人工点蓝色『点击上传』。这里以 DrissionPage 的 _upload_list 是否被消费为准。
    返回 (ok, err_message)。
    """
    files = [str(Path(p).absolute()) for p in files if str(p or "").strip()]
    if not files:
        return False, "没有可上传的文件"
    last_err = ""
    for attempt in range(1, max(1, int(attempts)) + 1):
        # 上传前先关闭可能遮挡「点击上传」的提示弹窗（我知道了/升级引导等）
        _dismiss_blocking_popups(tab)
        try:
            tab.set.upload_files(files)
            if not getattr(tab, "_upload_list", None):
                last_err = "文件选择拦截未就绪"
                continue
        except Exception as e:  # noqa: BLE001
            last_err = (f"{type(e).__name__}: {str(e).splitlines()[0][:120]}"
                        if str(e).strip() else type(e).__name__)
            continue
        # 1) 真实鼠标坐标点击
        pos_up = _visible_text_center(tab, "点击上传")
        if pos_up:
            try:
                tab.actions.move_to(pos_up)
                time.sleep(0.1)
                tab.actions.click()
            except Exception as e:  # noqa: BLE001
                last_err = (f"coordinate: {type(e).__name__}: {str(e).splitlines()[0][:100]}"
                            if str(e).strip() else f"coordinate: {type(e).__name__}")
            if _wait_upload_chooser(tab, 3.0):
                _LOG.info("点击上传成功（坐标 %s，第%d次）", pos_up, attempt)
                return True, ""
        # 2) 元素点击
        try:
            upload_el = tab.ele('text:点击上传', timeout=2)
            if upload_el:
                upload_el.click()
                if _wait_upload_chooser(tab, 2.5):
                    _LOG.info("点击上传成功（元素点击，第%d次）", attempt)
                    return True, ""
        except Exception as e:  # noqa: BLE001
            last_err = (f"element: {type(e).__name__}: {str(e).splitlines()[0][:100]}"
                        if str(e).strip() else f"element: {type(e).__name__}")
        # 3) JS 派发真实鼠标事件 + click（叶子链接及祖先）
        if _click_upload_link_js(tab) and _wait_upload_chooser(tab, 3.0):
            _LOG.info("点击上传成功（JS点击链接，第%d次）", attempt)
            return True, ""
        last_err = last_err or "点击未触发文件选择器"
        _LOG.warning("点击上传未触发文件选择器 attempt=%d pos=%s err=%s",
                     attempt, pos_up, last_err)
        time.sleep(0.8)
    return False, last_err


def _click_exact_text_js(tab, text: str) -> bool:
    """在页面内按完整可见文本 JS 点击（用于页签点击坐标被遮挡/未生效时兜底）。"""
    js = """
return (function(text){
  var els=document.querySelectorAll('button,a,span,div,li,p,label');
  for(var i=0;i<els.length;i++){
    var e=els[i];
    var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
    if(t!==text) continue;
    var r=e.getBoundingClientRect();
    var st=getComputedStyle(e);
    if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden'||st.opacity==='0') continue;
    e.click();
    return true;
  }
  return false;
})(%s)
""" % json.dumps(text, ensure_ascii=False)
    try:
        return bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _open_upload_tab(tab, plan_id: str, timeout: float = 20.0) -> bool:
    """打开「添加视频」抽屉并真正切到「上传视频」页签。

    关键：必须点击「上传视频」页签并确认上传面板（『点击上传』/拖拽上传区域）真的出现，
    才能进行页面内选文件上传；不能只点完就返回，否则会停在「我的视频」列表导致：
    - 文件其实没上传到上传页；
    - 或上传后仍是「已选择 0/N」，最终「确定」不可用/不回传。
    失败自动重开素材抽屉 + 交替真实鼠标/元素/JS 点击重试。
    """
    end = time.time() + max(6.0, timeout)
    last_click_at = 0.0
    tries = 0

    def _wait_ready(sec: float = 4.0) -> bool:
        wait_end = time.time() + sec
        while time.time() < wait_end:
            if _upload_page_ready(tab):
                return True
            time.sleep(0.5)
        return False

    while time.time() < end:
        if _auth_expired_skip_hit(tab):
            return False  # 已命中全域投放授权失效弹窗：由调用方按正常结束跳过
        if _dismiss_blocking_popups(tab):
            if _auth_expired_skip_hit(tab):
                return False
            continue
        if _upload_page_ready(tab):
            return True
        # 0) 专用：只认素材抽屉内的「上传视频」页签，带可见/命中测试；
        #    必须确认激活页签真的是上传视频，不能停在「我的视频」。
        pos_tab = _upload_tab_center(tab)
        if pos_tab:
            try:
                tab.actions.move_to(pos_tab)
                tab.actions.click()
                if _wait_ready(2.0):
                    _LOG.info("已进入上传视频页签（页签坐标点击 %s）", pos_tab)
                    return True
            except Exception:  # noqa: BLE001
                pass
            if _click_upload_tab_js(tab) and _wait_ready(2.0):
                _LOG.info("已进入上传视频页签（页签JS点击 %s）", pos_tab)
                return True
        for label in ("上传视频", "本地上传"):
            # 1) 真实鼠标坐标点击页签
            pos = _visible_text_center(tab, label)
            if pos:
                try:
                    tab.actions.move_to(pos)
                    tab.actions.click()
                    if _wait_ready(3.0):
                        _LOG.info("已进入上传视频页签（坐标点击 %s）", label)
                        return True
                except Exception:  # noqa: BLE001
                    pass
            # 2) 元素点击
            try:
                el = tab.ele(f'text:{label}', timeout=2)
                if el:
                    try:
                        el.click()
                    except Exception:  # noqa: BLE001
                        pass
                    if _wait_ready(2.0):
                        _LOG.info("已进入上传视频页签（元素点击 %s）", label)
                        return True
            except Exception:  # noqa: BLE001
                pass
            # 3) JS 精确文本点击
            if _click_exact_text_js(tab, label) and _wait_ready(2.5):
                _LOG.info("已进入上传视频页签（JS点击 %s）", label)
                return True
        if time.time() - last_click_at >= 4:
            last_click_at = time.time()
            tries += 1
            if tries in (2, 4) and not _plan_material_open(tab):
                # 抽屉可能被关掉了：重新点计划行的「素材」入口
                _click_plan_material(tab, plan_id, timeout=8)
                continue
            clicked = False
            if tries % 2 == 1:
                clicked = _click_text_real(tab, "添加视频")
            if not clicked:
                try:
                    for b in tab.eles('tag:button'):
                        if (b.text or '').strip() == '添加视频':
                            b.click()
                            clicked = True
                            break
                except Exception:  # noqa: BLE001
                    pass
            if not clicked:
                clicked = _click_text_real(tab, "添加视频")
            _ = clicked
        time.sleep(0.8)
    return False


def _click_plan_material(tab, plan_id: str, timeout: float = 20.0) -> bool:
    """点击计划行里的「素材」入口并确认抽屉已打开。

    入口是 .oc-promotion-product-adinfo-material，搜索后行是延迟渲染的，必须轮询等待；
    点击用 JS click（实测有效），CDP 坐标点击会被页面右侧浮层/滚动条挡住，不作为首选。
    点击后用「抽屉已出现添加视频/共N个视频」作为成功判据，否则继续重试。
    """
    js_click = """
return (function(pid){
  var els=document.querySelectorAll('.oc-promotion-product-adinfo-material');
  for(var i=0;i<els.length;i++){
    var e=els[i];
    var row=e.closest('.ovui-table__row')||e.closest('tr')||e.parentElement;
    var txt=(row&&row.innerText)||'';
    if(txt.indexOf(pid)<0) continue;
    var r=e.getBoundingClientRect();
    if(r.width<=0||r.height<=0) continue;
    e.scrollIntoView({block:'center'});
    e.click();
    return true;
  }
  return false;
})(%s)
""" % json.dumps(str(plan_id))
    # 兜底：页面改版导致固定 class 不存在时，按行内可见的「素材」文字入口点击
    js_click_fallback = """
return (function(pid){
  var rows=document.querySelectorAll('.ovui-table__row,tr');
  for(var i=0;i<rows.length;i++){
    var row=rows[i];
    var txt=((row&&row.innerText)||'').replace(/\\s+/g,' ').trim();
    if(txt.indexOf(pid)<0) continue;
    var nodes=row.querySelectorAll('a,button,span,div');
    for(var j=0;j<nodes.length;j++){
      var e=nodes[j];
      var t=(e.innerText||'').replace(/\\s+/g,'').trim();
      if(t!=='素材' && t!=='素材库') continue;
      var r=e.getBoundingClientRect();
      if(r.width<=0||r.height<=0) continue;
      e.scrollIntoView({block:'center'});
      e.click();
      return true;
    }
  }
  return false;
})(%s)
""" % json.dumps(str(plan_id))
    end = time.time() + max(3.0, timeout)
    while time.time() < end:
        try:
            hit = bool(tab.run_js(js_click, timeout=10))
        except Exception:  # noqa: BLE001
            hit = False
        if not hit:
            try:
                hit = bool(tab.run_js(js_click_fallback, timeout=10))
            except Exception:  # noqa: BLE001
                hit = False
        if hit:
            for _ in range(8):
                time.sleep(1)
                if _plan_material_open(tab):
                    return True
        time.sleep(1)
    return False


def _plan_row_exists(tab, plan_id: str) -> bool:
    """搜索结果表格里是否存在包含该计划ID的计划行（用于区分“搜不到计划”和“找不到素材入口”）。"""
    js = """
return (function(pid){
  var rows=document.querySelectorAll('.ovui-table__row,tr');
  for(var i=0;i<rows.length;i++){
    var t=(rows[i].innerText||'');
    if(t.indexOf(pid)>=0) return true;
  }
  return false;
})(%s)
""" % json.dumps(str(plan_id))
    try:
        return bool(tab.run_js(js, timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _plan_skip_kind(row_text: str) -> str:
    """识别计划行是否已暂停/已删除/已停止全域投放（应跳过上传，不计失败）。

    注意：活跃计划行里可能带「停止全域投放」操作按钮并同时显示投放中/推广中等状态，
    这种不能误判为已停止。
    """
    t = str(row_text or "")
    if not t:
        return ""
    if "已删除" in t:
        return "已删除"
    if "已暂停" in t:
        return "已暂停"
    if "停止全域投放" in t and not any(
            k in t for k in ("投放中", "推广中", "进行中", "生效中")):
        return "已停止全域投放"
    return ""


def check_plan_status(session, advertiser_id: str, plan_id: str, tab=None,
                      task_id: str = "") -> dict:
    """复查计划当前是否可用（只打开 uni-prom 搜索计划行，不上传任何素材）。

    返回 {status, message}；status ∈ available | auth_expired | paused | deleted |
    not_found | no_permission | login | error。
    auth_expired 表示页面提示全域投放授权已失效：上传会直接跳过并按正常结束处理。
    """
    def _out(status: str, message: str = "") -> dict:
        _LOG.info("[复查计划状态] task=%s adv=%s ad=%s status=%s msg=%s",
                  task_id, advertiser_id, plan_id, status, message[:200])
        return {"status": status, "message": message}

    if tab is None:
        try:
            tab = session.tab
        except Exception as e:  # noqa: BLE001
            return _out("error", f"无法取得工作标签：{str(e)[:160]}")
    if tab is None:
        return _out("error", "目标 profile 没有可用工作标签")
    _clear_auth_expired(tab)
    url = QC_UNI_PROM.format(aavid=advertiser_id)
    try:
        for _ in (1, 2):
            try:
                tab.get(url, timeout=60)
            except Exception:
                pass
            try:
                tab.set.activate()
            except Exception:
                pass
            time.sleep(QC_PAGE_SETTLE)
            if "qianchuan.jinritemai.com" in str(getattr(tab, "url", "") or ""):
                break
            time.sleep(1.5)
        if "/login" in str(getattr(tab, "url", "") or ""):
            return _out("login", "千川页面跳转到登录页，请先登录千川")
        if _auth_expired_popup(tab):
            return _out("auth_expired", _AUTH_EXPIRED_SKIP_MSG)
        _dismiss_blocking_popups(tab)
        if _auth_expired_skip_hit(tab):
            return _out("auth_expired", _AUTH_EXPIRED_SKIP_MSG)
        try:
            body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
        except Exception:
            body = ""
        if "选择账户" in body or "选择广告账户" in body:
            if str(advertiser_id) not in body:
                return _out("no_permission", f"当前账号未登录/无权限访问广告户 {advertiser_id}")
            try:
                clicked = tab.run_js(
                    """return (function(aid){
                      var all=Array.from(document.querySelectorAll('*'));
                      var leaves=all.filter(e=>e.children.length===0 && (e.textContent||'').indexOf(aid)>=0);
                      var e=leaves[0];
                      if(!e) return false;
                      var p=e; for(var i=0;i<6 && p;i++){ if(p.tagName==='A'||p.tagName==='BUTTON'||p.getAttribute('role')==='button'){break;} p=p.parentElement; }
                      (p||e).click(); return true;
                    })(%s)""" % json.dumps(str(advertiser_id)), timeout=8)
            except Exception:
                clicked = False
            if not clicked:
                return _out("no_permission", f"选择广告户 {advertiser_id} 失败")
            time.sleep(3)
            try:
                tab.get(url, timeout=60)
            except Exception:
                pass
            time.sleep(QC_PAGE_SETTLE)
        _chk = _ensure_target_advertiser(tab, str(advertiser_id), url)
        if not _chk.get("ok"):
            return _out("error", str(_chk.get("message") or "进页子账号校验失败"))
        _dismiss_blocking_popups(tab)
        if _auth_expired_skip_hit(tab):
            return _out("auth_expired", _AUTH_EXPIRED_SKIP_MSG)
        inp = None
        end = time.time() + 25
        while time.time() < end:
            try:
                inp = tab.ele('xpath://input[contains(@placeholder,"输入计划名称/ID")]', timeout=3)
            except Exception:
                inp = None
            if inp:
                break
            time.sleep(1)
        if not inp:
            return _out("error", "未找到计划搜索框（页面可能未加载或被弹窗遮挡）")
        inp.input(str(plan_id), clear=True)
        time.sleep(0.4)
        from DrissionPage.common import Keys
        inp.input(Keys.ENTER)
        time.sleep(5)
        row_js = """
return (function(pid){
  var rows=document.querySelectorAll('.ovui-table__row,tr');
  for(var i=0;i<rows.length;i++){
    var t=(rows[i].innerText||'').replace(/\\s+/g,' ').trim();
    if(t.indexOf(pid)>=0) return t.slice(0,500);
  }
  return '';
})(%s)
""" % json.dumps(str(plan_id))
        try:
            row_text = tab.run_js(row_js, timeout=8) or ""
        except Exception:
            row_text = ""
        if "已删除" in row_text:
            return _out("deleted", f"计划 {plan_id} 已删除")
        if "已暂停" in row_text:
            return _out("paused", f"计划 {plan_id} 已暂停")
        if _plan_skip_kind(row_text) == "已停止全域投放":
            return _out("stopped", f"计划 {plan_id} 已停止全域投放")
        if not row_text and not _plan_row_exists(tab, str(plan_id)):
            return _out("not_found", f"搜索不到计划 {plan_id} 的结果行（计划可能已删除或无权限）")
        return _out("available", f"计划 {plan_id} 存在且可投放")
    except Exception as e:  # noqa: BLE001
        return _out("error", f"{type(e).__name__}: {str(e).splitlines()[0][:140]}")


def _material_ids(tab) -> set[str]:
    js = """
return (function(){
  var out=[];
  document.querySelectorAll('.info-id').forEach(function(e){
    var t=(e.innerText||'').trim();
    var m=t.match(/素材ID[:：]\\s*(\\d+)/);
    if(m) out.push(m[1]);
  });
  return JSON.stringify(out);
})()
"""
    try:
        import json
        return set(json.loads(tab.run_js(js, timeout=8) or "[]"))
    except Exception:  # noqa: BLE001
        return set()


_CONFIRM_BTN_JS = """
return (function(){
  var wraps=Array.from(document.querySelectorAll('.ovui-modal__wrap,.ovui-modal,[role=dialog]'));
  for(var i=0;i<wraps.length;i++){
    var m=wraps[i];
    if((m.innerText||'').indexOf('确认添加')<0) continue;
    var bs=Array.from(m.querySelectorAll('button'));
    for(var j=0;j<bs.length;j++){
      var b=bs[j];
      if((b.innerText||'').replace(/\\s+/g,'').trim()!=='确定') continue;
      var r=b.getBoundingClientRect();
      var st=getComputedStyle(b);
      if(r.width<=0||r.height<=0||st.display==='none'||st.visibility==='hidden') continue;
      b.click();
      return true;
    }
  }
  return false;
})()
"""


def _modal_add_open(tab) -> bool:
    """页面是否仍显示「确认添加并开始投放」二次确认弹窗。"""
    try:
        body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
    except Exception:  # noqa: BLE001
        return False
    return "确认添加并开始投放" in body


def _confirm_add_modal(tab, timeout: float = 25.0, tries: int = 3) -> bool:
    """点击二次确认弹窗内部的「确定」，并确认弹窗真的关闭。

    抽屉底部也有一个「确定」按钮，按文字全局点击会落到抽屉那个上，弹窗不关、素材不入库；
    这里只点“包含 确认添加 的弹窗”内部的「确定」（JS click，实测 CDP 坐标点击会被遮挡），
    再用弹窗文案消失作为关闭判据，最多重试 tries 次。
    """
    # 1) 等弹窗出现（异步渲染，最多等 15 秒；用短间隔尽快推进下一条）
    appear_end = time.time() + 15
    while time.time() < appear_end and not _modal_add_open(tab):
        time.sleep(0.3)
    if not _modal_add_open(tab):
        return False
    # 2) 点确定，直到弹窗关闭
    clicks = 0
    end = time.time() + max(5.0, timeout)
    while time.time() < end:
        if not _modal_add_open(tab):
            return True
        if clicks < max(1, tries):
            try:
                if tab.run_js(_CONFIRM_BTN_JS, timeout=8):
                    clicks += 1
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)
    return not _modal_add_open(tab)


# ---------------- 进页子账号校验（防串户） ----------------
# 一个 Chrome 登录一个千川主账号，其下多个子账号（advertiser_id）。同户并发/页面残留
# 可能让标签停在别的子账号上，因此进页后必须确认"当前就是这个 advertiser_id 的户"。
# 页面结构会变：下面全部是"尽力而为"的读取，读不到时降级（不误判失败）；
# 这里不写死任何 advertiser_id / 子账号名称，全部来自入参与页面本身。

_READ_ACCOUNT_JS = """
return (function(){
  var out={aid:'',name:'',src:''};
  var body=(document.body?document.body.innerText:'')||'';
  // 1) 页面顶部账户信息区（前 1500 字）里已渲染的账户ID
  var head=body.slice(0,1500);
  var m=head.match(/(?:广告账户ID|账户ID|广告主ID|账户\\s*ID)[：:\\s]*(\\d{10,20})/);
  if(m){ out.aid=m[1]; out.src='dom_id'; }
  // 2) 顶部账户切换区已渲染的当前子账号名称（只做提示语，不参与判定）
  var sels=['[class*="advertiser-name" i]','[class*="advertiserName" i]',
            '[class*="account-name" i]','[class*="accountName" i]'];
  for(var i=0;i<sels.length && !out.name;i++){
    var els=null;
    try{ els=document.querySelectorAll(sels[i]); }catch(e){ continue; }
    for(var j=0;j<els.length;j++){
      var t=(els[j].innerText||'').replace(/\\s+/g,' ').trim();
      if(!t || t.length>30) continue;
      if(/^[\\d.,%\\-]+$/.test(t)) continue;
      out.name=t; break;
    }
  }
  return JSON.stringify(out);
})()
"""

_OPEN_SWITCHER_JS = """
return (function(){
  // 只在页面顶部（y<160）找账户切换入口，避免误点表格/列表里的其它元素
  var sels=['[class*="advertiser" i]','[class*="account-switch" i]',
            '[class*="accountSwitch" i]','[class*="account-entry" i]'];
  for(var i=0;i<sels.length;i++){
    var els=null;
    try{ els=document.querySelectorAll(sels[i]); }catch(e){ continue; }
    for(var j=0;j<els.length;j++){
      var e=els[j];
      var t=(e.innerText||'').replace(/\\s+/g,' ').trim();
      if(!t || t.length>40) continue;
      var r=e.getBoundingClientRect();
      if(r.width<=0||r.height<=0||r.top>160) continue;
      e.click(); return t;
    }
  }
  return '';
})()
"""

_CLICK_ADV_JS = """
return (function(aid){
  var all=Array.from(document.querySelectorAll('*'));
  var leaves=all.filter(function(e){return e.children.length===0 && (e.textContent||'').indexOf(aid)>=0;});
  var e=leaves[0];
  if(!e) return false;
  var p=e;
  for(var i=0;i<6 && p;i++){ if(p.tagName==='A'||p.tagName==='BUTTON'||p.getAttribute('role')==='button'){break;} p=p.parentElement; }
  (p||e).click(); return true;
})(%s)
"""


def _page_advertiser(tab) -> dict:
    """读页面当前所在的子账号：{'advertiser_id','name','source'}；读不到时 id 为空串。

    优先页面渲染的账户信息（顶部「账户ID」），其次 URL 的 aavid 参数（页面自身请求参数）。
    两者都读不到返回空 id —— 调用方据此降级，不当作"不匹配"。
    """
    info = {"advertiser_id": "", "name": "", "source": ""}
    try:
        raw = tab.run_js(_READ_ACCOUNT_JS, timeout=8)
        if raw:
            j = json.loads(raw) if isinstance(raw, str) else dict(raw)
            info["advertiser_id"] = str(j.get("aid") or "")
            info["name"] = str(j.get("name") or "")
            info["source"] = str(j.get("src") or "")
    except Exception:  # noqa: BLE001
        pass
    if not info["advertiser_id"]:
        try:
            m = re.search(r"[?&]aavid=(\d{10,20})", str(getattr(tab, "url", "") or ""))
            if m:
                info["advertiser_id"] = m.group(1)
                info["source"] = info["source"] or "url"
        except Exception:  # noqa: BLE001
            pass
    return info


def _open_account_switcher(tab) -> str:
    """打开账户切换浮层：先按文案，再按顶部账户区元素。返回点到的文字，失败返回空串。"""
    for text in ("切换账户", "切换广告账户", "选择账户", "切换账号"):
        if _js_click_text(tab, text, timeout=2.5):
            time.sleep(1.5)
            return text
    try:
        opened = str(tab.run_js(_OPEN_SWITCHER_JS, timeout=8) or "")
    except Exception:  # noqa: BLE001
        opened = ""
    if opened:
        time.sleep(1.5)
    return opened


def _click_advertiser_id(tab, advertiser_id: str) -> bool:
    """在已展开的账户列表里按 advertiser_id 点选（找不到该 ID 返回 False，不猜）。"""
    if not advertiser_id:
        return False
    try:
        return bool(tab.run_js(_CLICK_ADV_JS % json.dumps(str(advertiser_id)), timeout=8))
    except Exception:  # noqa: BLE001
        return False


def _ensure_target_advertiser(tab, advertiser_id: str, url: str) -> dict:
    """进页后校验当前子账号 == 目标子账号，防止把素材传到别人的户。

    返回 {"ok": bool, "note": str, "message": str}：
    - 一致：ok=True；
    - 不一致：打开切换入口 → 按 advertiser_id 点选 → 重新进入 uni-prom → 二次校验；
    - 两次仍不一致：ok=False + 可读的 message（含"当前/目标"），调用方必须停止上传；
    - 页面完全读不到当前子账号（结构变化）：降级 ok=True + note（不误判失败）。
    """
    target = str(advertiser_id or "")
    if not target:
        return {"ok": True, "note": "未指定目标子账号，跳过进页子账号校验", "message": ""}
    cur = _page_advertiser(tab)
    if cur.get("advertiser_id") == target:
        return {"ok": True, "note": "", "message": ""}
    if not cur.get("advertiser_id"):
        # 降级：页面结构与预期不符，读不到当前子账号，按原流程继续
        return {"ok": True,
                "note": f"未能从页面读到当前子账号（来源 {cur.get('source') or '无'}），"
                        f"已跳过子账号校验，按目标 {target} 继续",
                "message": ""}
    first = str(cur.get("advertiser_id") or "")
    first_label = f"{first}（{cur.get('name')}）" if cur.get("name") else first
    opened = _open_account_switcher(tab)
    picked = _click_advertiser_id(tab, target)
    if picked:
        time.sleep(4)
        try:
            tab.get(url, timeout=60)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(QC_PAGE_SETTLE)
    second = str(_page_advertiser(tab).get("advertiser_id") or "") if picked else ""
    if second == target:
        return {"ok": True, "note": f"子账号已从 {first} 切换到目标 {target}", "message": ""}
    if picked and not second:
        # 切换后仍读不到：仍属"读不到"的降级情形，不误判失败，只留提示
        return {"ok": True,
                "note": f"已尝试切到目标子账号 {target}，但页面读不到当前子账号，按原流程继续",
                "message": ""}
    return {"ok": False, "note": "",
            "message": (f"子账号不匹配：当前子账号 {first_label}，目标 {target}，切换失败"
                        f"（切换入口{'已打开' if opened else '未找到'}，"
                        f"{'未能点选目标子账号' if not picked else '二次校验仍不一致'}）")}


def _body_material_info_failed(body: str) -> bool:
    """平台上传失败提示：上传失败（获取素材信息失败），请重新上传。"""
    return "获取素材信息失败" in str(body or "")


_BATCH_MATERIAL_FAIL_ROWS_JS = """
return (function(){
  var out=[];
  var all=Array.from(document.querySelectorAll('*'));
  for(var i=0;i<all.length;i++){
    var e=all[i];
    if(e.children.length!==0) continue;
    var t=(e.textContent||'').trim();
    if(!t || t.indexOf('获取素材信息失败')<0) continue;
    var row=e;
    var best=e;
    for(var j=0;j<9 && row;j++){
      var rt=(row.innerText||'');
      var cnt=(rt.match(/\\.mp4/g)||[]).length;
      if(cnt>=1){
        best=row;
        if(cnt===1) break;
      }
      row=row.parentElement;
    }
    var txt=((best&&best.innerText)||t).replace(/\\s+/g,' ');
    if(txt && out.indexOf(txt)<0) out.push(txt.slice(0,400));
  }
  return out;
})()
"""


def _batch_material_fail_rows(tab) -> list:
    """返回当前上传列表里提示「获取素材信息失败」的行文本。"""
    try:
        rows = tab.run_js(_BATCH_MATERIAL_FAIL_ROWS_JS, timeout=8) or []
    except Exception:  # noqa: BLE001
        rows = []
    return [str(x) for x in rows if str(x).strip()]


def _batch_material_fail_names(tab, names: list) -> set:
    """从「获取素材信息失败」行文本中解析出失败文件名；无法定位时按整批处理。"""
    rows = _batch_material_fail_rows(tab)
    hit = {nm for nm in names if any(nm in row for row in rows)}
    if rows and not hit:
        hit = set(names)
    return hit


def upload_plan_video(session, advertiser_id: str, plan_id: str, video_path: str,
                      tab=None, task_id: str = "") -> dict:
    """上传一个视频到指定计划素材。返回 {status, ad_id, video_id, message}。

    tab：调用方分配的**专用上传标签**（由 main 创建并在整轮回传后关闭）；
         不传时退回会话工作标签。本函数不会关闭传入的标签。
    """
    vid_id = Path(video_path).stem
    if not Path(video_path).exists():
        _LOG.warning("[单条上传] task=%s adv=%s ad=%s file=%s status=failed err=本地视频不存在",
                     task_id, advertiser_id, plan_id, video_path)
        return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                "message": f"本地视频不存在：{video_path}"}
    path, _upscaled_note, _prep_err = _prepare_upload_source(Path(video_path), task_id=task_id)
    if path is None:
        _LOG.warning("[单条上传] task=%s adv=%s ad=%s file=%s status=rejected_spec err=%s",
                     task_id, advertiser_id, plan_id, Path(video_path).name, _prep_err)
        return {"status": "rejected_spec", "ad_id": str(plan_id),
                "video_id": vid_id, "material_id": None,
                "message": f"本地预处理失败，未上传：{_prep_err}"}
    _LOG.info("[单条上传开始] task=%s adv=%s ad=%s file=%s prepared=%s note=%s",
              task_id, advertiser_id, plan_id, Path(video_path).name, path, _upscaled_note)
    name = path.name
    _adv_note = ""  # 子账号校验的降级说明（读不到当前子账号时记录，随结果消息透出）
    # 必须使用 BrowserSession 在目标 profile/context 中分配的工作标签；
    # 绝不复用 page.get_tabs() 里可能属于其它 profile 的 uni-prom 标签。
    if tab is None:
        try:
            tab = session.tab
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": f"无法取得目标 profile 的工作标签：{str(e)[:160]}"}
    if tab is None:
        return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                "message": "目标 profile 没有可用工作标签（未创建/CDP 上下文异常）"}
    _clear_auth_expired(tab)  # 新一次上传：清掉上一次的授权失效跳过标记
    url = QC_UNI_PROM.format(aavid=advertiser_id)
    try:
        # 每次进入前重新导航，清掉上一次的抽屉/弹窗/选择账户状态。
        try:
            for _nav_try in (1, 2):
                try:
                    tab.get(url, timeout=60)
                except Exception:
                    pass
                try:
                    tab.set.activate()
                except Exception:
                    pass
                time.sleep(QC_PAGE_SETTLE)
                cur_url = str(getattr(tab, "url", "") or "")
                if "qianchuan.jinritemai.com" in cur_url:
                    break
                time.sleep(1.5)
            cur_url = str(getattr(tab, "url", "") or "")
        except Exception as e:  # noqa: BLE001
            _detail = (str(e).splitlines()[0][:140] if str(e).strip()
                       else "专用 Chrome 会话不可用或页面未响应")
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": f"打开 uni-prom 失败（{type(e).__name__}）：{_detail}"}
        if "/login" in cur_url:
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": "目标 profile 的千川页面跳转到登录页，请先登录千川"}
        # 页面出现「以下全域投放授权已失效，相关全域投放不可用」弹窗：按正常结束跳过该计划上传
        if _auth_expired_popup(tab):
            return _auth_expired_result(plan_id, vid_id)
        # 0) 有的千川账号打开 uni-prom 会先落到「选择账户」，此时按真实 advertiser_id 选择；
        #    不猜测账号，页面没有该 ID 就明确失败。
        _dismiss_blocking_popups(tab)
        try:
            _body0 = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
        except Exception:
            _body0 = ""
        if "选择账户" in _body0 or "选择广告账户" in _body0:
            if str(advertiser_id) not in _body0:
                return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                        "plan_unavailable": True, "issue_code": "C_NO_PERMISSION",
                        "message": f"当前账号未登录/无权限访问广告户 {advertiser_id}（页面选择账户中未找到该ID）"}
            try:
                clicked = tab.run_js(
                    """return (function(aid){
                      var all=Array.from(document.querySelectorAll('*'));
                      var leaves=all.filter(e=>e.children.length===0 && (e.textContent||'').indexOf(aid)>=0);
                      var e=leaves[0];
                      if(!e) return false;
                      var p=e; for(var i=0;i<6 && p;i++){ if(p.tagName==='A'||p.tagName==='BUTTON'||p.getAttribute('role')==='button'){break;} p=p.parentElement; }
                      (p||e).click(); return true;
                    })(%s)""" % __import__("json").dumps(str(advertiser_id)), timeout=8)
            except Exception:
                clicked = False
            if not clicked:
                return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                        "plan_unavailable": True, "issue_code": "C_NO_PERMISSION",
                        "message": f"选择广告户 {advertiser_id} 失败"}
            time.sleep(4)
            try:
                tab.get(url, timeout=60)
            except Exception:
                pass
            time.sleep(QC_PAGE_SETTLE)
        # 0.5) 进页子账号校验（防串户）：确认页面当前就是目标 advertiser_id 的户。
        #      不一致时按 advertiser_id 切换并二次校验；两次仍不一致直接失败，
        #      绝不带着错误的子账号继续上传。
        _chk = _ensure_target_advertiser(tab, str(advertiser_id), url)
        _adv_note = str(_chk.get("note") or "")
        if not _chk.get("ok"):
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": str(_chk.get("message") or "进页子账号校验失败")}
        _dismiss_blocking_popups(tab)
        if _auth_expired_skip_hit(tab):
            return _auth_expired_result(plan_id, vid_id)
        # 1) 搜索计划ID（等待页面加载，最多 25 秒）
        inp = None
        end = time.time() + 25
        while time.time() < end:
            try:
                inp = tab.ele('xpath://input[contains(@placeholder,"输入计划名称/ID")]', timeout=3)
            except Exception:
                inp = None
            if inp:
                break
            time.sleep(1)
        if not inp:
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": "未找到计划搜索框（页面可能未加载或被弹窗遮挡）"}
        inp.input(str(plan_id), clear=True)
        time.sleep(0.4)
        from DrissionPage.common import Keys
        inp.input(Keys.ENTER)
        time.sleep(5)
        # 计划状态必须可投放；已暂停的计划平台会清空上传文件，不能当成功。
        row_js = """
return (function(pid){
  var rows=document.querySelectorAll('.ovui-table__row,tr');
  for(var i=0;i<rows.length;i++){
    var t=(rows[i].innerText||'').replace(/\\s+/g,' ').trim();
    if(t.indexOf(pid)>=0) return t.slice(0,500);
  }
  return '';
})(%s)
""" % __import__("json").dumps(str(plan_id))
        try:
            row_text = tab.run_js(row_js, timeout=8) or ""
        except Exception:
            row_text = ""
        _skip_kind = _plan_skip_kind(row_text)
        if _skip_kind:
            # 计划已暂停/已删除/已停止全域投放：按正常跳过处理，不计入失败
            return {"status": "skipped_already_present", "ad_id": str(plan_id),
                    "video_id": vid_id, "material_id": None,
                    "message": f"计划 {plan_id} {_skip_kind}，已跳过（不计入失败）"}
        # 2) 打开计划行的「素材」
        if not _click_plan_material(tab, plan_id):
            if not _plan_row_exists(tab, str(plan_id)):
                return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                        "plan_unavailable": True, "issue_code": "C_PLAN_NOT_FOUND",
                        "message": f"搜索不到计划 {plan_id} 的结果行（计划可能已删除或无权限），无法进入素材列表"}
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": f"找到计划 {plan_id} 但未找到/点不开『素材』入口（页面结构变化），无法进入素材列表"}
        time.sleep(4)
        if _auth_expired_popup(tab):
            return _auth_expired_result(plan_id, vid_id)
        before_ids = _material_ids(tab)
        try:
            _bb = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
            _m = re.search(r"共(\d+)个视频", _bb)
            before_count = int(_m.group(1)) if _m else 0
            # 需求：计划素材列表里已存在同名视频也必须继续真实上传，不做预跳过
        except Exception:
            before_count = 0
        # 3) 添加视频 → 上传视频（真实鼠标点击 + 自动重试/重开抽屉）
        if not _open_upload_tab(tab, str(plan_id), timeout=22):
            if _auth_expired_skip_hit(tab):
                return _auth_expired_result(plan_id, vid_id)
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": "未能进入『上传视频』上传页（未点中上传视频页签或添加视频抽屉未打开；已自动重试）"}
        if _auth_expired_skip_hit(tab):
            return _auth_expired_result(plan_id, vid_id)
        time.sleep(2)
        # 4) 先启用文件选择拦截并设置文件，再真实点击“点击上传”；
        #    以文件选择器是否真的被注入为准，点不中就换方式重试。
        clicked_upload, click_err = _click_upload_entry(tab, [str(path)])
        if not clicked_upload:
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": f"点击上传失败：{click_err or '点击未触发上传'}"}
        # 5) 等待文件出现在列表并完成自动勾选（已选择 1/487）
        #    平台会对不合规素材直接拒绝（例如「素材尺寸（宽度）不符合规范」）：
        #    罗盘下载的是 540×960 转码版，千川要求竖版 ≥720×1280，必须显式区分，
        #    否则会被误报成“未出现/未勾选”。
        #    平台提示「上传失败（获取素材信息失败），请重新上传」：先重新上传一次；
        #    仍是同样错误则直接点抽屉「确定」继续（随后弹出的确认弹窗再点一次「确定」）。
        seen = False
        reject_msg = ""
        material_info_fail = False
        material_retried = False
        while True:
            end = time.time() + UPLOAD_WAIT
            while time.time() < end:
                try:
                    body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                except Exception:
                    body = ""
                if _body_auth_expired(body):
                    _auth_expired_popup(tab)
                    return _auth_expired_result(plan_id, vid_id)
                if _body_material_info_failed(body):
                    material_info_fail = True
                    break
                if name in body and ("已选择 1/" in body or "上传成功" in body):
                    seen = True
                    break
                # 只匹配错误文案本身；抽屉里的静态说明含“分辨率/素材尺寸”，不能作为判据
                for kw in ("不符合规范", "不符合要求", "请检查后重新上传"):
                    if kw in body:
                        reject_msg = kw
                        break
                if reject_msg:
                    break
                time.sleep(2)
            if material_info_fail and not material_retried:
                material_retried = True
                _LOG.warning(
                    "[单条上传] 平台提示获取素材信息失败，重新上传 task=%s adv=%s ad=%s file=%s",
                    task_id, advertiser_id, plan_id, name)
                re_ok, re_err = _click_upload_entry(tab, [str(path)])
                if re_ok:
                    material_info_fail = False
                    reject_msg = ""
                    continue
                _LOG.warning("[单条上传] 重新上传触发失败：%s", re_err or "未知错误")
            break
        if reject_msg:
            return {"status": "rejected_spec", "ad_id": str(plan_id),
                    "video_id": vid_id, "material_id": None,
                    "message": f"平台拒绝该素材（{reject_msg}）：{name}，需改用符合千川规格的原片"}
        if material_info_fail:
            _LOG.warning(
                "[单条上传] 重试仍获取素材信息失败，按【确定】继续 task=%s adv=%s ad=%s file=%s",
                task_id, advertiser_id, plan_id, name)
        if not seen and not material_info_fail:
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": "上传后文件未出现在文件列表或未完成勾选"}
        # 平台通常会自动勾选，但新版页面可能停在「已选择 0/N」；
        # 仅当确实为 0 时按文件名补勾一次，避免把已自动选中的取消。
        time.sleep(1)
        try:
            _sel_body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
            _m_sel = re.search(r"已选择\s*(\d+)\s*/", _sel_body)
            if _m_sel and int(_m_sel.group(1)) <= 0:
                tab.run_js(_BATCH_SELECT_JS % json.dumps([name], ensure_ascii=False), timeout=8)
                time.sleep(1.5)
                _LOG.info("上传后平台未自动勾选，已按文件名补勾选 %s", name)
        except Exception:  # noqa: BLE001
            pass
        # 点击上传抽屉底部「确定」（只取 .oc-create-material-submit-bar-btn-group 里的按钮）
        confirm_btn = None
        _confirm_deadline = time.time() + 8.0
        while time.time() < _confirm_deadline and confirm_btn is None:
            for b in tab.eles('css:.oc-create-material-submit-bar-btn-group button'):
                try:
                    if (b.text or '').strip() == '确定' and b.states.is_enabled:
                        confirm_btn = b
                        break
                except Exception:
                    pass
            if confirm_btn is None:
                time.sleep(1.0)
        if not confirm_btn:
            return {"status": "failed", "ad_id": str(plan_id), "video_id": vid_id,
                    "material_id": None,
                    "message": ("上传失败（获取素材信息失败）：已重新上传仍失败，"
                                "且『确定』按钮不可用（可能文件未勾选），等待重试")
                    if material_info_fail else
                    "『确定』按钮不可用（可能文件未勾选）"}
        try:
            confirm_btn.click()
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                    "message": f"点击确定失败：{str(e).splitlines()[0][:160]}"}
        # 第二次确认弹窗：“确认添加并开始投放…吗？”
        # 只点弹窗内部的「确定」，并以弹窗文案消失作为关闭判据（见 _confirm_add_modal）。
        if not _confirm_add_modal(tab):
            return {"status": "failed", "ad_id": str(plan_id), "video_id": vid_id,
                    "material_id": None,
                    "message": "『确认添加并开始投放』弹窗未关闭（确定未点中）"}
        # 6) 确认弹窗已关闭 = 平台已受理本次添加：立即写回结果并继续下一个回传，
        #    不再同步阻塞等待 12s toast + VERIFY_WAIT(60s) 素材列表复核（这段复核很容易
        #    错过 2 秒 toast 后空等一分钟，拖慢整个并发队列）。
        #    仅「获取素材信息失败」重试仍失败的特殊路径保留核对，避免误记成功。
        new_ids: set[str] = set()
        after_count = before_count
        success_toast = False
        last_body = ""
        material_id = ""
        name_seen = False
        if material_info_fail:
            end = time.time() + VERIFY_WAIT
            _toast_end = time.time() + 12.0
            while time.time() < _toast_end:
                try:
                    _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                    last_body = _ab
                    _m2 = re.search(r"共(\d+)个视频", _ab)
                    if _m2:
                        after_count = int(_m2.group(1))
                    if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                        success_toast = True
                        break
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.5)
            if not success_toast:
                while time.time() < end:
                    time.sleep(0.8)
                    new_ids = _material_ids(tab) - before_ids
                    try:
                        _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                        last_body = _ab
                        _m2 = re.search(r"共(\d+)个视频", _ab)
                        if _m2:
                            after_count = int(_m2.group(1))
                        if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                            success_toast = True
                    except Exception:  # noqa: BLE001
                        pass
                    if new_ids or after_count > before_count or success_toast:
                        break
            material_id = sorted(new_ids)[-1] if new_ids else ""
            if not new_ids and after_count <= before_count and not success_toast:
                try:
                    if _click_plan_material(tab, plan_id):
                        time.sleep(4)
                        _rb = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                        last_body = _rb
                        _m3 = re.search(r"共(\d+)个视频", _rb)
                        if _m3:
                            after_count = int(_m3.group(1))
                        name_seen = bool(name in _rb or vid_id in _rb)
                except Exception:  # noqa: BLE001
                    pass
            if not new_ids and after_count <= before_count and not name_seen:
                try:
                    from app import config
                    dbg = config.DATA_DIR / f"upload_debug_{plan_id}_{int(time.time())}.txt"
                    dbg.write_text(
                        json.dumps({"url": str(getattr(tab, "url", "")), "plan": plan_id,
                                    "advertiser": advertiser_id, "file": name,
                                    "before_count": before_count, "after_count": after_count,
                                    "body": last_body[-6000:]}, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:  # noqa: BLE001
                    pass
                return {"status": "failed", "ad_id": str(plan_id), "video_id": vid_id,
                        "material_id": None,
                        "message": ("上传失败（获取素材信息失败）：已重新上传仍失败，已点【确定】并确认，"
                                    "素材未出现在计划素材列表，等待重试")}
        else:
            # 仅用极短时间抓即时成功信号（toast/素材总数），抓不到也按已受理直接成功返回
            _quick_end = time.time() + 1.0
            while time.time() < _quick_end:
                try:
                    _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                    last_body = _ab
                    _m2 = re.search(r"共(\d+)个视频", _ab)
                    if _m2:
                        after_count = int(_m2.group(1))
                    if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                        success_toast = True
                        break
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.25)
            try:
                new_ids = _material_ids(tab) - before_ids
            except Exception:  # noqa: BLE001
                new_ids = set()
            material_id = sorted(new_ids)[-1] if new_ids else ""
        if new_ids or after_count > before_count:
            msg = f"已添加到计划素材：{name}（素材ID {material_id or '未读取到'}，总数 {before_count}→{after_count}）"
        elif name_seen:
            msg = f"计划素材已包含该视频：{name}（平台去重未重复新增，总数 {after_count}，视为已存在）"
        elif success_toast:
            msg = f"页面提示上传成功：{name}（已确认添加）"
        else:
            msg = f"已确认提交添加素材：{name}（平台已受理，继续下一条）"
        if _upscaled_note:
            msg += _upscaled_note
        if _adv_note:
            msg += f"（{_adv_note}）"
        return {"status": "uploaded", "ad_id": str(plan_id),
                "video_id": vid_id, "material_id": material_id,
                "message": msg}
    except Exception as e:  # noqa: BLE001
        return {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                "message": f"计划素材上传异常：{str(e).splitlines()[0][:200]}"}


# 批量上传时若平台只自动勾选了部分文件，按文件名所在行补勾复选框（不取消已勾选）。
_BATCH_SELECT_JS = """
return (function(names){
  var clicked=0;
  var all=Array.from(document.querySelectorAll('*'));
  for(var k=0;k<names.length;k++){
    var nm=names[k];
    var el=null;
    for(var j=0;j<all.length;j++){
      var e=all[j];
      if(e.children.length===0 && (e.textContent||'').indexOf(nm)>=0){ el=e; break; }
    }
    if(!el) continue;
    var row=el;
    for(var i=0;i<10 && row;i++){
      if(row.querySelector && row.querySelector('.ovui-checkbox,input[type=checkbox]')) break;
      row=row.parentElement;
    }
    if(!row) continue;
    var cb=row.querySelector('.ovui-checkbox')||row.querySelector('input[type=checkbox]');
    if(!cb) continue;
    var inp=cb.querySelector('input[type=checkbox]')||cb;
    var checked=(cb.className||'').indexOf('checked')>=0 || (inp.checked===true);
    if(!checked){ cb.click(); clicked += 1; }
  }
  return clicked;
})(%s)
"""

# 读取上传列表中每一条「不符合规范/码率不符合」的素材行文本（含文件名，便于只标记真正被拒的文件）
_BATCH_REJECT_ROWS_JS = """
return (function(){
  var kws=['不符合规范','不符合要求','请检查后重新上传','码率不符合','时长不符合','分辨率不符合'];
  var out=[];
  var all=Array.from(document.querySelectorAll('*'));
  for(var i=0;i<all.length;i++){
    var e=all[i];
    if(e.children.length!==0) continue;
    var t=(e.textContent||'').trim();
    if(!t) continue;
    var hit=false;
    for(var k=0;k<kws.length;k++){ if(t.indexOf(kws[k])>=0){hit=true;break;} }
    if(!hit) continue;
    var row=e;
    var best=e;
    for(var j=0;j<9 && row;j++){
      var rt=(row.innerText||'');
      var cnt=(rt.match(/\\.mp4/g)||[]).length;
      if(cnt>=1){
        best=row;
        if(cnt===1) break;
      }
      row=row.parentElement;
    }
    var txt=((best&&best.innerText)||t).replace(/\\s+/g,' ');
    if(txt && out.indexOf(txt)<0) out.push(txt.slice(0,400));
  }
  return out;
})()
"""


def _batch_reject_rows(tab) -> list:
    """返回当前上传列表里被平台判定不符合规范的行文本列表。"""
    try:
        rows = tab.run_js(_BATCH_REJECT_ROWS_JS, timeout=8) or []
    except Exception:  # noqa: BLE001
        rows = []
    return [str(x) for x in rows if str(x).strip()]


def upload_plan_batch(session, advertiser_id: str, plan_id: str, video_paths,
                      tab=None, task_id: str = "") -> list:
    """一次打开上传抽屉，把同一计划下多个视频批量提交（减少反复跳转/开关抽屉）。

    返回与 video_paths 等长、同顺序的结果列表；每个元素结构同 upload_plan_video。
    本地预处理（放大/比例/时长裁剪）逐个执行；平台上传与确认只走一次。
    """
    paths = [Path(p) for p in (video_paths or [])]
    n = len(paths)
    if n == 0:
        return []
    # 平台「添加视频」一次最多同时选 10 个文件，超过会被弹窗截断只传前 10 个；
    # 这里拆成 ≤10 个一组依次上传，结果按原顺序合并。
    if n > MAX_FILES_PER_BATCH:
        _LOG.info("[批量上传分批] task=%s adv=%s ad=%s total=%d chunk_size=%d",
                  task_id, advertiser_id, plan_id, n, MAX_FILES_PER_BATCH)
        merged: list = []
        for start in range(0, n, MAX_FILES_PER_BATCH):
            chunk = paths[start:start + MAX_FILES_PER_BATCH]
            merged.extend(upload_plan_batch(
                session, advertiser_id, plan_id, [str(x) for x in chunk],
                tab=tab, task_id=task_id))
        return merged
    _LOG.info("[批量上传开始] task=%s adv=%s ad=%s files=%d names=%s",
              task_id, advertiser_id, plan_id, n,
              ",".join(p.name for p in paths)[:500])
    out: list = [None] * n
    adv_note = ""

    def _err_rest(status: str, msg: str) -> list:
        _LOG.warning("[批量上传失败] task=%s adv=%s ad=%s files=%d status=%s msg=%s",
                     task_id, advertiser_id, plan_id, n, status, msg[:500])
        # 计划不可用类失败带上明确标记/分类：调用方据此整计划一次判定并冻结 C 类
        extra: dict = {}
        if "已暂停" in msg or "已删除" in msg or "请先启用计划" in msg:
            extra = {"plan_unavailable": True, "issue_code": "C_PLAN_UNAVAILABLE"}
        elif "搜索不到计划" in msg or "结果行" in msg:
            extra = {"plan_unavailable": True, "issue_code": "C_PLAN_NOT_FOUND"}
        elif "无权限" in msg or "选择广告户" in msg:
            extra = {"plan_unavailable": True, "issue_code": "C_NO_PERMISSION"}
        for i in range(n):
            if out[i] is None:
                out[i] = {"status": status, "ad_id": str(plan_id),
                          "video_id": paths[i].stem, "material_id": None, "message": msg,
                          **extra}
        return out

    prepared = []  # (idx, 真实上传路径, 原始video_id, 处理说明)
    for i, p in enumerate(paths):
        if not p.exists():
            _LOG.warning("[批量上传预处理] task=%s adv=%s ad=%s file=%s status=failed err=本地视频不存在",
                         task_id, advertiser_id, plan_id, p.name)
            out[i] = {"status": "failed", "ad_id": str(plan_id), "video_id": None,
                      "material_id": None, "message": f"本地视频不存在：{p}"}
            continue
        up, note, err = _prepare_upload_source(p, task_id=task_id)
        if up is None:
            _LOG.warning("[批量上传预处理] task=%s adv=%s ad=%s file=%s status=rejected_spec err=%s",
                         task_id, advertiser_id, plan_id, p.name, err)
            out[i] = {"status": "rejected_spec", "ad_id": str(plan_id),
                      "video_id": p.stem, "material_id": None,
                      "message": f"本地预处理失败，未上传：{err}"}
            continue
        prepared.append((i, Path(up), p.stem, note))
    if not prepared:
        return out

    if tab is None:
        try:
            tab = session.tab
        except Exception as e:  # noqa: BLE001
            return _err_rest("failed", f"无法取得目标 profile 的工作标签：{str(e)[:160]}")
    if tab is None:
        return _err_rest("failed", "目标 profile 没有可用工作标签（未创建/CDP 上下文异常）")
    _clear_auth_expired(tab)  # 新一次上传：清掉上一次的授权失效跳过标记

    url = QC_UNI_PROM.format(aavid=advertiser_id)
    try:
        try:
            for _nav_try in (1, 2):
                try:
                    tab.get(url, timeout=60)
                except Exception:
                    pass
                try:
                    tab.set.activate()
                except Exception:
                    pass
                time.sleep(QC_PAGE_SETTLE)
                cur_url = str(getattr(tab, "url", "") or "")
                if "qianchuan.jinritemai.com" in cur_url:
                    break
                time.sleep(1.5)
            cur_url = str(getattr(tab, "url", "") or "")
        except Exception as e:  # noqa: BLE001
            _detail = (str(e).splitlines()[0][:140] if str(e).strip()
                       else "专用 Chrome 会话不可用或页面未响应")
            return _err_rest("failed", f"打开 uni-prom 失败（{type(e).__name__}）：{_detail}")
        if "/login" in cur_url:
            return _err_rest("failed", "目标 profile 的千川页面跳转到登录页，请先登录千川")
        # 页面出现「以下全域投放授权已失效，相关全域投放不可用」弹窗：按正常结束跳过该计划上传
        if _auth_expired_popup(tab):
            return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)

        # 选择账户页兜底（按真实 advertiser_id）
        _dismiss_blocking_popups(tab)
        try:
            _body0 = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
        except Exception:
            _body0 = ""
        if "选择账户" in _body0 or "选择广告账户" in _body0:
            if str(advertiser_id) not in _body0:
                return _err_rest("failed", f"当前账号未登录/无权限访问广告户 {advertiser_id}（页面选择账户中未找到该ID）")
            try:
                clicked = tab.run_js(
                    """return (function(aid){
                      var all=Array.from(document.querySelectorAll('*'));
                      var leaves=all.filter(e=>e.children.length===0 && (e.textContent||'').indexOf(aid)>=0);
                      var e=leaves[0];
                      if(!e) return false;
                      var p=e; for(var i=0;i<6 && p;i++){ if(p.tagName==='A'||p.tagName==='BUTTON'||p.getAttribute('role')==='button'){break;} p=p.parentElement; }
                      (p||e).click(); return true;
                    })(%s)""" % json.dumps(str(advertiser_id)), timeout=8)
            except Exception:
                clicked = False
            if not clicked:
                return _err_rest("failed", f"选择广告户 {advertiser_id} 失败")
            time.sleep(4)
            try:
                tab.get(url, timeout=60)
            except Exception:
                pass
            time.sleep(QC_PAGE_SETTLE)

        _chk = _ensure_target_advertiser(tab, str(advertiser_id), url)
        adv_note = str(_chk.get("note") or "")
        if not _chk.get("ok"):
            return _err_rest("failed", str(_chk.get("message") or "进页子账号校验失败"))
        _dismiss_blocking_popups(tab)
        if _auth_expired_skip_hit(tab):
            return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)

        # 搜索计划
        inp = None
        end = time.time() + 25
        while time.time() < end:
            try:
                inp = tab.ele('xpath://input[contains(@placeholder,"输入计划名称/ID")]', timeout=3)
            except Exception:
                inp = None
            if inp:
                break
            time.sleep(1)
        if not inp:
            return _err_rest("failed", "未找到计划搜索框（页面可能未加载或被弹窗遮挡）")
        inp.input(str(plan_id), clear=True)
        time.sleep(0.4)
        from DrissionPage.common import Keys
        inp.input(Keys.ENTER)
        time.sleep(5)
        row_js = """
return (function(pid){
  var rows=document.querySelectorAll('.ovui-table__row,tr');
  for(var i=0;i<rows.length;i++){
    var t=(rows[i].innerText||'').replace(/\\s+/g,' ').trim();
    if(t.indexOf(pid)>=0) return t.slice(0,500);
  }
  return '';
})(%s)
""" % json.dumps(str(plan_id))
        try:
            row_text = tab.run_js(row_js, timeout=8) or ""
        except Exception:
            row_text = ""
        _skip_kind = _plan_skip_kind(row_text)
        if _skip_kind:
            # 计划已暂停/已删除/已停止全域投放：按正常跳过处理，不计入失败
            return _err_rest("skipped_already_present",
                             f"计划 {plan_id} {_skip_kind}，已跳过（不计入失败）")

        if not _click_plan_material(tab, plan_id):
            if not _plan_row_exists(tab, str(plan_id)):
                return _err_rest("failed", f"搜索不到计划 {plan_id} 的结果行（计划可能已删除或无权限），无法进入素材列表")
            return _err_rest("failed", f"找到计划 {plan_id} 但未找到/点不开『素材』入口（页面结构变化），无法进入素材列表")
        time.sleep(4)
        if _auth_expired_popup(tab):
            return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)
        before_ids = _material_ids(tab)
        try:
            _bb = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
            _m = re.search(r"共(\d+)个视频", _bb)
            before_count = int(_m.group(1)) if _m else 0
        except Exception:
            _bb, before_count = "", 0
        # 需求：计划素材列表里已存在同名视频也必须继续真实上传，不做预跳过
        to_upload = list(prepared)
        if not to_upload:
            return out

        # 打开添加视频 → 上传视频
        add_btn = None
        for b in tab.eles('tag:button'):
            try:
                if (b.text or '').strip() == '添加视频':
                    add_btn = b
                    break
            except Exception:
                pass
        if not add_btn:
            if not _click_text_real(tab, "添加视频"):
                return _err_rest("failed", "未找到『添加视频』按钮")
        else:
            try:
                add_btn.click()
            except Exception:  # noqa: BLE001
                if not _click_text_real(tab, "添加视频"):
                    return _err_rest("failed", "点击添加视频失败")
        if not _open_upload_tab(tab, str(plan_id), timeout=22):
            if _auth_expired_skip_hit(tab):
                return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)
            return _err_rest("failed", "未能进入『上传视频』上传页（未点中上传视频页签或添加视频抽屉未打开；已自动重试）")
        if _auth_expired_skip_hit(tab):
            return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)
        time.sleep(2)

        # 一次性把多个文件交给文件选择器，再点一次「点击上传」；以选择器是否被触发为准
        clicked_upload, click_err = _click_upload_entry(
            tab, [str(p) for _, p, _, _ in to_upload])
        if not clicked_upload:
            _LOG.warning("[批量上传点击失败] task=%s adv=%s ad=%s files=%s err=%s",
                         task_id, advertiser_id, plan_id,
                         ",".join(p.name for _, p, _, _ in to_upload)[:300],
                         click_err or "点击未触发上传")
            return _err_rest("failed", f"点击上传失败：{click_err or '点击未触发上传'}")

        names = [p.name for _, p, _, _ in to_upload]
        vids = [vid for _, _, vid, _ in to_upload]
        need = len(to_upload)
        # 按文件数放宽等待时间，避免大文件批量上传还在进行时被误判失败
        wait_secs = max(UPLOAD_WAIT, UPLOAD_WAIT_PER_FILE * need)
        seen = False
        reject_msg = ""
        reject_rows: list = []
        last_body = ""
        material_fail_names: set = set()
        material_fail_final = False
        material_retried = False
        _LOG.info("[批量上传等待] task=%s adv=%s ad=%s need=%d wait=%.0fs names=%s",
                  task_id, advertiser_id, plan_id, need, wait_secs,
                  ",".join(names)[:400])
        while True:
            end = time.time() + wait_secs
            material_hit = False
            seen = False
            reject_msg = ""
            while time.time() < end:
                try:
                    body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                    last_body = body
                except Exception:
                    body = ""
                if _body_auth_expired(body):
                    _auth_expired_popup(tab)
                    return _err_rest("skipped_already_present", _AUTH_EXPIRED_SKIP_MSG)
                if _body_material_info_failed(body):
                    material_hit = True
                    hit_names = _batch_material_fail_names(tab, names)
                    material_fail_names = hit_names or set(names)
                    break
                if "最多同时可选" in body:
                    # 平台一次最多同时选 10 个文件：点取消关闭提示并明确报错，避免空等超时
                    try:
                        for b in tab.eles('tag:button'):
                            if (b.text or "").strip() in ("取消", "我知道了"):
                                b.click()
                                break
                    except Exception:  # noqa: BLE001
                        pass
                    return _err_rest(
                        "failed",
                        "平台提示一次最多同时选 10 个文件，当前批次超出限制，请关闭提示后点「补跑回传」重试")
                all_listed = all((nm in body or vid in body) for nm, vid in zip(names, vids))
                if all_listed:
                    sel = 0
                    msel = re.search(r"已选择\s*(\d+)\s*/", body)
                    if msel:
                        sel = int(msel.group(1))
                    if sel < need:
                        try:
                            tab.run_js(_BATCH_SELECT_JS % json.dumps(names, ensure_ascii=False), timeout=8)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        try:
                            body = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                        except Exception:
                            pass
                        msel = re.search(r"已选择\s*(\d+)\s*/", body)
                        sel = int(msel.group(1)) if msel else sel
                    if sel >= need or "上传成功" in body or (need == 1 and "已选择 1/" in body):
                        seen = True
                        break
                    for kw in ("不符合规范", "不符合要求", "请检查后重新上传"):
                        if kw in body:
                            reject_msg = kw
                            break
                    if reject_msg:
                        break
                for kw in ("不符合规范", "不符合要求", "请检查后重新上传"):
                    if kw in body:
                        reject_msg = kw
                        break
                if reject_msg:
                    break
                time.sleep(2)
            if material_hit and not material_retried:
                material_retried = True
                retry_paths = [str(p) for _, p, vid, _ in to_upload
                               if p.name in material_fail_names or vid in material_fail_names]
                if not retry_paths:
                    retry_paths = [str(p) for _, p, _, _ in to_upload]
                _LOG.warning(
                    "[批量上传] 平台提示获取素材信息失败，重新上传 task=%s adv=%s ad=%s "
                    "failed=%s all=%s",
                    task_id, advertiser_id, plan_id,
                    ",".join(sorted(material_fail_names))[:300], ",".join(names)[:400])
                re_ok, re_err = _click_upload_entry(tab, retry_paths)
                if re_ok:
                    material_fail_names = set()
                    reject_rows = []
                    continue
                _LOG.warning("[批量上传] 重新上传触发失败：%s", re_err or "未知错误")
            if material_hit:
                material_fail_final = True
                _LOG.warning(
                    "[批量上传] 重试仍获取素材信息失败，按【确定】继续 task=%s adv=%s ad=%s failed=%s",
                    task_id, advertiser_id, plan_id,
                    ",".join(sorted(material_fail_names))[:300])
            break
        if reject_msg:
            # 只标记真正被平台拒绝的文件；同批其它文件重新走上传，不能整批判死
            reject_rows = _batch_reject_rows(tab)
            rejected_set = {
                idx for idx, p, vid, note in to_upload
                if any((p.name in row or vid in row) for row in reject_rows)
            }
            if not rejected_set and need == 1:
                rejected_set = {to_upload[0][0]}
            _LOG.warning(
                "[批量上传平台拒收] task=%s adv=%s ad=%s keyword=%s "
                "reject_rows=%s rejected_files=%s all_files=%s",
                task_id, advertiser_id, plan_id, reject_msg,
                json.dumps(reject_rows[:4], ensure_ascii=False)[:800],
                ",".join(p.name for idx, p, vid, note in to_upload if idx in rejected_set)[:400],
                ",".join(names)[:400],
            )
            if rejected_set:
                for idx, p, vid, note in to_upload:
                    if idx in rejected_set:
                        row_msg = next(
                            (r for r in reject_rows if p.name in r or vid in r), "")
                        out[idx] = {"status": "rejected_spec", "ad_id": str(plan_id),
                                    "video_id": vid, "material_id": None,
                                    "message": (f"平台拒绝素材（{reject_msg}）：{p.name}"
                                                + (f"；{row_msg[:160]}" if row_msg else ""))}
                remain = [(idx, p) for idx, p, vid, note in to_upload
                          if idx not in rejected_set]
                if remain:
                    _LOG.info(
                        "[批量上传拒收后重试其它文件] task=%s adv=%s ad=%s remain=%s",
                        task_id, advertiser_id, plan_id,
                        ",".join(p.name for _, p in remain)[:400],
                    )
                    rr = upload_plan_batch(
                        session, advertiser_id, plan_id,
                        [str(p) for _, p in remain], tab=tab, task_id=task_id)
                    for (_idx, _p), _r in zip(remain, rr or []):
                        out[_idx] = _r
                return out
            # 页面只给报错文案、定位不到具体文件：逐个上传隔离坏文件，避免整批失败
            _LOG.warning(
                "[批量上传拒收无法定位文件] task=%s adv=%s ad=%s 改为逐个上传隔离 files=%s",
                task_id, advertiser_id, plan_id, ",".join(names)[:400],
            )
            for idx, p, vid, note in to_upload:
                if out[idx] is not None:
                    continue
                rr = upload_plan_batch(
                    session, advertiser_id, plan_id, [str(p)], tab=tab, task_id=task_id)
                out[idx] = (rr[0] if rr else {
                    "status": "failed", "ad_id": str(plan_id), "video_id": vid,
                    "material_id": None, "message": f"平台拒绝素材（{reject_msg}）：{p.name}"})
            return out
        if not seen and not material_fail_final:
            _LOG.warning(
                "[批量上传等待超时/未完成勾选] task=%s adv=%s ad=%s need=%d wait=%.0fs "
                "last_body=%s",
                task_id, advertiser_id, plan_id, need, wait_secs,
                last_body[:600].replace("\n", " | "),
            )
            return _err_rest("failed", "批量上传后文件未全部出现在列表或未完成勾选")

        time.sleep(1)
        confirm_btn = None
        for b in tab.eles('css:.oc-create-material-submit-bar-btn-group button'):
            try:
                if (b.text or '').strip() == '确定' and b.states.is_enabled:
                    confirm_btn = b
            except Exception:
                pass
        if not confirm_btn:
            if material_fail_final:
                return _err_rest(
                    "failed",
                    "上传失败（获取素材信息失败）：已重新上传仍失败，且『确定』按钮不可用，等待重试")
            return _err_rest("failed", "『确定』按钮不可用（可能文件未勾选）")
        try:
            confirm_btn.click()
        except Exception as e:  # noqa: BLE001
            return _err_rest("failed", f"点击确定失败：{str(e).splitlines()[0][:160]}")
        if not _confirm_add_modal(tab):
            return _err_rest("failed", "『确认添加并开始投放』弹窗未关闭（确定未点中）")

        # 确认弹窗关闭 = 平台已受理：立即写回结果并继续下一个回传，不再同步阻塞
        # 等待 12s toast + VERIFY_WAIT(60s) 素材列表复核。
        # 仅「获取素材信息失败」重试仍失败的特殊路径保留核对，避免误记成功。
        new_ids: set = set()
        after_count = before_count
        success_toast = False
        last_body = ""
        name_seen = False
        material_body = ""
        missing_set: set = set()
        material_failed_idx: set = set()
        added = 0
        if material_fail_final:
            end = time.time() + VERIFY_WAIT
            _toast_end = time.time() + 12.0
            while time.time() < _toast_end:
                try:
                    _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                    last_body = _ab
                    m2 = re.search(r"共(\d+)个视频", _ab)
                    if m2:
                        after_count = int(m2.group(1))
                    if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                        success_toast = True
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            if not success_toast:
                while time.time() < end:
                    time.sleep(0.8)
                    new_ids = _material_ids(tab) - before_ids
                    try:
                        _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                        last_body = _ab
                        m2 = re.search(r"共(\d+)个视频", _ab)
                        if m2:
                            after_count = int(m2.group(1))
                        if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                            success_toast = True
                    except Exception:
                        pass
                    if new_ids or after_count > before_count or success_toast:
                        break
            if not new_ids and after_count <= before_count and not success_toast:
                try:
                    if _click_plan_material(tab, plan_id):
                        time.sleep(4)
                        _rb = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                        last_body = _rb
                        material_body = _rb
                        m3 = re.search(r"共(\d+)个视频", _rb)
                        if m3:
                            after_count = int(m3.group(1))
                        name_seen = all((nm in _rb or vid in _rb) for nm, vid in zip(names, vids))
                except Exception:
                    pass
            added_early = max(0, after_count - before_count)
            if 0 < added_early < need and not material_body:
                try:
                    if _click_plan_material(tab, plan_id):
                        time.sleep(4)
                        material_body = tab.run_js(
                            "return document.body?document.body.innerText:''", timeout=8) or ""
                        m4 = re.search(r"共(\d+)个视频", material_body)
                        if m4:
                            after_count = int(m4.group(1))
                except Exception:  # noqa: BLE001
                    material_body = ""
            if not material_body:
                try:
                    if _click_plan_material(tab, plan_id):
                        time.sleep(4)
                        material_body = tab.run_js(
                            "return document.body?document.body.innerText:''", timeout=8) or ""
                        m4 = re.search(r"共(\d+)个视频", material_body)
                        if m4:
                            after_count = int(m4.group(1))
                except Exception:  # noqa: BLE001
                    material_body = ""
            if not new_ids and after_count <= before_count and not success_toast and not name_seen:
                try:
                    from app import config
                    dbg = config.DATA_DIR / f"upload_debug_{plan_id}_{int(time.time())}.txt"
                    dbg.write_text(
                        json.dumps({"url": str(getattr(tab, "url", "")), "plan": plan_id,
                                    "advertiser": advertiser_id, "files": names,
                                    "before_count": before_count, "after_count": after_count,
                                    "body": last_body[-6000:]}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
                except Exception:
                    pass
                return _err_rest("failed", "点击确认后批量素材未出现在计划素材列表（已保存 upload_debug 快照）")
            for idx, p, vid, note in to_upload:
                if p.name not in material_fail_names and vid not in material_fail_names:
                    continue
                if material_body and (p.name in material_body or vid in material_body):
                    continue
                material_failed_idx.add(idx)
            if material_body and added_early < need:
                for idx, p, vid, note in to_upload:
                    if idx in material_failed_idx:
                        continue
                    if not (p.name in material_body or vid in material_body):
                        missing_set.add(idx)
        else:
            # 仅用极短时间抓即时成功信号（toast/素材总数），抓不到也按已受理直接成功返回
            _quick_end = time.time() + 1.0
            while time.time() < _quick_end:
                try:
                    _ab = tab.run_js("return document.body?document.body.innerText:''", timeout=8) or ""
                    last_body = _ab
                    m2 = re.search(r"共(\d+)个视频", _ab)
                    if m2:
                        after_count = int(m2.group(1))
                    if any(x in _ab for x in ("添加成功", "提交成功", "操作成功", "上传成功")):
                        success_toast = True
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            try:
                new_ids = _material_ids(tab) - before_ids
            except Exception:
                new_ids = set()

        material_id = sorted(new_ids)[-1] if new_ids else ""
        added = max(0, after_count - before_count)
        _LOG.info(
            "[批量上传结果汇总] task=%s adv=%s ad=%s need=%d before=%s after=%s added=%d "
            "new_ids=%d success_toast=%s name_seen=%s material_id=%s missing=%s material_failed=%s",
            task_id, advertiser_id, plan_id, need, before_count, after_count, added,
            len(new_ids), success_toast, name_seen, material_id,
            ",".join(p.name for idx, p, vid, note in to_upload if idx in missing_set)[:400],
            ",".join(p.name for idx, p, vid, note in to_upload if idx in material_failed_idx)[:400],
        )
        for idx, p, vid, note in to_upload:
            if idx in material_failed_idx:
                out[idx] = {
                    "status": "failed", "ad_id": str(plan_id), "video_id": vid,
                    "material_id": None,
                    "message": ("上传失败（获取素材信息失败）：已重新上传仍失败，"
                                "已点【确定】并确认，该视频未进入计划素材列表，等待重试"),
                }
                continue
            if idx in missing_set:
                out[idx] = {
                    "status": "failed", "ad_id": str(plan_id), "video_id": vid,
                    "material_id": None,
                    "message": (f"批量确认后计划素材列表未找到该视频：{p.name}"
                                f"（本次新增 {added}/{need}，可能被平台忽略/仍在处理），等待重试"),
                }
                continue
            if new_ids or added > 0:
                msg = (f"已批量添加到计划素材：{p.name}（共 {need} 个视频，素材ID "
                       f"{material_id or '未读取到'}，总数 {before_count}→{after_count}）")
            elif name_seen:
                msg = f"计划素材已包含该视频：{p.name}（平台去重未重复新增，总数 {after_count}，视为已存在）"
            elif success_toast:
                msg = f"页面提示批量上传成功：{p.name}（已确认添加）"
            else:
                msg = f"已确认提交添加素材：{p.name}（平台已受理，继续下一条）"
            if note:
                msg += note
            if adv_note:
                msg += f"（{adv_note}）"
            out[idx] = {"status": "uploaded", "ad_id": str(plan_id),
                        "video_id": vid, "material_id": material_id,
                        "message": msg}
        return out
    except Exception as e:  # noqa: BLE001
        _LOG.exception("[批量上传异常] task=%s adv=%s ad=%s files=%s err=%s",
                       task_id, advertiser_id, plan_id,
                       ",".join(p.name for p in paths)[:400], str(e)[:300])
        return _err_rest("failed", f"计划素材批量上传异常：{str(e).splitlines()[0][:200]}")

