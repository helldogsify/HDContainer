# -*- coding: utf-8 -*-
"""Internet radio for HDContainer.

1.19.0: a list of free stations in the tray menu. 1.21.0 (user, 2026-12-04: «Убери все
радиостанции из меню. Теперь радио это одна кнопка, которая открывает окно радио. Там я смогу
удалять и править радиостанции внутри»): the tray has one row that opens the radio window
(radio_ui.py); the stations live in an editable file, seeded once from radio_catalog.py;
besides live streams a station can be a YouTube channel / playlist or a SoundCloud page,
played track by track through yt-dlp (downloaded on first use).

Design goals (user, 2026-11-28: «всё должно быть легко и минималистично», «не грузить компы
и сеть», «оптимизация сразу»):
- nothing runs while the radio is off: one worker thread exists only while a station plays,
  no polling timers (the window and the tray row are redrawn on state changes only);
- decoding by Windows itself: Media Foundation source reader (HTTP + MP3 / AAC decoders
  are part of Windows), PCM to waveOut through a small ring of buffers (about 1.5 s),
  volume set on the waveOut stream (Windows mixes in float: no loss, unlike scaling samples).
"""
import os
import re
import sys
import time
import json
import math
import random
import ctypes
import audioop
import tempfile
import threading
import traceback
import subprocess
import urllib.parse
import urllib.request
from ctypes import wintypes
import tkinter as tk

import rec_audio as ra
from rec_audio import vcall, release
import jsonstore

RSTR = {
    "tab": {"en": "Radio", "ru": "Радио", "es": "Radio", "pt": "Rádio", "de": "Radio", "fr": "Radio", "zh": "电台"},
    "own": {"en": "Personal"},
    "paused": {"en": "Pause", "ru": "Пауза", "es": "Pausa", "pt": "Pausa", "de": "Pause", "fr": "Pause", "zh": "暂停"},
    "off": {"en": "Radio off", "ru": "Радио выключено", "es": "Radio apagada", "pt": "Rádio desligado", "de": "Radio aus", "fr": "Radio éteinte", "zh": "电台已关闭"},
    "hk_row": {"en": "Radio", "ru": "Радио", "es": "Radio", "pt": "Rádio", "de": "Radio", "fr": "Radio", "zh": "电台"},
    "hk_keys": {"en": "Ctrl + Num: 0 on/off · 1 genre (twice: back) · . station (twice: back) · 2 quieter · 3 louder", "ru": "Ctrl + Num: 0 вкл/выкл · 1 жанр (дважды: назад) · , станция (дважды: назад) · 2 тише · 3 громче"},
    "no_link": {"en": "no connection", "ru": "нет связи", "es": "sin conexión", "pt": "sem conexão", "de": "keine Verbindung", "fr": "pas de connexion", "zh": "无连接"},
    "search": {"en": "Search or link", "ru": "Поиск или ссылка"},
    "add": {"en": "Add", "ru": "Добавить"},
    "rename": {"en": "Rename", "ru": "Переименовать"},
    "edit_link": {"en": "Change link", "ru": "Изменить ссылку"},
    "move_to": {"en": "Move to…", "ru": "Переместить в…"},
    "delete": {"en": "Delete", "ru": "Удалить"},
    "new_genre": {"en": "New genre", "ru": "Новый жанр"},
    "del_genre": {"en": "Delete «%s» and its %d stations?", "ru": "Удалить «%s» и %d станций в нём?"},
    "world": {"en": "Radio directory", "ru": "Каталог радио"},
    "nothing": {"en": "Nothing found", "ru": "Ничего не найдено"},
    "vk_later": {"en": "VK: needs «My PC», not ready yet", "ru": "VK: нужен «Мой ПК», ещё не готов"},
    "ytdl_fail": {"en": "yt-dlp could not be downloaded", "ru": "не удалось скачать yt-dlp"},
    "login": {"en": "sign-in needed", "ru": "нужен вход"},
    "browser": {"en": "Browser", "ru": "Браузер"},
    "pc_off": {"en": "%s is offline", "ru": "%s не в сети"},
}
LANG_GET = lambda: "en"


def R(key):
    s = RSTR.get(key, {})
    return s.get(LANG_GET()) or s.get("en") or key


def _data_dir():
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return os.path.join(base, "HDContainer")


def _local_dir():
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return os.path.join(base, "HDContainer")


CREATE_NO_WINDOW = 0x08000000


# ---------------------------------------------------------------------------
#  Station kinds
# ---------------------------------------------------------------------------
def kind_of(url):
    """'yt' | 'sc' | 'vk' | 'pc' | 'stream' by the host of the (first) link."""
    url = (url.split() or [""])[0]
    if url.startswith("pc:"):
        return "pc"
    try:
        h = urllib.parse.urlparse(url.strip()).netloc.lower()
    except Exception:
        return "stream"
    h = h[4:] if h.startswith("www.") else h
    if h in ("youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        path = urllib.parse.urlparse(url.strip()).path.rstrip("/")
        if h == "youtu.be" or path == "/watch" or path.endswith("/live"):
            return "ytlive"
        return "yt"
    if h in ("soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"):
        return "sc"
    if h in ("vk.com", "vk.ru", "m.vk.com", "m.vk.ru"):
        return "vk"
    return "stream"


def is_link(text):
    t = text.strip()
    if re.match(r"^https?://\S+$", t, re.I):
        return True
    return bool(re.match(r"^(www\.)?[\w-]+(\.[\w-]+)+(/\S*)?$", t)) and "." in t and " " not in t


def norm_link(text):
    t = text.strip()
    if not re.match(r"^https?://", t, re.I):
        t = "https://" + t
    if kind_of(t) in ("yt", "ytlive"):
        # a channel link without a tab = its uploads (yt-dlp would list the tabs instead)
        m = re.match(r"^(https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+))/?(?:[?#].*)?$", t, re.I)
        if m:
            t = m.group(1) + "/videos"
    return t


# ---------------------------------------------------------------------------
#  Store: the user's stations and genres, %APPDATA%\HDContainer\HDContainer_radio.json
#  {"v": 1, "genres": [{"id", "name"}], "stations": [{"id", "g", "name", "url", "kind", "kbps"}]}
# ---------------------------------------------------------------------------
DEFAULT_LISTS = [
    # (genre, name, url, kind): link stations played track by track through yt-dlp;
    # every page listed tracks through yt-dlp on 2026-12-04
    ("own", "usbdump", "https://www.youtube.com/@usbdump/videos", "yt"),
    ("ytmix", "Liquicity", "https://www.youtube.com/@liquicity/videos", "yt"),
    ("ytmix", "Majestic Casual", "https://www.youtube.com/@MajesticCasual/videos", "yt"),
    ("soundcloud", "Chillhop", "https://soundcloud.com/chillhopdotcom/tracks", "sc"),
    ("soundcloud", "Lofi Girl", "https://soundcloud.com/lofi_girl/tracks", "sc"),
    ("soundcloud", "Majestic Casual", "https://soundcloud.com/majesticcasual/tracks", "sc"),
    ("soundcloud", "Monstercat", "https://soundcloud.com/monstercat/tracks", "sc"),
    ("soundcloud", "NoCopyrightSounds", "https://soundcloud.com/nocopyrightsounds/tracks", "sc"),
]
EXTRA_GENRES = [("own", "Personal"), ("ytmix", "YouTube"), ("soundcloud", "SoundCloud"), ("electroswing", "ElectroSwing"),
                ('deathmetal', 'Death Metal'), ('blackmetal', 'Black Metal'), ('grindcore', 'Grindcore'), ('hardcore', 'Hardcore · Metalcore'), ('poppunk', 'Pop Punk'), ('postpunk', 'Post-Punk'), ('numetal', 'Nu Metal')]

# Stations added to every list once, also to lists made by an earlier version (key -> station);
# a station the user deleted stays deleted (its key is remembered in "seeded").
# User 2026-12-04: «давай сделаем Яндекс Музыку Маши, мой ВК, саундклауд Джамсайда»,
# «Из Вк возьмём два потока. Чисто только мои треки добавленные мной. И мою волну».
MY_PC = "Montenegro-PC"
ADDED = [
    # user 2026-12-04: «мне нужны репосты я ради репостов это всё и делал», «Это все должно быть одна
    # радиостанция JS»: his own mixes and all his reposts in one station
    ("lofigirl-live", "own", "Lofi Girl", "https://www.youtube.com/@LofiGirl/live", {}),
    ("darklofi-live", "own", "Dark Lofi", "https://www.youtube.com/@illadvisedrecords/live", {}),
    ("lg-sleep", "ytmix", "Lofi Girl · sleep", "https://www.youtube.com/watch?v=VAlMDl00mYY", {}),
    ("lg-synth", "ytmix", "Lofi Girl · synthwave", "https://www.youtube.com/watch?v=4xDzrJKXOOY", {}),
    ("lg-jazz", "ytmix", "Lofi Girl · jazz lofi", "https://www.youtube.com/watch?v=E2vONfzoyRI", {}),
    ("lg-house", "ytmix", "Lofi Girl · lofi house", "https://www.youtube.com/watch?v=3PFJ9SETS4M", {}),
    ("lg-dark", "ytmix", "Lofi Girl · dark ambient", "https://www.youtube.com/watch?v=S_MOd40zlYU", {}),
    ("lg-synthamb", "ytmix", "Lofi Girl · synth ambient", "https://www.youtube.com/watch?v=GSfT7H87zq4", {}),
    ("es-jazzradio", "electroswing", "Jazz Radio · Electro Swing", "http://jazz-wr04.ice.infomaniak.ch/jazz-wr04-128.mp3", {}),
    ("es-smart", "electroswing", "Smart Radio", "http://stream.glueckserver.de:8000/smartradio.mp3", {}),
    ("es-nightingale", "electroswing", "Radio Nightingale · Dieselpunk", "http://streams.radioriel.org:8040/stream", {}),
    ("es-caprice", "electroswing", "Caprice · Electro Swing", "http://213.141.131.10:8002/electroswing", {}),
    ("es-yt-detective", "electroswing", "Electro Swing Radio · Detective Chill", "https://www.youtube.com/watch?v=e7BP1M28EU8", {}),
    ("es-yt-manami", "electroswing", "Manami's Swing Beats", "https://www.youtube.com/watch?v=dBR0tdCCUvU", {}),
    ("es-yt-swingwave", "electroswing", "Swingwave Radio", "https://www.youtube.com/watch?v=HoYuaulgH_M", {}),
    ("es-yt-cafe", "electroswing", "Electric Music Cafe · Vintage Jazz Remix", "https://www.youtube.com/watch?v=WUNcTe1rLdM", {}),
    ("es-megaton", "electroswing", "Megaton Cafe Radio", "http://us2.internet-radio.com:8443/stream", {}),
    ("es-crooner", "electroswing", "Crooner Radio · Swing", "http://croonerradio_swing.ice.infomaniak.ch/croonerradio-swing-midfi.mp3", {}),
    ("deathmetal-0", "deathmetal", 'Rock Antenne Heavy Metal', 'https://stream.rockantenne.de/heavy-metal/stream/aacp', {}),
    ("deathmetal-1", "deathmetal", 'Thrashking Radio', 'http://thrashking.stream.laut.fm/thrashking', {}),
    ("deathmetal-2", "deathmetal", 'DrGnu - Death Metal', 'http://streams.radiobob.de/deathmetal/mp3-192/mediaplayer/', {}),
    ("deathmetal-3", "deathmetal", 'RADIO BOB! BOBs Death Metal', 'http://streams.radiobob.de/deathmetal/mp3-128/streams.radiobob.de/', {}),
    ("deathmetal-4", "deathmetal", 'Mosh Head Black Metal ID', 'https://moshhead-blackmetal.stream.laut.fm/moshhead-blackmetal', {}),
    ("deathmetal-5", "deathmetal", 'Bandung Death Metal Syndicate', 'https://stream.zeno.fm/t9wdzppre5zuv', {}),
    ("deathmetal-6", "deathmetal", 'DJ 666 Geordieblackcore', 'http://dj666geordieblackcore.stream.laut.fm/dj666geordieblackcore?t302=2026-12-02_05-39-44&uuid=a50215db-6c60-10fb-0258-d10041a433a5', {}),
    ("deathmetal-7", "deathmetal", '666 Forgotten Castle', 'https://stream.zeno.fm/j9tx7izezf4vv', {}),
    ("blackmetal-0", "blackmetal", 'SomaFM Metal Detector (128k AAC)', 'https://ice2.somafm.com/metal-128-aac', {}),
    ("blackmetal-1", "blackmetal", 'True Black Metal Radio', 'http://trueblackmetalradio.com:666/radio', {}),
    ("blackmetal-2", "blackmetal", 'Radio Caprice - Atmospheric/Ambient Black Metal', 'http://79.120.39.202:8002/aabmds', {}),
    ("blackmetal-3", "blackmetal", 'Radio Caprice - Folk Black Metal', 'http://79.120.12.130:8002/folkblackmet', {}),
    ("blackmetal-4", "blackmetal", 'laut.fm - Dark Sound United', 'http://stream.laut.fm/dark-sound-united', {}),
    ("grindcore-0", "grindcore", 'core-mix', 'http://stream.laut.fm/core-mix', {}),
    ("grindcore-1", "grindcore", 'DJ 666 Geordieblackcore', 'http://dj666geordieblackcore.stream.laut.fm/dj666geordieblackcore?t302=2026-12-02_05-39-44&uuid=a50215db-6c60-10fb-0258-d10041a433a5', {}),
    ("grindcore-2", "grindcore", 'Radio Diabolus', 'https://dunkelhost.com:7800/isdn', {}),
    ("grindcore-3", "grindcore", 'Josema Metal Radio', 'https://radio.josema.zapto.org:8443/listen/metal/radio', {}),
    ("hardcore-0", "hardcore", 'Crucial Velocity Radio', 'http://ais-sa2.cdnstream1.com/1369_128', {}),
    ("hardcore-1", "hardcore", "RADIO BOB! BOB's metalcore", 'http://streams.radiobob.de/metalcore/mp3-192/streams.radiobob.de/', {}),
    ("hardcore-2", "hardcore", 'CORE Radio!', 'http://194.58.97.117:8000/coreradio', {}),
    ("poppunk-0", "poppunk", 'Exclusively Ramones', 'https://streaming.exclusive.radio/er/ramones/icecast.audio', {}),
    ("poppunk-1", "poppunk", 'Exclusively Green Day', 'https://streaming.exclusive.radio/er/greenday/icecast.audio', {}),
    ("poppunk-2", "poppunk", 'Laut.FM RadioRock', 'http://stream.laut.fm/radiorock', {}),
    ("poppunk-3", "poppunk", 'Scream Radio', 'https://stream.zeno.fm/us9zu5w8zxhvv', {}),
    ("poppunk-4", "poppunk", 'RADIO BOB! 2000er Rock [64 kbit/s AAC]', 'http://streams.radiobob.de/2000er/aac-64/mediaplayer/', {}),
    ("poppunk-5", "poppunk", 'Radio Caprice - Pop Punk', 'http://79.111.14.76:8002/poppunk', {}),
    ("poppunk-6", "poppunk", 'PunkRockRadio.ca', 'https://stream.radio.co/s904013bb1/listen', {}),
    ("postpunk-0", "postpunk", 'Ultra Dark Radio', 'http://stream.laut.fm/ultradarkradio', {}),
    ("postpunk-1", "postpunk", 'Darksynth Radio', 'http://stream.laut.fm/darksynthradio', {}),
    ("postpunk-2", "postpunk", 'DARK ZERO RADIO', 'http://stream.laut.fm/darkzeroradio', {}),
    ("postpunk-3", "postpunk", '0 N - Gothic on Radio', 'https://0n-gothic.radionetz.de/0n-gothic.mp3', {}),
    ("postpunk-4", "postpunk", 'NEU RADIO', 'https://nr9.newradio.it/proxy/ebaruffa?mp=/stream', {}),
    ("postpunk-5", "postpunk", 'Hazzard of Darkness', 'http://hazzardstream.de:7777/listen1', {}),
    ("postpunk-6", "postpunk", 'laut.fm DarkClubRadio', 'http://stream.laut.fm/darkclubradio', {}),
    ("numetal-0", "numetal", 'Best Of Rock.FM Alternative Rock', 'https://bestofrockfm.stream.vip/altrock/mp3-256/bestofrock.fm/', {}),
    ("numetal-1", "numetal", 'Radio Caprice - Nu Metal', 'http://79.111.14.76:8002/numetal', {}),
    ("numetal-2", "numetal", 'Radio BOB - Nu Metal (mp3 192)', 'https://streams.radiobob.de/numetal/mp3-192/', {}),
    ("numetal-3", "numetal", 'core-mix', 'http://stream.laut.fm/core-mix', {}),
    ("numetal-4", "numetal", 'RADIO BOB! 2000er Rock [64 kbit/s AAC]', 'http://streams.radiobob.de/2000er/aac-64/mediaplayer/', {}),
    ("numetal-5", "numetal", 'NRJ LINKIN PARK', 'https://streaming.nrjaudio.fm/ouvfbfoarp52', {}),
    ("numetal-6", "numetal", 'Linkin Park · Radio Maximum', 'https://maximum-linkinpark.hostingradio.ru/linkinpark96.aacp', {}),
    ("numetal-7", "numetal", 'Linkin Park Radio', 'https://linkinpark-radio.stream.laut.fm/linkin_park-radio', {}),
    ("numetal-8", "numetal", 'Korn', 'https://stream.pcradio.ru/korn-hi', {}),
    ("numetal-9", "numetal", 'Limp Bizkit', 'https://stream.pcradio.ru/limp_bizkit-hi', {}),
    ("numetal-10", "numetal", 'Limp Bizkit Station', 'https://limp-bizkit-station.stream.laut.fm/limp-bizkit-station', {}),
    ("numetal-11", "numetal", 'Slipknot', 'https://stream.pcradio.ru/SlipKnot-hi', {}),
    ("js", "own", "JS", "https://soundcloud.com/jamside/tracks https://soundcloud.com/jamside/reposts", {}),
    ("vk-my", "own", "VK · Мои треки", "pc:vk-my", {"host": MY_PC}),
    ("vk-mix", "own", "VK · Моя волна", "pc:vk-mix", {"host": MY_PC}),
    ("ya-wave", "own", "Яндекс Музыка · Моя волна", "pc:ya-wave", {"host": MY_PC}),
    ("ya-likes", "own", "Яндекс Музыка · Мне нравится", "pc:ya-likes", {"host": MY_PC}),
]


class Store:
    FILE = "HDContainer_radio.json"

    def __init__(self, log, legacy=None):
        self.log = log
        self.path = os.path.join(_data_dir(), self.FILE)
        self.readonly = False
        data, status = jsonstore.load(self.path, self._valid, log)
        if data is None:
            if status == jsonstore.BROKEN:
                self.readonly = True        # never write a fresh list over the user's broken file
            data = self._seed(legacy or {})
            if not self.readonly:
                self._write(data)
        self.genres = data["genres"]
        self.stations = data["stations"]
        self.seeded = data.setdefault("seeded", [])
        self.rev = float(data.get("rev") or 0)
        self.on_change = None
        # User ruling 2026-12-04: «Если я что-то переименовал или переименовался в новый жанр, или создал
        # новый жанр, это должно остаться… ты не должен это менять. С этого момента так» -> an update
        # never renames, moves or deletes the user's stations or genres; it may only add new ones.
        self._add_new_defaults()
        self._n = 1 + max([int(s["id"][1:], 36) for s in self.stations if re.match(r"^s[0-9a-z]+$", s["id"])] or [0])

    @staticmethod
    def _valid(d):
        return isinstance(d, dict) and isinstance(d.get("genres"), list) and isinstance(d.get("stations"), list)

    def _seed(self, legacy):
        import radio_catalog as cat
        genres = [{"id": g, "name": n} for g, n in EXTRA_GENRES]
        genres += [{"id": g, "name": n} for g, n in cat.GENRES if g not in dict(EXTRA_GENRES)]
        st, i = [], 0
        for g, name, url, kind in DEFAULT_LISTS:
            i += 1
            st.append({"id": "s%s" % _b36(i), "g": g, "name": name, "url": url, "kind": kind, "kbps": 0})
        for n, u in (legacy.get("own") or []):          # 1.19 «Personal» stations
            if n and u:
                i += 1
                st.append({"id": "s%s" % _b36(i), "g": "own", "name": str(n), "url": str(u),
                           "kind": kind_of(str(u)), "kbps": 0})
        for g, name, url, kb in cat.STATIONS:
            i += 1
            st.append({"id": "s%s" % _b36(i), "g": g, "name": name, "url": url, "kind": "stream", "kbps": kb})
        return {"v": 1, "genres": genres, "stations": st}

    def _add_new_defaults(self):
        changed = False
        for key, g, name, url, extra in ADDED:      # new genres first, in their own order, at the end
            if key not in self.seeded and self.genre(g) is None:
                self.genres.append({"id": g, "name": dict(EXTRA_GENRES).get(g, g)})
        for key, g, name, url, extra in reversed(ADDED):
            if key in self.seeded:
                continue
            self.seeded.append(key)
            changed = True
            if any(s["url"] == url for s in self.stations):
                continue
            if self.genre(g) is None:               # a new genre goes last: the user's order stays
                gname = dict(EXTRA_GENRES).get(g, g)
                self.genres.append({"id": g, "name": gname})
            sid = "s%s" % _b36(self._next_n())
            st = {"id": sid, "g": g, "name": name, "url": url, "kind": kind_of(url), "kbps": 0}
            st.update(extra)
            idx = next((i for i, x in enumerate(self.stations) if x["g"] == g), len(self.stations))
            self.stations.insert(idx, st)
        if changed:
            self.save(user=False)

    def _next_n(self):
        n = 1 + max([int(s["id"][1:], 36) for s in self.stations if re.match(r"^s[0-9a-z]+$", s["id"])] or [0])
        return n

    def _write(self, data):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            jsonstore.save(self.path, data)
        except Exception:
            self.log("radio store save failed:\n" + traceback.format_exc())

    def doc(self):
        return {"v": 1, "rev": self.rev, "genres": self.genres, "stations": self.stations, "seeded": self.seeded}

    def save(self, user=True):
        """user=True: an edit of the user -> a new revision, shared with the other devices."""
        if user:
            self.rev = time.time()
        if not self.readonly:
            self._write(self.doc())
        if user and self.on_change is not None:
            try:
                self.on_change()
            except Exception:
                self.log("radio store on_change failed:\n" + traceback.format_exc())

    def replace(self, d):
        """A newer list from another device: taken as it is (not re-shared)."""
        self.genres[:] = d["genres"]
        self.stations[:] = d["stations"]
        self.seeded[:] = [k for k in dict.fromkeys(list(self.seeded) + list(d.get("seeded") or []))]
        self.rev = float(d.get("rev") or 0)
        self._n = max(self._n, self._next_n())
        if not self.readonly:
            self._write(self.doc())

    # ---- lookups ----
    def get(self, sid):
        for s in self.stations:
            if s["id"] == sid:
                return s
        return None

    def by_name(self, name):
        for s in self.stations:
            if s["name"] == name:
                return s
        return None

    def genre(self, gid):
        for g in self.genres:
            if g["id"] == gid:
                return g
        return None

    def genre_name(self, gid):
        g = self.genre(gid)
        return g["name"] if g else ""

    def in_genre(self, gid):
        return [s for s in self.stations if s["g"] == gid]

    def search(self, q):
        q = q.lower().strip()
        return [s for s in self.stations if q in s["name"].lower() or q in self.genre_name(s["g"]).lower()]

    # ---- edits ----
    def add(self, gid, name, url, kind=None, kbps=0):
        sid = "s%s" % _b36(self._n)
        self._n += 1
        s = {"id": sid, "g": gid, "name": name, "url": url, "kind": kind or kind_of(url), "kbps": int(kbps or 0)}
        # new stations go first in their genre: they are what the user looks for next
        idx = next((i for i, x in enumerate(self.stations) if x["g"] == gid), len(self.stations))
        self.stations.insert(idx, s)
        self.save()
        return s

    def update(self, sid, **kw):
        s = self.get(sid)
        if s is not None:
            s.update(kw)
            if "url" in kw:
                s["kind"] = kind_of(kw["url"])
            self.save()
        return s

    def delete(self, sid):
        self.stations[:] = [s for s in self.stations if s["id"] != sid]
        self.save()

    def move(self, sid, gid, before=None):
        """Put the station into genre gid, before the station `before` (None = at the end)."""
        s = self.get(sid)
        if s is None or sid == before:
            return
        self.stations.remove(s)
        s["g"] = gid
        idx = None
        if before is not None:
            idx = next((i for i, x in enumerate(self.stations) if x["id"] == before), None)
        if idx is None:
            last = [i for i, x in enumerate(self.stations) if x["g"] == gid]
            idx = (last[-1] + 1) if last else len(self.stations)
        self.stations.insert(idx, s)
        self.save()

    def add_genre(self, name):
        base = re.sub(r"[^a-z0-9]+", "", name.lower())[:12] or "g"
        gid, i = base, 2
        while self.genre(gid):
            gid, i = "%s%d" % (base, i), i + 1
        self.genres.append({"id": gid, "name": name})
        self.save()
        return gid

    def rename_genre(self, gid, name):
        g = self.genre(gid)
        if g:
            g["name"] = name
            self.save()

    def delete_genre(self, gid):
        self.genres[:] = [g for g in self.genres if g["id"] != gid]
        self.stations[:] = [s for s in self.stations if s["g"] != gid]
        self.save()

    def move_genre(self, gid, before=None):
        g = self.genre(gid)
        if g is None or gid == before:
            return
        self.genres.remove(g)
        idx = next((i for i, x in enumerate(self.genres) if x["id"] == before), len(self.genres))
        self.genres.insert(idx, g)
        self.save()


def _b36(n):
    s = ""
    while True:
        n, r = divmod(n, 36)
        s = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + s
        if not n:
            return s


# ---------------------------------------------------------------------------
#  yt-dlp: downloaded on first use to %LOCALAPPDATA%\HDContainer\tools, updated weekly
# ---------------------------------------------------------------------------
YTDL_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"


class Ytdl:
    UPDATE_S = 7 * 86400

    def __init__(self, log):
        self.log = log
        self.dir = os.path.join(_local_dir(), "tools")
        self.exe = os.path.join(self.dir, "yt-dlp.exe")
        self.lock = threading.Lock()
        self._updated = False

    def ensure(self):
        with self.lock:
            if not os.path.exists(self.exe):
                os.makedirs(self.dir, exist_ok=True)
                tmp = self.exe + ".part"
                req = urllib.request.Request(YTDL_URL, headers={"User-Agent": "HDContainer"})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                    while True:
                        b = r.read(1 << 18)
                        if not b:
                            break
                        f.write(b)
                if os.path.getsize(tmp) < 5 * 1024 * 1024:
                    os.remove(tmp)
                    raise OSError("yt-dlp download incomplete")
                os.replace(tmp, self.exe)
                self.log("radio: yt-dlp downloaded")
            elif not self._updated and time.time() - os.path.getmtime(self.exe) > self.UPDATE_S:
                self._updated = True
                threading.Thread(target=self._update, name="ytdl-update", daemon=True).start()
        return self.exe

    def _update(self):
        try:
            with self.lock:
                p = subprocess.run([self.exe, "-U"], capture_output=True, timeout=180,
                                   creationflags=CREATE_NO_WINDOW)
                os.utime(self.exe, None)
            self.log("radio: yt-dlp -U: %s" % p.stdout.decode("utf-8", "replace").strip()[-200:])
        except Exception as ex:
            self.log("radio: yt-dlp update failed: %r" % ex)

    def run(self, args, timeout=90, stop=None):
        exe = self.ensure()
        p = subprocess.Popen([exe, "--no-warnings", "--ignore-config", "--no-cache-dir"] + args,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)
        t0 = time.time()
        while True:
            try:                        # communicate keeps reading the pipes (a full pipe would block yt-dlp)
                out, err = p.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if (stop is not None and stop.is_set()) or time.time() - t0 > timeout:
                    p.kill()
                    p.communicate()
                    raise OSError("yt-dlp stopped")
        if p.returncode:
            raise OSError("yt-dlp: " + err.decode("utf-8", "replace").strip()[-300:])
        return out.decode("utf-8", "replace")


YTDL = None


def ytdl(log):
    global YTDL
    if YTDL is None:
        YTDL = Ytdl(log)
    return YTDL


def list_title(url, log):
    """Name of a channel / playlist / profile for a new link station ('' if unknown)."""
    out = ytdl(log).run(["--flat-playlist", "--playlist-end", "1", "--print", "%(playlist_title|)s\t%(playlist_uploader|)s\t%(channel|)s", url],
                        timeout=60)
    line = (out.strip().splitlines() or [""])[0]
    for t in line.split("\t"):
        t = re.sub(r"\s*-\s*(Videos|Tracks|Popular tracks|Uploads.*|Likes|Playlists|Shorts)$", "", t.strip(), flags=re.I)
        t = re.sub(r"\s*\((Tracks|Likes|Reposts|Albums|Playlists)\)$", "", t, flags=re.I).strip()
        if re.search(r"\w", t) and t.upper() != "NA":
            return t
    # no readable name (a channel named with invisible characters): the handle of the link
    path = [x for x in urllib.parse.urlparse(url).path.split("/") if x]
    return path[0].lstrip("@") if path else ""


def stream_title(url, timeout=6.0):
    """icy-name of a live stream ('' if none)."""
    req = urllib.request.Request(url, headers={"Icy-MetaData": "1", "User-Agent": "HDContainer"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        n = r.headers.get("icy-name") or ""
    try:
        n = n.encode("latin-1").decode("utf-8")
    except Exception:
        pass
    return n.strip()


# ---------------------------------------------------------------------------
#  Sources: what a Player plays
# ---------------------------------------------------------------------------
class StreamSource:
    live = True

    def __init__(self, url):
        self.url = url

    def media(self):
        u = self.url
        low = urllib.parse.urlparse(u).path.lower()
        if low.endswith((".m3u", ".pls")):       # a playlist file: its first stream
            req = urllib.request.Request(u, headers={"User-Agent": "HDContainer"})
            with urllib.request.urlopen(req, timeout=8) as r:
                text = r.read(65536).decode("utf-8", "replace")
            m = re.search(r"(https?://\S+)", text)
            if m:
                return m.group(1)
        return u


class PcSource:
    """«My PC»: music of a signed-in browser on a linked PC (music_host.py), as raw PCM over the
    Devices link, or straight from this process when this PC is the host."""
    live = True
    pcm = True

    def __init__(self, key, host_name, ctl):
        self.key, self.host_name, self.ctl = key, host_name, ctl
        self.url = "pc:" + key
        self.ch = None

    def local(self):
        return self.ctl.is_this_pc(self.host_name)

    def open(self, stop):
        """Iterator of ("pcm", bytes) / ("now", title)."""
        if self.local():
            import music_host
            return music_host.host(self.ctl.log).local_stream(self.key, stop)
        return self._remote(stop)

    def _remote(self, stop):
        import lan
        ch = self.ctl.open_link(self.host_name)
        self.ch = ch
        try:
            ch.sock.settimeout(40)
            ch.send_json({"op": "music_pcm", "src": self.key})
            try:
                head = ch.reply()
            except lan.LinkError as ex:
                if ex.code == "login":
                    raise LoginNeeded(self.key)
                raise
            yield ("now", head.get("now", ""))
            while not stop.is_set():
                k, b = ch.recv()
                if k == b"D":
                    yield ("pcm", b)
                elif k == b"J":
                    d = json.loads(b.decode("utf-8"))
                    if "now" in d:
                        yield ("now", d["now"])
        finally:
            self.ch = None
            ch.close()

    def abort(self):
        ch = self.ch
        if ch is not None:
            ch.close()

    def control(self, act):
        """next / prev on the host; runs on its own thread."""
        def run():
            try:
                if self.local():
                    import music_host
                    music_host.host(self.ctl.log).ctl(act)
                else:
                    ch = self.ctl.open_link(self.host_name)
                    try:
                        ch.call({"op": "music_ctl", "act": act})
                    finally:
                        ch.close()
            except Exception as ex:
                self.ctl.log("radio: my pc %s: %r" % (act, ex))
        threading.Thread(target=run, name="radio-pc-ctl", daemon=True).start()


class LoginNeeded(Exception):
    pass


class YtLiveSource:
    """A YouTube 24/7 live (or one video): the audio HLS of it through hls_relay (Media Foundation
    has no HLS), or the direct audio URL of an ordinary video. The resolved address is kept until
    it expires, so the next start skips yt-dlp (~3 s)."""
    live = True
    _cache = {}                 # url -> (expires, media url)

    def __init__(self, url, log):
        self.url, self.log = url, log
        self.relay = None

    def media(self):
        self.close()
        now = time.time()
        hit = self._cache.get(self.url)
        if hit and hit[0] > now:
            m = hit[1]
        else:
            out = ytdl(self.log).run(["-f", "234/233/bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/18", "-g", self.url],
                                     timeout=60)
            m = out.strip().splitlines()[0]
            exp = re.search(r"[/?&]expire[/=](\d+)", m)
            self._cache[self.url] = ((int(exp.group(1)) - 600) if exp else now + 1800, m)
        if ".m3u8" in m or "/manifest/" in m:
            import hls_relay
            self.relay = hls_relay.Relay(m, self.log)
            return self.relay.local_url
        return m

    def forget(self):
        self._cache.pop(self.url, None)

    def close(self):
        r, self.relay = self.relay, None
        if r is not None:
            r.close()


class ListSource:
    """A YouTube channel / playlist or a SoundCloud page: its tracks in random order, each
    resolved by yt-dlp; the next one is resolved while the current one plays."""
    live = False
    LIST_TTL = 6 * 3600
    _lists = {}                     # url -> (time, [(page url, title)])

    def __init__(self, url, kind, log):
        self.url, self.kind, self.log = url, kind, log
        self.order = []
        self.pos = 0
        self._next = None           # (thread, result list)
        self.history = []           # (page, title) in the order played
        self.back = False           # the next take() returns the previous track
        self.cache = os.path.join(_local_dir(), "radio")

    def _list_file(self):
        import hashlib
        return os.path.join(self.cache, "lists", hashlib.sha1(self.url.encode("utf-8")).hexdigest()[:16] + ".json")

    def _items(self, stop):
        """The track list: from memory, else from the disk copy at once (refreshed in the
        background when older than LIST_TTL), else read with yt-dlp."""
        hit = self._lists.get(self.url)
        if hit and time.time() - hit[0] < self.LIST_TTL:
            return hit[1]
        try:
            with open(self._list_file(), "r", encoding="utf-8") as f:
                d = json.load(f)
            items = [tuple(x) for x in d["items"]]
            if items:
                self._lists[self.url] = (d["t"], items)
                if time.time() - d["t"] >= self.LIST_TTL:
                    threading.Thread(target=self._refresh, name="radio-list", daemon=True).start()
                return items
        except (OSError, ValueError, KeyError):
            pass
        return self._read_items(stop)

    def _refresh(self):
        try:
            self._read_items(threading.Event())
        except Exception as ex:
            self.log("radio: list refresh %s: %r" % (self.url, ex))

    def _read_items(self, stop):
        items, seen = [], set()
        for link in self.url.split():           # a station may hold several links: one mixed list
            out = ytdl(self.log).run(["--flat-playlist", "--playlist-end", "3000", "--print", "%(url)s\t%(title)s", link],
                                     timeout=120, stop=stop)
            for line in out.splitlines():
                u, _s, t = line.partition("\t")
                if u.startswith("http") and u.strip() not in seen:
                    seen.add(u.strip())
                    items.append((u.strip(), t.strip()))
        if not items:
            raise OSError("empty list")
        self._lists[self.url] = (time.time(), items)
        try:
            os.makedirs(os.path.dirname(self._list_file()), exist_ok=True)
            jsonstore.save(self._list_file(), {"t": time.time(), "url": self.url, "items": items})
        except OSError:
            pass
        return items

    def _resolve(self, page, stop):
        """(media URL or file, cleanup)."""
        if self.kind == "yt":
            out = ytdl(self.log).run(["-f", "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/18", "-g", page], timeout=60, stop=stop)
            return out.strip().splitlines()[0], None
        # SoundCloud streams are HLS (Media Foundation has no HLS): played as it arrives through
        # hls_relay (0.6 s to sound instead of downloading the whole track first: 12-80 s)
        out = ytdl(self.log).run(["-f", "hls_aac_96k/hls_aac_160k/http_mp3_128/bestaudio", "--no-playlist", "-g", page],
                                 timeout=60, stop=stop)
        m = out.strip().splitlines()[0]
        if ".m3u8" not in m and "/playlist" not in m:
            return m, None                          # a plain MP3 / M4A address
        import hls_relay
        relay = hls_relay.Relay(m, self.log)
        return relay.local_url, relay.close

    def _pick(self, stop):
        items = self._items(stop)
        if not self.order or self.pos >= len(self.order):
            self.order = list(range(len(items)))
            random.shuffle(self.order)
            self.pos = 0
        page, title = items[self.order[self.pos]]
        self.pos += 1
        self.history.append((page, title))
        return page, title

    def _start_next(self, stop):
        res = []

        def run():
            try:
                page, title = self._pick(stop)
                media, cleanup = self._resolve(page, stop)
                res.append((media, title, cleanup))
            except Exception as ex:
                res.append(ex)
        th = threading.Thread(target=run, name="radio-next", daemon=True)
        th.start()
        self._next = (th, res)

    def take(self, stop):
        """Blocking: (media, title, cleanup) of the next track; starts resolving the one after."""
        if self.back:
            self.back = False
            # history = [..., previous, current, prefetched next]: the prefetch is dropped
            self.close()
            if self.history and len(self.history) >= 2:
                self.history.pop()              # the prefetched one (picked but not played)
            if len(self.history) >= 2:
                self.history.pop()              # the current one
                page, title = self.history[-1]
                media, cleanup = self._resolve(page, stop)
                self._start_next(stop)
                return media, title, cleanup
        if self._next is None:
            self._start_next(stop)
        th, res = self._next
        while th.is_alive() and not stop.is_set():
            th.join(0.2)
        self._next = None
        if stop.is_set():
            return None
        if not res or isinstance(res[0], Exception):
            raise res[0] if res else OSError("no track")
        self._start_next(stop)
        return res[0]

    def close(self):
        """Delete a prefetched download that will never play."""
        nx, self._next = self._next, None
        if nx is None:
            return

        def wait():
            nx[0].join(200)
            r = nx[1]
            if r and not isinstance(r[0], Exception) and r[0][2]:
                r[0][2]()
        threading.Thread(target=wait, daemon=True).start()


def clean_cache():
    """Leftover SoundCloud downloads of a crash (tracks are deleted after playing)."""
    d = os.path.join(_local_dir(), "radio")
    try:
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if n.startswith("sc-") and time.time() - os.path.getmtime(p) > 3600:
                os.remove(p)
    except OSError:
        pass


# ---------------------------------------------------------------------------
#  waveOut (winmm): a few buffers in flight, CALLBACK_EVENT so the worker sleeps in the kernel
# ---------------------------------------------------------------------------
winmm = ctypes.WinDLL("winmm")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
WAVE_MAPPER = 0xFFFFFFFF
CALLBACK_EVENT = 0x00050000
WHDR_DONE = 0x00000001


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class WAVEHDR(ctypes.Structure):
    pass


WAVEHDR._fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", wintypes.DWORD),
                    ("dwBytesRecorded", wintypes.DWORD), ("dwUser", ctypes.c_size_t),
                    ("dwFlags", wintypes.DWORD), ("dwLoops", wintypes.DWORD),
                    ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t)]
HWO = ctypes.c_void_p
winmm.waveOutOpen.argtypes = [ctypes.POINTER(HWO), wintypes.UINT, ctypes.POINTER(WAVEFORMATEX),
                              ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
for _n in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
    getattr(winmm, _n).argtypes = [HWO, ctypes.POINTER(WAVEHDR), wintypes.UINT]
winmm.waveOutSetVolume.argtypes = [HWO, wintypes.DWORD]
for _n in ("waveOutReset", "waveOutClose", "waveOutPause", "waveOutRestart"):
    getattr(winmm, _n).argtypes = [HWO]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, ctypes.c_void_p]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

CHUNK_S = 0.25          # one waveOut buffer
QUEUE_N = 6             # buffers in flight: 1.5 s, enough for stream jitter (MF buffers too)
PREROLL_N = 3           # start the sound once this much is queued


class WaveOut:
    def __init__(self, rate, ch, bits):
        self.block = ch * bits // 8
        self.rate = rate
        fmt = WAVEFORMATEX(1, ch, rate, rate * self.block, self.block, bits, 0)
        self.event = kernel32.CreateEventW(None, False, False, None)
        self.h = HWO()
        mm = winmm.waveOutOpen(ctypes.byref(self.h), WAVE_MAPPER, ctypes.byref(fmt), self.event, 0, CALLBACK_EVENT)
        if mm:
            kernel32.CloseHandle(self.event)
            raise OSError("waveOutOpen failed: %d" % mm)
        self.lock = threading.Lock()
        self.busy = []          # [(WAVEHDR, buffer)] in order
        self.paused = True
        winmm.waveOutPause(self.h)

    def set_volume(self, v):
        """0..1, squared: closer to how loudness is heard."""
        with self.lock:
            if self.h is not None:
                x = max(0, min(0xFFFF, int(round(v * v * 0xFFFF))))
                winmm.waveOutSetVolume(self.h, x | (x << 16))

    def reap(self):
        while self.busy and self.busy[0][0].dwFlags & WHDR_DONE:
            hdr, _buf = self.busy.pop(0)
            winmm.waveOutUnprepareHeader(self.h, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))

    def write(self, data, stop):
        """Queue data; blocks (in the kernel) while QUEUE_N buffers are in flight."""
        while True:
            with self.lock:
                if self.h is None or stop.is_set():
                    return
                self.reap()
                if len(self.busy) < QUEUE_N:
                    buf = ctypes.create_string_buffer(data, len(data))
                    hdr = WAVEHDR()
                    hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
                    hdr.dwBufferLength = len(data)
                    winmm.waveOutPrepareHeader(self.h, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                    winmm.waveOutWrite(self.h, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
                    self.busy.append((hdr, buf))
                    if self.paused and len(self.busy) >= PREROLL_N:
                        self.paused = False
                        winmm.waveOutRestart(self.h)
                    return
            kernel32.WaitForSingleObject(self.event, 500)

    def starving(self):
        """True when everything queued has been played (the stream stalled): preroll again."""
        with self.lock:
            if self.h is None:
                return
            self.reap()
            if not self.busy and not self.paused:
                self.paused = True
                winmm.waveOutPause(self.h)

    def drain(self, *evs):
        """Wait until everything queued has played (the end of a track), unless an event is set."""
        while True:
            with self.lock:
                if self.h is None:
                    return
                self.reap()
                if not self.busy:
                    return
                if self.paused:             # less than the preroll was queued: play it anyway
                    self.paused = False
                    winmm.waveOutRestart(self.h)
            if any(e.is_set() for e in evs):
                return
            kernel32.WaitForSingleObject(self.event, 250)

    def close(self):
        with self.lock:
            h, self.h = self.h, None
            if h is None:
                return
            winmm.waveOutReset(h)
            for hdr, _buf in self.busy:
                winmm.waveOutUnprepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(WAVEHDR))
            self.busy = []
            winmm.waveOutClose(h)

    def dispose(self):
        """Worker only, after close(): the event may still be waited on until then."""
        self.close()
        if self.event:
            kernel32.CloseHandle(self.event)
            self.event = None


# ---------------------------------------------------------------------------
#  Player: one worker thread per started station
# ---------------------------------------------------------------------------
FIRST_AUDIO = 0xFFFFFFFD
READ_ARGS = (wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
             ctypes.POINTER(ctypes.c_int64), ctypes.POINTER(ctypes.c_void_p))
U32_ARGS = (ctypes.POINTER(ra.GUID), ctypes.POINTER(ctypes.c_uint32))
RETRY_S = (2, 5, 10, 20, 30)        # reconnect pauses; after the last one the player gives up


class Player:
    """state: 'connecting' | 'playing' | 'error'; on_state(player) / on_track(player, title)
    are called from the worker."""

    def __init__(self, source, volume, on_state, log, on_track=None):
        self.source = source
        self.url = getattr(source, "url", "")
        self.volume = volume
        self.on_state = on_state
        self.on_track = on_track
        self.log = log
        self.state = "connecting"
        self.error = ""
        self.stop_ev = threading.Event()
        self.skip_ev = threading.Event()
        self.out = None
        self.thread = threading.Thread(target=self._run, name="radio", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_ev.set()
        out = self.out
        if out is not None:
            out.close()             # silent at once, even while ReadSample still waits on the network
        if getattr(self.source, "pcm", False):
            self.source.abort()

    def prev(self):
        """Previous track of a list / My PC station."""
        if getattr(self.source, "pcm", False):
            self.source.control("prev")
            return
        if self.source.live:
            return
        self.source.back = True
        self.skip_ev.set()
        out = self.out
        if out is not None:
            out.close()

    def skip(self):
        """Next track of a list station."""
        if getattr(self.source, "pcm", False):
            self.source.control("next")
            return
        if self.source.live:
            return
        self.skip_ev.set()
        out = self.out
        if out is not None:
            out.close()

    def _set(self, state):
        if self.state != state and not self.stop_ev.is_set():
            self.state = state
            try:
                self.on_state(self)
            except Exception:
                pass

    def _run(self):
        if getattr(self.source, "pcm", False):
            self._run_pc()
            return
        ra.co_init()
        mp, rw = ra._mf()
        mp.MFStartup(ra.MF_VERSION, 0)
        try:
            if self.source.live:
                self._run_live(mp, rw)
            else:
                self._run_list(mp, rw)
        finally:
            mp.MFShutdown()
            close = getattr(self.source, "close", None)
            if close is not None:
                close()

    def _run_pc(self):
        fails = 0
        while not self.stop_ev.is_set():
            played = False
            try:
                played = self._pcm_session(self.source.open(self.stop_ev))
            except LoginNeeded:
                self.error = "login"
                self._set("error")
                return
            except Exception as ex:
                if not self.stop_ev.is_set():
                    self.log("radio: my pc %s: %r" % (self.url, ex))
                    self.error = str(ex)
            if self.stop_ev.is_set():
                break
            fails = 0 if played else fails + 1
            if fails >= len(RETRY_S):
                self._set("error")
                break
            self._set("connecting")
            if self.stop_ev.wait(RETRY_S[max(0, fails - 1)]):
                break

    def _pcm_session(self, events):
        """48 kHz stereo 16-bit PCM from «My PC» straight into waveOut."""
        played = False
        out = WaveOut(48000, 2, 16)
        out.set_volume(self.volume)
        self.out = out
        chunk = int(48000 * CHUNK_S) * out.block
        pend = bytearray()
        try:
            for kind, data in events:
                if self.stop_ev.is_set():
                    break
                if kind == "now":
                    if self.on_track is not None and data:
                        try:
                            self.on_track(self, data)
                        except Exception:
                            pass
                    continue
                pend += data
                out.starving()
                while len(pend) >= chunk:
                    b = bytes(pend[:chunk])
                    del pend[:chunk]
                    out.write(b, self.stop_ev)
                    if not played:
                        played = True
                        self._set("playing")
            return played
        finally:
            close = getattr(events, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass
            self.out = None
            out.dispose()

    def _run_live(self, mp, rw):
        fails = 0
        while not self.stop_ev.is_set():
            played = False
            try:
                played = self._session(mp, rw, self.source.media())
            except Exception as ex:
                self.log("radio: %s: %r" % (self.url, ex))
                if hasattr(self.source, "forget"):
                    self.source.forget()
            if self.stop_ev.is_set():
                break
            fails = 0 if played else fails + 1
            if fails >= len(RETRY_S):
                self._set("error")
                break
            self._set("connecting")
            if self.stop_ev.wait(RETRY_S[max(0, fails - 1)]):
                break

    def _run_list(self, mp, rw):
        fails = 0
        while not self.stop_ev.is_set():
            self._set("connecting")
            try:
                got = self.source.take(self.stop_ev)
            except Exception as ex:
                self.log("radio: %s: %r" % (self.url, ex))
                fails += 1
                if fails >= 4:
                    self._set("error")
                    break
                if self.stop_ev.wait(RETRY_S[min(fails, len(RETRY_S)) - 1]):
                    break
                continue
            if got is None:
                break
            media, title, cleanup = got
            self.skip_ev.clear()
            if self.on_track is not None:
                try:
                    self.on_track(self, title)
                except Exception:
                    pass
            played = False
            try:
                played = self._session(mp, rw, media)
            except Exception as ex:
                self.log("radio: %s: %r" % (title, ex))
            finally:
                if cleanup:
                    cleanup()
            fails = 0 if played or self.skip_ev.is_set() else fails + 1
            if fails >= 4:
                self._set("error")
                break

    def _session(self, mp, rw, url):
        """One connection / one track: open, decode, play until the stream ends, stop or skip.
        Returns True when sound was played (the next failure then counts from zero)."""
        reader = ptype = ctype = None
        played = False
        try:
            reader = ctypes.c_void_p()
            hr = rw.MFCreateSourceReaderFromURL(ctypes.c_wchar_p(url), None, ctypes.byref(reader))
            if hr < 0:
                raise ra.COMError(hr, "MFCreateSourceReaderFromURL")
            if self.stop_ev.is_set():
                return False
            ptype = ctypes.c_void_p()
            mp.MFCreateMediaType(ctypes.byref(ptype))
            vcall(ptype, 24, ra.SET_GUID, ctypes.byref(ra.MF_MT_MAJOR_TYPE), ctypes.byref(ra.MFMediaType_Audio))
            vcall(ptype, 24, ra.SET_GUID, ctypes.byref(ra.MF_MT_SUBTYPE), ctypes.byref(ra.MFAudioFormat_PCM))
            vcall(reader, 7, (wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p), FIRST_AUDIO, None, ptype,
                  what="SetCurrentMediaType")
            ctype = ctypes.c_void_p()
            vcall(reader, 6, (wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)), FIRST_AUDIO, ctypes.byref(ctype),
                  what="GetCurrentMediaType")

            def u32(k):
                v = ctypes.c_uint32()
                vcall(ctype, 7, U32_ARGS, ctypes.byref(k), ctypes.byref(v), what="GetUINT32")
                return v.value
            rate = u32(ra.MF_MT_AUDIO_SAMPLES_PER_SECOND)
            ch = u32(ra.MF_MT_AUDIO_NUM_CHANNELS)
            bits = u32(ra.MF_MT_AUDIO_BITS_PER_SAMPLE)
            out = WaveOut(rate, ch, bits)
            out.set_volume(self.volume)
            self.out = out
            if self.stop_ev.is_set() or self.skip_ev.is_set():
                return False
            width = bits // 8
            chunk = int(rate * CHUNK_S) * out.block
            pend = bytearray()
            idx, flags, ts = wintypes.DWORD(), wintypes.DWORD(), ctypes.c_int64()
            p, n = ctypes.c_void_p(), wintypes.DWORD()
            ended = False
            while not self.stop_ev.is_set() and not self.skip_ev.is_set():
                smp = ctypes.c_void_p()
                vcall(reader, 9, READ_ARGS, FIRST_AUDIO, 0, ctypes.byref(idx), ctypes.byref(flags),
                      ctypes.byref(ts), ctypes.byref(smp), what="ReadSample")
                if flags.value & 3:             # error / end of stream
                    release(smp)
                    ended = True
                    break
                if not smp.value:
                    continue
                buf = ctypes.c_void_p()
                try:
                    vcall(smp, 41, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(buf), what="ToContiguous")
                    vcall(buf, 3, (ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)),
                          ctypes.byref(p), None, ctypes.byref(n), what="Lock")
                    pend += ctypes.string_at(p, n.value)
                    vcall(buf, 4, (), what="Unlock")
                finally:
                    release(buf)
                    release(smp)
                out.starving()
                while len(pend) >= chunk:
                    data = bytes(pend[:chunk])
                    del pend[:chunk]
                    out.write(data, self.stop_ev)
                    if not played:
                        played = True
                        self._set("playing")
            if ended and not self.source.live and pend and not self.stop_ev.is_set():
                data = bytes(pend[:len(pend) - len(pend) % out.block])
                out.write(data, self.stop_ev)
            if ended and not self.source.live:
                out.drain(self.stop_ev, self.skip_ev)       # the end of a track plays out
            return played
        finally:
            out, self.out = self.out, None
            if out is not None:
                out.dispose()
            release(ctype)
            release(ptype)
            release(reader)


# ---------------------------------------------------------------------------
#  Controller: tray row, the radio window, saved station and volume (settings["radio"])
# ---------------------------------------------------------------------------
ICON_MUSIC, ICON_STOP, ICON_PLAY = chr(0xE8D6), chr(0xE71A), chr(0xE768)
G_GENRE_PREV, G_GENRE_NEXT = chr(0xE892), chr(0xE893)          # |<  >|
G_STATION_PREV, G_STATION_NEXT = chr(0xE76B), chr(0xE76C)      # <  >
G_RANDOM = chr(0xE8B1)                                          # shuffle


class RadioController:
    def __init__(self, app, lang_get, log):
        global LANG_GET
        LANG_GET = lang_get
        self.app = app
        self.log = log
        self.player = None
        self.current = None             # station id while a player exists
        self.temp = {}                  # id -> station dict of directory stations being tried
        s = app.settings.get("radio", {}) if isinstance(app.settings.get("radio"), dict) else {}
        self.store = Store(log, s)
        self.volume = min(1.0, max(0.0, float(s.get("volume", 0.6))))
        self.genre_last = {}
        for g, v in (s.get("genre_last") or {}).items():
            st = self.store.get(v) or self.store.by_name(v)        # 1.19 kept names
            if st is not None:
                self.genre_last[g] = st["id"]
        self.keys_on = bool(s.get("keys", True))
        self.paused = False
        self.track = ""                 # now playing title ("" = unknown)
        self._genre_job = None          # pending single «.» (a second press within GENRE_DOUBLE_MS = back)
        self.caption = None
        self.window = None
        self.browser_view = None
        self.win_geo = s.get("win") or ""
        self.keys = NumpadKeys(lambda act: app.post(lambda: self.key(act)), lambda: self.player is not None,
                               lambda: self.paused)
        self._station_job = None        # pending single «.» (a second press = previous station)
        if self.keys_on:
            self._hook(True)
        last = s.get("last") or ""
        st = self.store.get(last) or self.store.by_name(last)
        self.last = st["id"] if st else None
        threading.Thread(target=clean_cache, name="radio-clean", daemon=True).start()
        try:
            self._sync_init()
        except Exception:
            log("radio: list sync unavailable: " + traceback.format_exc())
        try:                            # this PC can serve «My PC» music to linked devices
            import lan
            import music_host
            lan.MUSIC_HOST = lambda: music_host.host(log)
        except Exception:
            log("radio: music host unavailable: " + traceback.format_exc())

    # ---- one station list for all linked devices ----
    def _sync_init(self):
        import lan
        self._snap = json.dumps(self.store.doc(), ensure_ascii=False)
        self._push_job = None
        self.store.on_change = self._changed_list
        lan.RADIO_SYNC = self._sync_serve
        self.app.root.after(8000, self.pull_list)      # the link needs a few seconds to find peers

    def _peers(self):
        lan_ctl = getattr(self.app, "lan", None)
        node = getattr(lan_ctl, "node", None)
        if node is None or not node.running:
            return None, []
        return node, [p for p in node.snapshot() if p.get("paired") and p.get("online") and not p.get("revoked")]

    def _sync_serve(self, req):                 # Devices link thread
        op = req.get("op")
        if op == "radio_list_get":
            return {"ok": 1, "doc": self._snap}
        if op == "radio_list_put":
            doc = req.get("doc") or ""
            try:
                d = json.loads(doc)
                rev = float(d.get("rev") or 0)
            except (ValueError, TypeError, AttributeError):
                raise ValueError("bad list")
            if rev > self.store.rev and Store._valid(d):
                self.app.post(lambda: self._take(d))
            return {"ok": 1}
        raise ValueError("unknown radio operation")

    def _take(self, d):
        """tk thread: a newer list from another device."""
        if float(d.get("rev") or 0) <= self.store.rev:
            return
        self.store.replace(d)
        self._snap = json.dumps(self.store.doc(), ensure_ascii=False)
        if self.window is not None:
            try:
                self.window.list_replaced()
            except Exception:
                self.log("radio window refresh failed:\n" + traceback.format_exc())
        self.log("radio: station list taken from another device")

    def _changed_list(self):
        """tk thread: the user edited the list -> to the other devices, 1 s after the last edit."""
        self._snap = json.dumps(self.store.doc(), ensure_ascii=False)
        if self._push_job is not None:
            try:
                self.app.root.after_cancel(self._push_job)
            except Exception:
                pass
        self._push_job = self.app.root.after(1000, self._push)

    def _push(self):
        self._push_job = None
        doc = self._snap
        node, peers = self._peers()
        if not peers:
            return

        def run():
            for p in peers:
                try:
                    ch = node.open(p["id"])
                    try:
                        ch.call({"op": "radio_list_put", "doc": doc})
                    finally:
                        ch.close()
                except Exception as ex:
                    self.log("radio: list to %s: %r" % (p.get("name"), ex))
        threading.Thread(target=run, name="radio-push", daemon=True).start()

    def pull_list(self):
        """Take the newest list among the online linked devices (at start, when the window opens)."""
        node, peers = self._peers()
        if not peers:
            return

        def run():
            for p in peers:
                try:
                    ch = node.open(p["id"])
                    try:
                        r = ch.call({"op": "radio_list_get"})
                    finally:
                        ch.close()
                    d = json.loads(r.get("doc") or "{}")
                    if Store._valid(d) and float(d.get("rev") or 0) > self.store.rev:
                        self.app.post(lambda d=d: self._take(d))
                except Exception as ex:
                    self.log("radio: list from %s: %r" % (p.get("name"), ex))
        threading.Thread(target=run, name="radio-pull", daemon=True).start()

    # ---- «My PC» ----
    def device_name(self):
        lan_ctl = getattr(self.app, "lan", None)
        try:
            if lan_ctl is not None:
                return lan_ctl.device_name()
        except Exception:
            pass
        import socket
        return socket.gethostname()

    def is_this_pc(self, name):
        import socket
        n = (name or "").strip().lower()
        return not n or n in (self.device_name().lower(), socket.gethostname().lower())

    def open_link(self, name):
        lan_ctl = getattr(self.app, "lan", None)
        node = getattr(lan_ctl, "node", None)
        if node is None or not node.running:
            raise OSError(R("pc_off") % name)
        for p in node.snapshot():
            if p.get("paired") and p.get("name", "").lower() == name.lower():
                return node.open(p["id"])
        raise OSError(R("pc_off") % name)

    def station(self, sid):
        if not sid:
            return None
        return self.temp.get(sid) or self.store.get(sid)

    # ---- playback ----
    def play(self, sid):
        st = self.station(sid)
        if st is None:
            return
        self.stop(save=False)
        self.current = sid
        self.paused = False
        self.track = ""
        if sid not in self.temp:
            self.last = sid
            self.genre_last[st["g"]] = sid
        kind = st.get("kind") or "stream"
        if kind == "vk":
            self.player = _Failed(R("vk_later"))
            self.track = R("vk_later")
            self._save()
            self._changed()
            return
        if kind == "pc":
            src = PcSource(st["url"][3:], st.get("host") or MY_PC, self)
        elif kind == "stream":
            src = StreamSource(st["url"])
        elif kind == "ytlive":
            src = YtLiveSource(st["url"], self.log)
        else:
            src = ListSource(st["url"], kind, self.log)
        self.player = Player(src, self.volume, self._on_state, self.log, self._on_track)
        self._save()
        if kind == "stream":
            self._fetch_track(st)
        elif kind == "ytlive":
            self.track = ""
        self._changed()

    def stop(self, save=True):
        pl, self.player = self.player, None
        self.current = None
        self.track = ""
        if pl is not None:
            pl.stop()
        if save:
            self._save()
            self._changed()

    def toggle(self):
        if self.player is not None:
            self.stop()
        elif self.last:
            self.play(self.last)

    def skip_track(self):
        if self.player is not None:
            self.player.skip()

    def prev_track(self):
        if self.player is not None and hasattr(self.player, "prev"):
            self.player.prev()

    def state(self):
        return self.player.state if self.player is not None else None

    def is_list(self):
        st = self.station(self.current)
        return st is not None and st.get("kind") in ("yt", "sc", "pc")

    def _on_state(self, player):            # worker thread
        def ui():
            if player is self.player:
                if player.state == "error" and player.error:
                    self.track = R("login") if player.error == "login" else player.error
                self._changed()
                if player.state == "error" and player.error == "login" and self.window is not None:
                    self.window.open_browser(self.current)
        self.app.post(ui)

    def _on_track(self, player, title):     # worker thread
        def ui():
            if player is self.player:
                self.track = title
                self._changed()
        self.app.post(ui)

    def _changed(self):
        """State, station or track changed: redraw the open tray menu, the window, the caption."""
        if self.caption is not None:
            self.caption.set_loading(self.state() == "connecting")
        try:
            self.app._repopup()
        except Exception:
            pass
        if self.window is not None:
            try:
                self.window.on_player()
            except Exception:
                self.log("radio window update failed:\n" + traceback.format_exc())

    def set_volume(self, v):
        self.volume = min(1.0, max(0.0, round(v, 2)))
        if self.player is not None:
            self.player.volume = self.volume
            out = getattr(self.player, "out", None)
            if out is not None:
                out.set_volume(self.volume)

    def _save(self):
        try:
            d = dict(self.app.settings.get("radio") or {})
            d.pop("open", None)
            d.update(volume=self.volume, last=self.last, genre_last=self.genre_last, keys=self.keys_on,
                     win=self.win_geo)
            self.app._set_setting("radio", d)
        except Exception:
            self.log("radio settings save failed:\n" + traceback.format_exc())

    def shutdown(self):
        self.stop(save=False)
        self._hook(False)
        if self.window is not None:
            try:
                self.window.close()
            except Exception:
                pass
        if self.caption is not None:
            self.caption.destroy()
            self.caption = None

    # ---- window ----
    def warm_pc(self):
        """The radio window opened: start the «My PC» browser now, so a VK / Yandex station
        does not wait for Chrome to start (it closes by itself when unused)."""
        hosts = set(s.get("host") or MY_PC for s in self.store.stations if s.get("kind") == "pc")

        def run():
            for h in hosts:
                try:
                    if self.is_this_pc(h):
                        import music_host
                        music_host.host(self.log).warm()
                    else:
                        ch = self.open_link(h)
                        try:
                            ch.call({"op": "music_warm"})
                        finally:
                            ch.close()
                except Exception as ex:
                    self.log("radio: warm %s: %r" % (h, ex))
        if hosts:
            threading.Thread(target=run, name="radio-warm", daemon=True).start()

    def open_window(self):
        if self.window is not None:
            self.window.show()
            return
        self.pull_list()                # no browser warm-up: nothing runs on the main PC until played
        try:
            import radio_ui
            self.window = radio_ui.RadioWindow(self)
        except Exception:
            self.window = None
            self.log("radio window failed:\n" + traceback.format_exc())

    # ---- now playing title of a live stream: once per pick, on a short-lived thread ----
    def _fetch_track(self, st):
        sid, url = st["id"], st["url"]

        def run():
            try:
                t = fetch_title(url)
            except Exception as ex:
                self.log("radio title %s: %r" % (st["name"], ex))
                return
            if t:
                self.app.post(lambda: self._got_track(sid, t))
        threading.Thread(target=run, name="radio-title", daemon=True).start()

    def _got_track(self, sid, t):
        if sid != self.current:
            return
        self.track = t
        st = self.station(sid)
        if self.caption is not None and st is not None:
            self.caption.update_track(self.store.genre_name(st["g"]), st["name"], t)
        self._changed()

    # ---- Ctrl + Numpad ----
    def _hook(self, on):
        try:
            import voice_sys as vs
            if on:
                vs.HUB.add(self.keys)
            else:
                vs.HUB.remove(self.keys)
        except Exception:
            self.log("radio keys hook failed:\n" + traceback.format_exc())

    def set_keys(self, on):
        self.keys_on = bool(on)
        self._hook(self.keys_on)
        self._save()

    def _say(self, name, gid=None, dg=0, ds=0, vol=None):
        """The caption: genre icons (the current one big), the station on a dark band."""
        if self.caption is None:
            # clicks on it (user 2026-12-04: «кликами по иконкам тоже можно их менять, а клик по
            # станции меняет станцию») come from its window procedure: only queued here
            self.caption = Caption(self.app.root, self.log,
                                   lambda what: self.app.post(lambda: self._caption_click(what)))
        gs = self._genres()
        if gid is not None and gid not in gs:
            gs = [gid]
        self.caption.show(gs, gs.index(gid) if gid in gs else None, name, dg=dg, ds=ds,
                          loading=self.state() == "connecting", vol=vol)

    def _announce(self, dg=0, ds=0):
        st = self.station(self.current)
        if st is not None:
            self._say(st["name"], st["g"], dg=dg, ds=ds)

    def _caption_click(self, what):
        if self.player is None:
            return
        if what in ("genre-", "genre+"):
            self._move("genre", -1 if what == "genre-" else 1)
        elif what in ("station-", "station+"):
            self._move("station", -1 if what == "station-" else 1)
        elif what in ("vol+", "vol-"):
            self.key(what)

    def _genres(self):
        have = set(s["g"] for s in self.store.stations)
        return [g["id"] for g in self.store.genres if g["id"] in have]

    def _here(self):
        """Station the keys move from: the playing one, else the last one, else the first."""
        st = self.station(self.current) or self.station(self.last)
        if st is None or st["id"] in self.temp:
            st = self.store.stations[0] if self.store.stations else None
        return st

    def _pick_genre(self, step):
        gs = self._genres()
        here = self._here()
        if not gs or here is None:
            return
        g = gs[(gs.index(here["g"]) + step) % len(gs)] if here["g"] in gs else gs[0]
        ids = [s["id"] for s in self.store.in_genre(g)]
        self.play(self.genre_last.get(g) if self.genre_last.get(g) in ids else ids[0])
        self._announce(dg=step)

    def step(self, d):
        """Previous / next station of the genre (window buttons: no caption, the window shows it)."""
        here = self._here()
        if here is None:
            return
        ids = [s["id"] for s in self.store.in_genre(here["g"])]
        i = ids.index(here["id"]) if here["id"] in ids else 0
        self.play(ids[(i + d) % len(ids)])

    GENRE_DOUBLE_MS = 350

    def key(self, act):
        """tk thread: one Ctrl+Numpad action (user 2026-12-04: «Ctrl + 0 на нампаде включает радио и
        при включенном листает Жанр вперёд, а даблклик назад. Ctrl + . на нампаде при включенном
        листает радиостанцию вперёд, а даблклик назад»; Ctrl + Num+ / Num- = volume by 5 %)."""
        if act in ("vol+", "vol-"):
            if self.player is None:
                return
            self.set_volume(self.volume + (0.05 if act == "vol+" else -0.05))
            self._save_later()
            if self.window is not None:
                self.window.on_volume()
            st = self.station(self.current)
            if st is not None:
                self._say(st["name"], st["g"], vol=self.volume)
            self._changed()
            return
        if act == "power":
            if self.player is not None:
                st = self.station(self.current)
                self.stop()
                self._say(R("off"), st["g"] if st else None)
            else:
                here = self._here()
                if here is not None:
                    self.play(here["id"])
                    self._announce()
            return
        if act in ("genre", "station") and self.player is None:
            return
        if act == "station" and self.player is None:
            return
        attr = "_genre_job" if act == "genre" else "_station_job"
        job = getattr(self, attr)
        # one press = forward, but only after a short wait: a second press within it means back,
        # and no stream is opened for the one that would be skipped at once
        if job is not None:
            self.app.root.after_cancel(job)
            setattr(self, attr, None)
            self._move(act, -1)
            return

        def single():
            setattr(self, attr, None)
            self._move(act, 1)
        setattr(self, attr, self.app.root.after(self.GENRE_DOUBLE_MS, single))

    def _move(self, act, d):
        if act == "genre":
            self._pick_genre(d)
            return
        here = self._here()
        if here is None:
            return
        ids = [s["id"] for s in self.store.in_genre(here["g"])]
        i = ids.index(here["id"]) if here["id"] in ids else 0
        self.play(ids[(i + d) % len(ids)])
        self._announce(ds=d)

    # ---- tray menu: one row that opens the window ----
    def build_popup(self, parent, width, col, font, font_sm, icon_font, close=None):
        """Off: the row «Радио» (click = the radio window, ▶ = play). On: the same place holds the
        controls instead (user 2026-12-04: «Кнопки управления радио заменяют строку радио когда
        радио включено. А если нет - то это просто строка радио и всё»): stop, genre back,
        station back, random, station forward, genre forward, the volume; the wheel = volume."""
        st = self.state()
        row = tk.Frame(parent, bg=col["sf"], height=32, width=width)
        row.pack(fill="x")
        row.pack_propagate(False)

        def wheel(e):
            if self.player is None:
                return
            self.set_volume(self.volume + (0.05 if e.delta > 0 else -0.05))
            vol.configure(text="%d%%" % round(self.volume * 100))
            self._save_later()
            if self.window is not None:
                self.window.on_volume()

        def btn(parent_, glyph, act, fg=None, w=3):
            b = tk.Label(parent_, text=glyph, bg=col["sf"], fg=fg or col["tx"], font=(icon_font, 10), width=w,
                         cursor="hand2")
            b.pack(side="left", fill="y")
            b.bind("<Enter>", lambda _e: b.configure(bg=col["hv"]))
            b.bind("<Leave>", lambda _e: b.configure(bg=col["sf"]))
            b.bind("<Button-1>", lambda _e: (act(), "break")[1])
            b.bind("<MouseWheel>", wheel)
            return b

        if st is None:
            row.destroy()                   # off: only the tile of the tools row (tray_toggle)
            return
        vol = tk.Label(row, text="%d%%" % round(self.volume * 100), bg=col["sf"], fg=col["dim"], font=font_sm,
                       width=5)
        vol.pack(side="right", padx=(0, 8))
        vol.bind("<MouseWheel>", wheel)
        row.bind("<MouseWheel>", wheel)
        inner = tk.Frame(row, bg=col["sf"])
        inner.pack(side="left", fill="y", padx=(8, 0))
        btn(inner, ICON_STOP, self.stop, fg=col["err"] if st == "error" else col["ac"])
        btn(inner, G_GENRE_PREV, lambda: self._move("genre", -1))
        btn(inner, G_STATION_PREV, lambda: self._move("station", -1))
        btn(inner, G_RANDOM, self.shuffle)
        btn(inner, G_STATION_NEXT, lambda: self._move("station", 1))
        btn(inner, G_GENRE_NEXT, lambda: self._move("genre", 1))

    def tray_toggle(self):
        """The radio tile of the tray menu: on (the last station, with the caption) / off."""
        if self.player is not None:
            st = self.station(self.current)
            self.stop()
            self._say(R("off"), st["g"] if st else None)
        else:
            here = self._here()
            if here is not None:
                self.play(here["id"])
                self._announce()
        self._changed()

    def shuffle(self):
        """A random station of any genre, never the one playing now."""
        pool = [s for s in self.store.stations if s["id"] != self.current and s["id"] not in self.temp]
        if not pool:
            return
        st = random.choice(pool)
        self.play(st["id"])
        self._announce()

    _save_job = None

    def _save_later(self):
        """Wheel ticks come in bursts: write the settings file once, 1 s after the last."""
        if self._save_job is not None:
            try:
                self.app.root.after_cancel(self._save_job)
            except Exception:
                pass

        def run():
            self._save_job = None
            self._save()
        self._save_job = self.app.root.after(1000, run)


class _Failed:
    """A station that cannot play here (VK until «My PC» exists): shown as an error."""
    state = "error"

    def __init__(self, why):
        self.why = why
        self.volume = 1.0

    def stop(self):
        pass

    def skip(self):
        pass


# ---------------------------------------------------------------------------
#  Now playing title: one short look at the ICY metadata (about 16 KB), only when a
#  station is picked; no polling (user: «не грузить сеть»)
# ---------------------------------------------------------------------------
def fetch_title(url, timeout=6.0):
    import re
    import urllib.request
    req = urllib.request.Request(url, headers={"Icy-MetaData": "1", "User-Agent": "HDContainer"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        mi = int(r.headers.get("icy-metaint") or 0)
        if not mi or mi > 256 * 1024:
            return ""
        left = mi
        while left > 0:
            b = r.read(min(left, 16384))
            if not b:
                return ""
            left -= len(b)
        n = r.read(1)
        if not n or not n[0]:
            return ""
        meta = r.read(n[0] * 16)
    text = ""
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            text = meta.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    m = re.search(r"StreamTitle='(.*?)';", text, re.S)
    t = (m.group(1) if m else "").strip(" -\x00")
    return "" if t.lower() in ("", "unknown", "-", "live") else t


# ---------------------------------------------------------------------------
#  Ctrl + Numpad keys (a handler of voice_sys.HUB, the one shared keyboard hook)
# ---------------------------------------------------------------------------
VK_NUM0, VK_NUM1, VK_NUM2, VK_NUM3 = 0x60, 0x61, 0x62, 0x63
VK_DECIMAL, VK_SEPARATOR = 0x6E, 0x6C
# user 2026-12-04: «Ctrl + Num1 - пауза, Ctrl + Num2 - тише, Ctrl + Num3 - громче»
# then: «нафиг не нужна пауза», «запятая меняет станцию, а единица жанр»: Num0 = on / off
KEY_ACT = {VK_NUM0: "power", VK_NUM1: "genre", VK_DECIMAL: "station", VK_SEPARATOR: "station",
           VK_NUM2: "vol-", VK_NUM3: "vol+"}
ONLY_PLAYING = ("genre", "station", "vol+", "vol-")     # these pass through while the radio is off
REPEATING = ("vol+", "vol-")                   # a held key keeps changing the volume
_OTHER_MODS = (0x10, 0x12, 0x5B, 0x5C)             # Shift, Alt, Win: another chord, not ours


class NumpadKeys:
    """Ctrl + Num0 / Num1 / Num2 / Num3 / Num-decimal (user: «только все Alt+», then «давай на
    Ctrl управление радио»: Ctrl has no Alt-code typing, no window menu and no Left-Alt
    dictation to collide with). Ctrl alone is never swallowed."""

    def __init__(self, on_key, playing=lambda: True, paused=lambda: False):
        self.paused = paused
        self.on_key = on_key            # called on the hook thread: must only queue
        self.playing = playing          # attribute read only: safe from the hook thread
        self._swallowed = set()

    def _handle(self, vk, up):
        act = KEY_ACT.get(vk)
        if act is None:
            return False
        if up:
            if vk in self._swallowed:
                self._swallowed.discard(vk)
                return True
            return False
        import voice_sys as vs
        u = ctypes.windll.user32
        if not u.GetAsyncKeyState(0x11) & 0x8000:            # Ctrl
            return False
        if any(u.GetAsyncKeyState(m) & 0x8000 for m in _OTHER_MODS) or vs.hotkeys_excluded_now("radio"):
            return False
        if act in ONLY_PLAYING and not self.playing():
            return False                # Ctrl+Num- / + stay the zoom keys of other programs
        if vk not in self._swallowed or act in REPEATING:   # auto-repeat: one action, but volume repeats
            self._swallowed.add(vk)
            self.on_key(act)
        return True


# ---------------------------------------------------------------------------
#  Caption at the top of the screen: genre / station / track in white, then it fades out.
#  Layered, click-through, never activated; a tk timer runs only while it is visible.
# ---------------------------------------------------------------------------
class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


_u32 = ctypes.WinDLL("user32")
_u32.MonitorFromPoint.restype = ctypes.c_void_p
_u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
_u32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_u32.LoadCursorW.restype = ctypes.c_void_p
_u32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_u32.SetCursor.restype = ctypes.c_void_p
_u32.SetCursor.argtypes = [ctypes.c_void_p]


class Caption:
    """Top-centre caption (user 2026-12-04): the genre icon big in the middle with a dark
    translucent band carrying the station name, the previous / next genre icons smaller on the
    left and right. Switching slides the icons (genre) or the name (station); while the station
    connects a light sweeps round the big icon so it never looks frozen. Layered, click-through,
    never activated; tk timers run only while it is visible."""
    SHOW_MS, FADE_MS, STEP_MS, ANIM_MS = 2600, 450, 16, 260
    CLS = "HDContainerRadioCaption"
    SIDE = 0.6                                  # side icon size / big icon size

    def __init__(self, root, log, on_click=None):
        import recorder as rc           # its Win32 / Pillow helpers (already loaded by the app)
        self.rc, self.root, self.log = rc, root, log
        self.on_click = on_click        # called from the window procedure: must only queue
        self._band_rect = None
        self.hwnd = None
        self._dc = None
        self._job = None                # fade timer
        self._tick_job = None           # animation timer
        self._alpha = 255
        self._img = None
        self._xy = (0, 0)
        self._proc = rc.WNDPROC(self._wndproc)
        self.s = rc._dpi_scale()
        self.B = int(128 * self.s)
        self.D = int(self.B * (0.5 + self.SIDE / 2) + 18 * self.s)
        self.pad = int(14 * self.s)
        self.W = 2 * self.D + int(self.B * self.SIDE) + 2 * self.pad
        self.H = self.B + 2 * self.pad
        self.gs, self.gi = [], None
        self.og = 0.0                   # genre slide offset (slots), animates to 0
        self.os = 0.0                   # station slide offset, animates to 0
        self.name, self.old_name = "", ""
        self.loading = False
        self.vol = None                 # target volume shown by the bar (None = no bar)
        self.vol_shown = None           # the bar glides to the target
        self.pulse = 0.0                # 1 right after a volume step: the big icon bumps
        self._t0 = 0.0
        self._fonts = None

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == 0x0021:                       # WM_MOUSEACTIVATE
            return 3                            # MA_NOACTIVATE
        if msg == 0x0020:                       # WM_SETCURSOR: a hand over the clickable parts
            _u32.SetCursor(_u32.LoadCursorW(None, 32649))
            return 1
        if msg == 0x020A and self.on_click is not None:   # WM_MOUSEWHEEL over it = volume (user 2026-12-04)
            try:
                self.on_click("vol+" if ctypes.c_short((wp >> 16) & 0xFFFF).value > 0 else "vol-")
            except Exception:
                pass
            return 0
        if msg in (0x0201, 0x0204) and self.on_click is not None:    # WM_LBUTTONDOWN / WM_RBUTTONDOWN
            x, y = ctypes.c_short(lp & 0xFFFF).value, ctypes.c_short((lp >> 16) & 0xFFFF).value
            what = self._hit(x, y, msg == 0x0204)
            if what:
                try:
                    self.on_click(what)
                except Exception:
                    pass
            return 0
        return self.rc.u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _hit(self, x, y, right):
        """Side icons = genre back / forward, the band (and the big icon) = station forward,
        a right click there = station back."""
        cx = self.W / 2
        b = self._band_rect
        if b and b[0] <= x <= b[2] and b[1] <= y <= b[3]:
            return "station-" if right else "station+"
        if x < cx - self.B / 2:
            return "genre-"
        if x > cx + self.B / 2:
            return "genre+"
        return "station-" if right else "station+"

    def _create(self):
        rc = self.rc
        hinst = rc.k32.GetModuleHandleW(None)
        wc = rc.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(rc.WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = self.CLS
        rc.u32.RegisterClassExW(ctypes.byref(wc))
        ex = rc.WS_EX_LAYERED | rc.WS_EX_TOPMOST | rc.WS_EX_TOOLWINDOW | rc.WS_EX_NOACTIVATE
        self.hwnd = rc.u32.CreateWindowExW(ex, self.CLS, "HDContainer radio", rc.WS_POPUP,
                                           0, 0, 10, 10, None, None, hinst, None)

    # ---- state ----
    def show(self, gs, gi, name, dg=0, ds=0, loading=False, vol=None):
        try:
            if not self.hwnd:
                self._create()
            visible = self._lines_visible()
            if visible and dg:
                self.og += dg                   # keeps sliding from where it is now
            else:
                self.og = 0.0
            if visible and (ds or dg) and name != self.name:
                self.old_name, self.os = self.name, float(ds or dg)
            elif not visible or name != self.name:
                self.os = 0.0
            self.gs, self.gi, self.name = list(gs), gi, name
            self.loading = loading
            if vol is not None:
                if self.vol_shown is None or not visible or self.vol is None:
                    self.vol_shown = vol
                self.pulse = 1.0 if (vol > (self.vol or 0)) or self.vol is None else -1.0
            else:
                self.vol_shown = None
            self.vol = vol
            self._alpha = 255
            if self._job is not None:
                self.root.after_cancel(self._job)
                self._job = None
            self._xy = self._pos(self.W, self.H)
            self._frame()
            self.rc.u32.ShowWindow(self.hwnd, 4)          # SW_SHOWNOACTIVATE
            self._run()
        except Exception:
            self.log("radio caption failed:\n" + traceback.format_exc())

    def set_loading(self, on):
        if on == self.loading or not self._lines_visible():
            self.loading = on
            return
        self.loading = on
        self._alpha = 255
        if self._job is not None:
            self.root.after_cancel(self._job)
            self._job = None
        self._run()

    def update_track(self, *_a):
        """The caption shows the station only (user 2026-12-04)."""

    def _lines_visible(self):
        return bool(self.hwnd) and (self._job is not None or self._tick_job is not None)

    # ---- timers: animation while sliding or loading, then hold, then fade ----
    def _run(self):
        if self._tick_job is None:
            self._last = time.time()
            self._tick_job = self.root.after(self.STEP_MS, self._tick)

    def _tick(self):
        self._tick_job = None
        try:
            now = time.time()
            dt = now - self._last
            self._last = now
            k = 1.0 - 0.5 ** (dt * 1000 / (self.ANIM_MS / 4))       # ease out, ~ANIM_MS to settle
            self.og -= self.og * k
            self.os -= self.os * k
            if abs(self.og) < 0.004:
                self.og = 0.0
            if abs(self.os) < 0.004:
                self.os = 0.0
            if self.vol is not None and self.vol_shown is not None:
                self.vol_shown += (self.vol - self.vol_shown) * k
                if abs(self.vol - self.vol_shown) < 0.002:
                    self.vol_shown = self.vol
            self.pulse -= self.pulse * k
            if abs(self.pulse) < 0.01:
                self.pulse = 0.0
            self._frame()
            if self.og or self.os or self.loading or self.pulse or (self.vol is not None and self.vol_shown != self.vol):
                self._tick_job = self.root.after(self.STEP_MS, self._tick)
            else:
                self._job = self.root.after(self.SHOW_MS, self._fade)
        except Exception:
            self.log("radio caption failed:\n" + traceback.format_exc())

    def _fade(self):
        self._alpha -= max(1, int(255 * self.STEP_MS / self.FADE_MS))
        if self._alpha <= 0:
            self._job = None
            self.rc.u32.ShowWindow(self.hwnd, 0)
            return
        self._blit()
        self._job = self.root.after(self.STEP_MS, self._fade)

    # ---- drawing ----
    def _font(self):
        if self._fonts is None:
            rc, s = self.rc, self.s
            self._fonts = rc._font(["seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"], int(15 * s))
        return self._fonts

    def _frame(self):
        from PIL import Image, ImageDraw, ImageFilter
        import radio_icons
        s, B, D, W, H = self.s, self.B, self.D, self.W, self.H
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        cx, cy = W / 2, H / 2
        slots = []
        if self.gi is not None and self.gs:
            n = len(self.gs)
            lo, hi = int(math.floor(-2 - self.og)), int(math.ceil(2 - self.og))
            for k in range(lo, hi + 1):
                x = k + self.og
                if abs(x) > 1.6 or (n < 3 and k != 0 and abs(k) >= n):
                    continue
                if n == 1 and k != 0:
                    continue
                slots.append((abs(x), x, self.gs[(self.gi + k) % n]))
        fast = bool(self.og)
        for ax, x, gid in sorted(slots, reverse=True):      # far ones first, the centre on top
            f = min(ax, 1.0)
            size = B * (1 - (1 - self.SIDE) * f) * (1 + 0.07 * self.pulse * max(0.0, 1 - ax * 2))
            a = 1.0 - 0.45 * f
            if ax > 1.0:
                a *= max(0.0, 1 - (ax - 1.0) / 0.6)
            if a <= 0.01:
                continue
            ic = radio_icons.image(gid, size, fast=fast)
            if a < 0.999:
                ic.putalpha(ic.split()[3].point(lambda v, a=a: int(v * a)))
            px, py = int(cx + x * D - ic.width / 2), int(cy - ic.height / 2)
            # a soft shadow keeps the tiles readable on light backgrounds
            sh = Image.new("RGBA", (ic.width + 16, ic.height + 16), (0, 0, 0, 0))
            sh.putalpha(Image.new("L", sh.size, 0))
            m = ic.split()[3].point(lambda v, a=a: int(v * 0.5))
            sh.paste((0, 0, 0, 255), (8, 10), m)
            sh = sh.filter(ImageFilter.GaussianBlur(5 * s))
            img.alpha_composite(sh, (max(0, px - 8), max(0, py - 8)))
            img.alpha_composite(ic, (px, py))
        if self.loading:
            self._sweep(img, cx, cy)
        self._band(img, cx, cy)
        self._img = img
        self._blit()

    def _sweep(self, img, cx, cy):
        """Connecting: a bright arc runs round the big icon and the tile breathes (not frozen)."""
        from PIL import Image, ImageDraw, ImageFilter
        B, s = self.B, self.s
        t = time.time()
        ring = Image.new("RGBA", img.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ring)
        r = B / 2 + 5 * s
        box = (cx - r, cy - r, cx + r, cy + r)
        start = (t * 360 * 0.9) % 360
        w = max(2, int(3 * s))
        d.rounded_rectangle(box, radius=int(B * 0.23 + 5 * s), outline=(255, 255, 255, 40), width=w)
        mask = Image.new("L", img.size, 0)
        ImageDraw.Draw(mask).pieslice((cx - 2 * r, cy - 2 * r, cx + 2 * r, cy + 2 * r), start, start + 70, fill=255)
        hot = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(hot).rounded_rectangle(box, radius=int(B * 0.23 + 5 * s), outline=(255, 255, 255, 235), width=w)
        ring.paste(hot, (0, 0), mask.filter(ImageFilter.GaussianBlur(6 * s)))
        img.alpha_composite(ring)
        # the tile dims and brightens slowly
        k = 0.5 + 0.5 * math.sin(t * 5)
        veil = Image.new("RGBA", (B, B), (0, 0, 0, 0))
        ImageDraw.Draw(veil).rounded_rectangle((0, 0, B - 1, B - 1), radius=int(B * 0.23), fill=(0, 0, 0, int(70 * k)))
        img.alpha_composite(veil, (int(cx - B / 2), int(cy - B / 2)))

    def _band(self, img, cx, cy):
        from PIL import Image, ImageDraw
        s, B, W = self.s, self.B, self.W
        f = self._font()
        probe = ImageDraw.Draw(img)

        def fit(t):
            t = t or ""
            while t and probe.textlength(t, font=f) > W - 2 * self.pad - 30 * s:
                t = t[:-2] + "…" if not t.endswith("…") else t[:-2] + "…"
            return t
        name, old = fit(self.name), fit(self.old_name)
        bh = int(34 * s)
        tw = max(probe.textlength(name, font=f), probe.textlength(old, font=f) if self.os else 0)
        bw = int(min(W - 2 * self.pad, max(B * 1.3, tw + 36 * s)))
        y0 = int(cy + B * 0.16)
        self._band_rect = (cx - bw / 2, y0, cx + bw / 2, y0 + bh)
        band = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(band).rounded_rectangle((cx - bw / 2, y0, cx + bw / 2, y0 + bh), radius=int(6 * s), fill=(8, 8, 10, 175))
        img.alpha_composite(band)
        layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
        dl = ImageDraw.Draw(layer)
        asc = f.getbbox("Hg")
        ty = y0 + (bh - (asc[3] - asc[1])) / 2 - asc[1]
        if self.vol is not None:
            ty -= 3 * s
        shift = 40 * s
        if self.os:
            a_old = int(255 * max(0.0, min(1.0, (abs(self.os) - 0.45) / 0.55)))
            dl.text((cx - probe.textlength(old, font=f) / 2 - (1 - abs(self.os)) * shift * (1 if self.os > 0 else -1), ty),
                    old, font=f, fill=(255, 255, 255, a_old))
        a_new = int(255 * max(0.0, min(1.0, (0.55 - abs(self.os)) / 0.55)))
        dl.text((cx - probe.textlength(name, font=f) / 2 + self.os * shift, ty), name, font=f, fill=(255, 255, 255, a_new))
        # clip the sliding text to the band
        clip = Image.new("L", img.size, 0)
        ImageDraw.Draw(clip).rounded_rectangle((cx - bw / 2, y0, cx + bw / 2, y0 + bh), radius=int(6 * s), fill=255)
        from PIL import ImageChops
        layer.putalpha(ImageChops.multiply(layer.split()[3], clip))
        img.alpha_composite(layer)
        if self.vol is not None:
            d = ImageDraw.Draw(img)
            x0, x1, yb = cx - bw / 2 + 12 * s, cx + bw / 2 - 12 * s, y0 + bh - 6 * s
            v = self.vol_shown if self.vol_shown is not None else self.vol
            d.rounded_rectangle((x0, yb, x1, yb + 3 * s), radius=int(1.5 * s), fill=(255, 255, 255, 70))
            d.rounded_rectangle((x0, yb, x0 + (x1 - x0) * max(0.0, min(1.0, v)), yb + 3 * s),
                                radius=int(1.5 * s), fill=(255, 255, 255, 240))

    def _pos(self, W, H):
        """Top centre of the work area of the monitor under the mouse."""
        p = wintypes.POINT()
        _u32.GetCursorPos(ctypes.byref(p))
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        _u32.GetMonitorInfoW(_u32.MonitorFromPoint(p, 2), ctypes.byref(mi))
        r = mi.rcWork
        return r.left + (r.right - r.left - W) // 2, r.top + int(10 * self.s)

    def _blit(self):
        from PIL import Image
        rc, img = self.rc, self._img
        W, H = img.size
        if self._dc is None or self._dc[3] != (W, H) or self._dc[5] is not img:
            a = img.split()[3]
            r, g, b, _ = img.convert("RGBa").split()
            data = Image.merge("RGBA", (b, g, r, a)).tobytes()
            if self._dc is None or self._dc[3] != (W, H):
                self._free_dc()
                bmi = rc.BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(rc.BITMAPINFOHEADER)
                bmi.biWidth, bmi.biHeight, bmi.biPlanes, bmi.biBitCount = W, -H, 1, 32
                mdc = rc.g32.CreateCompatibleDC(None)
                bits = ctypes.c_void_p()
                hbm = rc.g32.CreateDIBSection(mdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
                old = rc.g32.SelectObject(mdc, hbm)
                self._dc = [mdc, hbm, old, (W, H), bits, None]
            ctypes.memmove(self._dc[4], data, len(data))
            self._dc[5] = img                   # fade steps only change the global alpha
        mdc = self._dc[0]
        blend = rc.BLENDFUNCTION(0, 0, max(0, min(255, self._alpha)), 1)
        sdc = rc.u32.GetDC(None)
        try:
            rc.u32.UpdateLayeredWindow(self.hwnd, sdc, ctypes.byref(wintypes.POINT(*self._xy)),
                                       ctypes.byref(rc.SIZE(W, H)), mdc, ctypes.byref(wintypes.POINT(0, 0)),
                                       0, ctypes.byref(blend), rc.ULW_ALPHA)
        finally:
            rc.u32.ReleaseDC(None, sdc)

    def _free_dc(self):
        if self._dc:
            mdc, hbm, old = self._dc[:3]
            self.rc.g32.SelectObject(mdc, old)
            self.rc.g32.DeleteObject(hbm)
            self.rc.g32.DeleteDC(mdc)
            self._dc = None

    def destroy(self):
        if self._job is not None:
            try:
                self.root.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        self._free_dc()
        if self.hwnd:
            self.rc.u32.DestroyWindow(self.hwnd)
            self.hwnd = None
