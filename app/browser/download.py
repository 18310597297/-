"""文件/二进制落盘助手。

为什么不用 base64？
- 视频/明细体积可能几十 MB，http fetch -> arrayBuffer -> base64 再经 run_js 回传
  既慢又占内存，不适合大文件。因此这里走「Python 侧 HTTP 下载」。

带登录 cookie 的下载降级链（按顺序尝试，任一成功即返回）：

  ① 从 session.page 取同源 cookie，用 requests（若可用）流式下载，支持 Range。
  ② 无 requests 时，用标准库 urllib.request + 同样 cookie 下载。
  ③ 取不到 cookie 或前两者都失败，退化到 DrissionPage 浏览器下载
     （page.download / download.by_browser，由浏览器自身携带登录态落盘）。

只用 requests 的 try/except 可选导入 —— 未安装时不报错，自动走 urllib。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:  # requests 可选：装了就走更稳的流式下载，没装退 urllib
    import requests  # type: ignore
except Exception:  # noqa: BLE001
    requests = None  # type: ignore[assignment]

import urllib.request

from .driver import BrowserSession

# MP4 的 ftyp box：字节 [4:8] 等于 b"ftyp"
_MP4_MAGIC = b"ftyp"
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def save_response_bytes(path: str | Path, data: bytes) -> Path:
    """写文件（自动建父目录），返回最终路径。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def _atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    """原子写文件：先写 .part 再替换，避免中断留下半截视频。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, p)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        raise
    return p


def _iter_requests_blocks(url: str, jar: dict[str, str], headers: dict[str, str],
                          timeout: int, chunk: int):
    """requests 流式块生成器（绕过系统代理）。"""
    s = requests.Session()  # type: ignore[union-attr]
    s.trust_env = False
    try:
        r = s.get(
            url, headers=headers, cookies=jar, stream=True, timeout=timeout,
            proxies={"http": None, "https": None},
        )
        with r:
            r.raise_for_status()
            for block in r.iter_content(chunk_size=chunk):
                if block:
                    yield block
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass


def _iter_urllib_blocks(url: str, jar: dict[str, str], headers: dict[str, str],
                        timeout: int, chunk: int):
    """urllib 流式块生成器（绕过系统代理）。"""
    hdrs = dict(headers)
    if jar:
        hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
    req = urllib.request.Request(url, headers=hdrs)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:  # noqa: S310 - 仅内部可信 URL
        while True:
            block = resp.read(chunk)
            if not block:
                break
            yield block


def _stream_to_path(blocks, path: Path, timeout: int, label: str) -> int:
    """把块流式写入 <path>.part，成功后原子替换为 path，返回字节数。

    边下边写，避免几十 MB 视频在内存中驻留两份；失败自动清理临时文件。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    deadline = time.monotonic() + max(1, int(timeout))
    total = 0
    try:
        with open(tmp, "wb") as f:
            for block in blocks:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{label} 下载超时（>{timeout}s）")
                if block:
                    f.write(block)
                    total += len(block)
        if total <= 0:
            raise RuntimeError(f"{label} 下载为空")
        os.replace(tmp, path)
        return total
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:  # noqa: BLE001
            pass
        raise


def _cookies_from_session(session: BrowserSession) -> dict[str, str]:
    """从当前页取 cookie，拼成 {name: value}。取不到返回空 dict。

    用 DrissionPage 的 cookies(all_domains=False)：返回同源（Network）cookie，
    元素形如 {'name','value','domain'}。
    """
    try:
        cookie_list = session.page.cookies(all_domains=False)
    except Exception:
        return {}
    jar: dict[str, str] = {}
    for c in cookie_list or []:
        name = c.get("name")
        value = c.get("value")
        if name and value is not None:
            jar[name] = value
    return jar


def _cookies_from_tab(tab) -> dict[str, str]:
    """从**指定标签页**取 cookie（多 profile/多店铺并行时，cookie 必须来自该店铺标签）。"""
    try:
        cookie_list = tab.cookies(all_domains=False)
    except Exception:
        return {}
    jar: dict[str, str] = {}
    for c in cookie_list or []:
        name = c.get("name")
        value = c.get("value")
        if name and value is not None:
            jar[name] = value
    return jar


def _download_with_requests(url: str, jar: dict[str, str], headers: dict[str, str],
                            timeout: int, chunk: int) -> bytes:
    """用 requests 流式下载（requests 已确保可用）。

    关键：显式**绕过系统代理**。本机常开系统代理（如 Clash 127.0.0.1:7897），
    它会把国内 CDN（douyinvod.com）的流量转发坏，表现为下载中途
    `SSL: UNEXPECTED_EOF_WHILE_READING`。直连则正常（已实测 206 + ftyp）。
    """
    s = requests.Session()  # type: ignore[union-attr]
    s.trust_env = False  # 忽略 HTTP(S)_PROXY / ~/.netrc 等
    deadline = time.monotonic() + max(1, int(timeout))
    try:
        r = s.get(
            url, headers=headers, cookies=jar, stream=True, timeout=timeout,
            proxies={"http": None, "https": None},
        )
        with r:
            r.raise_for_status()
            buf = bytearray()
            for block in r.iter_content(chunk_size=chunk):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"HTTP 下载超时（>{timeout}s）")
                if block:
                    buf.extend(block)
            return bytes(buf)
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass


def _download_with_urllib(url: str, jar: dict[str, str], headers: dict[str, str],
                          timeout: int, chunk: int) -> bytes:
    """标准库 urllib 下载（带 cookie；同样绕过系统代理）。"""
    hdrs = dict(headers)
    if jar:
        hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
    req = urllib.request.Request(url, headers=hdrs)
    # 绕过系统代理：用空 ProxyHandler 覆盖默认（默认会读系统代理）
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + max(1, int(timeout))
    with opener.open(req, timeout=timeout) as resp:  # noqa: S310 - 仅内部可信 URL
        buf = bytearray()
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"urllib 下载超时（>{timeout}s）")
            block = resp.read(chunk)
            if not block:
                break
            buf.extend(block)
        return bytes(buf)


def _download_via_browser(session: BrowserSession, url: str, path: Path,
                          timeout: int = 30) -> bytes:
    """降级：让浏览器自己下载，然后读回字节。

    用 DrissionPage 的 DrissionGet（page.download）：它借用浏览器会话下载，
    天然带登录态。save_path 指定目录、rename 指定文件名、file_exists='overwrite'。
    外层加硬超时，避免浏览器下载卡住导致整个任务线程永久阻塞。
    """
    page = session.page
    path.parent.mkdir(parents=True, exist_ok=True)
    q: queue.Queue = queue.Queue(maxsize=1)

    def _run() -> None:
        try:
            res = page.download(
                url,
                save_path=str(path.parent),
                rename=path.name,
                file_exists="overwrite",
                timeout=max(1, int(timeout)),
            )
            q.put((True, res))
        except Exception as e:  # noqa: BLE001
            q.put((False, e))

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    try:
        ok, result = q.get(timeout=max(1, int(timeout)) + 5)
    except queue.Empty:
        raise TimeoutError(f"浏览器下载超时（>{timeout}s）")
    if not ok:
        raise result
    # DrissionGet.download() 实际返回 (mission.result, mission.info) 元组：
    # result 为 'success'/'skipped'/False 等，info 通常是最终落盘路径或失败原因。
    res_obj = result
    if isinstance(result, tuple) and len(result) >= 2:
        state, info = result[0], result[1]
        if state is False or state is None:
            raise RuntimeError(f"浏览器下载失败：{info}")
        res_obj = info
    # 兼容 mission 对象或路径字符串，尽量拿到实际路径。
    real = path
    try:
        if hasattr(res_obj, "path") and res_obj.path:
            pth = Path(str(res_obj.path))
            if pth.exists():
                real = pth
        elif isinstance(res_obj, (str, Path)):
            pth = Path(str(res_obj))
            if pth.exists():
                real = pth
    except Exception:
        pass
    if not real.exists():
        # 兜底：下载目录下按文件名找
        if path.exists():
            real = path
        else:
            raise RuntimeError(f"浏览器下载后未找到文件：{path}")
    return real.read_bytes()


def _page_fetch_range(session: BrowserSession, url: str, start: int, end: int,
                      timeout: int = 60, tab=None) -> tuple[bytes, int | None]:
    """页内 fetch 取 [start, end] 字节（Range）。返回 (bytes, 总长或None)。

    借 Chrome 的网络栈绕过 Python TLS 对个别 CDN 的 SSL EOF。
    单块小（默认 4MB），base64 回传不易超限。
    tab：可选，指定在哪个标签页里 fetch（多店铺并行时用该店铺标签，带该 profile 的登录态）。
    """
    url_js = json.dumps(url)
    js = (
        "return new Promise(function(resolve){"
        "  var ctrl=new AbortController();"
        f"  var tm=setTimeout(function(){{ctrl.abort();}}, {(int(timeout) * 1000)});"
        f"  fetch({url_js}, {{credentials:'include', signal:ctrl.signal, "
        f"headers:{{'Range':'bytes={int(start)}-{int(end)}'}}}})"
        "    .then(function(r){ return r.arrayBuffer().then(function(ab){"
        "      clearTimeout(tm);"
        "      var bytes=new Uint8Array(ab); var bin='';"
        "      var CH=0x8000;"
        "      for(var i=0;i<bytes.length;i+=CH){"
        "        bin += String.fromCharCode.apply(null, bytes.subarray(i,i+CH));"
        "      }"
        "      var cr=r.headers.get('content-range')||'';"
        "      resolve(JSON.stringify({ok:true, status:r.status, cr:cr, b64:btoa(bin)}));"
        "    }); })"
        "    .catch(function(e){ clearTimeout(tm);"
        "      resolve(JSON.stringify({ok:false, err:String(e)})); });"
        "})"
    )
    raw = (tab if tab is not None else session.page).run_js(js, timeout=int(timeout) + 20)
    if raw is None:
        raise RuntimeError("页内 fetch 无返回")
    import base64, re
    try:
        obj = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"页内 fetch 返回非 JSON：{str(raw)[:150]}") from e
    if not obj.get("ok"):
        raise RuntimeError(f"页内 fetch 失败：{obj.get('err')}")
    data = base64.b64decode(obj.get("b64") or "")
    total = None
    m = re.search(r"/(\d+)\s*$", obj.get("cr") or "")
    if m:
        total = int(m.group(1))
    return data, total


def _download_via_page_fetch(session: BrowserSession, url: str,
                             chunk: int = 4 * 1024 * 1024, timeout: int = 90,
                             tab=None) -> bytes:
    """降级③：用浏览器页面内 fetch **分块 Range** 取整个文件。

    背景：某些 douyinvod CDN 节点对 Python TLS 栈报 SSL EOF，但浏览器内 fetch
    能正常拿到 206。分块（默认 4MB）避免单次 base64 回传过大导致 run_js 超时。
    首块用 Range 探测 total（content-range）；支持不支持 Range 的服务器（total None 时直接当整块）。
    """
    buf = bytearray()
    start = 0
    total: int | None = None
    guard = 0
    while True:
        guard += 1
        if guard > 4096:
            raise RuntimeError("页内 fetch 分块超过 4096 次，疑似死循环")
        end = start + chunk - 1
        want = end - start + 1
        data, t = _page_fetch_range(session, url, start, end, timeout=timeout, tab=tab)
        if total is None and t is not None:
            total = t
        if not data:
            break
        buf.extend(data)
        start += len(data)
        if total is not None and start >= total:
            break
        if total is None:
            # 无 content-range（服务器不支持 Range）：这一次已拿到整文件，结束。
            break
        if len(data) < want:
            # 返回不足请求块：已到末尾
            break
    if not buf:
        raise RuntimeError("页内 fetch 得到空数据")
    return bytes(buf)


def fetch_bytes(
    session: BrowserSession,
    url: str,
    headers: dict | None = None,
    *,
    path: str | Path | None = None,
    timeout: int = 60,
    chunk: int = 256 * 1024,
    tab=None,
    verify_mp4: bool = True,
) -> bytes:
    """抓取 URL 的二进制内容。

    - 若给出 path：**流式写盘**（先写 .part 再原子替换），避免大视频内存双份驻留，
      默认做 .mp4 magic 校验（verify_mp4=False 时原样落盘，由调用方识别/转换）；
      此时返回 b""（调用方以落盘文件为准）。
    - 若未给 path，仅在内存中返回字节（不落盘）。

    tab：可选，指定用哪个标签页取 cookie / 页内 fetch（多店铺并行时必传，
         否则会取到默认会话那个 profile 的 cookie）。不传 = 旧行为。
    实现走上文所述的降级链 ①②流式下载 ③页内 fetch ④浏览器下载。
    """
    # 兼容防御：play_url 可能是 aigc 等非 URL 标识，绝不能当链接抓取
    if not str(url or "").lower().startswith(("http://", "https://")):
        raise ValueError(f"非法的资源地址：{str(url or '')[:80]!r}")
    req_headers = {
        "User-Agent": _DEFAULT_UA,
        "Referer": f"{urlparse(url).scheme}://{urlparse(url).netloc}/",
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)

    jar = _cookies_from_tab(tab) if tab is not None else _cookies_from_session(session)

    if path is not None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        last_err: Exception | None = None
        done = False

        def _check_magic_bytes(head: bytes) -> None:
            if not verify_mp4 or target.suffix.lower() != ".mp4":
                return
            if len(head) >= 8 and head[4:8] != _MP4_MAGIC:
                try:
                    if target.exists():
                        target.unlink()
                except Exception:  # noqa: BLE001
                    pass
                raise ValueError(
                    f"非法的 MP4（magic 不符，[4:8]={head[4:8]!r}）：{target}"
                )

        # ① requests 流式落盘（若安装且有 cookie）
        if jar and requests is not None:
            try:
                _stream_to_path(
                    _iter_requests_blocks(url, jar, req_headers, timeout, chunk),
                    target, timeout, "requests")
                done = True
            except Exception as e:  # noqa: BLE001
                last_err = e
        # ② urllib 流式落盘
        if not done and jar:
            try:
                _stream_to_path(
                    _iter_urllib_blocks(url, jar, req_headers, timeout, chunk),
                    target, timeout, "urllib")
                done = True
            except Exception as e:  # noqa: BLE001
                last_err = e
        # ①② 成功后读取文件头做 magic 校验
        if done:
            try:
                with open(target, "rb") as f:
                    head = f.read(8)
            except Exception as e:  # noqa: BLE001
                raise ValueError(f"下载文件不可读：{e}")
            _check_magic_bytes(head)
            return b""

        # ③ 页内 fetch（借 Chrome 的 TLS 栈；对 Python TLS 报 SSL EOF 的 CDN 节点有效）
        data: bytes | None = None
        try:
            data = _download_via_page_fetch(session, url, timeout=max(timeout, 45), tab=tab)
        except Exception as e:  # noqa: BLE001
            last_err = e
        if data is not None:
            _check_magic_bytes(data[:8])
            _atomic_write_bytes(target, data)
            return b""

        # ④ 浏览器下载（DrissionGet；拿不到 cookie 或前述都失败时的最后兜底）
        data = _download_via_browser(session, url, target,
                                     timeout=min(max(int(timeout), 10), 30))
        _check_magic_bytes(data[:8])
        _atomic_write_bytes(target, data)
        return b""

    # 未给 path：保持旧行为，仅在内存返回字节
    data: bytes | None = None
    last_err: Exception | None = None

    if jar and requests is not None:
        try:
            data = _download_with_requests(url, jar, req_headers, timeout, chunk)
        except Exception as e:  # noqa: BLE001
            last_err = e
    if data is None and jar:
        try:
            data = _download_with_urllib(url, jar, req_headers, timeout, chunk)
        except Exception as e:  # noqa: BLE001
            last_err = e
    if data is None:
        try:
            data = _download_via_page_fetch(session, url, timeout=max(timeout, 45), tab=tab)
        except Exception as e:  # noqa: BLE001
            last_err = e
    if data is None:
        raise RuntimeError(
            f"未能下载（无 cookie 且未给 path 无法走浏览器下载）：{last_err}"
        )
    return data
