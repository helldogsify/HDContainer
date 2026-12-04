# -*- coding: utf-8 -*-
"""The radio window (1.21.0): genres on the left, their stations on the right, one field on top
for search and for adding a link (stream, YouTube, SoundCloud), the player along the bottom.

Editing is direct (user, 2026-12-04: «Там я смогу удалять и править радиостанции внутри»):
the «⋯» of a row (or a right click) renames, changes the link, moves or deletes; rows are
dragged to reorder, a station dropped on a genre moves there. No timers: the window redraws
when the controller reports a change (RadioController._changed -> on_player).
"""
import json
import threading
import traceback
import urllib.parse
import urllib.request
import tkinter as tk

import radio
import lan_ui

ICON = "Segoe MDL2 Assets"
G_PLAY, G_STOP, G_PREV, G_NEXT = chr(0xE768), chr(0xE71A), chr(0xE892), chr(0xE893)
G_MORE, G_ADD, G_SEARCH, G_VOL, G_SKIP = chr(0xE712), chr(0xE710), chr(0xE721), chr(0xE767), chr(0xE72A)
G_ON, G_ERR = chr(0xE767), chr(0xE783)
KIND_LABEL = {"yt": "YouTube", "sc": "SoundCloud", "vk": "VK", "pc": ""}
DIR_API = "https://de1.api.radio-browser.info/json/stations/search"


class RadioWindow:
    def __init__(self, ctl):
        self.ctl = ctl
        self.store = ctl.store
        self.root = ctl.app.root
        c = self.c = lan_ui.colors()
        self.u = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.query = ""
        self.dir_q = None               # query of the directory results shown
        self.dir_res = []               # temp station dicts from the radio directory
        self._dir_job = None
        self._drag = None
        self._editing = False
        st = ctl.station(ctl.current) or ctl.station(ctl.last)
        self.genre = st["g"] if st and self.store.genre(st["g"]) else (self.store.genres[0]["id"] if self.store.genres else None)

        win = tk.Toplevel(self.root)
        self.win = win
        win.title(radio.R("tab"))
        ico = lan_ui._C("_ICON", "")
        try:
            if ico:
                win.iconbitmap(ico)
        except Exception:
            pass
        win.configure(bg=c["sf"])
        W, H = int(860 * self.u), int(580 * self.u)
        geo = ctl.win_geo
        if not geo:
            sx, sy = win.winfo_screenwidth(), win.winfo_screenheight()
            geo = "%dx%d+%d+%d" % (W, H, max(0, (sx - W) // 2), max(0, (sy - H) // 2))
        win.geometry(geo)
        win.minsize(int(560 * self.u), int(360 * self.u))
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<MouseWheel>", self._wheel)
        win.bind("<Escape>", lambda e: self._clear_search())
        self._build()
        self.render_genres()
        self.render_list()
        self.on_player()
        self.show()
        self._see_genre()

    # ------------------------------------------------------------------ window
    def show(self):
        try:
            self.win.deiconify()
            self.win.lift()
            self.win.focus_force()
        except Exception:
            pass

    def close(self):
        try:
            self.ctl.win_geo = self.win.geometry()
            self.ctl._save()
        except Exception:
            pass
        self.ctl.window = None
        if self._load_job is not None:
            self.win.after_cancel(self._load_job)
            self._load_job = None
        try:
            self.win.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------------ layout
    def _build(self):
        c, u, win = self.c, self.u, self.win
        bar = tk.Frame(win, bg=c["bg"], height=int(64 * u))
        bar.pack(side="bottom", fill="x")
        bar.pack_propagate(False)
        tk.Frame(win, bg=c["border"], height=1).pack(side="bottom", fill="x")
        self._build_bar(bar)

        side = tk.Frame(win, bg=c["bg"], width=int(220 * u))
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(win, bg=c["border"], width=1).pack(side="left", fill="y")
        self.g_area = Scroll(side, c["bg"], c)
        self.g_area.pack(fill="both", expand=True, pady=(int(8 * u), 0))

        main = tk.Frame(win, bg=c["sf"])
        main.pack(side="left", fill="both", expand=True)
        top = tk.Frame(main, bg=c["sf2"], height=int(36 * u))
        top.pack(fill="x", padx=int(14 * u), pady=(int(12 * u), int(8 * u)))
        top.pack_propagate(False)
        tk.Label(top, text=G_SEARCH, font=(ICON, 10), bg=c["sf2"], fg=c["dim"]).pack(side="left", padx=(int(10 * u), int(6 * u)))
        self.sv = tk.StringVar()
        e = tk.Entry(top, textvariable=self.sv, bg=c["sf2"], fg=c["tx"], insertbackground=c["tx"], relief="flat",
                     font=c["font"], highlightthickness=0, bd=0)
        e.pack(side="left", fill="both", expand=True, padx=(0, int(10 * u)))
        self.entry = e
        self._ph = tk.Label(top, text=radio.R("search"), font=c["font"], bg=c["sf2"], fg=c["dim"])
        self._ph.bind("<Button-1>", lambda _e: e.focus_set())
        self._place_ph()
        e.bind("<FocusIn>", lambda _e: self._place_ph())
        e.bind("<FocusOut>", lambda _e: self._place_ph())
        e.bind("<Return>", lambda _e: self._enter())
        self.sv.trace_add("write", lambda *_a: self._typed())
        self.s_area = Scroll(main, c["sf"], c)
        self.s_area.pack(fill="both", expand=True)

    def _place_ph(self):
        if self.sv.get() or self.root.focus_get() is self.entry:
            self._ph.place_forget()
        else:
            self._ph.place(in_=self.entry, x=0, rely=0.5, anchor="w")

    def _build_bar(self, bar):
        c, u = self.c, self.u

        def gbtn(parent, glyph, cmd, size=13):
            b = tk.Label(parent, text=glyph, font=(ICON, size), bg=c["bg"], fg=c["tx"], cursor="hand2",
                         width=3)
            b.bind("<Enter>", lambda _e: b.configure(fg=c["accent_hi"]))
            b.bind("<Leave>", lambda _e: b.configure(fg=c["tx"]))
            b.bind("<Button-1>", lambda _e: cmd())
            return b
        left = tk.Frame(bar, bg=c["bg"])
        left.pack(side="left", padx=(int(10 * u), int(6 * u)))
        self.b_prev = gbtn(left, G_PREV, self.ctl.prev_track, 11)
        self.b_play = gbtn(left, G_PLAY, self._toggle, 16)
        self.b_play.pack(side="left")
        self.b_next = gbtn(left, G_NEXT, self.ctl.skip_track, 11)

        right = tk.Frame(bar, bg=c["bg"])
        right.pack(side="right", padx=(int(6 * u), int(16 * u)))
        tk.Label(right, text=G_VOL, font=(ICON, 10), bg=c["bg"], fg=c["dim"]).pack(side="left", padx=(int(8 * u), int(4 * u)))
        self.vol = Slider(right, self.ctl.volume, self._set_volume, c, int(120 * u), int(24 * u))
        self.vol.pack(side="left")
        self.l_vol = tk.Label(right, text="", font=c["font_sm"], bg=c["bg"], fg=c["dim"], width=4, anchor="e")
        self.l_vol.pack(side="left")

        self.load_cv = tk.Canvas(bar, height=2, bg=c["bg"], highlightthickness=0, bd=0)
        self.load_cv.place(x=0, y=0, relwidth=1, height=2)
        self._load_job = None
        self._load_x = 0.0
        mid = tk.Frame(bar, bg=c["bg"])
        mid.pack(side="left", fill="both", expand=True, padx=(int(6 * u), 0))
        inner = tk.Frame(mid, bg=c["bg"])
        inner.place(relx=0, rely=0.5, anchor="w", relwidth=1)
        self.l_name = tk.Label(inner, text="", font=c["font_title"], bg=c["bg"], fg=c["tx"], anchor="w")
        self.l_name.pack(fill="x")
        self.l_track = tk.Label(inner, text="", font=c["font_sm"], bg=c["bg"], fg=c["dim"], anchor="w")
        self.l_track.pack(fill="x")

    # ------------------------------------------------------------------ player bar
    def _loading(self, on):
        if on and self._load_job is None:
            self._load_tick()
        elif not on and self._load_job is not None:
            self.win.after_cancel(self._load_job)
            self._load_job = None
            self.load_cv.delete("all")

    def _load_tick(self):
        W = max(1, self.load_cv.winfo_width())
        seg = W * 0.22
        self._load_x = (self._load_x + W * 0.012) % (W + seg)
        x = self._load_x - seg
        self.load_cv.delete("all")
        self.load_cv.create_rectangle(x, 0, x + seg, 2, fill=self.c["accent"], outline="")
        self._load_job = self.win.after(16, self._load_tick)

    def on_player(self):
        c, ctl = self.c, self.ctl
        st = ctl.state()
        self._loading(st == "connecting")
        cur = ctl.station(ctl.current) or (ctl.station(ctl.last) if st is None else None)
        self.b_play.configure(text=G_STOP if st is not None else G_PLAY)
        name = cur["name"] if cur else ""
        self.l_name.configure(text=name, fg=c["tx"] if st is not None else c["dim"])
        if st == "error":
            self.l_track.configure(text=ctl.track or radio.R("no_link"), fg=c["danger"])
        elif st == "connecting":
            self.l_track.configure(text="…" if not ctl.track else ctl.track, fg=c["dim"])
        elif st == "playing":
            self.l_track.configure(text=ctl.track or (cur and self.store.genre_name(cur["g"])) or "", fg=c["dim"])
        else:
            self.l_track.configure(text=(cur and self.store.genre_name(cur["g"])) or "", fg=c["dim"])
        if st is not None and ctl.is_list():          # tracks can be switched: ⏮ ▶ ⏭
            self.b_prev.pack(side="left", before=self.b_play)
            self.b_next.pack(side="left", after=self.b_play)
        else:                                       # one live stream: ▶ only
            self.b_prev.pack_forget()
            self.b_next.pack_forget()
        self.on_volume()
        if not self._editing and self._drag is None:
            self.render_genres()
            self.render_list()

    def on_volume(self):
        self.vol.set(self.ctl.volume)
        self.l_vol.configure(text="%d%%" % round(self.ctl.volume * 100))

    def _set_volume(self, v):
        self.ctl.set_volume(v)
        self.l_vol.configure(text="%d%%" % round(self.ctl.volume * 100))
        self.ctl._save_later()
        try:
            self.ctl.app._repopup()
        except Exception:
            pass

    def _toggle(self):
        if self.ctl.player is not None:
            self.ctl.stop()
        else:
            sid = self.ctl.last or (self.store.in_genre(self.genre)[0]["id"] if self.store.in_genre(self.genre) else None)
            if sid:
                self.ctl.play(sid)

    def _wheel(self, e):
        w = self.win.winfo_containing(e.x_root, e.y_root)
        while w is not None:
            if w is self.g_area.canvas or w is self.g_area:
                self.g_area.scroll(e.delta)
                return
            if w is self.s_area.canvas or w is self.s_area:
                self.s_area.scroll(e.delta)
                return
            if w is self.vol or w is self.b_play.master.master:
                self._set_volume(self.ctl.volume + (0.05 if e.delta > 0 else -0.05))
                self.vol.set(self.ctl.volume)
                return
            w = getattr(w, "master", None)

    # ------------------------------------------------------------------ genres
    def render_genres(self):
        c, u = self.c, self.u
        box = self.g_area.inner
        for w in box.winfo_children():
            w.destroy()
        cur = self.ctl.station(self.ctl.current)
        playing_g = cur["g"] if cur and self.ctl.player is not None else None
        for g in self.store.genres:
            sel = g["id"] == self.genre and not self.query
            bg = c["sf"] if sel else c["bg"]
            row = tk.Frame(box, bg=bg, height=int(36 * u), cursor="hand2")
            row.pack(fill="x")
            row.pack_propagate(False)
            more = tk.Label(row, text=G_MORE, font=(ICON, 9), bg=bg, fg=bg, width=3, cursor="hand2")
            more.pack(side="right")
            ic = tk.Label(row, image=self._genre_icon(g["id"]), bg=bg, cursor="hand2", bd=0)
            ic.pack(side="left", padx=(int(10 * u), int(8 * u)))
            t = tk.Label(row, text=g["name"], font=c["font"], bg=bg, anchor="w", cursor="hand2",
                         fg=c["accent_hi"] if g["id"] == playing_g else (c["tx"] if sel else c["dim"]))
            t.pack(side="left", fill="x", expand=True)
            key = ("g", g["id"])
            for w in (row, ic, t, more):
                w._rkey = key
            self._hover((row, ic, t), bg, c["hover"], more)
            self._draggable((row, ic, t), key, lambda gid=g["id"]: self.select(gid))
            more.bind("<Button-1>", lambda e, gid=g["id"]: self._genre_menu(gid, e.x_root, e.y_root))
            for w in (row, ic, t):
                w.bind("<Button-3>", lambda e, gid=g["id"]: self._genre_menu(gid, e.x_root, e.y_root))
        row = tk.Frame(box, bg=c["bg"], height=int(30 * u), cursor="hand2")
        row.pack(fill="x", pady=(int(6 * u), int(10 * u)))
        row.pack_propagate(False)
        ic = tk.Label(row, text=G_ADD, font=(ICON, 9), bg=c["bg"], fg=c["accent_hi"], cursor="hand2")
        ic.pack(side="left", padx=(int(16 * u), int(8 * u)))
        t = tk.Label(row, text=radio.R("new_genre"), font=c["font"], bg=c["bg"], fg=c["dim"], anchor="w", cursor="hand2")
        t.pack(side="left", fill="x", expand=True)
        self._hover((row, ic, t), c["bg"], c["hover"])
        for w in (row, ic, t):
            w.bind("<Button-1>", lambda _e: self._new_genre())
        self.g_area.update_bar()

    def _genre_icon(self, gid):
        """Square picture of a genre (radio_icons, by id), cached per window."""
        cache = self.__dict__.setdefault("_gicons", {})
        if gid not in cache:
            from PIL import ImageTk
            import radio_icons
            cache[gid] = ImageTk.PhotoImage(radio_icons.image(gid, int(26 * self.u)), master=self.win)
        return cache[gid]

    def _see_genre(self):
        lbl = self._label_of(self.g_area.inner, ("g", self.genre))
        if lbl is not None:
            self.win.update_idletasks()
            self.g_area.see(lbl.master)

    def select(self, gid):
        self.genre = gid
        if self.query:
            self.sv.set("")
        self.render_genres()
        self.render_list(top=True)

    def _genre_menu(self, gid, x, y):
        g = self.store.genre(gid)
        if g is None:
            return
        n = len(self.store.in_genre(gid))

        def ask_delete():
            if n == 0:
                self._delete_genre(gid)
                return
            lan_ui.PopupMenu(self.win, x, y, [(radio.R("del_genre") % (g["name"], n),
                                                lambda: self._delete_genre(gid), {"danger": True})], self.c)
        lan_ui.PopupMenu(self.win, x, y, [
            (radio.R("rename"), lambda: self._rename_genre(gid)),
            None,
            (radio.R("delete"), ask_delete, {"danger": True}),
        ], self.c)

    def _delete_genre(self, gid):
        cur = self.ctl.station(self.ctl.current)
        if cur is not None and cur["g"] == gid and self.ctl.current not in self.ctl.temp:
            self.ctl.stop()
        self.store.delete_genre(gid)
        if self.genre == gid:
            self.genre = self.store.genres[0]["id"] if self.store.genres else None
        self.render_genres()
        self.render_list(top=True)

    def _rename_genre(self, gid):
        lbl = self._label_of(self.g_area.inner, ("g", gid))
        g = self.store.genre(gid)
        if lbl is None or g is None:
            return

        def done(text):
            if text:
                self.store.rename_genre(gid, text)
        self._inline(lbl, g["name"], done)

    def _new_genre(self):
        gid = self.store.add_genre(radio.R("new_genre"))
        self.genre = gid
        self.render_genres()
        self.render_list(top=True)
        self.g_area.see_end()
        self._rename_genre(gid)

    # ------------------------------------------------------------------ stations
    def render_list(self, top=False):
        c, u = self.c, self.u
        box = self.s_area.inner
        for w in box.winfo_children():
            w.destroy()
        q = self.query.strip()
        if q and radio.is_link(q):
            self._add_row(box, radio.norm_link(q))
        elif q:
            mine = self.store.search(q)[:200]
            for s in mine:
                self._station_row(box, s, show_genre=True)
            if self.dir_q == q:
                self._caption(box, radio.R("world"))
                for s in self.dir_res:
                    self._station_row(box, s, temp=True)
                if not self.dir_res and not mine:
                    self._caption(box, radio.R("nothing"))
        elif self.genre:
            for s in self.store.in_genre(self.genre):
                self._station_row(box, s)
        tk.Frame(box, bg=c["sf"], height=int(12 * u)).pack(fill="x")
        if top:
            self.s_area.canvas.yview_moveto(0)
        self.s_area.update_bar()

    def _caption(self, box, text):
        tk.Label(box, text=text, font=self.c["font_sm"], bg=self.c["sf"], fg=self.c["dim"], anchor="w").pack(
            fill="x", padx=int(18 * self.u), pady=(int(14 * self.u), int(4 * self.u)))

    def _station_row(self, box, s, show_genre=False, temp=False):
        c, u, ctl = self.c, self.u, self.ctl
        is_cur = s["id"] == ctl.current
        state = ctl.state() if is_cur else None
        bg = c["sf"]
        row = tk.Frame(box, bg=bg, height=int(30 * u), cursor="hand2")
        row.pack(fill="x", padx=(int(6 * u), int(10 * u)))
        row.pack_propagate(False)
        glyph, gfg = "", c["dim"]
        if state == "playing":
            glyph, gfg = G_ON, c["accent_hi"]
        elif state == "connecting":
            glyph, gfg = G_ON, c["dim"]
        elif state == "error":
            glyph, gfg = G_ERR, c["danger"]
        ic = tk.Label(row, text=glyph, font=(ICON, 9), bg=bg, fg=gfg, width=3)
        ic.pack(side="left")
        more = tk.Label(row, text=G_ADD if temp else G_MORE, font=(ICON, 9), bg=bg, fg=bg, width=3, cursor="hand2")
        more.pack(side="right")
        extra = []
        tag = KIND_LABEL.get(s.get("kind"), "")
        if show_genre:
            tag = self.store.genre_name(s["g"]) + (" · " + tag if tag else "")
        elif temp:
            tag = s.get("info", "")
        if tag:
            x = tk.Label(row, text=tag, font=c["font_sm"], bg=bg, fg=c["dim"])
            x.pack(side="right", padx=(int(8 * u), 0))
            extra.append(x)
        fg = c["accent_hi"] if is_cur and state != "error" else (c["danger"] if state == "error" else c["tx"])
        t = tk.Label(row, text=s["name"], font=c["font"], bg=bg, fg=fg, anchor="w", cursor="hand2")
        t.pack(side="left", fill="x", expand=True)
        key = ("t" if temp else "s", s["id"])
        parts = (row, ic, t) + tuple(extra)
        for w in parts + (more,):
            w._rkey = key
        self._hover(parts, bg, c["hover"], more)

        def click(sid=s["id"]):
            if sid == ctl.current:
                ctl.stop()
            else:
                if temp:
                    ctl.temp[sid] = s
                ctl.play(sid)
        if temp:
            self._clickable(parts, click)
            more.bind("<Button-1>", lambda _e: self._add_from_dir(s))
        else:
            self._draggable(parts, key, click)
            more.bind("<Button-1>", lambda e: self._station_menu(s["id"], e.x_root, e.y_root))
            for w in parts:
                w.bind("<Button-3>", lambda e: self._station_menu(s["id"], e.x_root, e.y_root))

    def _add_row(self, box, url):
        c, u = self.c, self.u
        row = tk.Frame(box, bg=c["sf"], height=int(34 * u), cursor="hand2")
        row.pack(fill="x", padx=(int(6 * u), int(10 * u)), pady=(int(2 * u), 0))
        row.pack_propagate(False)
        ic = tk.Label(row, text=G_ADD, font=(ICON, 10), bg=c["sf"], fg=c["accent_hi"], width=3)
        ic.pack(side="left")
        g = self.store.genre_name(self.genre)
        t = tk.Label(row, text="%s → %s" % (radio.R("add"), g) if g else radio.R("add"), font=c["font"],
                     bg=c["sf"], fg=c["tx"], anchor="w")
        t.pack(side="left")
        kind = radio.kind_of(url)
        k = tk.Label(row, text=KIND_LABEL.get(kind) or urllib.parse.urlparse(url).netloc, font=c["font_sm"],
                     bg=c["sf"], fg=c["dim"])
        k.pack(side="right", padx=(0, int(10 * u)))
        parts = (row, ic, t, k)
        self._hover(parts, c["sf"], c["hover"])
        self._clickable(parts, self._enter)

    def _station_menu(self, sid, x, y):
        s = self.store.get(sid)
        if s is None:
            return

        def move_menu():
            GenrePicker(self.win, x, y, self.store.genres, s["g"], lambda gid: self._move(sid, gid), self.c, self.u)
        items = []
        if s.get("kind") == "pc":
            items.append((radio.R("browser"), lambda: self.open_browser(sid)))
        lan_ui.PopupMenu(self.win, x, y, items + [
            (radio.R("rename"), lambda: self._rename(sid)),
            (radio.R("edit_link"), lambda: self._relink(sid)),
            (radio.R("move_to"), move_menu),
            None,
            (radio.R("delete"), lambda: self._delete(sid), {"danger": True}),
        ], self.c)

    def list_replaced(self):
        """The station list came from another device: keep the place if the genre still exists."""
        if self.store.genre(self.genre) is None:
            self.genre = self.store.genres[0]["id"] if self.store.genres else None
        if not self._editing:
            self.render_genres()
            self.render_list()

    def open_browser(self, sid):
        st = self.store.get(sid)
        if st is None or st.get("kind") != "pc":
            return
        v = getattr(self.ctl, "browser_view", None)
        if v is not None and not v.closed:
            v.win.lift()
            return
        self.ctl.browser_view = BrowserView(self.ctl, st)

    def _move(self, sid, gid):
        self.store.move(sid, gid)
        self.render_list()

    def _delete(self, sid):
        if sid == self.ctl.current:
            self.ctl.stop()
        if self.ctl.last == sid:
            self.ctl.last = None
        self.store.delete(sid)
        self.render_list()

    def _rename(self, sid):
        lbl = self._label_of(self.s_area.inner, ("s", sid))
        s = self.store.get(sid)
        if lbl is None or s is None:
            return

        def done(text):
            if text:
                self.store.update(sid, name=text)
        self._inline(lbl, s["name"], done)

    def _relink(self, sid):
        lbl = self._label_of(self.s_area.inner, ("s", sid))
        s = self.store.get(sid)
        if lbl is None or s is None:
            return

        def done(text):
            if text and radio.is_link(text):
                self.store.update(sid, url=radio.norm_link(text))
                if sid == self.ctl.current:
                    self.ctl.play(sid)
        self._inline(lbl, s["url"], done)

    # ------------------------------------------------------------------ search / add
    def _typed(self):
        self.query = self.sv.get()
        self._place_ph()
        if self._dir_job is not None:
            self.win.after_cancel(self._dir_job)
            self._dir_job = None
        q = self.query.strip()
        if q and not radio.is_link(q) and len(q) >= 3 and q != self.dir_q:
            self._dir_job = self.win.after(600, lambda: self._dir_search(q))
        self.render_genres()
        self.render_list(top=True)

    def _clear_search(self):
        if self.sv.get():
            self.sv.set("")

    def _enter(self):
        q = self.query.strip()
        if q and radio.is_link(q):
            self._add_link(radio.norm_link(q))

    def _add_link(self, url):
        have = next((s for s in self.store.stations if s["url"] == url), None)
        if have is not None:                # already in the list: go to it
            self.sv.set("")
            self.select(have["g"])
            if have["id"] != self.ctl.current:
                self.ctl.play(have["id"])
            return
        gid = self.genre or (self.store.genres[0]["id"] if self.store.genres else None)
        if gid is None:
            gid = self.store.add_genre(radio.R("own"))
        kind = radio.kind_of(url)
        host = urllib.parse.urlparse(url).netloc
        s = self.store.add(gid, host[4:] if host.startswith("www.") else host, url, kind)
        self.genre = gid
        self.sv.set("")
        self.ctl.play(s["id"])
        sid = s["id"]

        def run():
            try:
                name = radio.stream_title(url) if kind == "stream" else radio.list_title(url, self.ctl.log)
            except Exception as ex:
                self.ctl.log("radio: name of %s: %r" % (url, ex))
                return
            if name:
                def ui():
                    if self.store.get(sid) is not None:
                        self.store.update(sid, name=name[:80])
                        self.ctl._changed()
                self.ctl.app.post(ui)
        threading.Thread(target=run, name="radio-name", daemon=True).start()

    def _add_from_dir(self, s):
        gid = self.genre or (self.store.genres[0]["id"] if self.store.genres else self.store.add_genre(radio.R("own")))
        new = self.store.add(gid, s["name"], s["url"], "stream", s.get("kbps", 0))
        if self.ctl.current == s["id"]:
            self.ctl.temp.pop(s["id"], None)
            self.ctl.current = new["id"]
            self.ctl.last = new["id"]
        self.dir_res = [x for x in self.dir_res if x["id"] != s["id"]]
        self.render_genres()
        self.render_list()

    def _dir_search(self, q):
        self._dir_job = None

        def run():
            res = []
            try:
                url = DIR_API + "?" + urllib.parse.urlencode(dict(name=q, order="votes", reverse="true", limit=60,
                                                                  hidebroken="true"))
                req = urllib.request.Request(url, headers={"User-Agent": "HDContainer"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    data = json.loads(r.read().decode("utf-8"))
                have = set(s["url"] for s in self.store.stations)
                for d in data:
                    u = (d.get("url_resolved") or d.get("url") or "").strip()
                    if not u or u in have or (d.get("codec") or "").upper() not in ("MP3", "AAC", "AAC+"):
                        continue
                    have.add(u)
                    br = int(d.get("bitrate") or 0)
                    info = " · ".join(x for x in ((d.get("countrycode") or ""), ("%dk" % br if br else "")) if x)
                    res.append({"id": "t:" + (d.get("stationuuid") or u), "g": self.genre or "", "kind": "stream",
                                "name": " ".join((d.get("name") or "").split())[:70] or u, "url": u, "kbps": br,
                                "info": info})
                    if len(res) >= 30:
                        break
            except Exception as ex:
                self.ctl.log("radio directory search %r: %r" % (q, ex))

            def ui():
                if self.query.strip() == q and self.ctl.window is self:
                    self.dir_q, self.dir_res = q, res
                    if not self._editing:
                        self.render_list()
            self.ctl.app.post(ui)
        threading.Thread(target=run, name="radio-dir", daemon=True).start()

    # ------------------------------------------------------------------ helpers
    def _hover(self, parts, bg, hv, more=None):
        def enter(_e):
            for w in parts:
                w.configure(bg=hv)
            if more is not None:
                more.configure(bg=hv, fg=self.c["dim"])

        def leave(_e):
            for w in parts:
                w.configure(bg=bg)
            if more is not None:
                more.configure(bg=bg, fg=bg)
        for w in parts + ((more,) if more is not None else ()):
            w.bind("<Enter>", enter)
            w.bind("<Leave>", leave)
        if more is not None:
            more.bind("<Enter>", lambda _e: (enter(_e), more.configure(fg=self.c["tx"])), add="+")

    def _clickable(self, parts, cmd):
        for w in parts:
            w.bind("<ButtonRelease-1>", lambda _e: cmd())

    def _label_of(self, box, key):
        for row in box.winfo_children():
            for w in row.winfo_children():
                if getattr(w, "_rkey", None) == key and isinstance(w, tk.Label) and w.cget("anchor") == "w":
                    return w
        return None

    def _inline(self, lbl, text, done):
        """An entry in place of a label: Enter / leaving it saves, Esc cancels."""
        c = self.c
        self._editing = True
        e = tk.Entry(lbl.master, bg=c["sf2"], fg=c["tx"], insertbackground=c["tx"], relief="flat",
                     font=c["font"], highlightthickness=1, highlightbackground=c["accent"],
                     highlightcolor=c["accent"])
        e.insert(0, text)
        e.select_range(0, "end")
        e.place(in_=lbl, x=-4, rely=0.5, anchor="w", relwidth=1.0, width=4)
        e.focus_set()
        state = {"done": False}

        def finish(save):
            if state["done"]:
                return
            state["done"] = True
            val = e.get().strip()
            self._editing = False
            try:
                e.destroy()
            except Exception:
                pass
            if save and val and val != text:
                done(val)
            self.render_genres()
            self.render_list()
        e.bind("<Return>", lambda _e: finish(True))
        e.bind("<Escape>", lambda _e: (finish(False), "break")[1])
        e.bind("<FocusOut>", lambda _e: finish(True))

    # ---- drag to reorder / to move into a genre ----
    def _draggable(self, parts, key, click):
        for w in parts:
            w.bind("<ButtonPress-1>", lambda e: self._press(e, key))
            w.bind("<B1-Motion>", self._motion)
            w.bind("<ButtonRelease-1>", lambda e: self._release(e, click))

    def _press(self, e, key):
        self._drag = {"key": key, "x": e.x_root, "y": e.y_root, "on": False, "ghost": None, "mark": None,
                      "target": None}

    def _motion(self, e):
        d = self._drag
        if d is None:
            return
        if not d["on"]:
            if abs(e.x_root - d["x"]) + abs(e.y_root - d["y"]) < 6:
                return
            d["on"] = True
            name = (self.store.get(d["key"][1]) or {}).get("name") if d["key"][0] == "s" else self.store.genre_name(d["key"][1])
            g = tk.Toplevel(self.win)
            g.overrideredirect(True)
            g.attributes("-topmost", True)
            g.attributes("-alpha", 0.85)
            tk.Label(g, text=name or "", bg=self.c["accent"], fg="white", font=self.c["font"], padx=10, pady=3).pack()
            d["ghost"] = g
        d["ghost"].geometry("+%d+%d" % (e.x_root + 12, e.y_root + 6))
        self._mark_target(e.x_root, e.y_root)

    def _target(self, x, y):
        w = self.win.winfo_containing(x, y)
        while w is not None and getattr(w, "_rkey", None) is None:
            w = getattr(w, "master", None)
            if w is self.win:
                return None, None
        if w is None:
            return None, None
        row = w if isinstance(w, tk.Frame) else w.master
        return getattr(w, "_rkey", None), row

    def _mark_target(self, x, y):
        d = self._drag
        if d["mark"] is not None:
            d["mark"].destroy()
            d["mark"] = None
        d["target"] = None
        key, row = self._target(x, y)
        src = d["key"]
        if key is None or key == src or key[0] == "t":
            return
        if src[0] == "g" and key[0] != "g":
            return
        if src[0] == "s" and key[0] == "g":
            if key[1] == (self.store.get(src[1]) or {}).get("g"):
                return
            m = tk.Frame(row, bg=self.c["accent"], width=3)       # into this genre
            m.place(x=0, y=0, relheight=1)
            d["mark"], d["target"] = m, ("into", key[1])
            return
        if self.query:
            return                      # no reordering inside search results
        lower = y > row.winfo_rooty() + row.winfo_height() / 2
        m = tk.Frame(row, bg=self.c["accent"], height=2)
        m.place(x=0, rely=1.0 if lower else 0.0, relwidth=1, anchor="sw" if lower else "nw")
        d["mark"], d["target"] = m, ("after" if lower else "before", key[1])

    def _release(self, e, click):
        d, self._drag = self._drag, None
        if d is None:
            return
        if not d["on"]:
            click()
            return
        if d["ghost"] is not None:
            d["ghost"].destroy()
        if d["mark"] is not None:
            d["mark"].destroy()
        t = d["target"]
        src = d["key"]
        if t is None:
            self.on_player()
            return
        how, tid = t
        if src[0] == "g":
            order = [g["id"] for g in self.store.genres if g["id"] != src[1]]
            before = tid if how == "before" else (order[order.index(tid) + 1] if order.index(tid) + 1 < len(order) else None)
            self.store.move_genre(src[1], before)
        elif how == "into":
            self.store.move(src[1], tid)
        else:
            ids = [s["id"] for s in self.store.in_genre(self.genre) if s["id"] != src[1]]
            before = tid if how == "before" else (ids[ids.index(tid) + 1] if ids.index(tid) + 1 < len(ids) else None)
            self.store.move(src[1], self.genre, before)
        self.render_genres()
        self.render_list()


class Scroll(tk.Frame):
    """A vertical list: canvas + inner frame, wheel scrolling (routed by the window) and a slim
    bar on the right that shows only when the content is taller than the view."""

    def __init__(self, parent, bg, c):
        super().__init__(parent, bg=bg)
        self.c = c
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.bar = tk.Canvas(self, bg=bg, width=6, highlightthickness=0, bd=0)
        self.bar.pack(side="right", fill="y", padx=(0, 2))
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self._resize())
        self.canvas.bind("<Configure>", lambda e: (self.canvas.itemconfigure(self._win, width=e.width), self._resize()))
        self.canvas.configure(yscrollcommand=lambda a, b: self._draw(float(a), float(b)))
        self.bar.bind("<B1-Motion>", self._drag)
        self.bar.bind("<ButtonPress-1>", self._drag)

    def _resize(self):
        self.canvas.configure(scrollregion=(0, 0, self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()))

    def update_bar(self):
        self.inner.update_idletasks()
        self._resize()
        a, b = self.canvas.yview()
        self._draw(a, b)

    def _draw(self, a, b):
        self.bar.delete("all")
        if a <= 0.0 and b >= 1.0:
            return
        h = self.bar.winfo_height()
        self.bar.create_rectangle(1, int(a * h), 5, max(int(a * h) + 12, int(b * h)), fill=self.c["sf2"], outline="")

    def _drag(self, e):
        h = max(1, self.bar.winfo_height())
        a, b = self.canvas.yview()
        self.canvas.yview_moveto(max(0.0, e.y / h - (b - a) / 2))

    def scroll(self, delta):
        a, b = self.canvas.yview()
        if a <= 0.0 and b >= 1.0:
            return
        self.canvas.yview_scroll(-3 if delta > 0 else 3, "units")

    def see(self, widget):
        """Scroll so that a row of the list is in view."""
        self.update_bar()
        H = max(1, self.inner.winfo_reqheight())
        y, h = widget.winfo_y(), widget.winfo_height()
        a, b = self.canvas.yview()
        if y < a * H or y + h > b * H:
            self.canvas.yview_moveto(max(0.0, (y - (b - a) * H / 3) / H))
            a, b = self.canvas.yview()
            self._draw(a, b)

    def see_end(self):
        self.update_bar()
        self.canvas.yview_moveto(1.0)


class Slider(tk.Canvas):
    """Volume: a line, its filled part and a knob; click or drag sets, the wheel steps by 5 %."""

    def __init__(self, parent, value, on_change, c, w, h):
        super().__init__(parent, width=w, height=h, bg=c["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.c, self.w, self.h, self.v, self.on_change = c, w, h, value, on_change
        self.bind("<ButtonPress-1>", self._at)
        self.bind("<B1-Motion>", self._at)
        self._draw()

    def set(self, v):
        self.v = v
        self._draw()

    def _at(self, e):
        r = 7
        self.v = min(1.0, max(0.0, (e.x - r) / float(self.w - 2 * r)))
        self._draw()
        self.on_change(self.v)

    def _draw(self):
        self.delete("all")
        r, y = 7, self.h // 2
        x = r + int(self.v * (self.w - 2 * r))
        self.create_line(r, y, self.w - r, y, fill=self.c["sf2"], width=3, capstyle="round")
        self.create_line(r, y, x, y, fill=self.c["accent"], width=3, capstyle="round")
        self.create_oval(x - 6, y - 6, x + 6, y + 6, fill=self.c["tx"], outline="")


class BrowserView:
    """The hidden music browser of «My PC», seen and used from here: its page as a picture,
    clicks, wheel and typing sent back (sign-in, bot checks). Refreshes only while open."""
    REFRESH_MS = 2000

    def __init__(self, ctl, st):
        import queue
        self.ctl, self.st = ctl, st
        self.root = ctl.app.root
        self.c = c = lan_ui.colors()
        self.host = st.get("host") or radio.MY_PC
        self.jobs = queue.Queue()
        self.img = None
        self.size = (1100, 820)
        self.closed = False
        self._job = None
        self._busy = False
        win = tk.Toplevel(self.root)
        self.win = win
        win.title("%s — %s" % (radio.R("browser"), self.host))
        try:
            ico = lan_ui._C("_ICON", "")
            if ico:
                win.iconbitmap(ico)
        except Exception:
            pass
        win.configure(bg=c["bg"])
        u = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        win.geometry("%dx%d" % (int(900 * u), int(720 * u)))
        top = tk.Frame(win, bg=c["bg"])
        top.pack(fill="x")
        back = tk.Label(top, text=chr(0xE72B), font=(ICON, 11), bg=c["bg"], fg=c["tx"], cursor="hand2", width=3)
        back.pack(side="left", pady=4)
        back.bind("<Button-1>", lambda _e: self._send({"t": "back"}))
        self.url = tk.Entry(top, bg=c["sf2"], fg=c["tx"], insertbackground=c["tx"], relief="flat", font=c["font"])
        self.url.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=6, ipady=3)
        self.url.bind("<Return>", lambda _e: (self._go(self.url.get().strip()), "break")[1])
        self.cv = tk.Canvas(win, bg=c["bg"], highlightthickness=0, bd=0, cursor="hand2")
        self.cv.pack(fill="both", expand=True)
        self.cv.bind("<Button-1>", self._click)
        self.cv.bind("<MouseWheel>", self._wheel)
        self.cv.bind("<Configure>", lambda _e: self._draw())
        win.bind("<Key>", self._key)
        win.protocol("WM_DELETE_WINDOW", self.close)
        threading.Thread(target=self._worker, name="radio-browser", daemon=True).start()
        start = {"vk": "https://vk.com/audios0", "ya": "https://music.yandex.ru/"}.get(st["url"][3:5])
        self._go(start)
        self.cv.focus_set()

    # ---- worker: every call to the host happens here ----
    def _worker(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            kind, arg = job
            try:
                if kind == "screen":
                    img, href = self._call_screen(arg)
                    self.ctl.app.post(lambda img=img, href=href: self._show(img, href))
                elif kind == "input":
                    self._call({"op": "music_input", "ev": arg}, lambda h: h.input(arg))
                    img, href = self._call_screen(None)
                    self.ctl.app.post(lambda img=img, href=href: self._show(img, href))
                elif kind == "done":
                    self._call({"op": "music_view_done"}, lambda h: h.done_viewing())
                    return
            except Exception as ex:
                self.ctl.log("radio browser: %r" % ex)
                self.ctl.app.post(lambda ex=ex: self._error(str(ex)))
            finally:
                self._busy = False

    def _host(self):
        import music_host
        return music_host.host(self.ctl.log)

    def _call(self, req, local):
        if self.ctl.is_this_pc(self.host):
            return local(self._host())
        ch = self.ctl.open_link(self.host)
        try:
            return ch.call(req)
        finally:
            ch.close()

    def _call_screen(self, url):
        if self.ctl.is_this_pc(self.host):
            return self._host().screen(url)
        ch = self.ctl.open_link(self.host)
        try:
            ch.sock.settimeout(40)
            head = ch.call({"op": "music_screen", "url": url})
            _k, b = ch.recv()
            return b, head.get("url", "")
        finally:
            ch.close()

    # ---- ui ----
    def _go(self, url):
        if url and not url.startswith("http"):
            url = "https://" + url
        self._busy = True
        self.jobs.put(("screen", url or None))

    def _send(self, ev):
        self._busy = True
        self.jobs.put(("input", ev))

    def _show(self, data, href):
        if self.closed:
            return
        try:
            import io
            from PIL import Image
            im = Image.open(io.BytesIO(data))
            im.load()
            self.size = im.size
            self.img = im
            if self.root.focus_get() is not self.url:
                self.url.delete(0, "end")
                self.url.insert(0, href)
            self._draw()
        except Exception as ex:
            self.ctl.log("radio browser picture: %r" % ex)
        if self._job is not None:
            self.win.after_cancel(self._job)
        self._job = self.win.after(self.REFRESH_MS, self._tick)

    def _tick(self):
        self._job = None
        if self.closed:
            return
        if not self._busy:
            self._busy = True
            self.jobs.put(("screen", None))
        else:
            self._job = self.win.after(self.REFRESH_MS, self._tick)

    def _error(self, text):
        if self.closed:
            return
        self.cv.delete("all")
        self.cv.create_text(20, 20, text=text, anchor="nw", fill=self.c["danger"], font=self.c["font"],
                            width=max(200, self.cv.winfo_width() - 40))
        if self._job is None:
            self._job = self.win.after(self.REFRESH_MS * 2, self._tick)

    def _scale(self):
        W, H = max(1, self.cv.winfo_width()), max(1, self.cv.winfo_height())
        k = min(W / self.size[0], H / self.size[1], 1.0)
        return k, int((W - self.size[0] * k) / 2), 0

    def _draw(self):
        if self.img is None:
            return
        from PIL import ImageTk
        k, ox, oy = self._scale()
        im = self.img if k >= 0.999 else self.img.resize((max(1, int(self.size[0] * k)), max(1, int(self.size[1] * k))))
        self._photo = ImageTk.PhotoImage(im)
        self.cv.delete("all")
        self.cv.create_image(ox, oy, image=self._photo, anchor="nw")

    def _pt(self, e):
        k, ox, oy = self._scale()
        return (e.x - ox) / k, (e.y - oy) / k

    def _click(self, e):
        self.cv.focus_set()
        x, y = self._pt(e)
        if 0 <= x <= self.size[0] and 0 <= y <= self.size[1]:
            self._send({"t": "click", "x": x, "y": y})

    def _wheel(self, e):
        x, y = self._pt(e)
        self._send({"t": "wheel", "x": x, "y": y, "dy": -e.delta})

    def _key(self, e):
        if self.root.focus_get() is self.url:
            return None
        special = {"Return": "Enter", "BackSpace": "Backspace", "Tab": "Tab", "Escape": "Escape", "Delete": "Delete",
                   "Left": "ArrowLeft", "Right": "ArrowRight", "Up": "ArrowUp", "Down": "ArrowDown"}
        if e.keysym in special:
            self._send({"t": "key", "k": special[e.keysym]})
            return "break"
        if e.state & 0x4 and e.keycode == 86:           # Ctrl+V on any layout: paste the clipboard
            try:
                self._send({"t": "text", "s": self.root.clipboard_get()})
            except Exception:
                pass
            return "break"
        if e.char and e.char.isprintable():
            self._send({"t": "text", "s": e.char})
            return "break"
        return None

    def close(self):
        self.closed = True
        if self._job is not None:
            try:
                self.win.after_cancel(self._job)
            except Exception:
                pass
        self.jobs.put(("done", None))
        self.ctl.browser_view = None
        try:
            self.win.destroy()
        except Exception:
            pass


class GenrePicker:
    """«Move to…»: every genre at once in as many columns as the screen needs (user 2026-12-04:
    «слишком много жанров … не помещается на экране»); click = move, Esc / click outside = close."""

    def __init__(self, parent, x, y, genres, current, on_pick, c, u):
        w = tk.Toplevel(parent)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=c["border"])
        self.w = w
        fr = tk.Frame(w, bg=c["sf"])
        fr.pack(padx=1, pady=1)
        row_h = int(26 * u)
        sh = w.winfo_screenheight()
        rows = max(6, int(sh * 0.8) // row_h)
        cols = max(1, -(-len(genres) // rows))
        rows = -(-len(genres) // cols)                  # balanced columns
        for i, g in enumerate(genres):
            cur = g["id"] == current
            lbl = tk.Label(fr, text=g["name"], bg=c["sf"], fg=c["accent_hi"] if cur else c["tx"], font=c["font"],
                           anchor="w", padx=int(12 * u), pady=int(3 * u), cursor="hand2")
            lbl.grid(row=i % rows, column=i // rows, sticky="we")
            lbl.bind("<Enter>", lambda _e, l=lbl: l.configure(bg=c["hover"]))
            lbl.bind("<Leave>", lambda _e, l=lbl: l.configure(bg=c["sf"]))
            lbl.bind("<ButtonRelease-1>", lambda _e, gid=g["id"]: self._pick(on_pick, gid))
        w.update_idletasks()
        ww, hh = w.winfo_reqwidth(), w.winfo_reqheight()
        sw = w.winfo_screenwidth()
        x = max(0, min(x, sw - ww - 4))
        y = max(0, min(y, sh - hh - 40))
        w.geometry("+%d+%d" % (x, y))
        w.focus_force()
        w.bind("<Escape>", lambda _e: self.close())
        w.after(200, lambda: w.winfo_exists() and w.bind("<FocusOut>", lambda _e: self.close()))

    def _pick(self, on_pick, gid):
        self.close()
        on_pick(gid)

    def close(self):
        try:
            self.w.destroy()
        except Exception:
            pass
