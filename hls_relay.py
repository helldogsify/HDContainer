# -*- coding: utf-8 -*-
"""HLS audio for the radio: Media Foundation has no HLS source, so a tiny local HTTP relay fetches
the playlist's segments in order and serves them as one stream on 127.0.0.1, which the MF source
reader plays like an Icecast stream.
- live playlists (YouTube 24/7 streams, MPEG-TS segments): endless, new segments as they appear;
- VOD playlists (SoundCloud tracks, fMP4 with an init segment): init + every segment, then the end,
  so a track starts after its first segments instead of after the whole download.
One relay per playing source; it ends when the player disconnects."""
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = {"User-Agent": "Mozilla/5.0"}


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _playlist(url):
    """dict(td, seq, segs, init, vod) of a media playlist (a master playlist: its first variant)."""
    text = _get(url).decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" in text:
        for line in text.splitlines():
            if line and not line.startswith("#"):
                return _playlist(urllib.parse.urljoin(url, line.strip()))
    td = float((re.search(r"#EXT-X-TARGETDURATION:(\d+(?:\.\d+)?)", text) or [0, 5])[1])
    seq = int((re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text) or [0, 0])[1])
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    segs = [urllib.parse.urljoin(url, l.strip()) for l in text.splitlines() if l.strip() and not l.startswith("#")]
    vod = "#EXT-X-ENDLIST" in text or "PLAYLIST-TYPE:VOD" in text
    return {"td": td, "seq": seq, "segs": segs, "init": urllib.parse.urljoin(url, m.group(1)) if m else None,
            "vod": vod}


class Relay:
    BACK = 3                    # live: start this many segments behind the edge (~15 s of buffer)
    AHEAD = 4                   # VOD: segments fetched in parallel ahead of the one being sent

    def __init__(self, url, log):
        self.url, self.log = url, log
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(2)
        self.port = self.srv.getsockname()[1]
        self.closed = False
        threading.Thread(target=self._accept, name="hls-relay", daemon=True).start()

    @property
    def local_url(self):
        return "http://127.0.0.1:%d/stream" % self.port

    def close(self):
        self.closed = True
        try:
            self.srv.close()
        except OSError:
            pass

    def _accept(self):
        while not self.closed:
            try:
                c, _a = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), name="hls-serve", daemon=True).start()

    def _serve(self, c):
        try:
            c.settimeout(60)
            req = b""
            while b"\r\n\r\n" not in req:
                b = c.recv(4096)
                if not b:
                    return
                req += b
            pl = _playlist(self.url)
            mp4 = bool(pl["init"]) or not pl["segs"] or ".ts" not in pl["segs"][0].split("?")[0]
            ctype = b"audio/mp4" if mp4 else b"video/mp2t"
            c.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: " + ctype + b"\r\nCache-Control: no-cache\r\n\r\n")
            if pl["init"]:
                c.sendall(_get(pl["init"]))
            if pl["vod"]:
                self._send_vod(c, pl["segs"])
            else:
                self._send_live(c, pl)
        except (OSError, ValueError):
            pass
        except Exception as ex:
            self.log("hls relay: %r" % ex)
        finally:
            try:
                c.close()
            except OSError:
                pass

    def _send_vod(self, c, segs):
        with ThreadPoolExecutor(max_workers=self.AHEAD) as ex:
            futs = {}
            for i in range(len(segs)):
                for j in range(i, min(len(segs), i + self.AHEAD)):
                    if j not in futs:
                        futs[j] = ex.submit(_get, segs[j])
                if self.closed:
                    return
                c.sendall(futs.pop(i).result())

    def _send_live(self, c, pl):
        next_seq = None
        while not self.closed:
            seq, segs = pl["seq"], pl["segs"]
            if next_seq is None or next_seq < seq:
                next_seq = seq + max(0, len(segs) - self.BACK)
            sent = False
            for i, s in enumerate(segs):
                if seq + i < next_seq:
                    continue
                c.sendall(_get(s))
                next_seq = seq + i + 1
                sent = True
                if self.closed:
                    return
            if not sent:
                time.sleep(max(1.0, pl["td"] / 2))
            pl = _playlist(self.url)
