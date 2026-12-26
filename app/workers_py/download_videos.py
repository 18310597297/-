"""罗盘视频下载 worker（Python + DrissionPage 版）。

对每个千川商品ID：
  1) 罗盘「短视频榜」按商品ID取关联视频（每条带 video_ref）
  2) 对选中的 video_ref 调 entity_by_ref {ref, access_type:1}
       —— 每换一个「不同」ref 扣 1 次日额度；同 ref 命中缓存不重复扣
       返回 { entity.video.play_url, entity.video.video_id, remaining_cnt }
  3) 用 play_url Range 下载落盘 <out_dir>/<pid>/<video_id>.mp4，校验 ftyp

并发：Python 版**串行**处理（同一个 page 不能并发 fetch）。

resolve 下载助手：优先用 app.browser.download 的 fetch_bytes / save_response_bytes
（该助手会携带 cookie 用 urllib/requests 下载，可跨域下载 douyinvod.com 绝对 URL）。
抖音 play_url 是跨域绝对地址，不能走 page 内 fetch（CORS + 大文件），故必须用该助手。
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

_LOG = logging.getLogger("juliang")

# 尝试导入下载助手；driver 尚未就绪时 import 失败不影响模块加载/语法检查。
try:
    from app.browser.download import fetch_bytes, save_response_bytes  # type: ignore
except Exception:  # noqa: BLE001
    fetch_bytes = None  # type: ignore
    save_response_bytes = None  # type: ignore


ENTITY_API = (
    "https://compass.jinritemai.com/compass_api/shop/common/market/entity_by_ref"
)

# 跨线程保护目标文件名分配：同一商品在多个子账号下会生成多个下载目标，
# 分片并行时可能同时写 <out_dir>/<商品ID>/ 目录，必须保证每个落盘路径唯一。
_DEST_LOCK = threading.Lock()
_RESERVED_DESTS: set[str] = set()

# 页面判定文案
_LOGIN_RE = ("扫码登录", "请登录", "登录已过期")
# 接口文本中的登录失效判定（榜单 st/msg、entity_by_ref 异常信息等）
_LOGIN_EXTRA = ("未登录", "登录失效", "登录状态", "not login", "no login", "session expired")


def _is_login_text(text) -> bool:
    """接口返回文本/异常信息是否提示登录失效。"""
    t = str(text or "")
    return any(w in t for w in _LOGIN_RE) or any(w in t for w in _LOGIN_EXTRA)


class NotLoggedIn(RuntimeError):
    """罗盘未登录；主流程遇到此异常应中止并上报。"""


def _d2c(s: str) -> str:
    """YYYY-MM-DD -> YYYY/MM/DD 00:00:00（同 .mjs d2c）。"""
    y, m, d = s.split("-")
    return f"{y}/{m}/{d} 00:00:00"


def _valid_remaining(v):
    """校验 remaining_cnt：真实非负整数原样使用（0 表示耗尽），9999 占位值按未知处理。"""
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    iv = int(v)
    if iv < 0 or iv >= 9999:
        return None
    return iv


def event_remaining(ev) -> Optional[int]:
    """从下载进度事件中取真实剩余额度（不合法/占位值返回 None）。"""
    if not isinstance(ev, dict):
        return None
    for key in ("remaining", "remaining_after"):
        rem = _valid_remaining(ev.get(key))
        if rem is not None:
            return rem
    return None


def _joinp(*parts: str) -> str:
    """正斜杠拼接路径（同 .mjs joinp）。落盘 file 字段与 .mjs 保持一致的斜杠风格。"""
    p = "/".join(str(x).replace("\\", "/") for x in parts)
    while "//" in p:
        p = p.replace("//", "/")
    return p


def date_type_for(begin: str, end: str) -> int:
    """罗盘 date_type：起止相同（单日）=1（近1天），否则=21（自定义区间）。

    空/非法输入按区间处理（21），避免把未知范围误判成单日。
    """
    b = str(begin or "").strip()
    e = str(end or "").strip()
    if b and e and b == e:
        return 1
    return 21


def remaining_targets(per_product: int, existing_counts) -> dict:
    """每商品目标剩余量 = max(0, per_product - existing)。

    - `per_product<=0`（不限）→ 返回 {}，表示不按商品限额。
    - `existing_counts` 为 {key: 已下载数}；缺失 key 视为 0。
      key 可以是商品ID，也可以是 target_key(advertiser_id, product_id)（子账号口径）。
    """
    try:
        target = int(per_product or 0)
    except (TypeError, ValueError):
        target = 0
    if target <= 0:
        return {}
    out: dict = {}
    for pid, cnt in (existing_counts or {}).items():
        key = str(pid or "")
        if not key:
            continue
        try:
            done = int(cnt or 0)
        except (TypeError, ValueError):
            done = 0
        out[key] = max(0, target - done)
    return out


def target_key(advertiser_id, product_id) -> str:
    """(子账号, 商品) 对的稳定字符串键（用于剩余量/计数映射，不用于文件名/目录）。"""
    return f"{str(advertiser_id or '')}|{str(product_id or '')}"


def item_key(item) -> str:
    """下载目标项的键：dict → (子账号, 商品) 对键；字符串 → 商品ID。"""
    if isinstance(item, dict):
        return target_key(item.get("advertiser_id"), item.get("product_id"))
    return str(item or "")


def normalize_targets(items) -> list[dict]:
    """把下载入参归一成 [{product_id, advertiser_id, advertiser_name, account}]。

    兼容两种入参（**不做商品级去重**：同一商品 N 个子账号 = N 条）：
      - 字符串商品ID（旧调用/内部按商品维度使用时）；
      - dict：[{"product_id": ..., "advertiser_id": ..., "advertiser_name": ...}]。
    """
    out: list[dict] = []
    for it in items or []:
        if isinstance(it, dict):
            pid = str(it.get("product_id") or "")
            if not pid:
                continue
            out.append({
                "product_id": pid,
                "advertiser_id": str(it.get("advertiser_id") or ""),
                "advertiser_name": str(it.get("advertiser_name") or ""),
                "account": str(it.get("account") or ""),
            })
        else:
            pid = str(it or "")
            if not pid:
                continue
            out.append({"product_id": pid, "advertiser_id": "",
                        "advertiser_name": "", "account": ""})
    return out



def map_download_status(downloaded: int = 0, target: int = 0, expected: int = 0,
                        quota_limited: bool = False, no_data: bool = False,
                        failed: bool = False) -> str:
    """把「已下载/目标/预期/中断原因」映射成下载闭环状态。

    判定顺序（plan D-005）：
      1) 目标（target>0，否则用平台 expected）已达成 → complete
      2) 无任何下载：no_data / failed / partial（目标>0 但异常未下载）
      3) 额度耗尽且未达标 → quota_limited
      4) 异常 → failed
      5) 下载数 < 目标 → partial（接口截断等非额度原因）
    """
    try:
        dl = max(0, int(downloaded or 0))
    except (TypeError, ValueError):
        dl = 0
    try:
        goal = int(target or 0)
    except (TypeError, ValueError):
        goal = 0
    if goal <= 0:
        try:
            goal = max(0, int(expected or 0))
        except (TypeError, ValueError):
            goal = 0
    if failed and dl <= 0:
        return "failed"
    if goal > 0 and dl >= goal:
        return "complete"
    if dl <= 0:
        if no_data:
            return "no_data"
        if failed:
            return "failed"
        if quota_limited and goal > 0:
            return "quota_limited"
        return "partial" if goal > 0 else "no_data"
    if quota_limited:
        return "quota_limited"
    if failed:
        return "failed"
    if goal <= 0:
        return "complete"
    return "partial"


def _normalize_to_mp4_inplace(path: str) -> tuple[bool, str]:
    """把非 MP4/非标准封装（如 CTYP 等）兼容转换为标准 MP4（就地替换 path）。

    先尝试 ffmpeg 无损重封装（-c copy），失败再转码为 H.264/AAC MP4。
    返回 (是否成功, 错误信息)；成功时文件仍是 path，且 [4:8]=='ftyp'。
    """
    p = Path(str(path or ""))
    if not p.exists() or p.stat().st_size <= 0:
        return False, "源文件不存在或为空"
    try:
        from app.workers_py.upload_plan import _ffmpeg_exe
        exe = _ffmpeg_exe()
    except Exception:  # noqa: BLE001
        exe = ""
    if not exe:
        return False, "未找到 ffmpeg（可设 JULIANG_FFMPEG，或安装 imageio-ffmpeg）"
    tmp = p.with_name(p.stem + ".conv.mp4")
    attempts = [
        # ① 重封装：仅改容器，不重编码，速度最快
        [exe, "-y", "-v", "error", "-i", str(p),
         "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
         "-movflags", "+faststart", str(tmp)],
        # ② 转码：封装兼容但编码/时间戳异常时兜底
        [exe, "-y", "-v", "error", "-i", str(p),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k",
         "-movflags", "+faststart", str(tmp)],
    ]
    last_err = ""
    for cmd in attempts:
        try:
            if tmp.exists():
                tmp.unlink()
            r = subprocess.run(cmd, capture_output=True, timeout=180)
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {str(e)[:120]}"
            continue
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            try:
                with open(tmp, "rb") as f:
                    head = f.read(12)
                if len(head) >= 8 and head[4:8] == b"ftyp":
                    os.replace(str(tmp), str(p))
                    return True, ""
                last_err = f"转换产物不是 MP4（magic={head[4:8]!r}）"
            except Exception as e:  # noqa: BLE001
                last_err = f"转换产物校验失败：{str(e)[:120]}"
        else:
            tail = (r.stderr or b"").decode("utf-8", "ignore")[-160:]
            last_err = f"ffmpeg rc={r.returncode} {tail}".strip()
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
    return False, last_err or "ffmpeg 未产出有效 MP4"


class _CorruptMediaError(RuntimeError):
    """落盘 MP4 完整性校验不通过（坏片/截断/无法解码）。"""


# 与回传异常分类保持一致的「坏片」关键词（命中即视为源视频文件不完整）
_CORRUPT_MEDIA_KEYWORDS = (
    "源视频文件不完整", "文件不完整", "无法解码", "视频文件损坏", "视频损坏", "源视频损坏",
)


def _is_corrupt_error(msg: str) -> bool:
    """异常信息是否属于源视频内容损坏/非 MP4 类（不做网络重试/换地址兜底）。"""
    t = str(msg or "")
    return any(w in t for w in _CORRUPT_MEDIA_KEYWORDS) or "非 MP4" in t or "非法的 MP4" in t


def validate_mp4_integrity(path: str) -> tuple[bool, str]:
    """校验落盘 MP4 是否完整可解码：标称时长（mvhd）对比实际可解码时长。

    - 文件不存在/非 ftyp 容器 → 不通过；
    - 有 ffmpeg 时实际解码到空输出，解析解码到的最远时间戳；解码失败或标称时长
      与实际可解码时长差距过大（截断下载/坏片）→ 不通过；
    - 无 ffmpeg 时退化为容器基础校验，避免误判正常文件。
    """
    p = Path(str(path or ""))
    try:
        if not p.exists() or p.stat().st_size <= 0:
            return False, "文件不存在或为空"
        with open(p, "rb") as f:
            head = f.read(12)
    except Exception as e:  # noqa: BLE001
        return False, f"读取失败：{str(e)[:80]}"
    if len(head) < 8 or head[4:8] != b"ftyp":
        return False, f"非 MP4 文件（magic={head[4:8]!r}）"
    nominal = 0.0
    exe = ""
    try:
        from app.workers_py import upload_plan as _up
        nominal = float(_up._mp4_duration(str(p)) or 0.0)
        exe = str(_up._ffmpeg_lookup() or "")
    except Exception:  # noqa: BLE001
        pass
    if not exe:
        return True, ""
    timeout = max(60, min(300, int(nominal * 2) + 30)) if nominal > 0 else 120
    try:
        r = subprocess.run(
            [exe, "-hide_banner", "-i", str(p), "-f", "null", "-"],
            capture_output=True, timeout=timeout)
        txt = (r.stderr or b"").decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        return False, f"解码校验失败：{type(e).__name__}: {str(e)[:100]}"
    times = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    decoded = max(((int(h) * 3600 + int(m) * 60 + float(s)) for h, m, s in times), default=0.0)
    if r.returncode != 0 or decoded <= 0:
        tail = (txt.strip().splitlines()[-1][:160] if txt.strip() else "")
        return False, f"无法解码：{tail or f'ffmpeg rc={r.returncode}'}"
    if nominal > 0 and (nominal - decoded) > max(1.0, nominal * 0.2):
        return False, f"源视频文件不完整：标称 {nominal:.1f}s，实际仅能解码 {decoded:.1f}s"
    return True, ""


def _persist_corrupt_source(task_id: str, pid: str, adv: str, adv_name: str,
                            vid: str, file_path: str, message: str) -> None:
    """坏片落盘失败后立即标记源视频不可用/冻结（不等回传预处理才暴露）。

    写入失败素材记录 + 冻结回传目标占位行（ad_id 为空）：异常清单立即出现该视频；
    冻结后后续重跑不会重复下载坏片，需人工「解除冻结并重试」或归档处理。
    """
    if not task_id or not pid or not vid:
        return
    msg = str(message or "源视频文件不完整")[:300]
    try:
        from app import storage
        try:
            storage.record_uploaded_material(
                task_id, pid, str(file_path or ""),
                name=os.path.basename(str(file_path or "")),
                video_id=str(vid), advertiser_id=str(adv or ""), status="failed",
                message=msg, ad_id="", target_kind="download_integrity", profile="",
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            storage.upsert_upload_targets([{
                "task_id": str(task_id), "product_id": str(pid),
                "advertiser_id": str(adv or ""), "advertiser_name": str(adv_name or ""),
                "ad_id": "", "video_id": str(vid), "file_path": str(file_path or ""),
                "status": "failed", "error": msg,
            }])
        except Exception:  # noqa: BLE001
            pass
        _LOG.warning(
            "[下载坏片冻结] task=%s pid=%s adv=%s video=%s file=%s msg=%s",
            task_id, pid, adv, vid, os.path.basename(str(file_path or "")), msg[:220],
        )
    except Exception:  # noqa: BLE001
        pass


def _aigc_from_douyin(session, video_id: str, dest: str, tab=None) -> int:
    """AIGC/无直链视频兜底：用 video_id 打开抖音视频页，抓 performance 里的音视频分轨合并 MP4。

    罗盘 entity_by_ref 对 AIGC 动态创意返回 play_url='aigc'，但同一视频在抖音页可播放：
    页面通过 MSE 拉取 douyinvod 的 media-video / media-audio 分轨，这里读取两条签名地址，
    分别下载后用 ffmpeg 合成标准 MP4（兼容预览与千川上传）。

    tab 传入时复用调用方的抖音标签页（下载任务级复用，结束由调用方关闭）；
    未传入时自行新建并在结束关闭。非 HEVC 且可无损合并时优先 `-c copy`，失败回退 H.264/AAC 转码。
    """
    vid = str(video_id or "").strip()
    if not vid:
        raise RuntimeError("缺少 video_id，无法从抖音兜底")
    own_tab = None
    tmp_tab = tab
    if tmp_tab is None:
        opener = getattr(session, "new_tab", None)
        if not callable(opener):
            opener = getattr(getattr(session, "page", None), "new_tab", None)
        if not callable(opener):
            raise RuntimeError("当前会话不支持打开抖音页面")
        tmp_tab = opener()
        own_tab = tmp_tab
    vtmp, atmp, mtmp = dest + ".v.mp4", dest + ".a.mp4", dest + ".merge.mp4"
    try:
        try:
            tmp_tab.get(f"https://www.douyin.com/video/{vid}", timeout=15)
        except Exception:
            pass  # 页面可能已发起请求但 JS 未完成，继续轮询 performance
        js = """
        return (function(){
          var arr = performance.getEntriesByType('resource').map(function(r){return r.name;});
          var urls = arr.filter(function(u){ return u.indexOf('media-video')>=0 || u.indexOf('media-audio')>=0; });
          var v = document.querySelector('video');
          var src = v ? (v.currentSrc || v.src || '') : '';
          var body = document.body ? (document.body.innerText || '').slice(0, 600) : '';
          return {urls: urls, src: src, body: body};
        })()
        """
        urls = []
        direct_src = ""
        # 缩短轮询间隔并尽早结束：视频轨+音频轨或直链一出现就停止等待
        started_wait = time.time()
        end = started_wait + 14
        login_wall_hits = 0
        kick_tries = 0
        while time.time() < end:
            time.sleep(0.4)
            try:
                info = tmp_tab.run_js(js, timeout=8) or {}
            except Exception:
                info = {}
            urls = (info.get("urls") or []) if isinstance(info, dict) else []
            direct_src = str((info.get("src") or "") if isinstance(info, dict) else "")
            if any("media-video" in u for u in urls) and any("media-audio" in u for u in urls):
                break
            # 有些视频页直接给完整渐进式 mp4（<video src=...douyinvod.com/...>），无分轨
            if direct_src.lower().startswith(("http://", "https://")):
                break
            # 页面可能因无用户手势不自动播放；主动静音 play() 触发 MSE 分轨请求（不依赖登录）
            if not urls and not direct_src and kick_tries < 3:
                kick_tries += 1
                try:
                    tmp_tab.run_js(
                        "try{var v=document.querySelector('video');"
                        "if(v){v.muted=true;var p=v.play();if(p&&p.catch){p.catch(function(){});}}}"
                        "catch(e){}return true;", timeout=4)
                except Exception:  # noqa: BLE001
                    pass
            body_txt = str((info.get("body") or "") if isinstance(info, dict) else "")
            if not urls and not direct_src and any(
                    k in body_txt for k in ("登录后免费畅享", "扫码登录", "登录后即可", "请先登录")):
                login_wall_hits += 1
                if login_wall_hits >= 3 and time.time() - started_wait >= 4.0:
                    raise RuntimeError(
                        "抖音页面要求登录，无法从抖音页获取 AIGC 视频地址；"
                        "请在对应下载账号的 Chrome 中登录抖音后重试"
                    )
            else:
                login_wall_hits = 0
        headers = {"Range": "bytes=0-", "Referer": "https://www.douyin.com/"}
        vurl = next((u for u in urls if "media-video" in u), "")
        aurl = next((u for u in urls if "media-audio" in u), "")
        if not vurl and direct_src.lower().startswith(("http://", "https://")):
            fetch_bytes(session, direct_src, headers=headers, path=mtmp, timeout=60,
                        tab=tmp_tab, verify_mp4=False)
            if not os.path.exists(mtmp) or os.path.getsize(mtmp) <= 0:
                raise RuntimeError("抖音视频直链下载为空")
            with open(mtmp, "rb") as f:
                d_magic = f.read(8)[4:8]
            if d_magic != b"ftyp":
                ok_norm, err_norm = _normalize_to_mp4_inplace(mtmp)
                if not ok_norm:
                    raise RuntimeError(f"抖音直链内容非 MP4 且转换失败：{err_norm[:120]}")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(mtmp, dest)
            return os.path.getsize(dest)
        if not vurl:
            raise RuntimeError("抖音页面未返回视频地址（视频可能已删除/不可访问）")
        fetch_bytes(session, vurl, headers=headers, path=vtmp, timeout=40,
                    tab=tmp_tab, verify_mp4=False)
        if not os.path.exists(vtmp) or os.path.getsize(vtmp) <= 0:
            raise RuntimeError("抖音视频轨下载为空")
        has_audio = False
        if aurl:
            try:
                fetch_bytes(session, aurl, headers=headers, path=atmp, timeout=40,
                            tab=tmp_tab, verify_mp4=False)
                has_audio = os.path.exists(atmp) and os.path.getsize(atmp) > 0
            except Exception:
                has_audio = False
        from app.workers_py.upload_plan import _ffmpeg_exe
        exe = _ffmpeg_exe()
        if not exe:
            raise RuntimeError("未找到 ffmpeg，无法合并音视频分轨")
        # 判断视频轨是否 HEVC（hvc1/hev1）：HEVC 平台不兼容，必须转 H.264；
        # 非 HEVC 时优先无损重封装（-c copy，速度快很多），失败再回退转码。
        is_hevc = True
        try:
            with open(vtmp, "rb") as f:
                head = f.read(4 * 1024 * 1024)
            is_hevc = (b"hvc1" in head) or (b"hev1" in head)
        except Exception:  # noqa: BLE001
            is_hevc = True
        attempts: list[list[str]] = []
        if not is_hevc:
            copy_cmd = [exe, "-y", "-i", vtmp]
            if has_audio:
                copy_cmd += ["-i", atmp]
            copy_cmd += ["-map", "0:v:0"]
            if has_audio:
                copy_cmd += ["-map", "1:a:0", "-c:a", "copy"]
            else:
                copy_cmd += ["-an"]
            copy_cmd += ["-c:v", "copy", "-movflags", "+faststart", mtmp]
            attempts.append(copy_cmd)
        trans_cmd = [exe, "-y", "-i", vtmp]
        if has_audio:
            trans_cmd += ["-i", atmp]
        trans_cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                      "-pix_fmt", "yuv420p"]
        if has_audio:
            trans_cmd += ["-c:a", "aac", "-b:a", "128k"]
        else:
            trans_cmd += ["-an"]
        trans_cmd += ["-movflags", "+faststart", mtmp]
        attempts.append(trans_cmd)
        last_err = ""
        ok_merge = False
        for cmd in attempts:
            try:
                if os.path.exists(mtmp):
                    os.remove(mtmp)
                r = subprocess.run(cmd, capture_output=True, timeout=180)
            except Exception as e:  # noqa: BLE001
                last_err = f"{type(e).__name__}: {str(e)[:160]}"
                continue
            if r.returncode != 0 or not os.path.exists(mtmp) or os.path.getsize(mtmp) <= 0:
                tail = (r.stderr or b"").decode("utf-8", "ignore")[-200:]
                last_err = f"rc={r.returncode} {tail}".strip()
                continue
            with open(mtmp, "rb") as f:
                magic = f.read(8)[4:8]
            if magic != b"ftyp":
                last_err = f"合并产物非 MP4（magic={magic!r}）"
                continue
            ok_merge = True
            break
        if not ok_merge:
            raise RuntimeError(f"音视频分轨合并失败：{last_err or '未知错误'}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.replace(mtmp, dest)
        ok_v, verr = validate_mp4_integrity(dest)
        if not ok_v:
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(verr)
        return os.path.getsize(dest)
    finally:
        try:
            if own_tab is not None:
                own_tab.close()
        except Exception:
            pass
        for p in (vtmp, atmp, mtmp):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


def download_videos(
    session,
    product_ids,
    begin_date: str,
    end_date: str,
    out_dir: str,
    out_json: str,
    per_product: int = 0,
    max_videos: int = 0,
    progress_cb=None,
    skip_video_ids=None,
    stop_on_preview_exhausted: bool = True,
    remaining_by_product=None,
    result_cb=None,
    tab=None,
    existing_by_target=None,
    task_id: str = "",
) -> dict:
    """对每个「(子账号, 商品)」目标下载罗盘「短视频榜」关联视频（真实 mp4）。

    参数
    ----
    session      : BrowserSession（已登录罗盘，由调用方提供）
    product_ids  : 下载目标列表。每项可为 dict
                   {"product_id","advertiser_id","advertiser_name"}（新口径，子账号维度，
                   **不做商品级去重**：同商品 N 个子账号 = N 条），
                   或字符串商品ID（旧口径，子账号记空串）。
    begin_date   : YYYY-MM-DD（视频流量统计区间，含）
    end_date     : YYYY-MM-DD
    out_dir      : 落盘根目录，文件为 <out_dir>/<pid>/<video_id>.mp4（目录结构不变）
    out_json     : 结果汇总输出路径
    per_product  : 每目标（子账号×商品）目标视频总数；**0 = 不限（有多少下多少）**，上限 100
    max_videos   : 单任务全局视频上限；0=不限制（默认 0，搜索返回多少下多少）
    progress_cb  : 可选回调 progress_cb(event: dict)，用于前端显示「正在处理的商品/文件」。
                   event 示例：{phase:'product'|'list'|'video', index, total, product_id,
                                advertiser_id, video_id, file, status, size?}
    skip_video_ids : 兼容旧调用保留：可传 video_id 集合，或 {目标键/商品ID: 集合或含
                   video_ids/refs 的 dict}；已成功下载的数据不再重复处理。
    stop_on_preview_exhausted : 视频额度耗尽后是否停止处理后续商品（默认 True）。
    existing_by_target : {target_key(advertiser_id, product_id) 或 product_id:
                   {"video_ids": [...], "refs": [...]} 或 video_id 集合}
                   由调用方从 videos 表读取的「已下载成功」状态，用于跳过已成功数据。
    remaining_by_product : {键: 本轮还可下载数}（target - existing，跨账号累计）。
                   None 表示不做商品级剩余限制（行为同 per_product）。
                   键优先用 target_key(advertiser_id, product_id)，缺失时回退商品ID。
    tab          : 可选，指定「由哪个标签页发请求」（多店铺并行时每店铺传自己的标签）。
                   不传 = 沿用 session 默认工作标签（旧行为，向后兼容）。
                   ⚠️ 同一 tab 不能被多个线程同时使用（通道内串行、店铺间并行）。

    返回
    ----
    dict: summary：
        {ok,total,done,no_data,failed,skipped,
         videos_downloaded,bytes,quota{...},concurrency,outDir,results[],
         unprocessed_products[],partial_products[],date_type}
    results[] 每项含下载闭环字段：
        target_videos/expected_videos/downloaded_videos/missing_videos/source，
        以及 advertiser_id/advertiser_name（该条视频归属的子账号）
    """
    if fetch_bytes is None or save_response_bytes is None:
        raise RuntimeError(
            "缺少下载助手：请确保 app.browser.download 提供 fetch_bytes / save_response_bytes"
        )

    def emit(**ev) -> None:
        """向前端回报当前进度；回调异常绝不影响下载。"""
        if progress_cb is None:
            return
        try:
            progress_cb(ev)
        except Exception:  # noqa: BLE001
            pass

    targets = normalize_targets(product_ids)
    begin_date = str(begin_date or "")
    end_date = str(end_date or "")
    out_dir = str(out_dir or "")
    out_json = str(out_json or "")
    if not targets or not begin_date or not end_date or not out_dir or not out_json:
        raise ValueError("product_ids/begin_date/end_date/out_dir/out_json 必填")

    per_product = int(per_product or 0)
    if per_product < 0:
        per_product = 0
    per_product = min(per_product, 100)  # 0 = 不限制（有多少下多少）
    max_videos = max(0, int(max_videos or 0))  # 0 = 不限制全局数量（有多少下多少）

    begin = _d2c(begin_date)
    end = _d2c(end_date)
    date_type = date_type_for(begin_date, end_date)

    # 跨账号累计的每商品剩余量（None = 不做商品级剩余限制）
    _remaining: dict = {}
    _has_remaining = remaining_by_product is not None
    if _has_remaining:
        for pid, n in (remaining_by_product or {}).items():
            key = str(pid or "")
            if not key:
                continue
            try:
                _remaining[key] = max(0, int(n or 0))
            except (TypeError, ValueError):
                _remaining[key] = 0

    # 全局状态
    state = {
        "reservations": 0,       # 已发起+进行中的 entity_by_ref 占用数
        "calls": 0,              # 实际成功的 entity_by_ref 次数
        "first_remaining": None,
        "last_remaining": None,
        "exhausted": False,       # 视频地址额度见底
        "downloaded": 0,
        "bytes": 0,
        "ref_cache": {},         # ref -> 换算结果（同 ref 不重复扣）
    }
    state["unprocessed"] = []      # 额度耗尽：未处理的商品
    state["partial"] = []          # 已处理但视频未下完的商品（含 video_ids）

    # 状态机制：已下载成功的数据（videos 表 / 调用方传入）不再重复处理。
    # 支持按 (子账号,商品) 目标键、商品ID 或全局 "*" 传入 video_id、video_ref 与稳定指纹。
    def _skip_pair(val) -> tuple[set[str], set[str], set[str], set[str]]:
        if isinstance(val, dict):
            ids = val.get("video_ids") or val.get("ids") or []
            refs = val.get("refs") or val.get("video_refs") or []
            fps = val.get("fps") or val.get("fingerprints") or []
            ufps = val.get("unsupported_fps") or []
            return ({str(x) for x in ids if x}, {str(x) for x in refs if x},
                    {str(x) for x in fps if x}, {str(x) for x in ufps if x})
        if isinstance(val, (set, list, tuple)):
            return {str(x) for x in val if x}, set(), set(), set()
        return set(), set(), set(), set()

    _skip_ids_by_key: dict[str, set[str]] = {}
    _skip_refs_by_key: dict[str, set[str]] = {}
    _skip_fps_by_key: dict[str, set[str]] = {}
    _skip_unsupported_by_key: dict[str, set[str]] = {}
    for _src in (existing_by_target, skip_video_ids):
        if not _src:
            continue
        if isinstance(_src, dict):
            for _k, _v in _src.items():
                _ids, _refs, _fps, _ufps = _skip_pair(_v)
                if _ids:
                    _skip_ids_by_key.setdefault(str(_k), set()).update(_ids)
                if _refs:
                    _skip_refs_by_key.setdefault(str(_k), set()).update(_refs)
                if _fps:
                    _skip_fps_by_key.setdefault(str(_k), set()).update(_fps)
                if _ufps:
                    _skip_unsupported_by_key.setdefault(str(_k), set()).update(_ufps)
        else:
            _ids, _refs, _fps, _ufps = _skip_pair(_src)
            if _ids:
                _skip_ids_by_key.setdefault("*", set()).update(_ids)
            if _refs:
                _skip_refs_by_key.setdefault("*", set()).update(_refs)
            if _fps:
                _skip_fps_by_key.setdefault("*", set()).update(_fps)
            if _ufps:
                _skip_unsupported_by_key.setdefault("*", set()).update(_ufps)

    def skip_sets_for(t: dict) -> tuple[set[str], set[str], set[str], set[str]]:
        """该目标已成功的 video_id / video_ref / 稳定指纹 / 终态不支持指纹集合。"""
        keys = (target_key(t.get("advertiser_id"), t.get("product_id")),
                str(t.get("product_id") or ""), "*")
        ids: set[str] = set()
        refs: set[str] = set()
        fps: set[str] = set()
        ufps: set[str] = set()
        for k in keys:
            ids |= _skip_ids_by_key.get(k, set())
            refs |= _skip_refs_by_key.get(k, set())
            fps |= _skip_fps_by_key.get(k, set())
            ufps |= _skip_unsupported_by_key.get(k, set())
        return ids, refs, fps, ufps

    _stop_on_exhausted = bool(stop_on_preview_exhausted)
    _used_names: dict[str, set[str]] = {}

    # 抖音兜底标签任务级复用：首个 AIGC 视频才新建，后续视频复用同一标签，
    # 任务结束/异常时统一关闭，避免每个视频都开关标签造成耗时。
    _aigc_tab_box: dict = {"tab": None}

    def get_aigc_tab():
        """取得（必要时新建）任务级复用的抖音兜底标签；不支持时返回 None。

        多账号并行下载时，抖音兜底标签必须建在**当前通道标签所属 profile 的
        browserContext** 里，否则会落到前台默认 profile（可能是未登录抖音的
        账号），页面出现登录墙导致 AIGC 兜底失败。
        """
        cur = _aigc_tab_box.get("tab")
        if cur is not None:
            try:
                if not getattr(cur, "closed", False):
                    return cur
            except Exception:  # noqa: BLE001
                pass
        tab_new = None
        if tab is not None:
            try:
                page_obj = session.page
                ref_tid = str(getattr(tab, "tab_id", "") or "")
                ctx_id = ""
                if ref_tid:
                    infos = (page_obj.run_cdp("Target.getTargets") or {}).get("targetInfos") or []
                    for tinfo in infos:
                        if str(tinfo.get("targetId") or "") == ref_tid:
                            ctx_id = str(tinfo.get("browserContextId") or "")
                            break
                if ctx_id:
                    created = page_obj.run_cdp(
                        "Target.createTarget", url="about:blank",
                        browserContextId=ctx_id) or {}
                    new_tid = str((created or {}).get("targetId") or "")
                    if new_tid:
                        tab_new = page_obj.get_tab(new_tid)
            except Exception:  # noqa: BLE001
                tab_new = None
        if tab_new is None:
            opener = getattr(session, "new_tab", None)
            if not callable(opener):
                opener = getattr(getattr(session, "page", None), "new_tab", None)
            if not callable(opener):
                return None
            try:
                tab_new = opener()
            except Exception:  # noqa: BLE001
                return None
        _aigc_tab_box["tab"] = tab_new
        return tab_new

    def close_aigc_tab() -> None:
        tab_old = _aigc_tab_box.get("tab")
        _aigc_tab_box["tab"] = None
        if tab_old is not None:
            try:
                tab_old.close()
            except Exception:  # noqa: BLE001
                pass

    def dest_for(pid: str, vid: str) -> str:
        """给候选视频分配唯一文件名，避免同名 video_id/重复行互相覆盖。

        目录仍按商品ID（<out_dir>/<pid>/），跨子账号同名视频沿用 __2/__3 序号，
        既有目录结构与历史 file_path 都不迁移。
        并行分片时用模块级锁 + 预留集合防止多个线程选到同一路径。
        """
        safe = str(vid or "video")
        n = 1
        with _DEST_LOCK:
            while True:
                name = f"{safe}.mp4" if n == 1 else f"{safe}__{n}.mp4"
                file = _joinp(out_dir, str(pid), name)
                norm = os.path.normcase(os.path.abspath(file))
                if (name not in _used_names.setdefault(str(pid), set())
                        and norm not in _RESERVED_DESTS and not os.path.exists(file)):
                    _used_names[str(pid)].add(name)
                    _RESERVED_DESTS.add(norm)
                    return file
                n += 1

    def release_dest(file: str) -> None:
        """下载失败时释放预留路径，允许后续重试重新使用。"""
        if not file:
            return
        with _DEST_LOCK:
            _RESERVED_DESTS.discard(os.path.normcase(os.path.abspath(file)))

    def rem_of(t: dict):
        """该目标本轮剩余可下载数：优先 (子账号,商品) 键，缺失回退商品ID 键。"""
        if not _has_remaining:
            return None
        k = target_key(t.get("advertiser_id"), t.get("product_id"))
        if k in _remaining:
            return _remaining[k]
        pid = str(t.get("product_id") or "")
        if pid in _remaining:
            return _remaining[pid]
        return None

    def dec_rem(t: dict) -> None:
        """剩余量递减（子账号键优先，回退商品ID 键）。"""
        for k in (target_key(t.get("advertiser_id"), t.get("product_id")),
                  str(t.get("product_id") or "")):
            if k in _remaining:
                _remaining[k] = max(0, int(_remaining[k]) - 1)
                return

    def cap_for(t: dict) -> int:
        """该目标本轮可下载上限（0 = 不限）。

        remaining_by_product 存在时按剩余量限制（跨账号累计后只补剩余）；
        目标不在映射中时回退 per_product（新目标）。
        """
        if _has_remaining:
            rem = rem_of(t)
            return per_product if rem is None else max(0, int(rem))
        return per_product

    def target_for(expected: int) -> int:
        """该商品的目标数：per_product>0 时用用户目标，否则用平台 expected。"""
        if per_product > 0:
            return per_product
        return max(0, int(expected or 0))

    def merge_closure(rec: dict, pid: str, expected: int) -> None:
        """回填每商品的下载闭环字段（target/expected/downloaded/missing）。"""
        new_downloaded = len(rec.get("videos") or [])
        skipped_existing = int(rec.get("skipped_existing") or 0)
        downloaded = new_downloaded + skipped_existing
        # 终态「不支持下载」（如 play_url=aigc）不计入可下载预期，避免永远 partial
        unsupported_n = (int(rec.get("unsupported") or 0)
                         + int(rec.get("skipped_unsupported") or 0))
        expected_eff = max(0, int(expected or 0) - unsupported_n)
        target = target_for(expected_eff)
        goal = target if target > 0 else expected_eff
        rec["target_videos"] = target
        rec["expected_videos"] = expected_eff
        rec["downloaded_videos"] = downloaded
        rec["missing_videos"] = max(0, int(goal or 0) - downloaded)

    def reserve() -> bool:
        if state["exhausted"]:
            return False
        if state["last_remaining"] is not None and state["last_remaining"] <= 0:
            state["exhausted"] = True
            return False
        if max_videos > 0 and state["reservations"] >= max_videos:
            return False
        state["reservations"] += 1
        return True

    def release() -> None:
        if state["reservations"] > 0:
            state["reservations"] -= 1

    def entity_by_ref(ref: str, force: bool = False) -> dict:
        """换取视频地址（扣额度）。对应 .mjs entityByRef。

        force=True 用于已缓存 ref 的播放地址过期(404)：同一天同 ref 重查命中缓存不扣额度，
        用来刷新 play_url；不会额外占用 max_videos/额度配额。
        """
        if not force and ref in state["ref_cache"]:
            return {"cached": True, **state["ref_cache"][ref]}
        if not force and not reserve():
            return {"skipped": True}

        try:
            j = session.fetch_json(
                ENTITY_API,
                method="POST",
                body={"ref": ref, "access_type": 1},
                headers={
                    "content-type": "application/json",
                    "Accept": "application/json, text/plain, */*",
                    "x-e2e-platform": "compass",
                    "Agw-Js-Conv": "str",
                },
                timeout=25000,
                tab=tab,
            )
            if not isinstance(j, dict):
                raise RuntimeError("entity_by_ref 返回非 JSON")
            if j.get("code") is not None and j.get("code") != 0:
                raise RuntimeError(f"entity_by_ref code={j.get('code')} msg={j.get('msg', '')}")

            video = (j.get("entity") or {}).get("video") or {}
            play_url = video.get("play_url") or ""
            video_id = video.get("video_id") or ""
            remaining_raw = j.get("remaining_cnt")
            remaining = _valid_remaining(remaining_raw)
            if remaining is not None:
                if state["first_remaining"] is None:
                    state["first_remaining"] = remaining
                state["last_remaining"] = remaining
                if remaining <= 0:
                    state["exhausted"] = True
            elif isinstance(remaining_raw, (int, float)):
                _LOG.info("entity_by_ref 返回异常占位额度 raw=%s，已忽略", remaining_raw)
            state["calls"] += 1
            res = {"play_url": play_url, "video_id": video_id, "remaining": remaining}
            state["ref_cache"][ref] = res
            # 成功：保留占用（额度真实消耗）
            return res
        except Exception:
            if not force:
                release()
            raise

    def download_play_url(play_url: str, dest: str, *, task_id: str = "",
                          product_id: str = "", video_id: str = "") -> int:
        """Range 下载 play_url 落盘并校验 ftyp。对应 .mjs downloadPlayUrl。

        - 传 path=dest 给 fetch_bytes：激活其「浏览器下载」降级链（③），
          requests/urllib 遇 SSL/网络抖动时仍有兜底。
        - verify_mp4=False 先原样落盘，再识别内容：标准 MP4 直接通过；CTYP 等
          非标准/非 MP4 封装尝试用 ffmpeg 兼容转换为标准 MP4 后再入库。
        - 对瞬时网络错误（SSL EOF/重置/超时）重试；对无法转换的内容错误不重试。
        """
        tid = str(task_id or "")
        pid = str(product_id or "")
        vid = str(video_id or "")
        # 已因坏片重下仍不完整被冻结的源视频：直接失败，不重复下载坏片
        if tid and pid and vid:
            try:
                from app import storage
                frozen = storage.is_source_video_frozen(tid, pid, vid)
            except Exception:  # noqa: BLE001
                frozen = False
            if frozen:
                raise RuntimeError(
                    f"源视频文件不完整已冻结：{vid}（需人工处理后解除冻结再重试）")
        corrupt_retried = False
        attempt = 0
        last_err: Exception | None = None
        while attempt < 3:  # 网络错误最多 3 次（坏片补下会重置计数）
            attempt += 1
            try:
                fetch_bytes(session, play_url, headers={"Range": "bytes=0-"}, path=dest,
                            timeout=30, tab=tab, verify_mp4=False)
                # verify_mp4=False 先原样落盘，下面再识别内容/尝试兼容转换
                size = os.path.getsize(dest)
                with open(dest, "rb") as f:
                    magic = f.read(8)[4:8]
                if magic != b"ftyp":
                    # 兼容处理：把 CTYP 等非标准封装/其它容器转成标准 MP4
                    ok, err = _normalize_to_mp4_inplace(dest)
                    if not ok:
                        try:
                            if os.path.exists(dest):
                                os.remove(dest)
                        except Exception:  # noqa: BLE001
                            pass
                        raise RuntimeError(
                            f"非 MP4 数据(magic={magic!r}, {size}B)，兼容转换失败：{err}")
                    size = os.path.getsize(dest)
                    with open(dest, "rb") as f:
                        magic2 = f.read(8)[4:8]
                    if magic2 != b"ftyp":
                        raise RuntimeError(
                            f"非 MP4 数据(magic={magic2!r}, {size}B)，转换后仍非 MP4")
                    # 兼容转换成功：magic 已核实为 ftyp，继续返回成功
                # 完整性校验：截断/坏片不进入成功记录，当场补下或上报冻结
                ok_v, verr = validate_mp4_integrity(dest)
                if not ok_v:
                    try:
                        if os.path.exists(dest):
                            os.remove(dest)
                    except Exception:  # noqa: BLE001
                        pass
                    raise _CorruptMediaError(verr)
                return size
            except _CorruptMediaError as e:
                # 坏片当场自动补下 1 次（同视频最多 1 次；台账已用尽时不再补下）
                if corrupt_retried:
                    raise RuntimeError(
                        f"{e}（已自动补下 1 次仍不完整，已移除坏文件并冻结该视频）")
                allow = False
                if tid and pid and vid:
                    try:
                        from app import issue_rules, storage
                        rc = int(storage.get_issue_retry_count(
                            tid, pid, vid, "redownload") or 0)
                        if rc < issue_rules.MAX_REDOWNLOAD:
                            storage.bump_issue_retry_count(tid, pid, vid, "redownload")
                            allow = True
                    except Exception:  # noqa: BLE001
                        allow = True
                else:
                    allow = True
                if not allow:
                    raise RuntimeError(
                        f"{e}（同视频自动补下次数已用尽，已移除坏文件并冻结该视频）")
                corrupt_retried = True
                attempt = 0
                _LOG.warning("[下载坏片补下] task=%s pid=%s vid=%s reason=%s",
                             tid, pid, vid, str(e)[:160])
                time.sleep(0.5)
                continue
            except Exception as e:  # noqa: BLE001
                last_err = e
                msg = str(e)
                # 内容类错误（magic 不符）直接抛出，不重试
                if "非 MP4" in msg or "非法的 MP4" in msg:
                    raise
                if attempt < 3:
                    time.sleep(1.5 * attempt)  # 退避
                    continue
        raise last_err if last_err else RuntimeError("下载失败")

    def download_video_list(rec: dict, videos: list[dict], t: dict, idx: int, total: int) -> bool:
        """对候选视频列表执行 entity_by_ref + 下载落盘。

        每目标上限 = cap_for(t)：remaining_by_product 提供时按「目标-已下载」剩余量限制，
        每成功下载一个就递减；remaining 归零即停止该目标（属目标达成，不算 capped）。
        ⚠️ 顺序：必须**先剔除已下载视频、再按剩余量截断**——cap 是「还需新下载」的数量，
        若先截断原始候选，已下载视频会占用名额，剩余新视频永远轮不到，
        违反「商品剩余视频切换下一个罗盘账号继续下载」（审核 BUG-01）。
        返回 capped：是否因额度耗尽/达全局上限而中途停止（用于标记 partial）。
        """
        pid = str(t.get("product_id") or "")
        adv = str(t.get("advertiser_id") or "")
        cap = cap_for(t)
        # 状态机制：已成功下载的 video_id / video_ref 直接跳过（不换地址、不扣额度）。
        # 必须先剔除再按剩余量截断，避免已成功视频占用新下载名额。
        skip_ids, skip_refs, skip_fps, skip_unsupported_fps = skip_sets_for(t)
        candidates = []
        skipped_here = 0
        for _v in videos:
            _vid0 = str(_v.get("video_id") or "")
            _ref0 = str(_v.get("ref") or "")
            _fp0 = str(_v.get("fp") or _v.get("fingerprint") or "")
            if _fp0 and _fp0 in skip_unsupported_fps:
                rec["skipped_unsupported"] = int(rec.get("skipped_unsupported") or 0) + 1
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=_vid0 or ("ref_" + _ref0[-12:] if _ref0 else ""),
                     file="", status="skipped_unsupported")
                continue
            if ((_vid0 and _vid0 in skip_ids) or (_ref0 and _ref0 in skip_refs)
                    or (_fp0 and _fp0 in skip_fps)):
                skipped_here += 1
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=_vid0 or ("ref_" + _ref0[-12:] if _ref0 else ""),
                     file="", status="skipped_existing")
                continue
            candidates.append(_v)
        if skipped_here:
            rec["skipped_existing"] = int(rec.get("skipped_existing") or 0) + skipped_here
        # per_product 模式且未传 remaining_by_product 时，已存在跳过的不占本轮新增名额
        if not _has_remaining and cap > 0:
            cap = max(0, cap - skipped_here)
        picked = candidates if cap == 0 else candidates[:cap]
        capped = False
        for v in picked:
            # 跨账号累计：剩余量为 0 → 该目标已达成，不再换取地址（不扣额度）
            rem = rem_of(t)
            if rem is not None and rem <= 0:
                break
            if state["exhausted"] and _stop_on_exhausted:
                rec["message"] += "视频地址额度已见底；"
                capped = True
                break
            if max_videos > 0 and state["reservations"] >= max_videos:
                rec["message"] += "已达本次上限；"
                capped = True
                break

            # 榜单 data 里已带 play_url：直接下载，不调 entity_by_ref、不扣额度
            direct = str(v.get("play_url") or "").strip()
            if direct and not direct.lower().startswith(("http://", "https://")):
                direct = ""  # 兼容：榜单里可能是 aigc 等非 URL 标识，不能当链接下载
            if direct:
                vid = str(v.get("video_id") or ("ref_" + str(v["ref"])[-12:]))
                file = dest_for(pid, vid)
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=vid, file=file, status="downloading",
                     remaining=state["last_remaining"])
                try:
                    size = download_play_url(direct, file, task_id=task_id,
                                             product_id=pid, video_id=vid)
                    state["downloaded"] += 1
                    state["bytes"] += size
                    rec["videos"].append(
                        {
                            "video_id": vid,
                            "author": v.get("author") or "",
                            "file": file,
                            "size": size,
                            "remaining_after": state["last_remaining"],
                            "watch_cnt": v.get("watch_cnt"),
                            "duration": v.get("duration") or 0,
                            "ref": v.get("ref") or "",
                            "video_fp": str(v.get("fp") or ""),
                            "direct": True,
                        }
                    )
                    dec_rem(t)
                    emit(phase="video", index=idx, total=total, product_id=pid,
                         advertiser_id=adv, video_id=vid, file=file, status="done", size=size,
                         remaining=state["last_remaining"])
                    time.sleep(0.5)
                    continue
                except Exception as e:  # noqa: BLE001
                    emsg = str(e)
                    release_dest(file)
                    if any(w in emsg for w in _CORRUPT_MEDIA_KEYWORDS):
                        # 坏片：不再换地址重复下载，立即标记源视频不可用并冻结
                        rec["content_failed"] = True
                        msg_c = emsg[:220]
                        rec["issues"].append({
                            "video_id": vid, "author": str(v.get("author") or ""),
                            "video_fp": str(v.get("fp") or ""), "status": "content_invalid",
                            "message": msg_c,
                        })
                        rec["message"] += f"下载失败（源视频损坏）：{msg_c}；"
                        if "已冻结" not in msg_c:
                            _persist_corrupt_source(
                                task_id, pid, adv, str(rec.get("advertiser_name") or ""),
                                vid, file, msg_c)
                        emit(phase="video", index=idx, total=total, product_id=pid,
                             advertiser_id=adv, video_id=vid, file=file, status="failed",
                             message=msg_c[:160])
                        continue
                    # 直链失效/过期时回退到 entity_by_ref 换取新地址
                    rec["message"] += f"直链下载失败，改走 entity_by_ref：{emsg[:80]}；"

            try:
                conv = entity_by_ref(v["ref"])
            except NotLoggedIn:
                raise
            except Exception as e:  # noqa: BLE001
                emsg = str(e)
                # entity_by_ref 报未登录 → 中止整个流程（与页面登录失效一致）
                if _is_login_text(emsg):
                    raise NotLoggedIn("NOT_LOGGED_IN: entity_by_ref 报未登录：" + emsg[:120])
                rec["fail_count"] = int(rec.get("fail_count") or 0) + 1
                rec["issues"].append({
                    "video_id": str(v.get("video_id") or ""), "author": str(v.get("author") or ""),
                    "video_fp": str(v.get("fp") or ""), "status": "entity_failed",
                    "message": f"换取视频地址失败：{emsg[:160]}",
                })
                rec["message"] += f"换取地址失败：{emsg[:100]}；"
                continue
            if conv.get("skipped"):
                break
            conv_url = str(conv.get("play_url") or "").strip()
            if not conv_url:
                rec["fail_count"] = int(rec.get("fail_count") or 0) + 1
                rec["issues"].append({
                    "video_id": str(conv.get("video_id") or v.get("video_id") or ""),
                    "author": str(v.get("author") or ""),
                    "video_fp": str(v.get("fp") or ""), "status": "no_play_url",
                    "message": "平台未返回视频地址（play_url 为空）",
                })
                rec["message"] += "未返回 play_url；"
                continue
            if not conv_url.lower().startswith(("http://", "https://")):
                # 兼容：entity_by_ref 对 AIGC 动态创意返回 play_url='aigc'（非 URL）。
                # 但同 video_id 在抖音页可播放（MSE 拉取音视频分轨），先尝试从抖音页面兜底下载；
                # 只有无 video_id/会话不支持打开页面时才记为终态不支持。
                _vid_u = str(conv.get("video_id") or v.get("video_id") or "")
                _opener = getattr(session, "new_tab", None)
                if not callable(_opener):
                    _opener = getattr(getattr(session, "page", None), "new_tab", None)
                if _vid_u and callable(_opener):
                    file = dest_for(pid, _vid_u)
                    emit(phase="video", index=idx, total=total, product_id=pid,
                         advertiser_id=adv, video_id=_vid_u, file=file, status="downloading",
                         message=f"play_url={conv_url[:24]!r}，改从抖音页面获取音视频分轨")
                    try:
                        size = _aigc_from_douyin(session, _vid_u, file, tab=get_aigc_tab())
                        state["downloaded"] += 1
                        state["bytes"] += size
                        rec["videos"].append({
                            "video_id": _vid_u,
                            "author": v.get("author") or "",
                            "file": file,
                            "size": size,
                            "remaining_after": conv.get("remaining"),
                            "watch_cnt": v.get("watch_cnt"),
                            "duration": v.get("duration") or 0,
                            "ref": v.get("ref") or "",
                            "video_fp": str(v.get("fp") or ""),
                            "fallback": "douyin_aigc",
                        })
                        dec_rem(t)
                        emit(phase="video", index=idx, total=total, product_id=pid,
                             advertiser_id=adv, video_id=_vid_u, file=file, status="done", size=size,
                             remaining=conv.get("remaining"))
                        time.sleep(0.5)
                        continue
                    except Exception as e:  # noqa: BLE001
                        release_dest(file)
                        femsg = str(e)[:180]
                        rec["fail_count"] = int(rec.get("fail_count") or 0) + 1
                        rec["issues"].append({
                            "video_id": _vid_u, "author": str(v.get("author") or ""),
                            "video_fp": str(v.get("fp") or ""), "status": "download_failed",
                            "message": (f"平台返回非直链地址（play_url={conv_url[:24]!r}），"
                                        f"抖音页面兜底失败：{femsg}"),
                        })
                        rec["message"] += f"抖音页面兜底失败：{femsg}；"
                        emit(phase="video", index=idx, total=total, product_id=pid,
                             advertiser_id=adv, video_id=_vid_u, file=file, status="failed",
                             message=femsg)
                        continue
                rec["unsupported"] = int(rec.get("unsupported") or 0) + 1
                rec["issues"].append({
                    "video_id": _vid_u, "author": str(v.get("author") or ""),
                    "video_fp": str(v.get("fp") or ""), "status": "unsupported",
                    "message": f"平台未提供可下载地址（play_url={conv_url[:24]!r}），不支持直接下载",
                })
                rec["message"] += (f"视频 {_vid_u or '-'} 平台返回非视频地址"
                                   f"（play_url={conv_url[:24]!r}），不支持直接下载；")
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=_vid_u, file="",
                     status="skipped_unsupported", message=f"play_url={conv_url[:24]!r}")
                continue

            vid = conv.get("video_id") or ("ref_" + v["ref"][-12:])
            file = dest_for(pid, vid)
            emit(phase="video", index=idx, total=total, product_id=pid,
                 advertiser_id=adv, video_id=vid, file=file, status="downloading",
                 remaining=conv.get("remaining"))
            try:
                size = download_play_url(conv_url, file, task_id=task_id,
                                         product_id=pid, video_id=vid)
                state["downloaded"] += 1
                state["bytes"] += size
                rec["videos"].append(
                    {
                        "video_id": vid,
                        "author": v.get("author") or "",
                        "file": file,
                        "size": size,
                        "remaining_after": conv.get("remaining"),
                        "watch_cnt": v.get("watch_cnt"),
                        "duration": v.get("duration") or 0,
                        "ref": v.get("ref") or "",
                        "video_fp": str(v.get("fp") or ""),
                    }
                )
                # 剩余量递减（跨账号累计目标）
                dec_rem(t)
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=vid, file=file, status="done", size=size,
                     remaining=conv.get("remaining"))
            except Exception as e:  # noqa: BLE001
                release_dest(file)
                emsg = str(e)
                # play_url 过期返回 404：同 ref 重查刷新地址（当天同 ref 不重复扣额度）后重试一次
                if "404" in emsg and v.get("ref"):
                    try:
                        fresh = entity_by_ref(v["ref"], force=True)
                        fresh_url = str(fresh.get("play_url") or "").strip()
                        if fresh_url.lower().startswith(("http://", "https://")):
                            file = dest_for(pid, vid)
                            emit(phase="video", index=idx, total=total, product_id=pid,
                                 advertiser_id=adv, video_id=vid, file=file, status="downloading",
                                 message="视频地址 404，已刷新 play_url 重试下载")
                            size = download_play_url(fresh_url, file, task_id=task_id,
                                                     product_id=pid, video_id=vid)
                            state["downloaded"] += 1
                            state["bytes"] += size
                            rec["videos"].append({
                                "video_id": vid,
                                "author": v.get("author") or "",
                                "file": file,
                                "size": size,
                                "remaining_after": fresh.get("remaining", conv.get("remaining")),
                                "watch_cnt": v.get("watch_cnt"),
                                "duration": v.get("duration") or 0,
                                "ref": v.get("ref") or "",
                                "video_fp": str(v.get("fp") or ""),
                            })
                            dec_rem(t)
                            emit(phase="video", index=idx, total=total, product_id=pid,
                                 advertiser_id=adv, video_id=vid, file=file, status="done",
                                 size=size, remaining=fresh.get("remaining", conv.get("remaining")))
                            time.sleep(0.5)
                            continue
                    except Exception as e2:  # noqa: BLE001
                        emsg = f"{emsg}；刷新 play_url 重试仍失败：{str(e2)[:140]}"
                if _is_corrupt_error(emsg):
                    rec["content_failed"] = True
                    _ist = "content_invalid"
                    if (any(w in emsg for w in _CORRUPT_MEDIA_KEYWORDS)
                            and "已冻结" not in emsg):
                        _persist_corrupt_source(
                            task_id, pid, adv, str(rec.get("advertiser_name") or ""),
                            str(vid or ""), file, emsg[:220])
                else:
                    rec["fail_count"] = int(rec.get("fail_count") or 0) + 1
                    _ist = "download_failed"
                rec["issues"].append({
                    "video_id": str(vid or ""), "author": str(v.get("author") or ""),
                    "video_fp": str(v.get("fp") or ""), "status": _ist,
                    "message": emsg[:220],
                })
                rec["message"] += f"下载失败：{emsg[:220]}；"
                emit(phase="video", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, video_id=vid, file=file, status="failed",
                     message=emsg[:160])
            time.sleep(0.5)  # 对应 sleep(500)
        return capped

    def process_rank_product(t: dict, idx: int = 1, total: int = 1) -> dict:
        """短视频榜模式：按商品ID取榜 → 直接下载（按目标 = 子账号 × 商品 各下各的）。"""
        from app.browser import compass_rank  # 局部导入

        pid = str(t.get("product_id") or "")
        adv = str(t.get("advertiser_id") or "")
        rec = {"product_id": pid, "advertiser_id": adv,
               "advertiser_name": str(t.get("advertiser_name") or ""),
               "status": "pending", "message": "", "videos": [], "source": "rank",
               "skipped_existing": 0, "skipped_unsupported": 0, "unsupported": 0,
               "issues": []}
        # 跨账号累计：目标已达成 → 不取榜（不换取地址，不扣额度）
        if cap_for(t) <= 0 and _has_remaining:
            rec.update(status="done", message="目标数量已达成，无需下载",
                       target_videos=per_product, expected_videos=0,
                       downloaded_videos=0, missing_videos=0)
            emit(phase="product", index=idx, total=total, product_id=pid,
                 advertiser_id=adv, file="", status="done")
            return rec
        try:
            emit(phase="product", index=idx, total=total, product_id=pid,
                 advertiser_id=adv, file="", status="opening")
            # 业务要求：在短视频榜页面搜索商品ID，抓页面实际返回的数据下载。
            # 搜索结果有多少条就下载多少条；必须翻页取全，且不做 video_ref 去重。
            try:
                page_data = compass_rank.search_product_videos(
                    session, pid, page_size=10, timeout=12, dedup=False, tab=tab)
            except Exception:  # noqa: BLE001
                page_data = None
            # 页面搜索框发出的请求带的是页面当前默认日期（近7天），会忽略任务/前端日期；
            # 因此以显式 begin_date/end_date + 固定类目参数查询为准，页面捕获仅作兜底。
            def _rank_ok(d) -> bool:
                return bool(d) and not d.get("error") and d.get("st") in (0, None)

            # 主类目优先；无结果时按配置顺序尝试兜底类目（如 鞋靴箱包/鞋靴/全部）
            cand = None
            data = None
            _first_empty: tuple[dict, str] | None = None
            _last_invalid = None
            _searched: list[str] = []
            _used_label = ""
            for _parts in _category_paths:
                _label = "/".join(_parts)
                try:
                    _q = rank_query if _label == _main_label else _query_for(_parts)
                except Exception as _ce:  # noqa: BLE001
                    _LOG.warning("短视频榜类目切换失败 pid=%s path=%s err=%s",
                                 pid, _label, str(_ce)[:160])
                    continue
                _searched.append(_label)
                _cand = compass_rank.collect_product_videos(
                    session, pid, begin_date, end_date, query=_q, dedup=False,
                    tab=tab,
                )
                _LOG.info("短视频榜搜索 pid=%s path=%s st=%s rows=%s videos=%d",
                          pid, _label, _cand.get("st"), _cand.get("rows"),
                          len(_cand.get("videos") or []))
                if _rank_ok(_cand):
                    if _cand.get("videos"):
                        data = _cand
                        _used_label = _label
                        cand = _cand
                        break
                    if _first_empty is None:
                        _first_empty = (_cand, _label)
                else:
                    _last_invalid = _cand
            if data is None:
                if _first_empty is not None:
                    data, _used_label = _first_empty
                elif _rank_ok(page_data):
                    data = page_data
                    _used_label = "页面搜索兜底"
                else:
                    data = _last_invalid or page_data
                    _used_label = _searched[-1] if _searched else _main_label
                cand = data
            if _used_label:
                rec["rank_category"] = _used_label
            rec["rank_categories_checked"] = _searched
            st = (data or {}).get("st")
            msg = (data or {}).get("msg") or ""
            # 榜单接口提示登录失效 → 抛出，交由上层中止
            if _is_login_text(msg):
                raise NotLoggedIn("NOT_LOGGED_IN: 短视频榜接口报未登录：" + str(msg)[:120])

            raw_videos = (data or {}).get("videos") or []
            videos = [
                {
                    "ref": v.get("video_ref"),
                    "video_id": v.get("video_id") or "",
                    # 榜单 data 已带可播放地址时直接下载，不再调 entity_by_ref
                    "play_url": v.get("video_play_url") or "",
                    "author": v.get("author") or "",
                    # 稳定指纹：跨轮次识别已成功视频（ref 为一次性临时令牌，不可用于跳过）
                    "fp": str(v.get("fingerprint") or ""),
                    "watch_cnt": None,
                    "duration": 0,
                }
                for v in raw_videos
                if v.get("video_ref")
            ]
            expected = int((data or {}).get("expected_videos") or len(videos) or 0)
            truncated = bool((data or {}).get("truncated"))
            # 诊断：记录实际请求参数，便于核对类目是否为 服饰内衣/服装/全部、搜索词是否为商品ID。
            rec["request_query"] = (data or {}).get("request_query") or {}

            if st not in (0, None):
                rec["status"] = "failed"
                rec["message"] = f"短视频榜返回 st={st} msg={msg}；"
                merge_closure(rec, pid, expected)
                emit(phase="product", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, file="", status="failed")
                return rec

            if not videos:
                # 已按顺序检查主类目与兜底类目仍无结果：直接标记跳过，不再换账号重试
                rec["status"] = "no_data"
                _checked_text = "、".join(_searched) if _searched else _main_label
                rec["message"] = (
                    f"未搜索到该商品视频，已跳过（已查类目：{_checked_text}；st={st}, msg={msg}）"
                )
                merge_closure(rec, pid, expected)
                emit(phase="product", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, file="", status="no_data", found=0)
                return rec
            if truncated:
                rec["message"] += "榜单返回 %d 条（标注总数 %s）；" % (len(videos), expected)
            emit(phase="list", index=idx, total=total, product_id=pid,
                 advertiser_id=adv, file="", status="listed", found=len(videos))

            capped = download_video_list(rec, videos, t, idx, total)
            merge_closure(rec, pid, expected)

            skipped_existing = int(rec.get("skipped_existing") or 0)
            if rec["videos"]:
                rec["status"] = "done"
                extra = (f"；已存在跳过 {skipped_existing} 个（成功数据不重复处理）"
                         if skipped_existing else "")
                rec["message"] = (rec["message"] + f"已下 {len(rec['videos'])} 个视频" + extra).strip()
            elif (skipped_existing > 0 or rec.get("unsupported") or rec.get("skipped_unsupported")) \
                    and not rec.get("fail_count"):
                # 候选均已成功下载/仅剩平台不支持下载的终态视频：不重复处理，不跨账号重试
                rec["status"] = "done"
                parts = []
                if skipped_existing > 0:
                    parts.append(f"已存在跳过 {skipped_existing} 个视频（已成功数据不重复处理）")
                if rec.get("skipped_unsupported"):
                    parts.append(f"跳过不支持下载 {rec.get('skipped_unsupported')} 个（终态不重试）")
                rec["message"] = (rec["message"] + "；".join(parts)).strip()
            elif rec["status"] == "pending":
                rec["status"] = "skipped" if capped else "failed"
                rec["message"] = rec["message"] or "未获取到视频文件"
            if capped:
                rec["partial"] = True
                state["partial"].append({
                    "product_id": pid,
                    "advertiser_id": adv,
                    "video_ids": [x.get("video_id") for x in rec["videos"] if x.get("video_id")],
                    "source": "rank",
                })
            emit(phase="product", index=idx, total=total, product_id=pid,
                 advertiser_id=adv, file="", status=rec["status"], videos=len(rec["videos"]))
            return rec
        except NotLoggedIn:
            raise
        except Exception as e:  # noqa: BLE001
            rec["status"] = "failed"
            rec["message"] = f"短视频榜取数失败：{str(e)[:180]}"
            merge_closure(rec, pid, 0)
            return rec

    # ---- 主流程 ----
    os.makedirs(out_dir, exist_ok=True)
    results: list[dict] = []
    total = len(targets)

    # 主类目「服饰内衣/服装/全部」 + 兜底「鞋靴箱包/鞋靴/全部」：
    # 只查询主类目时复用已捕获参数；仅当主类目无结果时才按需切换兜底类目（不消耗下载额度）。
    from app import config as _config
    from app.browser import compass_rank

    def _norm_cat_path(raw) -> list[str]:
        parts = [x.strip() for x in str(raw or "").split("/")]
        if len(parts) != 3 or any(not x for x in parts):
            return []
        return parts

    _main_parts = _norm_cat_path(getattr(_config, "RANK_CATEGORY_PATH", "")) or [
        "服饰内衣", "服装", "全部"
    ]
    _category_paths: list[list[str]] = [_main_parts]
    for _raw in (getattr(_config, "RANK_CATEGORY_FALLBACKS", None) or []):
        _p = _norm_cat_path(_raw)
        if _p and _p not in _category_paths:
            _category_paths.append(_p)
    _category_queries: dict[str, dict] = {}

    def _query_for(_parts: list[str]) -> dict:
        _key = "/".join(_parts)
        if _key not in _category_queries:
            _category_queries[_key] = compass_rank.select_category(
                session, path=_parts, tab=tab)
        return _category_queries[_key]

    try:
        rank_query = _query_for(_main_parts)
    except RuntimeError as e:
        if str(e).startswith("NOT_LOGGED_IN"):
            raise NotLoggedIn(str(e))
        raise
    _main_label = "/".join(_main_parts)

    try:
        for idx, t in enumerate(targets, 1):
            pid = str(t.get("product_id") or "")
            adv = str(t.get("advertiser_id") or "")
            if state["exhausted"] and _stop_on_exhausted:
                state["unprocessed"].append(pid)
                results.append(
                    {"product_id": pid, "advertiser_id": adv,
                     "advertiser_name": str(t.get("advertiser_name") or ""),
                     "status": "skipped",
                     "message": "视频地址额度已用尽，未处理", "videos": []}
                )
                emit(phase="product", index=idx, total=total, product_id=pid,
                     advertiser_id=adv, file="", status="skipped")
                continue
            try:
                res_item = process_rank_product(t, idx, total)
                results.append(res_item)
                # 每个商品处理完立即回调，外层可增量入库，前端无需等整轮结束才能看到视频
                if result_cb is not None:
                    try:
                        result_cb(res_item)
                    except Exception:  # noqa: BLE001
                        pass
            except NotLoggedIn:
                raise  # 致命：登录失效，中止并让调用方处理

        # 保持输入顺序（结果按遍历顺序追加，天然有序；此处显式排序以防未来变更）。
        # 同一商品可能在多个子账号下各有一条，排序键必须带上子账号，否则会互相错位。
        order = {(str(t.get("advertiser_id") or ""), str(t.get("product_id") or "")): i
                 for i, t in enumerate(targets)}
        results.sort(key=lambda r: order.get(
            (str(r.get("advertiser_id") or ""), str(r.get("product_id") or "")), 0))
    finally:
        close_aigc_tab()

    # 每目标的「本轮」下载闭环状态（main 会按 videos 表跨账号累计后再覆盖）
    for r in results:
        if r.get("status") == "skipped":
            r["download_status"] = "quota_limited"
            continue
        # 累计口径：本轮新下载 + 已成功跳过的数据（与 merge_closure / videos 表一致）
        downloaded = len(r.get("videos") or []) + int(r.get("skipped_existing") or 0)
        goal = int(r.get("target_videos") or r.get("expected_videos") or 0)
        r["download_status"] = map_download_status(
            downloaded=downloaded,
            target=int(r.get("target_videos") or 0),
            expected=int(r.get("expected_videos") or 0),
            quota_limited=bool(state["exhausted"] and goal > 0 and downloaded < goal),
            no_data=(r.get("status") == "no_data"),
            failed=(r.get("status") == "failed"),
        )

    summary = {
        "source": "rank",
        "date_type": date_type,
        "ok": all(
            r["status"] in ("done", "no_data", "skipped") for r in results
        ),
        "total": len(results),
        "done": sum(1 for r in results if r["status"] == "done"),
        "no_data": sum(1 for r in results if r["status"] == "no_data"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "complete": sum(1 for r in results if r.get("download_status") == "complete"),
        "partial": sum(1 for r in results if r.get("download_status") == "partial"),
        "quota_limited": sum(1 for r in results if r.get("download_status") == "quota_limited"),
        "videos_downloaded": state["downloaded"],
        "skipped_existing": sum(int(r.get("skipped_existing") or 0) for r in results),
        "unsupported": sum(int(r.get("unsupported") or 0) for r in results),
        "bytes": state["bytes"],
        "quota": {
            "calls": state["calls"],
            "first_remaining": state["first_remaining"],
            "last_remaining": state["last_remaining"],
            "start_estimate": (
                state["first_remaining"] + 1 if state["first_remaining"] is not None else None
            ),
            "exhausted": state["exhausted"],
        },
        "concurrency": 1,
        "outDir": out_dir,
        "results": results,
        "unprocessed_products": list(state["unprocessed"]),
        "partial_products": list(state["partial"]),
    }

    parent = os.path.dirname(out_json)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary
