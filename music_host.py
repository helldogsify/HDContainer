# -*- coding: utf-8 -*-
"""«My PC» music (radio 1.21): the user's own VK / Yandex Music played by a hidden Chrome on the
PC that is signed in to them, its sound taken from a silent audio endpoint and sent to the
device that listens (over the encrypted Devices link) or played right here.

User rulings (2026-12-04): «давай сделаем Яндекс Музыку Маши, мой ВК»; «это должно минимально
нагружать основной ПК. Супер лёгкая». So the browser exists only while such a station plays
(closed IDLE_S after the last listener), one tab, no images, no GPU; its sound goes to a
silent endpoint (setSinkId) and is captured with plain WASAPI loopback of that endpoint.
"""
import os
import re
import json
import time
import base64
import socket
import struct
import ctypes
import audioop
import secrets
import threading
import traceback
import subprocess
import urllib.parse
import urllib.request
from ctypes import wintypes

# ---------------------------------------------------------------------------
#  Sources: page, how to start it, what «next» means
# ---------------------------------------------------------------------------
SOURCES = {
    # VK: «Слушать VK Микс» (recommendations radio) and the user's own tracks shuffled
    "vk-mix": {"url": "https://vk.com/audios0", "start": "vk_mix"},
    "vk-my": {"url": "https://vk.com/audios0", "start": "vk_my"},
    # Yandex Music: «Моя волна» and «Мне нравится» shuffled
    # (user 2026-12-04: «там тоже должно быть два варианта волны «Мне нравится» и «Моя волна»»)
    "ya-wave": {"url": "https://music.yandex.ru/", "start": "ya_wave"},
    "ya-likes": {"url": "https://music.yandex.ru/collection", "start": "ya_likes"},
}

SINK_LABEL = "Steam Streaming Speakers"     # a silent endpoint present on the host (Steam)
# user 2026-12-04: «если выключено на всех устройствах, то и с основного пк выключиться должно…
# никаких фоновых процессов или браузеров. наглухо»: closed a few seconds after the last listener
# (only a station switch between two «Мой ПК» stations reuses it)
IDLE_S = 8
VIEW_IDLE_S = 60                            # the remote view of the browser (sign-in) keeps it longer
CDP_PORT = 9341

HOOK_JS = r"""
(() => {
  if (window.__hdc) return;
  const H = window.__hdc = {media: [], ac: [], ms: {}, sink: ''};
  const ms = navigator.mediaSession;
  if (ms && ms.setActionHandler) {
    const o = ms.setActionHandler.bind(ms);
    ms.setActionHandler = (a, f) => { H.ms[a] = f; try { return o(a, f); } catch (e) {} };
  }
  const route = (x) => { if (H.sink && x.setSinkId && x.sinkId !== H.sink) x.setSinkId(H.sink).catch(() => {}); };
  const op = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () {
    if (!H.media.includes(this)) H.media.push(this);
    route(this);
    return op.apply(this, arguments);
  };
  const AC = window.AudioContext;
  if (AC) {
    const W = function (o) { const c = new AC(o); H.ac.push(c); route(c); return c; };
    W.prototype = AC.prototype;
    window.AudioContext = W;
    window.webkitAudioContext = W;
  }
  H.setSink = async (label) => {
    let ds = await navigator.mediaDevices.enumerateDevices();
    if (!ds.some(d => d.kind === 'audiooutput' && d.deviceId && d.label)) {
      try { (await navigator.mediaDevices.getUserMedia({audio: true})).getTracks().forEach(t => t.stop()); } catch (e) {}
      ds = await navigator.mediaDevices.enumerateDevices();
    }
    const d = ds.find(d => d.kind === 'audiooutput' && d.label.includes(label));
    if (!d) return 'no-device';
    H.sink = d.deviceId;
    H.media.forEach(route); H.ac.forEach(route);
    return 'ok';
  };
  H.now = () => {
    const m = navigator.mediaSession && navigator.mediaSession.metadata;
    return m ? ((m.artist ? m.artist + ' — ' : '') + (m.title || '')) : '';
  };
  H.playing = () => H.media.some(m => !m.paused && !m.ended && m.readyState > 2);
  H.busy = () => H.media.some(m => !m.paused && !m.ended && !String(m.currentSrc || '').startsWith('data:'));
  H.act = (a) => { const f = H.ms[a]; if (f) { try { f({action: a}); return true; } catch (e) {} } return false; };
  H.clickText = (re) => {
    const r = new RegExp(re, 'i');
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = w.nextNode())) {
      if (r.test(n.textContent.trim())) {
        const e = n.parentElement;
        (e.closest('button,[role=button],a,[tabindex]') || e).click();
        return true;
      }
    }
    return false;
  };
  H.clickNear = (textRe, btnRe) => {
    // the button of a block found by its heading: the nearest ancestor of the text with such a button
    const r = new RegExp(textRe, 'i'), rb = new RegExp(btnRe, 'i');
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = w.nextNode())) {
      if (!r.test(n.textContent.trim())) continue;
      for (let e = n.parentElement, i = 0; e && i < 6; e = e.parentElement, i++) {
        const bs = [...e.querySelectorAll('button,[role=button]')];
        if (bs.length > 12) break;
        const b = bs.find(b => rb.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));
        if (b) { b.click(); return true; }
      }
    }
    return false;
  };
  H.clickRandom = (re, first) => {
    // a random one of the first `first` matching buttons (a random track of «мои треки»)
    const r = new RegExp(re, 'i');
    const bs = [...document.querySelectorAll('button,[role=button]')].filter(
      b => r.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '').trim())).slice(0, first);
    if (!bs.length) return false;
    bs[Math.floor(Math.random() * bs.length)].click();
    return true;
  };
  H.clickMain = (re) => {
    // the first matching button of the page body (Yandex: the big «Моя волна» play)
    const r = new RegExp(re, 'i');
    const b = [...document.querySelectorAll('main button, main [role=button]')].find(
      b => r.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim()));
    if (b) { b.click(); return true; }
    return false;
  };
  H.clickBiggest = (re) => {
    // the largest matching button on screen (Yandex: the big play of «Моя волна», not a card's)
    const r = new RegExp(re, 'i');
    let best = null, area = 0;
    for (const b of document.querySelectorAll('button,[role=button]')) {
      if (!r.test(((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).trim())) continue;
      const q = b.getBoundingClientRect(), a = q.width * q.height;
      if (a > area) { area = a; best = b; }
    }
    if (best) { best.click(); return true; }
    return false;
  };
  H.stopAll = () => {
    // through the site's own pause (its state stays right), the element only as a fallback
    if (!H.act('pause')) H.media.forEach(m => { try { m.pause(); } catch (e) {} });
    return true;
  };
  H.clickRandomIn = (headRe, btnRe) => {
    // a random matching button inside the block titled headRe (the nearest ancestor of the title
    // that holds at least 3 such buttons and not the whole page)
    const r = new RegExp(headRe, 'i'), rb = new RegExp(btnRe, 'i');
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let n;
    while ((n = w.nextNode())) {
      if (!r.test(n.textContent.trim())) continue;
      for (let e = n.parentElement, i = 0; e && i < 8; e = e.parentElement, i++) {
        const bs = [...e.querySelectorAll('button,[role=button]')].filter(
          b => rb.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '').trim()));
        if (bs.length >= 3) {
          if (bs.length > 60) break;            // that title was elsewhere (a menu): try the next one
          bs[Math.floor(Math.random() * bs.length)].click();
          return true;
        }
      }
    }
    return false;
  };
  H.shuffleOn = () => {
    const b = [...document.querySelectorAll('button,[role=button]')].find(
      b => /вперемешку|перемеш|случайном порядке|shuffle/i.test((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')));
    if (!b) return false;
    if (b.getAttribute('data-testactive') !== 'true' && b.getAttribute('aria-pressed') !== 'true') b.click();
    return true;
  };
  H.click = (re) => {
    const r = new RegExp(re, 'i');
    const b = [...document.querySelectorAll('button,[role=button],a')].find(
      b => r.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '').trim()));
    if (b) { b.click(); return true; }
    return false;
  };
})();
"""

START_JS = {
    "vk_mix": "window.__hdc.clickNear('^Слушать VK Микс$', '^Слушать$')",
    "vk_my": "window.__hdc.clickRandomIn('^Мои треки$', 'Начать прослушивание')",
    "ya_wave": "window.__hdc.clickBiggest('^Воспроизведение')",
    "ya_likes": "window.__hdc.clickRandom('^Воспроизведение $', 40)",
}


# ---------------------------------------------------------------------------
#  Minimal Chrome DevTools Protocol client (websocket, one target)
# ---------------------------------------------------------------------------
class CdpError(Exception):
    pass


class Cdp:
    def __init__(self, ws_url, timeout=15):
        m = re.match(r"ws://([^/:]+):(\d+)(/.*)", ws_url)
        if not m:
            raise CdpError("bad ws url " + ws_url)
        self.sock = socket.create_connection((m.group(1), int(m.group(2))), timeout=timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (m.group(3), m.group(1), m.group(2), key))
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            b = self.sock.recv(4096)
            if not b:
                raise CdpError("ws handshake closed")
            head += b
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise CdpError("ws handshake: " + head.split(b"\r\n", 1)[0].decode("latin-1"))
        self.buf = head.split(b"\r\n\r\n", 1)[1]
        self.sock.settimeout(None)
        self.n = 0
        self.lock = threading.Lock()
        self.waits = {}
        self.closed = False
        threading.Thread(target=self._reader, name="cdp", daemon=True).start()

    def _read(self, n):
        while len(self.buf) < n:
            b = self.sock.recv(65536)
            if not b:
                raise OSError("closed")
            self.buf += b
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _reader(self):
        msg = b""
        try:
            while True:
                h = self._read(2)
                fin, op, ln = h[0] & 0x80, h[0] & 0x0F, h[1] & 0x7F
                if ln == 126:
                    ln = struct.unpack(">H", self._read(2))[0]
                elif ln == 127:
                    ln = struct.unpack(">Q", self._read(8))[0]
                data = self._read(ln)
                if op == 8:
                    break
                if op in (0, 1, 2):
                    msg += data
                    if fin:
                        self._dispatch(msg)
                        msg = b""
        except Exception:
            pass
        self.closed = True
        for ev in list(self.waits.values()):
            ev[0].set()

    def _dispatch(self, raw):
        try:
            m = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        w = self.waits.get(m.get("id"))
        if w is not None:
            w[1].append(m)
            w[0].set()

    def _send(self, obj):
        data = json.dumps(obj).encode("utf-8")
        hdr = bytearray([0x81])
        mask = secrets.token_bytes(4)
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.lock:
            self.sock.sendall(bytes(hdr) + mask + masked)

    def call(self, method, params=None, timeout=20):
        if self.closed:
            raise CdpError("closed")
        with self.lock:
            self.n += 1
            mid = self.n
        w = (threading.Event(), [])
        self.waits[mid] = w
        try:
            self._send({"id": mid, "method": method, "params": params or {}})
            if not w[0].wait(timeout) or not w[1]:
                raise CdpError("%s: no answer" % method)
            r = w[1][0]
            if "error" in r:
                raise CdpError("%s: %s" % (method, r["error"].get("message")))
            return r.get("result", {})
        finally:
            self.waits.pop(mid, None)

    def eval(self, expr, timeout=20):
        r = self.call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True},
                      timeout=timeout)
        if r.get("exceptionDetails"):
            raise CdpError("js: " + str(r["exceptionDetails"].get("text")))
        return r.get("result", {}).get("value")

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass


def http_json(port, path, method="GET"):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------------
#  Chrome on a hidden desktop (no window anywhere, sound allowed)
# ---------------------------------------------------------------------------
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.CreateDesktopW.restype = wintypes.HANDLE
_u32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD,
                                wintypes.DWORD, ctypes.c_void_p]
DESKTOP = "HDContainerMusic"


class _SI(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class _PI(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD)]


def chrome_exe():
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", ""),
                 os.environ.get("LOCALAPPDATA", "")):
        p = os.path.join(base or "", r"Google\Chrome\Application\chrome.exe")
        if base and os.path.exists(p):
            return p
    return ""


def _local_dir():
    import tempfile
    return os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "HDContainer")


def profile_dir():
    return os.path.join(_local_dir(), "music", "chrome")


def start_chrome(port):
    exe = chrome_exe()
    if not exe:
        raise OSError("Chrome is not installed")
    prof = profile_dir()
    os.makedirs(prof, exist_ok=True)
    args = ['"%s"' % exe, '--user-data-dir="%s"' % prof, "--remote-debugging-port=%d" % port,
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required", "--use-fake-ui-for-media-stream",
            "--disable-gpu", "--disable-extensions", "--disable-sync", "--disable-component-update",
            "--disable-default-apps", "--disable-breakpad", "--no-pings", "--disable-background-networking",
            "--disable-site-isolation-trials", "--process-per-site", "--renderer-process-limit=1",
            "--disable-features=Translate,MediaRouter,DialMediaRouteProvider,OptimizationHints,"
            "AutofillServerCommunication,CertificateTransparencyComponentUpdater,SpareRendererForSitePerProcess",
            "--js-flags=--max-old-space-size=256",
            "--disable-renderer-backgrounding", "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows", "--window-size=1100,820", "about:blank"]
    hd = _u32.CreateDesktopW(DESKTOP, None, None, 0, 0x10000000, None)       # GENERIC_ALL
    if not hd:
        raise ctypes.WinError(ctypes.get_last_error())
    si = _SI()
    si.cb = ctypes.sizeof(_SI)
    si.lpDesktop = "WinSta0\\" + DESKTOP
    pi = _PI()
    ok = _k32.CreateProcessW(None, ctypes.create_unicode_buffer(" ".join(args)), None, None, False,
                             0x08000000, None, os.path.dirname(prof), ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    _k32.CloseHandle(pi.hThread)
    _k32.CloseHandle(pi.hProcess)
    return pi.dwProcessId


# ---------------------------------------------------------------------------
#  Loopback capture of one endpoint (by name): 48 kHz stereo 16-bit
# ---------------------------------------------------------------------------
RATE, CH = 48000, 2
BLOCK = CH * 2


def endpoint_id(label):
    import rec_audio as ra
    for i, n in ra.list_devices(0):         # eRender
        if label.lower() in n.lower():
            return i
    return None


class Capture:
    """Pushes PCM chunks of the endpoint's mix to every listener queue (silence is not sent:
    WASAPI loopback delivers nothing while nothing plays)."""

    def __init__(self, dev_id, log):
        self.dev_id, self.log = dev_id, log
        self.listeners = []
        self.lock = threading.Lock()
        self.last_sound = 0.0               # time of the last audible packet
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="music-capture", daemon=True)
        self.thread.start()

    def add(self, q):
        with self.lock:
            self.listeners.append(q)

    def remove(self, q):
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)

    def stop(self):
        self._stop.set()

    def _run(self):
        import rec_audio as ra
        from rec_audio import vcall, release
        ra.co_init()
        en = dev = client = cap = None
        try:
            en = ra._enumerator()
            dev = ra._device_by_id(en, self.dev_id)
            client = ctypes.c_void_p()
            vcall(dev, 3, (ctypes.POINTER(ra.GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                  ctypes.byref(ra.IID_IAudioClient), ra.CLSCTX_ALL, None, ctypes.byref(client), what="Activate")
            fmt = ra.pcm_format(RATE, CH)
            vcall(client, 3, (ctypes.c_int, wintypes.DWORD, ctypes.c_int64, ctypes.c_int64, ctypes.c_void_p, ctypes.c_void_p),
                  0, ra.AUDCLNT_STREAMFLAGS_LOOPBACK | ra.AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | ra.AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY,
                  ra.BUFFER_HNS, 0, ctypes.addressof(fmt), None, what="Initialize")
            cap = ctypes.c_void_p()
            vcall(client, 14, (ctypes.POINTER(ra.GUID), ctypes.POINTER(ctypes.c_void_p)),
                  ctypes.byref(ra.IID_IAudioCaptureClient), ctypes.byref(cap), what="GetService")
            vcall(client, 10, (), what="Start")
            nxt, nfr, flags = wintypes.UINT(), wintypes.UINT(), wintypes.DWORD()
            pdata = ctypes.c_void_p()
            devpos, qpc = ctypes.c_uint64(), ctypes.c_uint64()
            ga = (ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.DWORD),
                  ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64))
            pend = bytearray()
            while not self._stop.is_set():
                vcall(cap, 5, (ctypes.POINTER(wintypes.UINT),), ctypes.byref(nxt), what="GetNextPacketSize")
                if not nxt.value:
                    if pend:
                        self._push(bytes(pend))
                        pend.clear()
                    time.sleep(0.02)
                    continue
                vcall(cap, 3, ga, ctypes.byref(pdata), ctypes.byref(nfr), ctypes.byref(flags),
                      ctypes.byref(devpos), ctypes.byref(qpc), what="GetBuffer")
                n = nfr.value
                silent = flags.value & ra.BUF_SILENT or not pdata.value
                raw = bytes(n * BLOCK) if silent else ctypes.string_at(pdata.value, n * BLOCK)
                vcall(cap, 4, (wintypes.UINT,), n, what="ReleaseBuffer")
                if not silent and audioop.rms(raw, 2) > 20:
                    self.last_sound = time.time()
                pend += raw
                if len(pend) >= RATE * BLOCK // 10:         # 100 ms per message
                    self._push(bytes(pend))
                    pend.clear()
            vcall(client, 11, (), what="Stop")
        except Exception:
            self.log("music capture failed:\n" + traceback.format_exc())
        finally:
            for p in (cap, client, dev, en):
                release(p)
            with self.lock:
                for q in self.listeners:
                    q.put(None)

    def _push(self, b):
        with self.lock:
            for q in self.listeners:
                if q.qsize() > 40:                  # a slow listener: drop its oldest 2 s
                    try:
                        for _ in range(20):
                            q.get_nowait()
                    except Exception:
                        pass
                q.put(b)


class LoginNeeded(Exception):
    pass


# ---------------------------------------------------------------------------
#  Host: one browser, one playing source at a time, any number of listeners
# ---------------------------------------------------------------------------
class Host:
    def __init__(self, log):
        self.log = log
        self.lock = threading.RLock()
        self.pid = None
        self.cdp = None
        self.src = None
        self.cap = None
        self.listeners = 0
        self._idle_job = None
        self.images = False

    # ---- browser ----
    def _page(self):
        """The CDP connection of the one tab, starting Chrome when needed."""
        if self.cdp is not None and not self.cdp.closed:
            return self.cdp
        try:
            http_json(CDP_PORT, "/json/version")
            up = True
        except Exception:
            up = False
        if not up:
            self.pid = start_chrome(CDP_PORT)
            t0 = time.time()
            while time.time() - t0 < 30:
                try:
                    http_json(CDP_PORT, "/json/version")
                    break
                except Exception:
                    time.sleep(0.3)
            else:
                raise OSError("Chrome did not start")
        pages = [t for t in http_json(CDP_PORT, "/json/list") if t.get("type") == "page"]
        if not pages:
            pages = [http_json(CDP_PORT, "/json/new?about:blank", "PUT")]
        for extra in pages[1:]:
            try:
                http_json(CDP_PORT, "/json/close/" + extra["id"])
            except Exception:
                pass
        c = Cdp(pages[0]["webSocketDebuggerUrl"])
        c.call("Page.enable")
        c.call("Network.enable")
        c.call("Page.addScriptToEvaluateOnNewDocument", {"source": HOOK_JS})
        self._set_images(c, self.images)
        self.cdp = c
        return c

    def _set_images(self, c, on):
        pats = [] if on else ["*.jpg", "*.jpeg", "*.png", "*.webp", "*.gif", "*.avif", "*.mp4"]
        try:
            c.call("Network.setBlockedURLs", {"urls": pats})
        except Exception:
            pass

    def _navigate(self, c, url, wait=15):
        def tail(u):
            return u.rstrip("/").split("//")[-1].split("/", 1)[-1]
        try:
            same = tail(c.eval("location.href", timeout=5) or "") == tail(url)
        except Exception:
            same = False
        if same:                                # a single-page app does not reload on the same URL
            c.call("Page.reload")
        else:
            c.call("Page.navigate", {"url": url})
        t0 = time.time()
        time.sleep(1.0)
        while time.time() - t0 < wait:
            try:
                if c.eval("document.readyState", timeout=5) == "complete" and \
                        c.eval("typeof window.__hdc", timeout=5) == "object":
                    time.sleep(0.3)
                    return True
            except Exception:
                pass
            time.sleep(0.4)
        return False

    @staticmethod
    def _js(c, expr, wait=10.0, timeout=15):
        """eval that survives the page being replaced meanwhile (redirects after load)."""
        t0 = time.time()
        while True:
            try:
                return c.eval(expr, timeout=timeout)
            except CdpError:
                if time.time() - t0 > wait:
                    raise
                time.sleep(0.4)

    def close_browser(self):
        with self.lock:
            c, self.cdp = self.cdp, None
            if c is not None:
                try:
                    c.call("Browser.close", timeout=5)
                except Exception:
                    pass
                c.close()
            if self.cap is not None:
                self.cap.stop()
                self.cap = None
            self.src = None
            pid = getattr(self, "pid", None)
        if pid:
            # «никаких фоновых процессов или браузеров. наглухо»: whatever of that Chrome is still
            # alive a few seconds later goes (its profile folder is used by nothing else)
            def reap():
                time.sleep(4)
                if self.cdp is not None and getattr(self, "pid", None) == pid:
                    return                  # played again meanwhile on the same Chrome
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                                   creationflags=0x08000000, timeout=15)
                except Exception:
                    pass
            threading.Thread(target=reap, name="music-reap", daemon=True).start()

    # ---- playback ----
    def start(self, key):
        """Make `key` the playing source (only resumed when it is already loaded)."""
        with self.lock:
            if self._idle_job is not None:
                self._idle_job.cancel()
                self._idle_job = None
            if key not in SOURCES:
                raise ValueError("unknown source " + key)
            c = self._page()
            if self.cap is None or not self.cap.thread.is_alive():
                dev = endpoint_id(SINK_LABEL)
                if dev is None:
                    raise OSError("no «%s» audio device here" % SINK_LABEL)
                self.cap = Capture(dev, self.log)
            if self.src == key:
                if not c.eval("window.__hdc && window.__hdc.playing()", timeout=5):
                    self.ctl("play")
                return
            s = SOURCES[key]
            try:                                # the page of the source may already be open: no reload
                here = c.eval("typeof window.__hdc == 'object' ? location.href : ''", timeout=5) or ""
            except Exception:
                here = ""
            path = lambda u: urllib.parse.urlparse(u).path.rstrip("/")
            if not here.startswith("http") or path(here) != path(s["url"]):
                self._navigate(c, s["url"])
            r = self._js(c, "window.__hdc.setSink(%s)" % json.dumps(SINK_LABEL))
            if r != "ok":
                raise OSError("sound routing: " + str(r))
            if s["start"] == "ya_likes":        # «Мне нравится» is a playlist of its own address
                t0 = time.time()
                href = ""
                while not href and time.time() - t0 < 15:
                    href = c.eval("(document.querySelector('a[href*=\"/playlists/lk.\"]') || {}).href || ''", timeout=5)
                    if not href:
                        time.sleep(0.4)
                if not href:
                    raise LoginNeeded(key)
                self._navigate(c, href)
                self._js(c, "window.__hdc.setSink(%s)" % json.dumps(SINK_LABEL))
            t0 = time.time()
            while True:
                try:                            # the page may still be redrawing (or redirect) right now
                    if c.eval(START_JS[s["start"]], timeout=10):
                        break
                except CdpError:
                    pass
                if time.time() - t0 > 20:           # no start button: signed out or a check page
                    raise LoginNeeded(key)
                time.sleep(0.3)
            self.src = key
            try:
                self._settle(c, s)
            except Exception as ex:
                self.log("music: %s after start: %r" % (key, ex))

    def sounding(self, since):
        cap = self.cap
        return cap is not None and cap.last_sound >= since

    def _wait_sound(self, since, secs):
        t0 = time.time()
        while time.time() - t0 < secs:
            if self.sounding(since):
                return True
            time.sleep(0.1)
        return False

    def _settle(self, c, s):
        t_click = time.time() - 0.5
        if not self._wait_sound(t_click, 3) and self._js(c, "window.__hdc.busy()", wait=3):
            # the page is already playing a real stream that is still buffering: another click
            # would pause it (Yandex 2026-12-04: «был "клик" звук и дальше тишина»)
            self.log("music: %s buffering, waiting" % self.src)
            self._wait_sound(t_click, 10)
        if not self.sounding(t_click):
            # the click hit a player that was already starting (pages resume their last queue)
            self.log("music: %s silent after the start click, clicking again" % self.src)
            t_click = time.time()
            if not self.ctl("play"):
                self._js(c, START_JS[s["start"]], wait=3)
            if not self._wait_sound(t_click, 3):
                t_click = time.time()               # a page that ignored two clicks: the last try
                self._js(c, START_JS[s["start"]], wait=3)
                self._wait_sound(t_click, 4)
        if s["start"] in ("vk_my", "ya_likes"):     # liked tracks in random order from here on
            self._js(c, "window.__hdc.shuffleOn()", wait=3)

    def warm(self):
        """Chrome up and the tab attached ahead of a play request (closed again when idle)."""
        with self.lock:
            self._page()
            if self.listeners == 0:
                self._arm_idle()

    def _keep_playing(self):
        """Someone listens: a page that stopped by itself (or was paused by the site) plays on."""
        c = self.cdp
        if c is None or c.closed or self.src is None:
            return
        try:
            if not self.sounding(time.time() - 4):
                self._paused_for = getattr(self, "_paused_for", 0) + 1
                if self._paused_for >= 3:           # ~10 s of silence while listened to
                    self._paused_for = 0
                    self.log("music: %s was paused, resuming" % self.src)
                    if not self.ctl("play"):
                        self._js(c, START_JS[SOURCES[self.src]["start"]], wait=3)
            else:
                self._paused_for = 0
        except Exception:
            pass

    def now(self):
        c = self.cdp
        if c is None or c.closed:
            return ""
        try:
            return c.eval("window.__hdc ? window.__hdc.now() : ''", timeout=5) or ""
        except Exception:
            return ""

    def ctl(self, act):
        with self.lock:
            c = self.cdp
            if c is None or c.closed:
                return False
            m = {"next": "nexttrack", "prev": "previoustrack", "pause": "pause", "play": "play"}.get(act, act)
            ok = c.eval("window.__hdc.act(%s)" % json.dumps(m), timeout=5)
            if not ok and m == "pause":
                ok = c.eval("(window.__hdc.media.forEach(x => x.pause()), true)", timeout=5)

            return bool(ok)

    def listen(self, q):
        with self.lock:
            self.listeners += 1
            if self.cap is not None:
                self.cap.add(q)

    def unlisten(self, q):
        with self.lock:
            if self.cap is not None:
                self.cap.remove(q)
            self.listeners = max(0, self.listeners - 1)
            if self.listeners == 0:
                # pause a moment later, and only if nobody came back: a station switch stops the
                # old listener after the new source has already started
                t = threading.Timer(1.5, self._pause_if_alone)
                t.daemon = True
                t.start()
                self._arm_idle()

    def _pause_if_alone(self):
        with self.lock:
            if self.listeners == 0:
                try:
                    self.ctl("pause")
                except Exception:
                    pass

    def _arm_idle(self, secs=IDLE_S):
        if self._idle_job is not None:
            self._idle_job.cancel()
        self._idle_job = threading.Timer(secs, self._idle)
        self._idle_job.daemon = True
        self._idle_job.start()

    def _idle(self):
        with self.lock:
            self._idle_job = None
            if self.listeners == 0:
                self.log("music: browser closed, no listeners")
                self.close_browser()

    # ---- remote view of the browser (sign-in, bot checks) ----
    def screen(self, url=None):
        with self.lock:
            if self.listeners == 0:
                self._arm_idle(VIEW_IDLE_S)
            c = self._page()
            if not self.images:
                self.images = True
                self._set_images(c, True)
                if not url:
                    c.call("Page.reload")
                    time.sleep(1.5)
            if url:
                self._navigate(c, url)
            r = c.call("Page.captureScreenshot", {"format": "jpeg", "quality": 60})
            href = c.eval("location.href", timeout=5)
            return base64.b64decode(r["data"]), href

    def input(self, ev):
        with self.lock:
            c = self._page()
            t = ev.get("t")
            if t == "click":
                x, y = float(ev["x"]), float(ev["y"])
                for typ in ("mousePressed", "mouseReleased"):
                    c.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1})
            elif t == "wheel":
                c.call("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": float(ev["x"]), "y": float(ev["y"]),
                                                    "deltaX": 0, "deltaY": float(ev.get("dy", 0))})
            elif t == "text":
                c.call("Input.insertText", {"text": str(ev.get("s", ""))})
            elif t == "key":
                k = str(ev.get("k"))
                codes = {"Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "Delete": 46,
                         "ArrowLeft": 37, "ArrowRight": 39, "ArrowUp": 38, "ArrowDown": 40}
                for typ in ("rawKeyDown", "keyUp"):
                    p = {"type": typ, "key": k, "code": k, "windowsVirtualKeyCode": codes.get(k, 0)}
                    if k == "Enter" and typ == "rawKeyDown":
                        p["text"] = "\r"
                    c.call("Input.dispatchKeyEvent", p)
            elif t == "back":
                c.eval("history.back()")
            time.sleep(0.35)

    def done_viewing(self):
        with self.lock:
            if self.images and self.cdp is not None:
                self.images = False
                self._set_images(self.cdp, False)

    # ---- served over the Devices link (lan.Node._op hands "music*" here) ----
    def serve(self, ch, req, broken):
        op = req.get("op")
        if op == "music_pcm":
            self._serve_pcm(ch, req, broken)
        elif op == "music_ctl":
            ok = self.ctl(req.get("act", ""))
            ch.send_json({"ok": 1, "done": bool(ok), "now": self.now()})
        elif op == "music_screen":
            img, href = self.screen(req.get("url"))
            ch.send_json({"ok": 1, "url": href, "size": len(img)})
            ch.send_data(img)
        elif op == "music_input":
            self.input(req.get("ev") or {})
            ch.send_json({"ok": 1})
        elif op == "music_warm":
            threading.Thread(target=self.warm, name="music-warm", daemon=True).start()
            ch.send_json({"ok": 1})
        elif op == "music_view_done":
            self.done_viewing()
            ch.send_json({"ok": 1})
        else:
            raise ValueError("unknown music operation")

    def _serve_pcm(self, ch, req, broken):
        import queue
        try:
            self.start(req.get("src", ""))
        except LoginNeeded as ex:
            ch.send_json({"err": "sign-in needed", "code": "login", "src": str(ex)})
            return
        q = queue.Queue()
        self.listen(q)
        try:
            ch.send_json({"ok": 1, "rate": RATE, "ch": CH, "now": self.now()})
            last_now, t_now = None, 0.0
            ch.sock.settimeout(30)
            while True:
                try:
                    b = q.get(timeout=1.0)
                except Exception:
                    b = b""
                if b is None:
                    break
                if time.time() - t_now > 3:
                    t_now = time.time()
                    self._keep_playing()
                    n = self.now()
                    if n != last_now:
                        last_now = n
                        ch.send_json({"now": n})
                if b:
                    ch.send_data(b)
                else:
                    ch.send_json({"idle": 1})          # keeps the link alive while nothing plays
        except Exception:
            raise broken()
        finally:
            self.unlisten(q)

    # ---- the same, in this process (the host is the listening PC) ----
    def local_stream(self, src, stop):
        """Generator of ("pcm", bytes) / ("now", title) for a player on this PC."""
        import queue
        self.start(src)
        q = queue.Queue()
        self.listen(q)
        try:
            yield ("now", self.now())
            t_now, last = 0.0, None
            while not stop.is_set():
                try:
                    b = q.get(timeout=0.5)
                except Exception:
                    b = b""
                if b is None:
                    return
                if time.time() - t_now > 3:
                    t_now = time.time()
                    self._keep_playing()
                    n = self.now()
                    if n != last:
                        last = n
                        yield ("now", n)
                if b:
                    yield ("pcm", b)
        finally:
            self.unlisten(q)


HOST = None


def host(log):
    global HOST
    if HOST is None:
        HOST = Host(log)
    return HOST
