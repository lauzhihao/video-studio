"""视频号资讯卡片素材采集：X 推文卡、网页截图、og:image，外加供文案用的原文。

每张图都是 1080x608 的 RGB PNG（卡片中部 16:9 图片区），卡片和截图里的每个字都来自真实取回的
原文，不手打、不改写：
    tweet_card   api.fxtwitter.com 取推文 JSON，代码画一张白底 X 推文卡（头像、昵称、认证徽标、
                 正文、UTC 时间、互动数），再用无头 Chrome 截图；正文太长按「首段 + Show more」
                 截断（与 X 界面自己的折叠一致）；
    tweet_media  推文自带的图（或视频封面），16:9 裁满或白底居中；
    page_shot    无头 Chrome 打开网页，只截「标题 + 导语」那一列（不带导航、广告横幅、侧栏热榜）缩到
                 1080x608，并丢弃空白/大块纯色/验证码/403 页；
    og_image     解析 og:image / twitter:image，长边 >= 800 才用；
    stat_card    2–3 个数字的数据卡（数字取自素材原文，代码排版），素材图不够时补位。

来源顺序：topic["url"]，再 topic["related_urls"]。失败的 URL 跳过并记 note，不抛异常。

用法：
    python3 -m studio.card_materials gather <topic.json> <out_dir> [--max-images 4]
    python3 -m studio.card_materials tweet-card <status_url> <out.png>
    python3 -m studio.card_materials page-shot <url> <out.png>
    python3 -m studio.card_materials stat-card <stats.json> <out.png> [--source 来源文字]
"""
from __future__ import annotations

import argparse
import base64
import collections
import fcntl
import gzip
import html
import http.client
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from PIL import Image, ImageDraw, ImageOps

from studio import card_video

W, H = 1080, 608
CHROME = os.environ.get("CHROME_BIN") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
FALLBACK_PROXY = "http://127.0.0.1:10808"
CHROME_TIMEOUT = 40           # 无头 Chrome 出文件的最长等待秒数
CHROME_SLOTS = threading.Semaphore(2)   # 批量并发时最多同时开 2 个 Chrome
PAGE_VIEWPORT = (1000, 1400)  # 网页截图视口（CSS px），2x 出图；顶部 1000x562 CSS px 入卡
TEXT_LIMIT = 4000             # 网页正文取前多少字
MAX_URLS = 6                  # 最多处理几个来源 URL
WANT_TEXTS = 3                # 凑够几段原文就不再往后取
MIN_KEEP = 0.65               # 16:9 裁满最少保留多少面积，低于它改白底居中，免得截掉主体
MIN_OG_LONG_SIDE = 800
LINK_ONLY_RATIO = 0.8         # 正文块里链接文字占比达到它就丢（相关文章/推荐榜单，不是本条报道）

X_STATUS_RE = re.compile(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([^/?#]+)/status/(\d+)", re.I)
CHALLENGE_RE = re.compile(
    r"just a moment|attention required|access denied|verify you are human|are you a robot|"
    r"captcha|unusual traffic|enable javascript and cookies|checking your browser|"
    r"403 forbidden|page not found|请完成安全验证|安全验证|访问被拒绝|页面不存在|人机验证",
    re.I,
)

_UA_CACHE: List[str] = []


# ---------------------------------------------------------------------------
# 网络与 Chrome 底层
# ---------------------------------------------------------------------------

def _proxy() -> str:
    return (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
            or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or FALLBACK_PROXY)


def _user_agent() -> str:
    """桌面 Chrome UA，主版本号取本机 Chrome 的，免得被当成 HeadlessChrome 拦。"""
    if not _UA_CACHE:
        major = "141"
        try:
            v = subprocess.run([CHROME, "--version"], capture_output=True, text=True, timeout=15).stdout
            m = re.search(r"(\d+)\.\d+\.\d+\.\d+", v)
            if m:
                major = m.group(1)
        except (OSError, subprocess.SubprocessError):
            pass
        _UA_CACHE.append(f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                         f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")
    return _UA_CACHE[0]


class FetchError(RuntimeError):
    pass


@dataclass
class Fetched:
    body: bytes
    status: int
    ctype: str
    url: str


def http_get(url: str, timeout: int = 25, max_bytes: int = 25_000_000, accept: str = "*/*",
             referer: Optional[str] = None) -> Fetched:
    """GET 一个 URL（走代理、桌面 UA）；HTTP 4xx/5xx 也返回 status 与响应体，网络层失败抛 FetchError。"""
    proxy = _proxy()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    headers = {"User-Agent": _user_agent(), "Accept": accept, "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = opener.open(req, timeout=timeout)
        status = resp.status
    except urllib.error.HTTPError as e:
        resp, status = e, e.code
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise FetchError(f"{type(e).__name__}: {e}") from e
    try:
        body = resp.read(max_bytes + 1)
    except (http.client.HTTPException, OSError) as e:
        raise FetchError(f"读取响应失败 {type(e).__name__}: {e}") from e
    if len(body) > max_bytes:
        raise FetchError(f"响应超过 {max_bytes} 字节")
    if resp.headers.get("Content-Encoding", "").lower() == "gzip":
        try:
            body = gzip.decompress(body)
        except OSError:
            pass
    return Fetched(body, status, resp.headers.get("Content-Type", ""), resp.geturl() if hasattr(resp, "geturl") else url)


def _decode(f: Fetched) -> str:
    enc = "utf-8"
    m = re.search(r"charset=([\w-]+)", f.ctype, re.I)
    if m:
        enc = m.group(1)
    else:
        mb = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", f.body[:4096], re.I)
        if mb:
            enc = mb.group(1).decode("ascii", errors="ignore") or "utf-8"
    try:
        return f.body.decode(enc, errors="replace")
    except LookupError:
        return f.body.decode("utf-8", errors="replace")


def _kill_chrome(proc: subprocess.Popen, user_dir: str) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        time.sleep(0.3)
    subprocess.run(["pkill", "-9", "-f", user_dir], capture_output=True)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _chrome_flags(user_dir: str, size: Tuple[int, int]) -> List[str]:
    return ["--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
            "--no-default-browser-check", "--mute-audio", "--disable-blink-features=AutomationControlled",
            f"--user-data-dir={user_dir}", f"--user-agent={_user_agent()}",
            "--force-device-scale-factor=2", f"--window-size={size[0]},{size[1]}"]


def run_chrome(url: str, screenshot: str, size: Tuple[int, int] = (W, H), timeout: int = CHROME_TIMEOUT) -> bool:
    """无头 Chrome 打开 url（这里只用于本地 file:// 推文卡）并出 2x 截图到 screenshot。

    截图写完后 Chrome 进程不退出，所以轮询输出文件（出现且大小稳定），再杀整个进程组；超时返回 False。
    """
    user_dir = tempfile.mkdtemp(prefix="card_chrome_")
    args = [CHROME, *_chrome_flags(user_dir, size)]
    if not url.startswith("file:"):
        args.append(f"--proxy-server={_proxy()}")
    if os.path.exists(screenshot):
        os.remove(screenshot)
    args += [f"--screenshot={screenshot}", url]
    ok = False
    with CHROME_SLOTS:
        try:
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            shutil.rmtree(user_dir, ignore_errors=True)
            raise
        try:
            deadline, last_size = time.time() + timeout, -1
            while time.time() < deadline:
                time.sleep(0.4)
                size_now = os.path.getsize(screenshot) if os.path.exists(screenshot) else 0
                if size_now > 0 and size_now == last_size:
                    ok = True
                    break
                last_size = size_now
                if proc.poll() is not None:
                    ok = size_now > 0
                    break
        finally:
            _kill_chrome(proc, user_dir)
            shutil.rmtree(user_dir, ignore_errors=True)
    return ok


class _Cdp:
    """最小 CDP 客户端：--remote-debugging-pipe，fd3 写入、fd4 读出，消息以 NUL 结尾（不需要 websocket 库）。"""

    def __init__(self, user_dir: str, size: Tuple[int, int]) -> None:
        to_r, to_w = os.pipe()
        from_r, from_w = os.pipe()
        # 先挪到大号 fd，免得多线程下管道 fd 恰好是 3/4 而在 shell 里互相覆盖
        hi_r = fcntl.fcntl(to_r, fcntl.F_DUPFD, 100)
        hi_w = fcntl.fcntl(from_w, fcntl.F_DUPFD, 100)
        os.close(to_r)
        os.close(from_w)
        script = 'exec "$0" "$@" 3<&%d 4>&%d' % (hi_r, hi_w)
        cmd = ["/bin/sh", "-c", script, CHROME, *_chrome_flags(user_dir, size),
               f"--proxy-server={_proxy()}", "--remote-debugging-pipe"]
        try:
            self.proc = subprocess.Popen(cmd, pass_fds=(hi_r, hi_w), stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            for fd in (to_w, from_r):
                os.close(fd)
            raise
        finally:
            os.close(hi_r)
            os.close(hi_w)
        self._w, self._r = to_w, from_r
        self._buf = b""
        self._next_id = 0
        self.events: List[Dict[str, Any]] = []

    def close(self) -> None:
        for fd in (self._w, self._r):
            try:
                os.close(fd)
            except OSError:
                pass

    def _read_msg(self, deadline: float) -> Optional[Dict[str, Any]]:
        while b"\0" not in self._buf:
            left = deadline - time.time()
            if left <= 0:
                return None
            ready, _, _ = select.select([self._r], [], [], min(left, 1.0))
            if not ready:
                if self.proc.poll() is not None:
                    raise FetchError("Chrome 进程提前退出")
                continue
            chunk = os.read(self._r, 1 << 20)
            if not chunk:
                raise FetchError("Chrome 管道已关闭")
            self._buf += chunk
        raw, self._buf = self._buf.split(b"\0", 1)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, session: Optional[str] = None,
             timeout: float = 30) -> Dict[str, Any]:
        self._next_id += 1
        mid = self._next_id
        msg: Dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        os.write(self._w, json.dumps(msg).encode() + b"\0")
        deadline = time.time() + timeout
        while True:
            m = self._read_msg(deadline)
            if m is None:
                raise FetchError(f"CDP {method} 超时")
            if m.get("id") == mid:
                if "error" in m:
                    raise FetchError(f"CDP {method} 出错：{m['error'].get('message')}")
                return m.get("result") or {}
            self.events.append(m)

    def wait_event(self, name: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while True:
            for i, e in enumerate(self.events):
                if e.get("method") == name:
                    del self.events[i]
                    return True
            m = self._read_msg(deadline)
            if m is None:
                return False
            self.events.append(m)

    def pump(self, seconds: float) -> None:
        """空转读事件 seconds 秒（等页面 JS/横幅渲染），同时不让管道堵住。"""
        deadline = time.time() + seconds
        while time.time() < deadline:
            m = self._read_msg(deadline)
            if m is None:
                break
            self.events.append(m)


# 页内清理：藏掉 cookie/同意弹窗、遮罩、贴底横幅、广告位，解开滚动锁。选择器保守，只动明显的干扰物。
CLEANUP_JS = r"""
(function(){
  var vw=innerWidth, vh=innerHeight, n=0;
  function hide(el){ if(el && el.style){ el.style.setProperty('display','none','important'); n++; } }
  var known=['#onetrust-consent-sdk','#CybotCookiebotDialog','#CybotCookiebotDialogBodyUnderlay','.qc-cmp2-container',
    '[id^="sp_message_container"]','iframe[id^="sp_message_iframe"]','#usercentrics-root','#cmpbox','.cmpbox','#cmpwrapper',
    '#cookie-law-info-bar','.fc-consent-root','.truste_overlay','#didomi-host','.didomi-popup-container','#cookiescript_injected',
    '.cc-window','.cookie-banner','#cookie-banner','#cookieconsent','[class*="cookie-consent"]','[id*="cookie-consent"]',
    '[class*="cookie-banner"]','[id*="cookie-banner"]','[class*="cookiebanner"]','[class*="consent-banner"]','[id*="consent-banner"]',
    '[class*="gdpr"]','[id*="gdpr"]','[aria-modal="true"]','[role="dialog"]','[role="alertdialog"]','.modal-backdrop',
    'ins.adsbygoogle','[id^="google_ads"]','[id^="div-gpt-ad"]','[class*="adslot"]','[class*="ad-slot"]','[class*="advert"]',
    '[id*="advert"]','[class*="banner-ad"]','iframe[src*="doubleclick"]','iframe[src*="googlesyndication"]','[data-ad-slot]',
    '[aria-label="Advertisement" i]','[class*="newsletter-popup"]','[class*="popup"]'];
  known.forEach(function(q){ try{ document.querySelectorAll(q).forEach(function(el){
    if(el===document.body||el===document.documentElement||el.contains(document.querySelector('h1'))) return; hide(el); }); }catch(e){} });
  // 只含 "AD/Advertisement" 字样的广告位：往上爬到只含这几个字的最外层容器再藏
  var labels={'ad':1,'ads':1,'advertisement':1,'sponsored':1,'anzeige':1,'werbung':1,'广告':1};
  document.querySelectorAll('body *').forEach(function(el){
    if(el.children.length===0 && labels[(el.textContent||'').trim().toLowerCase()]){
      var t=(el.textContent||'').trim(), top=el, p=el.parentElement, k=0;
      while(p && p!==document.body && k<5 && (p.textContent||'').trim()===t){ top=p; p=p.parentElement; k++; }
      hide(top);
    }});
  // 泛化：大面积/贴底的 fixed 元素（弹窗、遮罩、付费墙、悬浮条）
  document.querySelectorAll('body *').forEach(function(el){
    var cs=getComputedStyle(el);
    if(cs.display==='none') return;
    if(cs.position==='fixed'){
      var r=el.getBoundingClientRect();
      if((r.width>=0.5*vw && r.height>=0.3*vh) || r.top>=0.45*vh || (r.width>=0.9*vw && r.height>=0.2*vh && r.top>0.3*vh)) hide(el);
    }});
  [document.documentElement, document.body].forEach(function(el){ if(el){
    el.style.setProperty('overflow','auto','important'); el.style.setProperty('position','static','important');
    el.style.setProperty('height','auto','important'); el.classList.remove('modal-open','no-scroll','overflow-hidden','noscroll'); }});
  window.scrollTo(0,0);
  return n;
})()
"""

# 算截图区域：以文章标题（h1）为锚点，只截标题 + 导语所在的那一列，避开顶部导航、广告横幅和侧栏热榜。
# 返回 {title:{x,y,w,h}|null, body:{x,y,w,h}|null}，单位 CSS px，宽高比恒为 16:9；同时藏掉会盖住截图区的 fixed/sticky 元素。
CLIP_JS = r"""
(function(){
  var vw=innerWidth, vh=innerHeight, MINW=560, MAXW=vw;   // 宽列（如 Ars Technica 的 960px）整列都要，不能截掉标题右边
  function vis(el){ var r=el.getBoundingClientRect(), cs=getComputedStyle(el);
    return r.width>40 && r.height>10 && cs.display!=='none' && cs.visibility!=='hidden' && parseFloat(cs.opacity)>0.05; }
  function txt(el){ return (el.innerText||'').replace(/\s+/g,' ').trim(); }
  function box(left,right,top){
    var x0=left-14, x1=right+14, w=x1-x0;
    if(w<MINW){ var c=(x0+x1)/2; x0=c-MINW/2; x1=c+MINW/2; }
    if(x1-x0>MAXW){ x1=x0+MAXW; }
    if(x0<0){ x1-=x0; x0=0; } if(x1>vw){ x0-=(x1-vw); x1=vw; if(x0<0)x0=0; }
    var cw=x1-x0;
    return {x:Math.round(x0), y:Math.max(0,Math.round(top)), w:Math.round(cw), h:Math.round(cw*9/16)};
  }
  var h1s=[].slice.call(document.querySelectorAll('h1')).filter(function(e){
    return vis(e) && txt(e).length>=6 && e.getBoundingClientRect().top<1.6*vh; });
  var h1=null;
  for(var i=0;i<h1s.length;i++){ if(h1s[i].closest('article,main,[role=main]')){ h1=h1s[i]; break; } }
  if(!h1) h1=h1s[0]||null;
  var paras=[].slice.call(document.querySelectorAll('article p, main p, p')).filter(function(p){
    return vis(p) && txt(p).length>=60 && p.getBoundingClientRect().top<3*vh; });
  var out={title:null, body:null}, keep=[];
  if(h1){
    var r=h1.getBoundingClientRect(), left=r.left, right=r.right;
    var near=paras.filter(function(p){ var q=p.getBoundingClientRect();
      return q.top>=r.bottom-4 && q.top<r.bottom+900 && q.left>=left-40 && q.right<=right+120; });
    if(near.length){ var q=near[0].getBoundingClientRect(); left=Math.min(left,q.left); right=Math.max(right,q.right); }
    var chrome=0;
    document.querySelectorAll('header,nav,[role=banner]').forEach(function(el){
      var b=el.getBoundingClientRect();
      if(vis(el) && b.top<=40 && b.bottom<r.top-4 && !el.contains(h1)) chrome=Math.max(chrome,b.bottom); });
    out.title=box(left,right,Math.max(r.top-64,chrome+2));
    keep.push(h1);
  }
  var bp=null;
  if(paras.length){
    bp=paras.filter(function(p){ return p.closest('article,main,[role=main]'); })[0]||paras[0];
    var pr=bp.getBoundingClientRect();
    out.body=box(pr.left,pr.right,pr.top-24);
  }
  // 藏掉会盖住截图区的悬浮元素（粘性导航、分享条、悬浮广告），标题/正文所在的祖先除外
  var rects=[out.title,out.body].filter(Boolean);
  document.querySelectorAll('body *').forEach(function(el){
    var cs=getComputedStyle(el);
    if(cs.position!=='fixed' && cs.position!=='sticky') return;
    if((h1&&el.contains(h1)) || (bp&&el.contains(bp))) return;
    var b=el.getBoundingClientRect();
    var hit=rects.some(function(c){ return b.right>c.x && b.left<c.x+c.w && b.bottom>c.y && b.top<c.y+c.h; });
    if(hit) el.style.setProperty('display','none','important'); });
  window.scrollTo(0,0);
  return JSON.stringify(out);
})()
"""

PROBE_JS = "JSON.stringify({title:document.title||'',text:(document.body?document.body.innerText:'').slice(0,1500),dom:document.documentElement.outerHTML})"


@dataclass
class Rendered:
    png: Optional[bytes]
    dom: str
    title: str
    text: str
    status: int
    png_alt: Optional[bytes] = None   # 备选截图：以正文首段为锚点（标题区不合格时用）


def cdp_render(url: str, *, shot: bool, clean: bool = True, size: Tuple[int, int] = PAGE_VIEWPORT,
               settle: float = 3.0, timeout: int = 70) -> Rendered:
    """无头 Chrome（CDP 管道）打开网页：等加载与横幅出现 → 清理弹窗/广告位 → 取渲染后的 DOM 与可见文字 → 截标题+导语区。

    出错抛 FetchError。整体最长约 timeout 秒。
    """
    user_dir = tempfile.mkdtemp(prefix="card_cdp_")
    cdp: Optional[_Cdp] = None
    with CHROME_SLOTS:
        try:
            cdp = _Cdp(user_dir, size)
            end = time.time() + timeout
            tid = cdp.call("Target.createTarget", {"url": "about:blank"}, timeout=20)["targetId"]
            sid = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True}, timeout=20)["sessionId"]
            cdp.call("Page.enable", session=sid)
            cdp.call("Network.enable", session=sid)
            cdp.call("Emulation.setDeviceMetricsOverride",
                     {"width": size[0], "height": size[1], "deviceScaleFactor": 2, "mobile": False}, session=sid)
            nav = cdp.call("Page.navigate", {"url": url}, session=sid, timeout=30)
            if nav.get("errorText"):
                raise FetchError(f"打不开：{nav['errorText']}")
            cdp.wait_event("Page.loadEventFired", timeout=min(25, max(1, end - time.time())))
            cdp.pump(settle)   # 等 cookie 管理器、懒加载内容渲染
            if clean:
                for _ in range(2):
                    cdp.call("Runtime.evaluate", {"expression": CLEANUP_JS, "returnByValue": True}, session=sid, timeout=15)
                    cdp.pump(0.8)
            status = 0
            for e in cdp.events:
                ep = e.get("params") or {}
                if e.get("method") == "Network.responseReceived" and ep.get("type") == "Document" \
                        and ep.get("frameId") == nav.get("frameId"):
                    status = int(ep["response"].get("status") or 0)   # 取重定向后的最后一次
            probe = cdp.call("Runtime.evaluate", {"expression": PROBE_JS, "returnByValue": True}, session=sid, timeout=20)
            info = json.loads(probe["result"]["value"])
            png = png_alt = None
            if shot:
                # 只截「标题 + 导语」这一列：标题为锚点的区域优先，正文首段为锚点的区域备选；都找不到才截整页顶部
                regions: Dict[str, Any] = {}
                try:
                    r = cdp.call("Runtime.evaluate", {"expression": CLIP_JS, "returnByValue": True}, session=sid, timeout=15)
                    regions = json.loads(r["result"]["value"])
                except (FetchError, KeyError, ValueError):
                    regions = {}
                shots: List[bytes] = []
                for key in ("title", "body"):
                    rg = regions.get(key)
                    if not rg:
                        continue
                    clip = {"x": rg["x"], "y": rg["y"], "width": rg["w"], "height": rg["h"], "scale": 1}
                    cap = cdp.call("Page.captureScreenshot", {"format": "png", "clip": clip, "captureBeyondViewport": True},
                                   session=sid, timeout=30)
                    shots.append(base64.b64decode(cap["data"]))
                if not shots:
                    clip = {"x": 0, "y": 0, "width": size[0], "height": round(size[0] * 9 / 16, 2), "scale": 1}
                    cap = cdp.call("Page.captureScreenshot", {"format": "png", "clip": clip}, session=sid, timeout=30)
                    shots.append(base64.b64decode(cap["data"]))
                png = shots[0]
                png_alt = shots[1] if len(shots) > 1 else None
            return Rendered(png, info["dom"], info["title"], info["text"], status, png_alt)
        finally:
            if cdp is not None:
                cdp.close()
                _kill_chrome(cdp.proc, user_dir)
            shutil.rmtree(user_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 图片工具
# ---------------------------------------------------------------------------

def _flatten(img: Image.Image) -> Image.Image:
    """带透明通道的图压到白底上（codex/推特图常是透明 PNG），统一成 RGB。"""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return img.convert("RGB")


def fit_16x9(img: Image.Image, w: int = W, h: int = H) -> Image.Image:
    """16:9 裁满；比例太离谱（会截掉大半）时改白底居中，免得截掉主体。"""
    img = _flatten(img)
    iw, ih = img.size
    ratio, target = iw / ih, w / h
    keep = target / ratio if ratio > target else ratio / target
    if keep >= MIN_KEEP:
        return ImageOps.fit(img, (w, h), Image.LANCZOS, centering=(0.5, 0.35))
    scale = min(w / iw, h / ih)
    nw, nh = max(1, round(iw * scale)), max(1, round(ih * scale))
    canvas = Image.new("RGB", (w, h), (255, 255, 255))
    canvas.paste(img.resize((nw, nh), Image.LANCZOS), ((w - nw) // 2, (h - nh) // 2))
    return canvas


def looks_blank(img: Image.Image) -> bool:
    """基本空白（一色占 98.5% 以上）或几乎没有对比度，视为无效截图。"""
    small = img.convert("RGB").resize((108, 61), Image.BILINEAR)
    data = small.tobytes()
    counts = collections.Counter((r >> 4, g >> 4, b >> 4) for r, g, b in zip(data[0::3], data[1::3], data[2::3]))
    top = counts.most_common(1)[0][1] / (108 * 61)
    return top >= 0.985


def _download_image(url: str, referer: Optional[str] = None) -> Image.Image:
    f = http_get(url, accept="image/avif,image/webp,image/apng,image/*,*/*;q=0.8", referer=referer)
    if f.status != 200:
        raise FetchError(f"图片 HTTP {f.status}")
    try:
        img = Image.open(BytesIO(f.body))
        img.load()
    except Exception as e:  # PIL 对坏图/不支持格式抛的异常类型很杂
        raise FetchError(f"不是可解码的图片（{f.ctype or '无 Content-Type'}）：{type(e).__name__}") from e
    return img


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 推文卡
# ---------------------------------------------------------------------------

X_LOGO = "M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"
BADGE = "M22.25 12c0-1.43-.88-2.67-2.19-3.34.46-1.39.2-2.9-.81-3.91s-2.52-1.27-3.91-.81c-.66-1.31-1.91-2.19-3.34-2.19s-2.67.88-3.33 2.19c-1.4-.46-2.91-.2-3.92.81s-1.26 2.52-.8 3.91c-1.31.67-2.2 1.91-2.2 3.34s.89 2.67 2.2 3.34c-.46 1.39-.21 2.9.8 3.91s2.52 1.26 3.91.81c.67 1.31 1.91 2.19 3.34 2.19s2.68-.88 3.34-2.19c1.39.45 2.9.2 3.91-.81s1.27-2.52.81-3.91c1.31-.67 2.19-1.91 2.19-3.34zm-11.71 4.2L6.8 12.46l1.41-1.42 2.26 2.26 4.8-5.23 1.47 1.36-6.2 6.77z"
ICONS = {
    "reply": "M21 12a8 8 0 0 1-11.6 7.1L3 20l1.1-4.6A8 8 0 1 1 21 12z",
    "repost": "M17 2l4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3",
    "like": "M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1.1-1.1a5.5 5.5 0 0 0-7.8 7.8l1.1 1.1L12 21.2l7.8-7.8 1.1-1.1a5.5 5.5 0 0 0 0-7.7z",
    "bookmark": "M19 21l-7-5-7 5V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z",
    "views": "M18 20V10M12 20V4M6 20v-6",
}

# 卡片模板：字号与折叠在页内 JS 里实测，避免 Python 侧估字宽。__XX__ 为占位符。
CARD_TEMPLATE = """<!doctype html><html lang="__LANG__"><head><meta charset="utf-8"><style>
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:1080px;height:608px;background:#fff;overflow:hidden}
body{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","Helvetica Neue","PingFang SC",Arial,sans-serif;color:#0f1419;-webkit-font-smoothing:antialiased}
.card{position:relative;width:1080px;height:608px;padding:34px 52px 0 52px}
.head{display:flex;align-items:center;height:96px}
.av{width:88px;height:88px;border-radius:50%;object-fit:cover;flex:none;background:#cfd9de}
.avph{width:88px;height:88px;border-radius:50%;flex:none;background:#cfd9de;color:#536471;font-size:44px;font-weight:700;display:flex;align-items:center;justify-content:center}
.who{margin-left:22px;flex:1;min-width:0;line-height:1.15}
.nm{display:flex;align-items:center;font-size:36px;font-weight:700;white-space:nowrap;overflow:hidden}
.nm span{overflow:hidden;text-overflow:ellipsis}
.nm svg{width:34px;height:34px;margin-left:8px;flex:none}
.hd{font-size:30px;color:#536471;margin-top:4px}
.xl{width:52px;height:52px;flex:none}
.body{position:absolute;left:52px;right:52px;top:152px;overflow:hidden;font-size:52px;line-height:1.3;letter-spacing:-0.005em;overflow-wrap:anywhere;white-space:pre-wrap}
.lk{color:#1d9bf0}
.more{display:block;margin-top:10px;color:#1d9bf0;white-space:normal}
.foot{position:absolute;left:52px;right:52px;bottom:26px}
.ts{font-size:26px;color:#536471;padding-bottom:14px;border-bottom:1px solid #eff3f4}
.stats{display:flex;justify-content:space-between;padding-top:14px;font-size:26px;color:#536471}
.st{display:inline-flex;align-items:center}
.st svg{width:30px;height:30px;margin-right:9px}
</style></head><body><div class="card">
<div class="head">__AVATAR__<div class="who">
<div class="nm"><span>__NAME__</span>__BADGE__</div>
<div class="hd">@__HANDLE__</div></div>
<svg class="xl" viewBox="0 0 24 24"><path fill="#0f1419" d="__XLOGO__"/></svg></div>
<div class="body" id="body"></div>
<div class="foot" id="foot"><div class="ts">__STAMP__ · <b style="color:#0f1419">__VIEWS__</b> Views</div>
<div class="stats">__STATS__</div></div>
</div><script>
(function(){
var T=__TOKENS__;
var body=document.getElementById('body'),foot=document.getElementById('foot');
body.style.height=(foot.offsetTop-body.offsetTop-22)+'px';
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');}
function render(k,ell,more,px){
  body.style.fontSize=px+'px';
  var h='';
  for(var i=0;i<k;i++){var t=esc(T[i][0]);h+=T[i][1]?'<span class="lk">'+t+'</span>':t;}
  if(ell)h=h.replace(/\\s+$/,'')+'\\u2026';
  if(more)h=h.replace(/\\s+$/,'')+'<span class="more" style="font-size:'+Math.max(px-8,28)+'px">Show more</span>';
  body.innerHTML=h;
}
function fits(){return body.scrollHeight<=body.clientHeight+1;}
var N=T.length,px,ends=[];
for(var i=0;i<N;i++){if(/\\n\\s*\\n/.test(T[i][0]))ends.push(i);}
var firstEnd=ends.length?ends[0]:N;
function tryFull(){for(px=52;px>=34;px-=2){render(N,false,false,px);if(fits())return true;}return false;}
function tryFirst(){
  if(!ends.length)return false;
  for(px=52;px>=34;px-=2){
    render(firstEnd,false,true,px);
    if(fits()){
      var best=firstEnd;
      for(var j=1;j<ends.length;j++){render(ends[j],false,true,px);if(fits())best=ends[j];else break;}
      render(best,false,true,px);
      return true;
    }
  }
  return false;
}
function trunc(){
  var lo=1,hi=Math.min(firstEnd,N),best=1;
  while(lo<=hi){var mid=(lo+hi)>>1;render(mid,true,true,34);if(fits()){best=mid;lo=mid+1;}else hi=mid-1;}
  render(best,true,true,34);
}
if(!tryFull()&&!tryFirst())trunc();
})();
</script></body></html>"""

_LINK_RE = re.compile(
    r"(https?://[^\s]+|(?<![\w@])[@#＃]\w+|"
    r"(?<![\w/.@-])(?:[a-z0-9-]+\.)+(?:com|ai|org|net|io|co|dev|app|news|cn|me|xyz|so|tv|md)(?:/[^\s]*)?)",
    re.I,
)
_WORD_RE = re.compile(r"\s+|[^\s⺀-鿿　-〿＀-￯가-힯]+|.", re.S)


def compact(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}K"
    if n >= 1000:
        return f"{n / 1000:.1f}K"
    return str(n)


def parse_x_status(url: str) -> Optional[Tuple[str, str]]:
    m = X_STATUS_RE.match(url or "")
    return (m.group(1), m.group(2)) if m else None


def fetch_tweet(status_url: str) -> Dict[str, Any]:
    """api.fxtwitter.com 取推文 JSON，返回 tweet 对象；取不到抛 FetchError。"""
    parsed = parse_x_status(status_url)
    if not parsed:
        raise FetchError(f"不是 X 帖子链接：{status_url}")
    api = f"https://api.fxtwitter.com/{parsed[0]}/status/{parsed[1]}"
    last = ""
    for attempt in range(2):
        try:
            f = http_get(api, timeout=25, accept="application/json")
            if f.status == 200:
                tw = json.loads(f.body.decode("utf-8")).get("tweet")
                if tw and tw.get("text") is not None:
                    return tw
                last = "fxtwitter 返回里没有 tweet"
            else:
                last = f"fxtwitter HTTP {f.status}"
                if f.status in (401, 403, 404, 410):
                    break
        except (FetchError, ValueError) as e:
            last = str(e)
        time.sleep(1.5)
    raise FetchError(f"取推文失败：{last}")


def tweet_display_text(tw: Dict[str, Any]) -> str:
    """推文正文：链接换成 X 界面里的显示形式，去掉图片/视频短链，行尾空白与多余空行收掉。"""
    text = tw.get("text") or ""
    raw = tw.get("raw_text") or {}
    for fc in raw.get("facets") or []:
        rep = fc.get("replacement")
        if not rep:
            continue
        if fc.get("type") == "media":
            text = text.replace(rep, "")
        elif fc.get("type") == "url":
            text = text.replace(rep, fc.get("display") or rep)
    text = re.sub(r"https?://(?:x|twitter)\.com/\S+/(?:photo|video)/\d+", "", text)
    text = text.replace("\r\n", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _tokens(text: str) -> List[List[Any]]:
    """把正文切成 [片段, 是否链接] 的小块：西文按词、中日韩按字，页内 JS 据此按块截断。"""
    out: List[List[Any]] = []
    pos = 0
    segs: List[Tuple[str, int]] = []
    for m in _LINK_RE.finditer(text):
        link = m.group(0)
        trail = re.search(r"[)\]，。,.;!?]+$", link)
        end = m.end() - (len(trail.group(0)) if trail else 0)
        if m.start() > pos:
            segs.append((text[pos:m.start()], 0))
        segs.append((text[m.start():end], 1))
        pos = end
    if pos < len(text):
        segs.append((text[pos:], 0))
    for seg, is_link in segs:
        for tok in _WORD_RE.findall(seg):
            out.append([tok, is_link])
    return out


def _avatar_data_uri(tw: Dict[str, Any], raw_dir: Optional[Path]) -> Optional[str]:
    url = ((tw.get("author") or {}).get("avatar_url")) or ""
    if not url:
        return None
    for cand in (url.replace("_200x200", "_400x400"), url):
        try:
            f = http_get(cand, timeout=20, max_bytes=3_000_000, accept="image/*")
        except FetchError:
            continue
        if f.status != 200 or not f.body:
            continue
        mime = f.ctype.split(";")[0].strip() or "image/jpeg"
        if raw_dir:
            (raw_dir / f"avatar_{tw.get('id', 'x')}.img").write_bytes(f.body)
        return f"data:{mime};base64," + base64.b64encode(f.body).decode()
    return None


def build_tweet_card_html(tw: Dict[str, Any], avatar: Optional[str]) -> str:
    """推文卡 HTML：正文、昵称、时间、数字全部取自 fxtwitter 的 JSON。"""
    au = tw.get("author") or {}
    ver = au.get("verification") or {}
    badge_color = None
    if ver.get("type") == "organization":
        badge_color = "#e2b719"
    elif ver.get("type") == "government":
        badge_color = "#829aab"
    elif ver.get("verified") or ver.get("type") == "individual":
        badge_color = "#1d9bf0"
    badge = (f'<svg viewBox="0 0 22 22"><path fill="{badge_color}" d="{BADGE}"/></svg>' if badge_color else "")
    name = au.get("name") or au.get("screen_name") or ""
    avatar_html = (f'<img class="av" src="{avatar}">' if avatar
                   else f'<div class="avph">{html.escape(name[:1].upper())}</div>')
    try:
        dt = datetime.strptime(tw["created_at"], "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
        stamp = dt.strftime("%-I:%M %p") + " UTC · " + dt.strftime("%b %-d, %Y")
    except (KeyError, ValueError):
        stamp = "UTC"

    def stat(icon: str, val: int) -> str:
        return (f'<span class="st"><svg viewBox="0 0 24 24" fill="none" stroke="#536471" stroke-width="2" '
                f'stroke-linecap="round" stroke-linejoin="round"><path d="{ICONS[icon]}"/></svg>{compact(val)}</span>')

    def num(key: str) -> int:
        v = tw.get(key)
        return int(v) if isinstance(v, (int, float)) else 0

    lang = (tw.get("lang") or "en").lower()
    lang = "zh-CN" if lang.startswith("zh") else lang.split("-")[0] or "en"
    tokens = json.dumps(_tokens(tweet_display_text(tw)), ensure_ascii=True).replace("</", "<\\/")
    repl = {
        "__LANG__": lang, "__AVATAR__": avatar_html, "__NAME__": html.escape(name), "__BADGE__": badge,
        "__HANDLE__": html.escape(au.get("screen_name") or ""), "__XLOGO__": X_LOGO, "__STAMP__": stamp,
        "__VIEWS__": compact(num("views")),
        "__STATS__": "".join(stat(i, num(k)) for i, k in (("reply", "replies"), ("repost", "retweets"),
                                                             ("like", "likes"), ("bookmark", "bookmarks"),
                                                             ("views", "views"))),
        "__TOKENS__": tokens,
    }
    doc = CARD_TEMPLATE
    for key, val in repl.items():
        doc = doc.replace(key, val)
    return doc


def tweet_card(status_url: str, png: str, tweet: Optional[Dict[str, Any]] = None,
               raw_dir: Optional[str] = None) -> Dict[str, Any]:
    """出推文卡 PNG（1080x608 RGB），返回推文 dict；失败抛 FetchError。raw_dir 存 JSON/HTML/2x 截图便于复核。"""
    tw = tweet or fetch_tweet(status_url)
    raw = Path(raw_dir) if raw_dir else Path(tempfile.mkdtemp(prefix="card_tw_"))
    raw.mkdir(parents=True, exist_ok=True)
    tid = str(tw.get("id") or "tweet")
    (raw / f"tweet_{tid}.json").write_text(json.dumps({"tweet": tw}, ensure_ascii=False, indent=1), encoding="utf8")
    doc_path = raw / f"tweet_{tid}.html"
    doc_path.write_text(build_tweet_card_html(tw, _avatar_data_uri(tw, raw)), encoding="utf8")
    shot = str(raw / f"tweet_{tid}_2x.png")
    if not run_chrome(doc_path.resolve().as_uri(), screenshot=shot, size=(W, H), timeout=CHROME_TIMEOUT):
        raise FetchError("推文卡 Chrome 截图超时")
    Image.open(shot).convert("RGB").resize((W, H), Image.LANCZOS).save(png)
    if not raw_dir:
        shutil.rmtree(raw, ignore_errors=True)
    return tw


def tweet_media(tweet: Dict[str, Any], png: str) -> str:
    """推文自带图（没有图就用视频封面）→ 16:9；返回来源说明，没有可用媒体抛 FetchError。"""
    media = tweet.get("media") or {}
    photos = media.get("photos") or [m for m in (media.get("all") or []) if m.get("type") == "photo"]
    if photos:
        url, what = photos[0].get("url"), "推文图片"
    else:
        vids = media.get("videos") or []
        thumb = next((v.get("thumbnail_url") for v in vids if v.get("thumbnail_url")), None)
        if not thumb:
            raise FetchError("推文没有图片或视频封面")
        url, what = thumb, "推文视频封面"
    if not url:
        raise FetchError("推文媒体缺 url")
    fit_16x9(_download_image(url)).save(png)
    return f"{what} {url}"


# ---------------------------------------------------------------------------
# 网页：正文、og、截图
# ---------------------------------------------------------------------------

class _PageParser(HTMLParser):
    """一遍扫出 <title>、<meta>、正文块。正文取 p/h1-h4/li/blockquote/figcaption，优先 article/main 内的。"""

    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "iframe",
            "template", "button", "select", "textarea"}
    BLOCK = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "figcaption"}
    VOID = {"meta", "link", "br", "img", "input", "hr", "source", "area", "base", "col", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.metas: Dict[str, str] = {}
        self.blocks: List[Tuple[str, str, bool]] = []   # (tag, text, in_article)
        self.loose: List[str] = []
        self._in_title = False
        self._skip = 0
        self._art = 0
        self._cur_tag: Optional[str] = None
        self._buf: List[str] = []
        self._a = 0            # 当前是否在 <a> 里
        self._link_chars = 0   # 当前块里链接文字的字数

    def _flush(self) -> None:
        if self._cur_tag:
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            plain_len = len(re.sub(r"\s+", "", text))
            # 整块几乎全是链接文字的（相关文章、推荐阅读、侧栏榜单）不是本条报道的内容，h1 除外
            link_only = plain_len > 0 and self._link_chars / plain_len >= LINK_ONLY_RATIO and self._cur_tag != "h1"
            if text and not link_only:
                self.blocks.append((self._cur_tag, text, self._art > 0))
        self._cur_tag, self._buf, self._link_chars = None, [], 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a and key not in self.metas:
                self.metas[key] = a["content"]
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "a":
            self._a += 1
        if tag in self.VOID:
            if tag == "br" and self._cur_tag:
                self._buf.append(" ")
            return
        if tag in self.SKIP:
            self._skip += 1
            return
        if tag in ("article", "main"):
            self._art += 1
        if tag in self.BLOCK and not self._skip:
            self._flush()
            self._cur_tag = tag

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
            return
        if tag == "a":
            self._a = max(0, self._a - 1)
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag in self.BLOCK:
            self._flush()
        if tag in ("article", "main"):
            self._art = max(0, self._art - 1)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        if self._cur_tag:
            self._buf.append(data)
            if self._a:
                self._link_chars += len(re.sub(r"\s+", "", data))
        elif len(data.strip()) >= 40:
            self.loose.append(re.sub(r"\s+", " ", data).strip())

    def close(self) -> None:
        super().close()
        self._flush()


@dataclass
class Page:
    url: str
    final_url: str = ""
    status: int = 0
    ctype: str = ""
    title: str = ""
    metas: Dict[str, str] = field(default_factory=dict)
    text: str = ""          # 标题 + 摘要 + 正文，前 TEXT_LIMIT 字
    body_len: int = 0       # 纯正文长度（不含标题摘要），判断要不要用 Chrome 渲染后再取
    blocked: str = ""       # 非空 = 不可用及原因
    via: str = "http"
    error: str = ""
    shot_png: Optional[bytes] = None   # load_page(shot=True) 时 Chrome 渲染出的标题+导语区截图（2x PNG 字节）
    shot_alt_png: Optional[bytes] = None   # 备选截图（以正文首段为锚点），主截图不合格时用
    shot_error: str = ""               # 没有截图的原因


def _parse_page(raw_html: str) -> Tuple[str, Dict[str, str], str, int]:
    p = _PageParser()
    try:
        p.feed(raw_html)
        p.close()
    except Exception:  # HTMLParser 遇到畸形标记偶尔抛错，取已解析的部分即可
        pass
    title = html.unescape((p.metas.get("og:title") or p.title or "")).strip()
    title = re.sub(r"\s+", " ", title)
    art = [b for b in p.blocks if b[2]]
    chosen = art if sum(len(b[1]) for b in art) >= 400 else p.blocks
    lines: List[str] = []
    seen = set()
    for tag, text, _ in chosen:
        need = 6 if tag.startswith("h") else 20
        if len(text) < need or text in seen:
            continue
        seen.add(text)
        lines.append(text)
    if sum(len(x) for x in lines) < 200:
        lines += [x for x in p.loose if x not in seen]
    body = "\n".join(lines)
    head: List[str] = []
    if title:
        head.append(f"标题：{title}")
    desc = (p.metas.get("og:description") or p.metas.get("description") or "").strip()
    if desc:
        head.append("摘要：" + desc.replace("\n", " "))
    pub = p.metas.get("article:published_time") or p.metas.get("og:updated_time") or ""
    if pub:
        head.append(f"发布时间：{pub}")
    text = "\n".join(head + [body]).strip()
    return title, p.metas, text[:TEXT_LIMIT], len(body)


def _blocked_reason(status: int, title: str, text: str) -> str:
    if status >= 400:
        return f"HTTP {status}"
    m = CHALLENGE_RE.search((title + "\n" + text[:600]))
    return f"疑似验证码/拦截页（命中「{m.group(0)}」）" if m else ""


def load_page(url: str, allow_chrome: bool = True, shot: bool = False) -> Page:
    """取网页 HTML 并解析；必要时用无头 Chrome 渲染。

    urllib 被拦（401/403/429/5xx、验证码页）、正文太少（多半是 JS 渲染），或需要截图（shot=True）时，
    走一次 Chrome：清掉弹窗/广告位后截顶部（page.shot_png），并用渲染后的 DOM 补正文。
    404/410 这类确定不存在的不重试。
    """
    page = Page(url=url, final_url=url)
    raw_html = ""
    try:
        f = http_get(url, timeout=25, max_bytes=6_000_000, accept="text/html,application/xhtml+xml,*/*;q=0.8")
        page.status, page.ctype, page.final_url = f.status, f.ctype, f.url
        if "pdf" in f.ctype.lower() or f.ctype.lower().startswith(("image/", "video/", "audio/")):
            page.blocked = f"非网页内容（{f.ctype.split(';')[0]}）"
            return page
        raw_html = _decode(f)
    except FetchError as e:
        page.error = str(e)
    if raw_html:
        page.title, page.metas, page.text, page.body_len = _parse_page(raw_html)
        page.blocked = _blocked_reason(page.status, page.title, page.text)
    else:
        page.blocked = f"HTTP {page.status}" if page.status else (page.error or "取不到网页")
    if allow_chrome and page.status not in (404, 410) and (page.blocked or page.body_len < 300 or shot):
        try:
            r = cdp_render(url, shot=shot)
        except FetchError as e:
            page.shot_error = f"Chrome 渲染失败：{e}"
        else:
            rblock = _blocked_reason(r.status or 200, r.title, r.text)
            if rblock:
                page.shot_error = f"渲染页{rblock}"
            else:
                title, metas, text, body_len = _parse_page(r.dom)
                page.shot_png, page.shot_alt_png = r.png, r.png_alt
                if page.blocked or body_len > page.body_len:
                    # urllib 拿到的是被拦页面时它的 meta 不可信，只用 Chrome 的；否则以 urllib 的 meta 为主
                    page.metas = metas if page.blocked else {**metas, **page.metas}
                    page.title, page.text, page.body_len = title, text, body_len
                    page.status, page.blocked, page.via = 200, "", "chrome"
    if not page.blocked and not page.text:
        page.blocked = "网页没有可读内容"
    if shot and page.shot_png is None and not page.shot_error:
        page.shot_error = page.blocked or "没有截图"
    return page


def max_flat_band(img: Image.Image) -> float:
    """最长的一段连续「纯色行」占图高的比例。截图里大块空白（黑底占位、留白）会让它变大；
    正常文字行之间的行距只有几十像素，不会超过 0.2。"""
    g = img.convert("L")
    run = best = 0
    for y in range(g.height):
        lo, hi = g.crop((0, y, g.width, y + 1)).getextrema()
        if hi - lo <= 14:
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best / g.height


def shot_reject_reason(img: Image.Image) -> str:
    """网页截图是否可用：空白、或含超过 20% 图高的连续大块纯色区都不要，返回原因，可用返回空串。"""
    if looks_blank(img):
        return "截图基本空白（可能是验证码/加载失败页）"
    band = max_flat_band(img)
    if band > 0.2:
        return f"截图里有 {band:.0%} 图高的连续纯色空白，读不出内容"
    return ""


def page_shot(url: str, png: str, raw_dir: Optional[str] = None, page: Optional[Page] = None) -> str:
    """无头 Chrome 截网页里「标题 + 导语」这一列（已清弹窗/广告位、避开导航和侧栏）；
    主截图不合格就换以正文首段为锚点的备选；都不合格抛 FetchError，成功返回 note。"""
    page = page or load_page(url, allow_chrome=True, shot=True)
    if page.shot_png is None:
        raise FetchError(page.shot_error or "没有截图")
    host = re.sub(r"[^a-z0-9]+", "-", (urlparse(url).netloc or "page").lower()).strip("-")
    reasons: List[str] = []
    for tag, blob in (("title", page.shot_png), ("body", page.shot_alt_png)):
        if not blob:
            continue
        if raw_dir:
            Path(raw_dir).mkdir(parents=True, exist_ok=True)
            (Path(raw_dir) / f"{host}_{tag}_2x.png").write_bytes(blob)
        im = Image.open(BytesIO(blob)).convert("RGB")
        out = im.resize((W, H), Image.LANCZOS)
        why = shot_reject_reason(out)
        if why:
            reasons.append(f"{tag} 区：{why}")
            continue
        out.save(png)
        anchor = "标题+导语" if tag == "title" else "正文首段"
        return (f"Chrome 无头渲染 @2x（已清 cookie 弹窗/广告位、去掉导航与侧栏），"
                f"截{anchor}区 {im.width}x{im.height} 缩到 {W}x{H}")
    raise FetchError("；".join(reasons) or "没有可用截图")


_BAD_OG_NAME = re.compile(r"favicon|sprite|placeholder|default[-_]?(?:og|share|social)", re.I)


def og_image(url: str, png: str, page: Optional[Page] = None) -> str:
    """取 og:image / twitter:image，长边 >= 800 才用；返回来源说明，不合格抛 FetchError。"""
    page = page or load_page(url, allow_chrome=False)
    src = ""
    for key in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
        if page.metas.get(key):
            src = urljoin(page.final_url or url, html.unescape(page.metas[key].strip()))
            break
    if not src:
        raise FetchError("页面没有 og:image / twitter:image")
    if _BAD_OG_NAME.search(urlparse(src).path):
        raise FetchError(f"og:image 像站点通用图，跳过：{src}")
    img = _download_image(src, referer=url)
    if max(img.size) < MIN_OG_LONG_SIDE:
        raise FetchError(f"og:image 太小（{img.size[0]}x{img.size[1]} < 长边 {MIN_OG_LONG_SIDE}）")
    fit_16x9(img).save(png)
    return f"og 图 {src}（原图 {img.size[0]}x{img.size[1]}）"


# ---------------------------------------------------------------------------
# 数据卡：只含素材原文里的数字
# ---------------------------------------------------------------------------

STAT_BG = (247, 248, 252)
STAT_ACCENT = (233, 53, 188)
STAT_INK = (28, 24, 44)
STAT_MUTED = (110, 108, 130)
STAT_LINE = (222, 222, 236)


def _split_value(value: str) -> Tuple[str, str, str]:
    """「约 82 亿美元」→ ("约", "82", "亿美元")；没有数字就整段当单位行。"""
    m = re.match(r"^([^\d]*)(\d[\d,.]*)\s*(.*)$", value.strip())
    return (m.group(1).strip(), m.group(2), m.group(3).strip()) if m else ("", "", value.strip())


def stat_card(stats: List[Dict[str, str]], png: str, source: str = "") -> str:
    """画一张 1080x608 数据卡：2–3 列，每列 大号数字 + 单位 + 说明。

    stats 每项 {"value": "1500 亿美元", "label": "追加回购授权"}；数字和说明由调用方保证取自素材原文
    （card_copy 的 stats 已做数字对账），这里只排版，不改写。source 是页脚「来源：…」的文字。返回说明。"""
    items = [x for x in stats if str(x.get("value") or "").strip() and str(x.get("label") or "").strip()]
    if not 2 <= len(items) <= 3:
        raise ValueError(f"数据卡要 2–3 项，现有 {len(items)} 项")
    img = Image.new("RGB", (W, H), STAT_BG)
    d = ImageDraw.Draw(img)
    heavy, bold = card_video.FONT_HEAVY, card_video.FONT_BOLD
    d.rectangle((64, 52, 72, 92), fill=STAT_ACCENT)
    d.text((92, 72), "关键数字", font=card_video._font(bold, 38), fill=STAT_INK, anchor="lm")
    margin, n = 64, len(items)
    col_w = (W - 2 * margin) / n
    base_y = 292
    for i, it in enumerate(items):
        cx = margin + col_w * (i + 0.5)
        if i:
            x = margin + col_w * i
            d.line((x, 150, x, 500), fill=STAT_LINE, width=2)
        pre, num, unit = _split_value(it["value"])
        size = 130
        pre_f = card_video._font(bold, 46)
        while True:
            num_f = card_video._font(heavy, size)
            total = (pre_f.getlength(pre) + 8 if pre else 0) + num_f.getlength(num or unit)
            if total <= col_w - 44 or size <= 56:
                break
            size -= 4
        x = cx - total / 2
        if pre:
            d.text((x, base_y), pre, font=pre_f, fill=STAT_MUTED, anchor="ls")
            x += pre_f.getlength(pre) + 8
        d.text((x, base_y), num or unit, font=num_f, fill=STAT_ACCENT, anchor="ls")
        y = base_y + 24
        if num and unit:
            uf = card_video._font(bold, 46)
            while uf.getlength(unit) > col_w - 30 and uf.size > 28:
                uf = card_video._font(bold, uf.size - 2)
            d.text((cx, y + 26), unit, font=uf, fill=STAT_INK, anchor="mm")
            y += 60
        lf = card_video._font(bold, 36)
        while lf.getlength(it["label"]) > col_w - 30 and lf.size > 24:
            lf = card_video._font(bold, lf.size - 2)
        d.text((cx, y + 40), it["label"], font=lf, fill=STAT_MUTED, anchor="mm")
    if source:
        d.text((64, H - 44), "来源：" + source, font=card_video._font(bold, 26), fill=STAT_MUTED, anchor="lm")
    img.save(png)
    return f"代码绘制的数据卡，{n} 个数字取自素材原文" + (f"（{source}）" if source else "")


# ---------------------------------------------------------------------------
# gather
# ---------------------------------------------------------------------------

def _tweet_source_text(tw: Dict[str, Any], url: str) -> str:
    au = tw.get("author") or {}
    ver = (au.get("verification") or {}).get("type") or ""
    head = (f"X 帖 @{au.get('screen_name', '')}（{au.get('name', '')}"
            f"{'，' + ver + ' 认证' if ver else ''}）UTC 发布于 {tw.get('created_at', '')}；"
            f"点赞 {tw.get('likes', 0)}、转发 {tw.get('retweets', 0)}、浏览 {tw.get('views', 0)}：")
    parts = [head + "\n" + tweet_display_text(tw)]
    q = tw.get("quote")
    if isinstance(q, dict) and q.get("text"):
        qa = q.get("author") or {}
        parts.append(f"该帖引用的帖子，@{qa.get('screen_name', '')}（{qa.get('name', '')}）：\n{q['text']}")
    card = tw.get("card")
    if isinstance(card, dict) and (card.get("title") or card.get("description")):
        parts.append(f"帖内链接卡片（{card.get('domain', '')}）：{card.get('title', '')} —— {card.get('description', '')}")
    art = tw.get("article")
    if isinstance(art, dict):
        blocks = ((art.get("content") or {}).get("blocks")) or []
        body = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("text"))
        parts.append(f"X 文章：{art.get('title', '')}\n{art.get('preview_text', '')}\n{body}".strip())
    return "\n\n".join(parts)[:TEXT_LIMIT + 800]


def gather(topic: Dict[str, Any], out_dir: str, max_images: int = 4) -> Dict[str, Any]:
    """为一个选题收集素材图与原文。图放 out_dir/img/NN.png 并写 img/sources.json，原始取回物放 out_dir/raw/。

    返回 {"images": [相对 out_dir 的路径], "sources": [{path, kind, from_url, note}],
          "source_texts": [{url, text}], "notes": [失败/跳过说明]}。
    """
    out = Path(out_dir)
    img_dir, raw_dir = out / "img", out / "raw"
    img_dir.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in img_dir.glob("[0-9][0-9].png"):
        old.unlink()

    urls: List[str] = []
    for u in [topic.get("url")] + list(topic.get("related_urls") or []):
        if u and u not in urls:
            urls.append(u)
    urls = urls[:MAX_URLS]

    images: List[str] = []
    sources: List[Dict[str, str]] = []
    texts: List[Dict[str, str]] = []
    notes: List[str] = []
    records: List[Dict[str, Any]] = []

    def room() -> bool:
        return len(images) < max_images

    def accept(kind: str, from_url: str, note: str, make: Callable[[str], Optional[str]]) -> bool:
        """make(png_path) 写出图并返回补充说明；成功才占用编号。"""
        if not room():
            return False
        rel = f"img/{len(images) + 1:02d}.png"
        try:
            extra = make(str(out / rel))
        except Exception as e:  # 单个素材失败只记 note，绝不抛出
            notes.append(f"{from_url} {kind} 失败：{type(e).__name__}: {e}")
            (out / rel).unlink(missing_ok=True)
            return False
        images.append(rel)
        sources.append({"path": rel, "kind": kind, "from_url": from_url, "note": (note + (" " + extra if extra else "")).strip()})
        records.append({"file": rel, "kind": kind, "from_url": from_url, "note": sources[-1]["note"], "fetched_at_utc": _now()})
        return True

    for url in urls:
        if not room() and len(texts) >= WANT_TEXTS:
            break
        try:
            if parse_x_status(url):
                tw = fetch_tweet(url)
                texts.append({"url": url, "text": _tweet_source_text(tw, url)})
                if room():
                    def make_card(p: str, tw=tw, url=url) -> Optional[str]:
                        tweet_card(url, p, tweet=tw, raw_dir=str(raw_dir))
                        return None
                    accept("tweet_card", url, f"@{(tw.get('author') or {}).get('screen_name', '')} 推文卡，正文/时间/数字取自 fxtwitter。", make_card)
                if room() and ((tw.get("media") or {}).get("photos") or (tw.get("media") or {}).get("videos")):
                    accept("tweet_media", url, "推文自带媒体。", lambda p, tw=tw: tweet_media(tw, p))
                continue
            if urlparse(url).netloc.lower().endswith(("x.com", "twitter.com")):
                notes.append(f"{url} 不是具体帖子链接，跳过")
                continue
            page = load_page(url, allow_chrome=True, shot=room())
            if page.blocked:
                notes.append(f"{url} 网页不可用：{page.blocked}")
                continue
            if page.text and len(texts) < WANT_TEXTS + 1:
                texts.append({"url": url, "text": page.text})
            if room():
                accept("page_shot", url, f"网页截图（{page.title[:40]}）。", lambda p, url=url, pg=page: page_shot(url, p, raw_dir=str(raw_dir), page=pg))
            if room():
                accept("og_image", url, "网页 og 图。", lambda p, url=url, pg=page: og_image(url, p, page=pg))
        except Exception as e:  # 一个来源整体失败不影响后面的来源
            notes.append(f"{url} 失败：{type(e).__name__}: {e}")

    (img_dir / "sources.json").write_text(json.dumps({
        "topic": topic.get("title") or topic.get("original_title") or "",
        "prepared_at_utc": _now(),
        "images": records,
        "notes": notes,
    }, ensure_ascii=False, indent=2), encoding="utf8")
    return {"images": images, "sources": sources, "source_texts": texts, "notes": notes}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m studio.card_materials", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gather", help="按 topic.json 收集素材图与原文")
    g.add_argument("topic_json")
    g.add_argument("out_dir")
    g.add_argument("--max-images", type=int, default=4)
    t = sub.add_parser("tweet-card", help="单条 X 帖 → 推文卡 PNG")
    t.add_argument("status_url")
    t.add_argument("out_png")
    s = sub.add_parser("page-shot", help="单个网页 → 标题+导语区截图 PNG")
    s.add_argument("url")
    s.add_argument("out_png")
    k = sub.add_parser("stat-card", help="stats.json（[{value,label}]）→ 数据卡 PNG")
    k.add_argument("stats_json")
    k.add_argument("out_png")
    k.add_argument("--source", default="")
    a = ap.parse_args(argv)
    if a.cmd == "gather":
        topic = json.loads(Path(a.topic_json).read_text(encoding="utf8"))
        res = gather(topic, a.out_dir, max_images=a.max_images)
        print(json.dumps({**res, "source_texts": [{"url": x["url"], "chars": len(x["text"])} for x in res["source_texts"]]},
                         ensure_ascii=False, indent=2))
    elif a.cmd == "tweet-card":
        tw = tweet_card(a.status_url, a.out_png)
        print("OK", a.out_png, "@" + (tw.get("author") or {}).get("screen_name", ""))
    elif a.cmd == "stat-card":
        print("OK", stat_card(json.loads(Path(a.stats_json).read_text(encoding="utf8")), a.out_png, a.source))
    else:
        print("OK", page_shot(a.url, a.out_png))
    return 0


if __name__ == "__main__":
    sys.exit(main())
