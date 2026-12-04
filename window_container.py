# -*- coding: utf-8 -*-
"""
Оконный контейнер (Window Container) — трей-архитектура, без главного окна.
===========================================================================
Никакого видимого интерфейса, кроме значка в системном трее. По клику —
контекстное меню:

    [Контейнер A] ▸ Активировать / Добавить окно / Сделать текущим /
                     Переименовать / Удалить
    [Контейнер B] ▸ ...
    ───────────────
    ➕ Создать контейнер…
    ➕ Добавить окно в текущий (…)
    ───────────────
    Выход

Каждый АКТИВНЫЙ контейнер — это невидимое полноэкранное окно-владелец
(layered, alpha 0, click-through). Окна-члены делаются "owned" этим хостом
через SetWindowLongPtr(GWLP_HWNDPARENT). Тогда:

  * каждое окно остаётся самостоятельным top-level → СВОЯ очередь ввода →
    клавиатура, буфер и раскладка (Alt+Shift) работают НАТИВНО;
  * owned-окна держатся над (невидимым) хостом, прячутся при его сворачивании
    и возвращаются при разворачивании (в т.ч. Win+D), уходят из таскбара/Alt+Tab;
  * хост — единственная кнопка группы в таскбаре (несёт имя и иконку контейнера);
  * окна можно ставить по экрану КАК УГОДНО — рамка контейнера их не ограничивает,
    их можно даже разворачивать на весь экран (перекрывать нечего — хост невидим).

Несколько контейнеров активны одновременно — несколько таких хостов.
Контейнеры сохраняются (имя + список приложений) и при активации
переподхватывают уже открытые окна, а недостающие приложения запускают заново.

⚠️ Windows УНИЧТОЖАЕТ owned-окно вместе с владельцем → перед уничтожением хоста
со всех его окон снимается владение (иначе убьём VS Code/Chrome). Плюс
восстановление осиротевших окон при старте — как страховка.
"""

import os
import sys
import json
import re
import time
import tempfile
import shutil
import subprocess
import threading
import traceback
import faulthandler
import winreg
import ctypes
from ctypes import wintypes
import jsonstore

# The --watchdog process only waits for the main one and puts windows back (ctypes and
# json): it skips tkinter and every feature module (Pillow, libtorrent, ...), which made
# it a full 32 MB copy of the app. The static imports stay, so PyInstaller still sees them.
_LIGHT = "--watchdog" in sys.argv[1:]
if not _LIGHT:
    import tkinter as tk
    import tkinter.font as tkfont

try:                                   # Pillow: аватар из любой картинки + чёткие иконки
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    from PIL import Image, ImageDraw, ImageTk
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

try:                                   # голосовой ввод (горячая клавиша -> Whisper -> LLM)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import voice
except Exception:
    voice = None
    _VOICE_IMPORT_ERR = traceback.format_exc()

try:                                   # «Конвертировать в» в меню Проводника
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import convert
except Exception:
    convert = None
    _CONVERT_IMPORT_ERR = traceback.format_exc()

try:                                   # torrent downloader (libtorrent)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import torrents
except Exception:
    torrents = None
    _TORRENTS_IMPORT_ERR = traceback.format_exc()

try:                                   # desktop boxes (panels on the desktop that hold files)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import boxes
except Exception:
    boxes = None
    _BOXES_IMPORT_ERR = traceback.format_exc()

try:                                   # screenshots (hotkey -> frozen screen -> region -> editor -> clipboard)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import screenshot
except Exception:
    screenshot = None
    _SCREENSHOT_IMPORT_ERR = traceback.format_exc()

try:                                   # shared hotkey exclusions live in voice_sys (read by every KeyHook)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import voice_sys
except Exception:
    voice_sys = None

try:                                   # drawn icons of the tray menu tool tiles (Pillow)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import tray_icons
except Exception:
    tray_icons = None

try:                                   # installed programs for the program pickers
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import programs
except Exception:
    programs = None

try:                                   # recorder: computer sound + microphone -> one file (work calls)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import recorder
except Exception:
    recorder = None
    _RECORDER_IMPORT_ERR = traceback.format_exc()

try:                                   # internet radio: a few free background stations in the tray menu
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import radio
except Exception:
    radio = None
    _RADIO_IMPORT_ERR = traceback.format_exc()

try:                                   # screen recording: region -> MP4 with sound (panel and frame hidden from capture)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import screenrec
except Exception:
    screenrec = None
    _SCREENREC_IMPORT_ERR = traceback.format_exc()

try:                                   # key scripts: a key in a chosen program -> a sequence of keys
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import macros
except Exception:
    macros = None
    _MACROS_IMPORT_ERR = traceback.format_exc()

try:                                   # LAN link between the user's own devices (files of all drives)
    if _LIGHT:
        raise ImportError("not loaded in the watchdog")
    import lan_ui
except Exception:
    lan_ui = None
    _LAN_IMPORT_ERR = traceback.format_exc()

VERSION = "1.20.1"
GITHUB_REPO = "helldogsify/HDContainer"
GITHUB_URL = "https://github.com/" + GITHUB_REPO
DONATE_ADDR = "TWG8Y5EyaqQf8GsJKJVhcaAMFZxxHoPWzC"
DONATE_NET = "USDT · TRON (TRC20)"

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)   # per-monitor v2
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)
version = ctypes.WinDLL("version", use_last_error=True)   # имена программ из exe


def _app_exe():
    # путь к НАШЕМУ exe: у собранного приложения — sys.executable (argv[0] может
    # быть относительным/из PATH, и тогда автозапуск/ярлык/сторож били мимо)
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    return os.path.abspath(sys.argv[0])


def _exe_dir():
    try:
        d = os.path.dirname(_app_exe())
        if os.path.isdir(d):
            return d
    except Exception:
        pass
    return os.getcwd()


def _data_dir():
    # СТАБИЛЬНОЕ место данных (не рядом с exe!), чтобы обновление/переустановка
    # в другую папку не теряли контейнеры
    base = os.environ.get("APPDATA") or os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = os.path.join(base, "HDContainer")
    try:
        os.makedirs(d, exist_ok=True)
        return d
    except Exception:
        return _exe_dir()


APP_NAME = "HDContainer"
IPC_TITLE = "HDContainer::IPC::singleton"

_EXE_DIR = _exe_dir()
_DIR = _data_dir()
_ICON = os.path.join(_EXE_DIR, "HDContainer.ico")          # иконка лежит рядом с exe
_LOG = os.path.join(_DIR, "HDContainer_debug.log")
_RECOVERY = os.path.join(_DIR, "HDContainer_recovery.json")
_STORE = os.path.join(_DIR, "HDContainer_containers.json")
_ICONDIR = os.path.join(_DIR, "icons")   # пользовательские иконки контейнеров


def _local_dir():
    # тяжёлые данные (модели Whisper ~0,5 ГБ) — в Local, не в Roaming
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    d = os.path.join(base, "HDContainer")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _migrate_data():
    # перенос данных из прежних мест (рядом с exe / Public\\WC / прошлая установка)
    # в стабильную папку — чтобы апдейт не «терял» контейнеры
    if os.path.exists(_STORE):
        return
    # Public\WC (старое место) больше не читаем: папка доступна на запись всем
    # пользователям ПК, подложенный туда json запускал бы чужие exe от нашего имени
    cands = [_EXE_DIR,
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "HDContainer")]
    best, best_key = None, (0, -1.0)   # выбираем по (число контейнеров, mtime)
    for d in cands:
        try:
            if not d or os.path.abspath(d) == os.path.abspath(_DIR):
                continue
            p = os.path.join(d, "HDContainer_containers.json")
            if not os.path.exists(p):
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    n = len(json.load(f))
            except Exception:
                n = 0
            key = (n, os.path.getmtime(p))
            if key > best_key:
                best_key, best = key, d
        except Exception:
            pass
    if not best or best_key[0] == 0:   # нечего восстанавливать
        return
    try:
        for name in ("HDContainer_containers.json", "HDContainer_settings.json"):
            src = os.path.join(best, name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(_DIR, name))
        src_icons = os.path.join(best, "icons")
        if os.path.isdir(src_icons):
            os.makedirs(_ICONDIR, exist_ok=True)
            for f in os.listdir(src_icons):
                try:
                    shutil.copy2(os.path.join(src_icons, f), os.path.join(_ICONDIR, f))
                except Exception:
                    pass
    except Exception:
        pass


_migrate_data()


def _trim_log():
    # лог только дописывался и рос без предела (месяцы работы = десятки МБ в
    # roaming-профиле): при старте оставляем хвост ~512 КБ, если вырос больше 2 МБ
    try:
        if os.path.getsize(_LOG) > 2 * 1024 * 1024:
            with open(_LOG, "rb") as f:
                f.seek(-512 * 1024, os.SEEK_END)
                tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]
            with open(_LOG, "wb") as f:
                f.write(b"[... older log trimmed ...]\n" + tail)
    except Exception:
        pass


_trim_log()


def log(msg):
    try:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except Exception:
        pass


# The crash log was never cut (the debug log has _trim_log): at a plain start of the main
# process a crash log over LOG_MAX moves to .old (one generation). The watchdog, which keeps
# the same file open, never rotates; a rename that fails (file busy) is skipped.
LOG_MAX = 1024 * 1024


def _rotate_logs():
    if _LIGHT or len(sys.argv) > 1:
        return
    for name in ("HDContainer_crash.log",):
        path = os.path.join(_DIR, name)
        try:
            if os.path.getsize(path) > LOG_MAX:
                os.replace(path, path + ".old")
        except OSError:
            pass


_rotate_logs()

# нативные крэши (ctypes/Access Violation) -> стек в файл (ДОЗАПИСЬ, чтобы стек
# не стирался при следующем запуске)
try:
    _CRASHF = open(os.path.join(_DIR, "HDContainer_crash.log"), "a")
    _CRASHF.write("\n==== STARTUP %s ====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    _CRASHF.flush()
    faulthandler.enable(_CRASHF)
except Exception:
    pass

log("==== STARTUP %s argv=%r ====" % (time.strftime("%Y-%m-%d %H:%M:%S"), sys.argv[1:]))


def _excepthook(et, ev, tb):
    log("UNCAUGHT:\n" + "".join(traceback.format_exception(et, ev, tb)))


sys.excepthook = _excepthook


# ---------------------------------------------------------------------------
# Палитра (для диалогов)
# ---------------------------------------------------------------------------
COL_BG       = "#1b1b1d"
COL_SURFACE  = "#232427"
COL_SURFACE2 = "#2d2e31"
COL_BORDER   = "#2a2b2c"
COL_HOVER    = "#303236"
COL_ACCENT   = "#4c8bf5"
COL_ACCENT_HI = "#629bff"
COL_TEXT     = "#e6e8ea"
COL_TEXT_DIM = "#9aa0a6"
COL_DANGER    = "#ff453a"        # опасные действия видно сразу, а не по наведению
COL_DANGER_HI = "#ff6b61"

FONT       = ("Segoe UI", 10)
FONT_SM    = ("Segoe UI", 9)
FONT_TITLE = ("Segoe UI Semibold", 10)
FONT_H     = ("Segoe UI Semibold", 14)

# значки меню — из системного шрифта значков Windows 10/11 (есть везде, в отличие
# от ⏻/⚙ в обычных шрифтах, которые на части систем рисуются пустым прямоугольником)
ICON_FONT = "Segoe MDL2 Assets"
ICON_SHOT, ICON_PHOTO = chr(0xE722), chr(0xE91B)      # camera, picture (tray rows)
ICON_ADD, ICON_SETTINGS, ICON_POWER = "\uE710", "\uE713", "\uE7E8"
ICON_BOX = "\uE7B8"
ICON_HISTORY = "\uE81C"
ICON_DOWNLOAD = chr(0xE896)
ICON_REC, ICON_STOP = chr(0xE7C8), chr(0xE71A)       # recorder: record dot, stop square
ICON_VIDEO = chr(0xE714)                             # screen recording: video camera
ICON_DEVICES = chr(0xE703)                           # Devices link (same glyph as its Settings section)
# Settings window: sidebar width and section glyphs (Segoe MDL2 Assets)
SETTINGS_SIDE_W = 210
SETTINGS_ICONS = {"general": chr(0xE713), "hotkeys": chr(0xE765), "voice": chr(0xE720), "recorder": chr(0xE7C8),
                  "screenrec": chr(0xE714), "macros": chr(0xE945),
                  "screenshot": chr(0xE722), "boxes": chr(0xE7B8), "convert": chr(0xE8AB),
                  "torrents": chr(0xE896), "lan": chr(0xE703)}

# ---------------------------------------------------------------------------
# Настройки + язык (i18n)
# ---------------------------------------------------------------------------
_SETTINGS = os.path.join(_DIR, "HDContainer_settings.json")


def write_json_atomic(path, obj):
    # temp file + fsync + replace: a crash or power loss never leaves a truncated file
    jsonstore.save(path, obj)


# True while the settings file could not be read and no backup worked: saving then
# would replace the user's settings (API keys included) with almost nothing
_SETTINGS_BROKEN = [False]


def load_settings(probe=False):
    """probe=True: a plain read for a side process (--convert), no backup bookkeeping."""
    if probe:
        try:
            with open(_SETTINGS, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}
    d, st = jsonstore.load(_SETTINGS, lambda x: isinstance(x, dict), log)
    _SETTINGS_BROKEN[0] = st == jsonstore.BROKEN
    return d if isinstance(d, dict) else {}


def save_settings(d, force=False):
    if _SETTINGS_BROKEN[0] and not force:
        # the unreadable file is kept as .broken-<ts>; the first deliberate save
        # by the user (force=True from the settings window) lifts the block
        log("save_settings skipped: the settings file was unreadable at start")
        return
    try:
        write_json_atomic(_SETTINGS, d)
        _SETTINGS_BROKEN[0] = False
    except Exception as ex:
        log("save_settings failed: %r" % ex)


LANG = "en"
LANG_NAMES = {"en": "English", "ru": "Русский", "es": "Español",
              "pt": "Português", "de": "Deutsch", "fr": "Français", "zh": "中文"}

STRINGS = {
    "container_n": {"en": "Container %d", "ru": "Контейнер %d", "es": "Contenedor %d", "pt": "Contêiner %d",
                    "de": "Container %d", "fr": "Conteneur %d", "zh": "容器 %d"},
    "activate": {"en": "Activate", "ru": "Активировать", "es": "Activar", "pt": "Ativar", "de": "Aktivieren", "fr": "Activer", "zh": "激活"},
    "deactivate": {"en": "Deactivate", "ru": "Деактивировать", "es": "Desactivar", "pt": "Desativar", "de": "Deaktivieren", "fr": "Désactiver", "zh": "停用"},
    "add_here": {"en": "Add windows here…", "ru": "Добавить окна сюда…", "es": "Añadir ventanas aquí…", "pt": "Adicionar janelas aqui…", "de": "Fenster hier hinzufügen…", "fr": "Ajouter des fenêtres ici…", "zh": "在此添加窗口…"},
    "make_current": {"en": "Make current", "ru": "Сделать текущим", "es": "Marcar como actual", "pt": "Tornar atual", "de": "Als aktuell setzen", "fr": "Définir comme actuel", "zh": "设为当前"},
    "rename": {"en": "Rename…", "ru": "Переименовать…", "es": "Renombrar…", "pt": "Renomear…", "de": "Umbenennen…", "fr": "Renommer…", "zh": "重命名…"},
    "set_icon": {"en": "Set icon…", "ru": "Задать иконку…", "es": "Establecer icono…", "pt": "Definir ícone…", "de": "Symbol festlegen…", "fr": "Définir l’icône…", "zh": "设置图标…"},
    "set_color": {"en": "Color label…", "ru": "Цветная метка…", "es": "Etiqueta de color…", "pt": "Etiqueta de cor…", "de": "Farbmarkierung…", "fr": "Étiquette de couleur…", "zh": "颜色标记…"},
    "clear_color": {"en": "Clear color", "ru": "Убрать цвет", "es": "Quitar color", "pt": "Remover cor", "de": "Farbe entfernen", "fr": "Retirer la couleur", "zh": "清除颜色"},
    "create_shortcut": {"en": "Create desktop shortcut", "ru": "Создать ярлык на рабочем столе", "es": "Crear acceso directo", "pt": "Criar atalho na área de trabalho", "de": "Desktop-Verknüpfung erstellen", "fr": "Créer un raccourci bureau", "zh": "创建桌面快捷方式"},
    "delete": {"en": "Delete", "ru": "Удалить", "es": "Eliminar", "pt": "Excluir", "de": "Löschen", "fr": "Supprimer", "zh": "删除"},
    "create_container": {"en": "Create container", "ru": "Создать контейнер", "es": "Crear contenedor", "pt": "Criar contêiner", "de": "Container erstellen", "fr": "Créer un conteneur", "zh": "创建容器"},
    "add_to_current": {"en": "Add windows to current (%s)", "ru": "Добавить окна в текущий (%s)", "es": "Añadir ventanas al actual (%s)", "pt": "Adicionar janelas ao atual (%s)", "de": "Fenster zum aktuellen hinzufügen (%s)", "fr": "Ajouter au conteneur actuel (%s)", "zh": "添加窗口到当前 (%s)"},
    "current": {"en": "current", "ru": "текущий", "es": "actual", "pt": "atual", "de": "aktuell", "fr": "actuel", "zh": "当前"},
    "settings": {"en": "Settings", "ru": "Настройки", "es": "Ajustes", "pt": "Configurações", "de": "Einstellungen", "fr": "Paramètres", "zh": "设置"},
    "tray_history": {"en": "History", "ru": "История", "es": "Historial", "pt": "Histórico", "de": "Verlauf", "fr": "Historique", "zh": "历史记录"},
    "tray_hist_voice": {"en": "Dictation", "ru": "Диктовки", "es": "Dictados", "pt": "Ditados", "de": "Diktate", "fr": "Dictées", "zh": "听写"},
    "tray_hist_shots": {"en": "Screenshots", "ru": "Скриншоты", "es": "Capturas", "pt": "Capturas", "de": "Bildschirmfotos", "fr": "Captures", "zh": "截图"},
    "tray_hist_dl": {"en": "Downloads", "ru": "Загрузки", "es": "Descargas", "pt": "Downloads", "de": "Downloads", "fr": "Téléchargements", "zh": "下载"},
    "tray_shot": {"en": "Screenshot", "ru": "Скриншот", "es": "Captura", "pt": "Captura", "de": "Screenshot", "fr": "Capture", "zh": "截图"},
    "tray_video": {"en": "Video", "ru": "Видео", "es": "Vídeo", "pt": "Vídeo", "de": "Video", "fr": "Vidéo", "zh": "录屏"},
    "tray_rec": {"en": "Recorder", "ru": "Диктофон", "es": "Grabadora", "pt": "Gravador", "de": "Rekorder", "fr": "Dictaphone", "zh": "录音"},
    "tray_containers": {"en": "Containers", "ru": "Контейнеры", "es": "Contenedores", "pt": "Contêineres", "de": "Container", "fr": "Conteneurs", "zh": "容器"},
    "tray_downloads": {"en": "Downloads", "ru": "Загрузки", "es": "Descargas", "pt": "Downloads", "de": "Downloads", "fr": "Téléchargements", "zh": "下载"},
    "quit": {"en": "Quit", "ru": "Выход", "es": "Salir", "pt": "Sair", "de": "Beenden", "fr": "Quitter", "zh": "退出"},
    "new_container": {"en": "New container", "ru": "Новый контейнер", "es": "Nuevo contenedor", "pt": "Novo contêiner", "de": "Neuer Container", "fr": "Nouveau conteneur", "zh": "新建容器"},
    "name_label": {"en": "Container name:", "ru": "Название контейнера:", "es": "Nombre del contenedor:", "pt": "Nome do contêiner:", "de": "Container-Name:", "fr": "Nom du conteneur :", "zh": "容器名称："},
    "rename_title": {"en": "Rename", "ru": "Переименовать", "es": "Renombrar", "pt": "Renomear", "de": "Umbenennen", "fr": "Renommer", "zh": "重命名"},
    "new_name": {"en": "New name:", "ru": "Новое название:", "es": "Nuevo nombre:", "pt": "Novo nome:", "de": "Neuer Name:", "fr": "Nouveau nom :", "zh": "新名称："},
    "delete_title": {"en": "Delete container", "ru": "Удалить контейнер", "es": "Eliminar contenedor", "pt": "Excluir contêiner", "de": "Container löschen", "fr": "Supprimer le conteneur", "zh": "删除容器"},
    "delete_msg": {"en": "Delete container “%s”?\nIts windows will return to the desktop.", "ru": "Удалить контейнер «%s»?\nОкна вернутся на рабочий стол.", "es": "¿Eliminar el contenedor «%s»?\nSus ventanas volverán al escritorio.", "pt": "Excluir o contêiner “%s”?\nAs janelas voltarão para a área de trabalho.", "de": "Container „%s“ löschen?\nSeine Fenster kehren zum Desktop zurück.", "fr": "Supprimer le conteneur « %s » ?\nSes fenêtres reviendront au bureau.", "zh": "删除容器“%s”？\n其窗口将返回桌面。"},
    "ok": {"en": "OK", "ru": "OK", "es": "Aceptar", "pt": "OK", "de": "OK", "fr": "OK", "zh": "确定"},
    "cancel": {"en": "Cancel", "ru": "Отмена", "es": "Cancelar", "pt": "Cancelar", "de": "Abbrechen", "fr": "Annuler", "zh": "取消"},
    "yes": {"en": "Yes", "ru": "Да", "es": "Sí", "pt": "Sim", "de": "Ja", "fr": "Oui", "zh": "是"},
    "no": {"en": "No", "ru": "Нет", "es": "No", "pt": "Não", "de": "Nein", "fr": "Non", "zh": "否"},
    "pick_title": {"en": "Add windows to the group", "ru": "Добавить окна в группу", "es": "Añadir ventanas al grupo", "pt": "Adicionar janelas ao grupo", "de": "Fenster zur Gruppe hinzufügen", "fr": "Ajouter des fenêtres au groupe", "zh": "将窗口加入分组"},
    "pick_hint": {"en": "Pick windows (several allowed) and click Add", "ru": "Выберите окна (можно несколько) и нажмите «Добавить»", "es": "Elige ventanas (varias posibles) y pulsa Añadir", "pt": "Escolha janelas (várias possíveis) e clique em Adicionar", "de": "Fenster auswählen (mehrere möglich) und Hinzufügen klicken", "fr": "Choisissez des fenêtres (plusieurs possibles) puis Ajouter", "zh": "选择窗口（可多选）并点击添加"},
    "add": {"en": "Add", "ru": "Добавить", "es": "Añadir", "pt": "Adicionar", "de": "Hinzufügen", "fr": "Ajouter", "zh": "添加"},
    "no_windows": {"en": "No suitable windows found.", "ru": "Подходящих окон не найдено.", "es": "No se encontraron ventanas adecuadas.", "pt": "Nenhuma janela adequada encontrada.", "de": "Keine passenden Fenster gefunden.", "fr": "Aucune fenêtre appropriée trouvée.", "zh": "未找到合适的窗口。"},
    "no_preview": {"en": "(no preview)", "ru": "(превью недоступно)", "es": "(sin vista previa)", "pt": "(sem prévia)", "de": "(keine Vorschau)", "fr": "(pas d’aperçu)", "zh": "(无预览)"},
    "icon_title": {"en": "Container “%s” icon (.ico)", "ru": "Иконка контейнера «%s» (.ico)", "es": "Icono del contenedor «%s» (.ico)", "pt": "Ícone do contêiner “%s” (.ico)", "de": "Symbol für Container „%s“ (.ico)", "fr": "Icône du conteneur « %s » (.ico)", "zh": "容器“%s”的图标 (.ico)"},
    "need_ico_title": {"en": "An .ico file is needed", "ru": "Нужен файл .ico", "es": "Se necesita un archivo .ico", "pt": "É necessário um arquivo .ico", "de": "Eine .ico-Datei wird benötigt", "fr": "Un fichier .ico est requis", "zh": "需要 .ico 文件"},
    "need_ico_msg": {"en": "The taskbar icon and shortcut need a .ico file.\nConvert a PNG to ICO and choose it.", "ru": "Для иконки на панели задач и ярлыка нужен .ico файл.\nСконвертируй PNG в ICO и выбери его.", "es": "El icono y el acceso directo necesitan un archivo .ico.\nConvierte un PNG a ICO y selecciónalo.", "pt": "O ícone e o atalho precisam de um arquivo .ico.\nConverta um PNG para ICO e escolha-o.", "de": "Symbol und Verknüpfung benötigen eine .ico-Datei.\nWandle ein PNG in ICO um und wähle es.", "fr": "L’icône et le raccourci nécessitent un fichier .ico.\nConvertissez un PNG en ICO et choisissez-le.", "zh": "任务栏图标和快捷方式需要 .ico 文件。\n请将 PNG 转换为 ICO 并选择。"},
    "color_title": {"en": "Color label “%s”", "ru": "Цветная метка «%s»", "es": "Etiqueta de color «%s»", "pt": "Etiqueta de cor “%s”", "de": "Farbmarkierung „%s“", "fr": "Étiquette de couleur « %s »", "zh": "颜色标记“%s”"},
    "shortcut_title": {"en": "Shortcut", "ru": "Ярлык", "es": "Acceso directo", "pt": "Atalho", "de": "Verknüpfung", "fr": "Raccourci", "zh": "快捷方式"},
    "shortcut_ok": {"en": "Shortcut created on the desktop:\n%s\n\nLaunching it raises the container and opens its apps.", "ru": "Ярлык создан на рабочем столе:\n%s\n\nЗапуск ярлыка поднимет контейнер и откроет его приложения.", "es": "Acceso directo creado en el escritorio:\n%s\n\nAl abrirlo se levanta el contenedor y sus apps.", "pt": "Atalho criado na área de trabalho:\n%s\n\nAbri-lo levanta o contêiner e abre seus apps.", "de": "Verknüpfung auf dem Desktop erstellt:\n%s\n\nIhr Start öffnet den Container und seine Apps.", "fr": "Raccourci créé sur le bureau :\n%s\n\nSon lancement ouvre le conteneur et ses apps.", "zh": "已在桌面创建快捷方式：\n%s\n\n运行它会唤起容器并打开其应用。"},
    "shortcut_fail": {"en": "Could not create the shortcut (see log).", "ru": "Не удалось создать ярлык (см. лог).", "es": "No se pudo crear el acceso directo (ver registro).", "pt": "Não foi possível criar o atalho (ver log).", "de": "Verknüpfung konnte nicht erstellt werden (siehe Log).", "fr": "Impossible de créer le raccourci (voir le journal).", "zh": "无法创建快捷方式（见日志）。"},
    "settings_title": {"en": "Settings", "ru": "Настройки", "es": "Ajustes", "pt": "Configurações", "de": "Einstellungen", "fr": "Paramètres", "zh": "设置"},
    "run_with_windows": {"en": "Start with Windows", "ru": "Запускать с Windows", "es": "Iniciar con Windows", "pt": "Iniciar com o Windows", "de": "Mit Windows starten", "fr": "Démarrer avec Windows", "zh": "随 Windows 启动"},
    "auto_update": {"en": "Automatic updates", "ru": "Автообновление", "es": "Actualizaciones automáticas", "pt": "Atualizações automáticas", "de": "Automatische Updates", "fr": "Mises à jour automatiques", "zh": "自动更新"},
    "language": {"en": "Language", "ru": "Язык", "es": "Idioma", "pt": "Idioma", "de": "Sprache", "fr": "Langue", "zh": "语言"},
    "guide_title": {"en": "How it works", "ru": "Как это работает", "es": "Cómo funciona", "pt": "Como funciona", "de": "So funktioniert es", "fr": "Comment ça marche", "zh": "工作原理"},
    "guide_text": {
        "en": "A task is usually several windows at once — editor, browser, terminal, a video. HDContainer groups them into one container that behaves like a single app, so you flip your whole workspace with one Alt+Tab instead of digging through windows.\n\n• Put the windows for a task into a container — one taskbar button, one Alt+Tab entry.\n• Switch tasks in a single keystroke; the whole set comes forward together.\n• Save a container as a desktop shortcut. Reopening it puts back windows that are still open exactly where they were; apps that were closed get relaunched, but their exact size and position can't always be restored.\n• Windows stay real — keyboard, clipboard and Alt+Shift layout switching keep working.\n• Tick a container in the menu to switch it on or off; name and color-label them to tell them apart. Quit from the tray to release all windows.",
        "ru": "Задача — это обычно несколько окон сразу: редактор, браузер, терминал, видео. HDContainer собирает их в один контейнер, который ведёт себя как одна программа, — и ты переключаешь весь рабочий набор одним Alt+Tab, а не ищешь окна по отдельности.\n\n• Сложи окна задачи в контейнер — одна кнопка в таскбаре, один Alt+Tab.\n• Переключай задачи одним нажатием; весь набор выходит вперёд вместе.\n• Сохрани контейнер ярлыком. При открытии окна, что ещё открыты, встают точно на свои места; закрытые приложения запускаются заново, но их точный размер и позицию воссоздать удаётся не всегда.\n• Окна остаются настоящими — клавиатура, буфер и смена раскладки Alt+Shift работают.\n• Галочкой в меню включаешь/выключаешь контейнер; имя и цветная метка — чтобы различать. Выход — через трей, он вернёт все окна.",
        "es": "Una tarea suele ser varias ventanas a la vez: editor, navegador, terminal, un vídeo. HDContainer las agrupa en un contenedor que se comporta como una sola app, así cambias todo tu espacio de trabajo con un Alt+Tab en vez de buscar ventanas una a una.\n\n• Mete las ventanas de una tarea en un contenedor — un botón en la barra, un Alt+Tab.\n• Cambia de tarea con una tecla; todo el conjunto aparece junto.\n• Guarda el contenedor como acceso directo. Al reabrirlo, las ventanas que siguen abiertas vuelven a su sitio exacto; las apps cerradas se relanzan, pero su tamaño y posición exactos no siempre se pueden restaurar.\n• Las ventanas siguen siendo reales — teclado, portapapeles y cambio de teclado Alt+Shift funcionan.\n• Marca un contenedor en el menú para activarlo o desactivarlo; ponles nombre y color para distinguirlos. Sal desde la bandeja para liberar las ventanas.",
        "pt": "Uma tarefa costuma ser várias janelas ao mesmo tempo: editor, navegador, terminal, um vídeo. O HDContainer as agrupa em um contêiner que se comporta como um único app, então você troca todo o seu espaço de trabalho com um Alt+Tab em vez de caçar janelas uma a uma.\n\n• Coloque as janelas de uma tarefa em um contêiner — um botão na barra, um Alt+Tab.\n• Troque de tarefa com uma tecla; todo o conjunto vem junto.\n• Salve o contêiner como atalho. Ao reabri-lo, as janelas ainda abertas voltam ao lugar exato; apps fechados são reabertos, mas o tamanho e a posição exatos nem sempre podem ser restaurados.\n• As janelas continuam reais — teclado, área de transferência e troca de layout Alt+Shift funcionam.\n• Marque um contêiner no menu para ligá-lo ou desligá-lo; dê nome e cor para distingui-los. Saia pela bandeja para liberar as janelas.",
        "de": "Eine Aufgabe besteht meist aus mehreren Fenstern zugleich — Editor, Browser, Terminal, ein Video. HDContainer fasst sie in einem Container zusammen, der sich wie eine einzige App verhält, sodass du deinen ganzen Arbeitsbereich mit einem Alt+Tab umschaltest, statt Fenster einzeln zu suchen.\n\n• Leg die Fenster einer Aufgabe in einen Container — ein Taskbar-Knopf, ein Alt+Tab.\n• Wechsle Aufgaben mit einem Tastendruck; der ganze Satz kommt zusammen nach vorn.\n• Speichere einen Container als Verknüpfung. Beim erneuten Öffnen kehren noch offene Fenster genau an ihren Platz zurück; geschlossene Apps werden neu gestartet, ihre genaue Größe und Position lassen sich aber nicht immer wiederherstellen.\n• Fenster bleiben echt — Tastatur, Zwischenablage und Alt+Shift-Layoutwechsel funktionieren.\n• Hake einen Container im Menü an, um ihn ein- oder auszuschalten; benenne und färbe sie zur Unterscheidung. Über das Tray beenden, um alle Fenster freizugeben.",
        "fr": "Une tâche, c'est souvent plusieurs fenêtres à la fois : éditeur, navigateur, terminal, une vidéo. HDContainer les regroupe dans un conteneur qui se comporte comme une seule appli, donc tu bascules tout ton espace de travail d'un seul Alt+Tab au lieu de chercher les fenêtres une à une.\n\n• Mets les fenêtres d'une tâche dans un conteneur — un bouton de barre, un Alt+Tab.\n• Change de tâche d'une touche ; tout l'ensemble revient groupé.\n• Enregistre un conteneur en raccourci. À sa réouverture, les fenêtres encore ouvertes reviennent exactement à leur place ; les applis fermées sont relancées, mais leur taille et position exactes ne sont pas toujours restaurables.\n• Les fenêtres restent réelles — clavier, presse-papiers et changement de disposition Alt+Shift fonctionnent.\n• Coche un conteneur dans le menu pour l'activer ou le désactiver ; nomme-les et colore-les pour les distinguer. Quitte via la zone de notification pour libérer les fenêtres.",
        "zh": "一个任务通常同时开着好几个窗口——编辑器、浏览器、终端、一个视频。HDContainer 把它们归为一个容器，像单个应用一样，于是你用一次 Alt+Tab 就切换整个工作区，而不必逐个去找窗口。\n\n• 把一个任务的窗口放进一个容器——一个任务栏按钮，一个 Alt+Tab。\n• 一键切换任务；整组窗口一起回到面前。\n• 把容器保存为桌面快捷方式。再次打开时，仍开着的窗口会精确回到原位；已关闭的应用会被重新启动，但其确切的大小和位置不一定能还原。\n• 窗口仍是真实窗口——键盘、剪贴板和 Alt+Shift 输入法切换都正常。\n• 在菜单里勾选容器即可开启或关闭；给它们命名和颜色以便区分。通过托盘退出可释放所有窗口。",
    },
    "credits": {"en": "Vibe-coded by hdk with Claude Code.\nFree for everyone.", "ru": "Завайбкодил hdk с помощью Claude Code.\nБесплатно для всех.", "es": "Hecho con flow por hdk con Claude Code.\nGratis para todos.", "pt": "Feito no flow por hdk com Claude Code.\nGrátis para todos.", "de": "Vibe-coded von hdk mit Claude Code.\nKostenlos für alle.", "fr": "Vibe-codé par hdk avec Claude Code.\nGratuit pour tous.", "zh": "由 hdk 借助 Claude Code 随性编写。\n对所有人免费。"},
    "donate_label": {"en": "Tip the author — %s:", "ru": "Поблагодарить автора — %s:", "es": "Apoyar al autor — %s:", "pt": "Agradecer ao autor — %s:", "de": "Den Autor unterstützen — %s:", "fr": "Soutenir l’auteur — %s :", "zh": "打赏作者 — %s："},
    "copy": {"en": "Copy", "ru": "Копировать", "es": "Copiar", "pt": "Copiar", "de": "Kopieren", "fr": "Copier", "zh": "复制"},
    "cut": {"en": "Cut", "ru": "Вырезать", "es": "Cortar", "pt": "Recortar", "de": "Ausschneiden", "fr": "Couper", "zh": "剪切"},
    "tor_unavailable": {"en": "Torrents don't work on this PC: the download engine failed to load (see the log).", "ru": "Торренты на этом ПК не работают: не загрузился движок загрузки (см. лог).", "es": "Los torrents no funcionan en este PC: no se cargó el motor de descarga (ver registro).", "pt": "Torrents não funcionam neste PC: o mecanismo de download não carregou (ver log).", "de": "Torrents funktionieren auf diesem PC nicht: Die Download-Engine wurde nicht geladen (siehe Log).", "fr": "Les torrents ne fonctionnent pas sur ce PC : le moteur de téléchargement n’a pas pu se charger (voir le journal).", "zh": "此电脑无法使用种子下载：下载引擎加载失败（见日志）。"},
    "paste": {"en": "Paste", "ru": "Вставить", "es": "Pegar", "pt": "Colar", "de": "Einfügen", "fr": "Coller", "zh": "粘贴"},
    "select_all": {"en": "Select all", "ru": "Выделить всё", "es": "Seleccionar todo", "pt": "Selecionar tudo", "de": "Alles auswählen", "fr": "Tout sélectionner", "zh": "全选"},
    "copied": {"en": "Copied", "ru": "Скопировано", "es": "Copiado", "pt": "Copiado", "de": "Kopiert", "fr": "Copié", "zh": "已复制"},
    "version_label": {"en": "Version %s", "ru": "Версия %s", "es": "Versión %s", "pt": "Versão %s", "de": "Version %s", "fr": "Version %s", "zh": "版本 %s"},
    "update_title": {"en": "Update", "ru": "Обновление", "es": "Actualización", "pt": "Atualização", "de": "Update", "fr": "Mise à jour", "zh": "更新"},
    "update_available": {"en": "Version %s is available. Update now?", "ru": "Доступна версия %s. Обновить сейчас?", "es": "La versión %s está disponible. ¿Actualizar ahora?", "pt": "A versão %s está disponível. Atualizar agora?", "de": "Version %s ist verfügbar. Jetzt aktualisieren?", "fr": "La version %s est disponible. Mettre à jour maintenant ?", "zh": "有新版本 %s。现在更新吗？"},
    "update_fail": {"en": "Update failed (see log).", "ru": "Не удалось обновить (см. лог).", "es": "Error al actualizar (ver registro).", "pt": "Falha na atualização (ver log).", "de": "Update fehlgeschlagen (siehe Log).", "fr": "Échec de la mise à jour (voir le journal).", "zh": "更新失败（见日志）。"},
    "update_fail_manual": {"en": "Couldn't update automatically — opening the download page so you can install the latest version manually.", "ru": "Не получилось обновить автоматически — открываю страницу загрузки, поставь последнюю версию вручную.", "es": "No se pudo actualizar automáticamente — abriendo la página de descarga para instalar la última versión manualmente.", "pt": "Não foi possível atualizar automaticamente — abrindo a página de download para instalar a versão mais recente manualmente.", "de": "Automatisches Update fehlgeschlagen — die Download-Seite wird geöffnet, bitte installiere die neueste Version manuell.", "fr": "Mise à jour automatique impossible — ouverture de la page de téléchargement pour installer la dernière version manuellement.", "zh": "无法自动更新——正在打开下载页面，请手动安装最新版本。"},
    "check_update": {"en": "Check for updates", "ru": "Проверить обновления", "es": "Buscar actualizaciones", "pt": "Verificar atualizações", "de": "Nach Updates suchen", "fr": "Rechercher des mises à jour", "zh": "检查更新"},
    "up_to_date": {"en": "You have the latest version.", "ru": "У вас последняя версия.", "es": "Tienes la última versión.", "pt": "Você tem a versão mais recente.", "de": "Du hast die neueste Version.", "fr": "Vous avez la dernière version.", "zh": "已是最新版本。"},
    "manage": {"en": "Manage containers", "ru": "Управление контейнерами", "es": "Gestionar contenedores", "pt": "Gerenciar contêineres", "de": "Container verwalten", "fr": "Gérer les conteneurs", "zh": "管理容器"},
    "reset_look": {"en": "Reset to default look", "ru": "Сбросить оформление", "es": "Restablecer apariencia", "pt": "Redefinir aparência", "de": "Aussehen zurücksetzen", "fr": "Réinitialiser l’apparence", "zh": "恢复默认外观"},
    "active": {"en": "Active", "ru": "Активен", "es": "Activo", "pt": "Ativo", "de": "Aktiv", "fr": "Actif", "zh": "已激活"},
    "edit_windows": {"en": "Edit windows…", "ru": "Редактировать окна…", "es": "Editar ventanas…", "pt": "Editar janelas…", "de": "Fenster bearbeiten…", "fr": "Modifier les fenêtres…", "zh": "编辑窗口…"},
    "edit_hint": {"en": "Tick the windows that belong to this container, then Apply", "ru": "Отметь окна, которые входят в контейнер, и нажми «Применить»", "es": "Marca las ventanas de este contenedor y pulsa Aplicar", "pt": "Marque as janelas deste contêiner e clique em Aplicar", "de": "Markiere die Fenster dieses Containers und klicke auf Übernehmen", "fr": "Coche les fenêtres de ce conteneur puis Appliquer", "zh": "勾选属于该容器的窗口，然后点击应用"},
    "apply": {"en": "Apply", "ru": "Применить", "es": "Aplicar", "pt": "Aplicar", "de": "Übernehmen", "fr": "Appliquer", "zh": "应用"},
    "arrange": {"en": "Arrange:", "ru": "Разложить:", "es": "Organizar:", "pt": "Organizar:", "de": "Anordnen:", "fr": "Disposer :", "zh": "排列："},
    "lay_cols": {"en": "Columns", "ru": "Колонки", "es": "Columnas", "pt": "Colunas", "de": "Spalten", "fr": "Colonnes", "zh": "并排列"},
    "lay_grid": {"en": "Grid", "ru": "Сетка", "es": "Cuadrícula", "pt": "Grade", "de": "Raster", "fr": "Grille", "zh": "网格"},
    "lay_master": {"en": "Master + stack", "ru": "Главное + стек", "es": "Principal + pila", "pt": "Principal + pilha", "de": "Haupt + Stapel", "fr": "Principal + pile", "zh": "主 + 堆叠"},
    "edit_container": {"en": "Edit container", "ru": "Изменить контейнер", "es": "Editar contenedor", "pt": "Editar contêiner", "de": "Container bearbeiten", "fr": "Modifier le conteneur", "zh": "编辑容器"},
    "tab_hotkeys": {"en": "Hotkeys", "ru": "Горячие клавиши", "es": "Atajos", "pt": "Atalhos", "de": "Tastenkürzel", "fr": "Raccourcis", "zh": "快捷键"},
    "hk_intro": {"en": "Every keyboard shortcut of HDContainer. The box turns a shortcut on or off.", "ru": "Все сочетания клавиш HDContainer. Галочка включает и выключает сочетание.", "es": "Todos los atajos de HDContainer. La casilla activa o desactiva cada uno.", "pt": "Todos os atalhos do HDContainer. A caixa liga ou desliga cada um.", "de": "Alle Tastenkürzel von HDContainer. Das Kästchen schaltet ein Kürzel ein oder aus.", "fr": "Tous les raccourcis de HDContainer. La case active ou désactive chacun.", "zh": "HDContainer 的所有快捷键。勾选框用于开启或关闭。"},
    "hk_dup": {"en": "Two shortcuts use the same keys: only one of them will work.", "ru": "У двух функций одинаковые клавиши — сработает только одна.", "es": "Dos atajos usan las mismas teclas: solo funcionará uno.", "pt": "Dois atalhos usam as mesmas teclas: só um vai funcionar.", "de": "Zwei Kürzel nutzen dieselben Tasten: nur eins wird funktionieren.", "fr": "Deux raccourcis utilisent les mêmes touches : un seul fonctionnera.", "zh": "两个功能使用了相同的按键：只有一个会生效。"},
    "hk_change": {"en": "Change…", "ru": "Изменить…", "es": "Cambiar…", "pt": "Alterar…", "de": "Ändern…", "fr": "Modifier…", "zh": "更改…"},
    "hk_exclude": {"en": "Not in these programs", "ru": "Не срабатывать в программах", "es": "No en estos programas", "pt": "Não nestes programas", "de": "Nicht in diesen Programmen", "fr": "Pas dans ces programmes", "zh": "在这些程序中不触发"},
    "hk_exclude_note": {"en": "While one of them is in front, all HDContainer hotkeys (dictation, recorder, screen recording, screenshots) go to it as usual — for games that use the same keys.", "ru": "Пока такая программа на переднем плане, все горячие клавиши HDContainer (диктовка, диктофон, запись видео, скриншоты) достаются ей, как обычно, — для игр, где эти клавиши заняты.", "es": "Mientras una de ellas está delante, todos los atajos de HDContainer (dictado, grabadora, grabación de pantalla, capturas) le llegan a ella como siempre: para juegos que usan las mismas teclas.", "pt": "Enquanto uma delas estiver em primeiro plano, todos os atalhos do HDContainer (ditado, gravador, gravação de tela, capturas) vão para ela como sempre — para jogos que usam as mesmas teclas.", "de": "Solange eines davon im Vordergrund ist, gehen alle HDContainer-Kürzel (Diktat, Rekorder, Bildschirmaufnahme, Bildschirmfotos) wie gewohnt an das Programm — für Spiele, die dieselben Tasten nutzen.", "fr": "Tant que l'un d'eux est au premier plan, tous les raccourcis de HDContainer (dictée, dictaphone, enregistrement d'écran, captures) lui reviennent comme d'habitude — pour les jeux qui utilisent les mêmes touches.", "zh": "当其中某个程序在前台时，HDContainer 的所有快捷键（听写、录音机、录屏、截图）照常交给它——适用于占用同样按键的游戏。"},
    "hk_exclude_add": {"en": "Add a program…", "ru": "Добавить программу…", "es": "Añadir programa…", "pt": "Adicionar programa…", "de": "Programm hinzufügen…", "fr": "Ajouter un programme…", "zh": "添加程序…"},
    "hk_exclude_file": {"en": "Choose an .exe file…", "ru": "Выбрать файл .exe…", "es": "Elegir un archivo .exe…", "pt": "Escolher um arquivo .exe…", "de": ".exe-Datei wählen…", "fr": "Choisir un fichier .exe…", "zh": "选择 .exe 文件…"},
    "hk_arm": {"en": "Recording starts after holding", "ru": "Запись начинается после удержания", "es": "La grabación empieza tras mantener", "pt": "A gravação começa após segurar", "de": "Aufnahme beginnt nach Halten von", "fr": "L'enregistrement démarre après", "zh": "按住多久后开始录音"},
    "hk_ms": {"en": "ms", "ru": "мс", "es": "ms", "pt": "ms", "de": "ms", "fr": "ms", "zh": "毫秒"},
    "hk_keep_note": {"en": "In these programs the hotkeys go to the program. Click a hotkey under a program to keep it working there (blue = works).", "ru": "В этих программах горячие клавиши достаются самой программе. Нажмите на клавишу под программой, чтобы она там продолжала работать (синяя — работает).", "es": "En estos programas los atajos van al programa. Pulsa un atajo bajo un programa para que siga funcionando allí (azul = funciona).", "pt": "Nestes programas os atalhos vão para o programa. Clique num atalho sob um programa para mantê-lo ativo ali (azul = funciona).", "de": "In diesen Programmen gehen die Kürzel an das Programm. Klicke ein Kürzel unter einem Programm an, damit es dort weiter funktioniert (blau = aktiv).", "fr": "Dans ces programmes, les raccourcis vont au programme. Clique sur un raccourci sous un programme pour qu'il y reste actif (bleu = actif).", "zh": "在这些程序中快捷键交给程序本身。点击程序下方的快捷键，可让它在那里继续生效（蓝色 = 生效）。"},
    "pp_title": {"en": "Choose a program", "ru": "Выбор программы", "es": "Elegir un programa", "pt": "Escolher um programa", "de": "Programm wählen", "fr": "Choisir un programme", "zh": "选择程序"},
    "pp_search": {"en": "Search: name or .exe", "ru": "Поиск: название или .exe", "es": "Buscar: nombre o .exe", "pt": "Buscar: nome ou .exe", "de": "Suche: Name oder .exe", "fr": "Recherche : nom ou .exe", "zh": "搜索：名称或 .exe"},
    "pp_loading": {"en": "Looking for installed programs…", "ru": "Ищу установленные программы…", "es": "Buscando programas instalados…", "pt": "Procurando programas instalados…", "de": "Suche installierte Programme…", "fr": "Recherche des programmes installés…", "zh": "正在查找已安装的程序…"},
    "pp_empty": {"en": "Nothing found", "ru": "Ничего не найдено", "es": "No se encontró nada", "pt": "Nada encontrado", "de": "Nichts gefunden", "fr": "Rien trouvé", "zh": "未找到"},
    "pp_hint": {"en": "● running now. Double click or Enter adds.", "ru": "● запущена сейчас. Двойной щелчок или Enter добавляет.", "es": "● en ejecución. Doble clic o Enter añade.", "pt": "● em execução. Clique duplo ou Enter adiciona.", "de": "● läuft gerade. Doppelklick oder Enter fügt hinzu.", "fr": "● en cours. Double clic ou Entrée ajoute.", "zh": "● 正在运行。双击或回车添加。"},
    "pp_add": {"en": "Add", "ru": "Добавить", "es": "Añadir", "pt": "Adicionar", "de": "Hinzufügen", "fr": "Ajouter", "zh": "添加"},
    "hk_exe_files": {"en": "Programs", "ru": "Программы", "es": "Programas", "pt": "Programas", "de": "Programme", "fr": "Programmes", "zh": "程序"},
    "tab_general": {"en": "General", "ru": "Общие", "es": "General", "pt": "Geral", "de": "Allgemein", "fr": "Général", "zh": "常规"},
    "save": {"en": "Save", "ru": "Сохранить", "es": "Guardar", "pt": "Salvar", "de": "Speichern", "fr": "Enregistrer", "zh": "保存"},
    "lbl_name": {"en": "Name", "ru": "Имя", "es": "Nombre", "pt": "Nome", "de": "Name", "fr": "Nom", "zh": "名称"},
    "lbl_icon": {"en": "Icon", "ru": "Иконка", "es": "Icono", "pt": "Ícone", "de": "Symbol", "fr": "Icône", "zh": "图标"},
    "lbl_color": {"en": "Color", "ru": "Цвет", "es": "Color", "pt": "Cor", "de": "Farbe", "fr": "Couleur", "zh": "颜色"},
    "lbl_windows": {"en": "Windows", "ru": "Окна", "es": "Ventanas", "pt": "Janelas", "de": "Fenster", "fr": "Fenêtres", "zh": "窗口"},
    "pick_apps": {"en": "Select ▾", "ru": "Выбрать ▾", "es": "Seleccionar ▾", "pt": "Selecionar ▾", "de": "Auswählen ▾", "fr": "Sélectionner ▾", "zh": "选择 ▾"},
    "apps_hint": {"en": "All windows of one app", "ru": "Все окна одной программы", "es": "Todas las ventanas de una app", "pt": "Todas as janelas de um app", "de": "Alle Fenster einer App", "fr": "Toutes les fenêtres d’une app", "zh": "某个程序的所有窗口"},
    "apps_row": {"en": "All %s windows · %d", "ru": "Все окна %s · %d", "es": "Todas las ventanas de %s · %d", "pt": "Todas as janelas de %s · %d", "de": "Alle %s-Fenster · %d", "fr": "Toutes les fenêtres %s · %d", "zh": "%s 的所有窗口 · %d"},
    "no_app_groups": {"en": "No app has more than one window", "ru": "Нет программ с несколькими окнами", "es": "Ninguna app tiene más de una ventana", "pt": "Nenhum app tem mais de uma janela", "de": "Keine App hat mehrere Fenster", "fr": "Aucune app n’a plusieurs fenêtres", "zh": "没有程序开着多个窗口"},
    "choose_ico": {"en": "Choose icon", "ru": "Выбрать иконку", "es": "Elegir icono", "pt": "Escolher ícone", "de": "Symbol wählen", "fr": "Choisir une icône", "zh": "选择图标"},
    "none_color": {"en": "None", "ru": "Без цвета", "es": "Ninguno", "pt": "Nenhuma", "de": "Keine", "fr": "Aucune", "zh": "无"},
    "shortcut_btn": {"en": "Desktop shortcut", "ru": "Ярлык на стол", "es": "Acceso directo", "pt": "Atalho", "de": "Verknüpfung", "fr": "Raccourci", "zh": "桌面快捷方式"},
    "updating": {"en": "Downloading the update…", "ru": "Загружаю обновление…", "es": "Descargando la actualización…", "pt": "Baixando a atualização…", "de": "Update wird heruntergeladen…", "fr": "Téléchargement de la mise à jour…", "zh": "正在下载更新…"},
    "installing": {"en": "Installing… the app will restart.", "ru": "Устанавливаю… приложение перезапустится.", "es": "Instalando… la app se reiniciará.", "pt": "Instalando… o app vai reiniciar.", "de": "Installation… die App startet neu.", "fr": "Installation… l’app va redémarrer.", "zh": "正在安装……应用将重启。"},
}


def T(key, *args):
    s = STRINGS.get(key, {})
    txt = s.get(LANG) or s.get("en") or key
    return (txt % args) if args else txt


# Tk привязывает Ctrl+C/V/X/A к латинским keysym: в русской раскладке приходит
# Ctrl+«м» и вставка молчит. Ловим по коду клавиши (на Windows keycode = VK),
# плюс меню по правой кнопке. Один раз на весь root — для всех Entry и Text.
_EDIT_VK = {0x43: "<<Copy>>", 0x56: "<<Paste>>", 0x58: "<<Cut>>", 0x41: "<<SelectAll>>"}


def install_edit_keys(root):
    def on_key(e):
        ev = _EDIT_VK.get(e.keycode)
        if ev is None or e.state & 0x20000:     # 0x20000 = Alt: AltGr-символы не трогаем
            return None
        e.widget.event_generate(ev)
        return "break"

    def on_menu(e):
        w = e.widget
        ro = str(w.cget("state")) in ("readonly", "disabled")
        w.focus_set()
        m = tk.Menu(root, tearoff=0)
        for key, ev, off in (("cut", "<<Cut>>", ro), ("copy", "<<Copy>>", False),
                             ("paste", "<<Paste>>", ro)):
            m.add_command(label=T(key), command=lambda ev=ev: w.event_generate(ev),
                          state="disabled" if off else "normal")
        m.add_separator()
        m.add_command(label=T("select_all"), command=lambda: w.event_generate("<<SelectAll>>"))
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    for cls in ("Entry", "Text"):
        root.bind_class(cls, "<Control-KeyPress>", on_key)
        root.bind_class(cls, "<Button-3>", on_menu)


def detect_lang():
    try:
        lid = kernel32.GetUserDefaultUILanguage() & 0x3FF
        return {0x09: "en", 0x19: "ru", 0x0A: "es", 0x16: "pt",
                0x07: "de", 0x0C: "fr", 0x04: "zh"}.get(lid, "en")
    except Exception:
        return "en"


def enable_dark_menus():
    """Тёмные системные контекстные меню (immersive dark mode, Win10 1903+/Win11)."""
    try:
        if sys.getwindowsversion().build < 18362:
            return
        ux = ctypes.WinDLL("uxtheme")
        set_mode = ux[135]            # SetPreferredAppMode / AllowDarkModeForApp
        set_mode.restype = ctypes.c_int
        set_mode.argtypes = [ctypes.c_int]
        set_mode(2)                   # ForceDark
        ux[136]()                     # FlushMenuThemes
    except Exception as ex:
        log("dark menus failed: %r" % ex)


def version_tuple(v):
    out = []
    for part in str(v).lstrip("vV").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out)


def is_release_version(v):
    # только «чистые» номера: 1.4.0-beta1 раньше разбирался как 1.4.1 и
    # предлагался как обновление поверх финальной 1.4.0
    return bool(re.fullmatch(r"\d+(\.\d+)*", str(v).lstrip("vV")))


SETUP_ASSET = "HDContainer-Setup.exe"


def fetch_latest_release():
    """(tag, setup_url, sha256) последнего релиза GitHub или (None, None, None).
    Берём ТОЛЬКО установщик с точным именем: раньше при неполном релизе
    подхватывался любой .exe (напр. портативный) и «ставился» как установщик."""
    import urllib.request
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/%s/releases/latest" % GITHUB_REPO,
            headers={"User-Agent": "HDContainer", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
        tag = (data.get("tag_name") or "").lstrip("vV")
        for a in data.get("assets", []):
            if (a.get("name") or "").lower() == SETUP_ASSET.lower():
                digest = str(a.get("digest") or "")
                sha = digest[7:].lower() if digest.startswith("sha256:") else None
                return tag, a.get("browser_download_url"), sha
        return tag, None, None
    except Exception as ex:
        log("update check failed: %r" % ex)
        return None, None, None


def is_installed_copy():
    # запущены из папки установки (рядом лежит деинсталлятор Inno)? Портативный
    # exe тихо «обновлять» установщиком нельзя — он поставит вторую копию
    if not getattr(sys, "frozen", False):
        return False
    try:
        return any(f.lower().startswith("unins") and f.lower().endswith(".exe")
                   for f in os.listdir(_EXE_DIR))
    except Exception:
        return False

# ---------------------------------------------------------------------------
# Win32 константы
# ---------------------------------------------------------------------------
GWL_STYLE = -16
GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
GWLP_WNDPROC = -4
GW_OWNER = 4
GA_ROOT = 2

WS_POPUP        = 0x80000000
WS_CLIPCHILDREN = 0x02000000
WS_CHILD        = 0x40000000
WS_MINIMIZEBOX  = 0x00020000
WS_SYSMENU      = 0x00080000

WS_EX_APPWINDOW  = 0x00040000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED    = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

LWA_ALPHA = 0x02

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_NOOWNERZORDER = 0x0200

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_MINIMIZE = 6
SW_SHOWNA = 8
SW_RESTORE = 9
SW_MAXIMIZE = 3
SW_SHOWMINNOACTIVE = 7

HWND_TOP = 0
SPI_GETWORKAREA = 0x0030

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_SETICON = 0x0080
WM_COMMAND = 0x0111
WM_COPYDATA = 0x004A
WM_HOTKEY = 0x0312

CREATE_NO_WINDOW = 0x08000000
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAY = WM_APP + 1
MONITOR_DEFAULTTONEAREST = 2
ERROR_ALREADY_EXISTS = 183

ICON_SMALL = 0
ICON_BIG = 1
IDI_APPLICATION = 32512
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
LR_SHARED = 0x8000

# меню
MF_STRING = 0x0000
MF_POPUP = 0x0010
MF_SEPARATOR = 0x0800
MF_GRAYED = 0x0001
MF_CHECKED = 0x0008
WM_SYSCOMMAND = 0x0112
WM_DWMSENDICONICTHUMBNAIL = 0x0323
WM_ACTIVATE = 0x0006
WA_INACTIVE = 0
IDM_EDIT = 0x9000          # своя команда меню окна «Редактировать контейнер»
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

# трей
NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04
NIF_INFO = 0x10
NIN_BALLOONUSERCLICK = 0x0405
COPYDATA_TORRENT = 2          # WM_COPYDATA dwData: the string is a .torrent path, not a container
COPYDATA_LAN = 3              # WM_COPYDATA dwData: a LAN link command ("pair NAME", "accept CODE", "open NAME")
WM_ENDSESSION = 0x0016

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

HWND = wintypes.HWND
LONG = wintypes.LONG
DWORD = wintypes.DWORD
UINT = wintypes.UINT
BOOL = wintypes.BOOL
LPCWSTR = wintypes.LPCWSTR
LPWSTR = wintypes.LPWSTR
HICON = wintypes.HICON
HMENU = wintypes.HMENU
HINSTANCE = wintypes.HINSTANCE
HANDLE = wintypes.HANDLE
POINT = wintypes.POINT

WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)


# ---------------------------------------------------------------------------
# Структуры
# ---------------------------------------------------------------------------
class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", UINT), ("style", UINT),
                ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", HINSTANCE),
                ("hIcon", HICON), ("hCursor", HANDLE),
                ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", LPCWSTR),
                ("lpszClassName", LPCWSTR), ("hIconSm", HICON)]


class COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [("dwData", ctypes.c_size_t), ("cbData", DWORD), ("lpData", ctypes.c_void_p)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", DWORD), ("biWidth", LONG), ("biHeight", LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", DWORD), ("biSizeImage", DWORD),
                ("biXPelsPerMeter", LONG), ("biYPelsPerMeter", LONG),
                ("biClrUsed", DWORD), ("biClrImportant", DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", DWORD * 3)]


class BITMAP(ctypes.Structure):
    _fields_ = [("bmType", LONG), ("bmWidth", LONG), ("bmHeight", LONG),
                ("bmWidthBytes", LONG), ("bmPlanes", wintypes.WORD),
                ("bmBitsPixel", wintypes.WORD), ("bmBits", ctypes.c_void_p)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", BOOL), ("xHotspot", DWORD), ("yHotspot", DWORD),
                ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, d1, d2, d3, d4):
        super().__init__()
        self.Data1, self.Data2, self.Data3 = d1, d2, d3
        for i, b in enumerate(d4):
            self.Data4[i] = b


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", DWORD)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.USHORT),
                ("r2", wintypes.USHORT), ("r3", wintypes.USHORT),
                ("pwszVal", ctypes.c_void_p), ("pad", ctypes.c_byte * 8)]


VT_LPWSTR = 31


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("hWnd", HWND), ("uID", UINT),
                ("uFlags", UINT), ("uCallbackMessage", UINT), ("hIcon", HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", DWORD), ("dwStateMask", DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", UINT),
                ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", DWORD),
                ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", HICON)]


# ---------------------------------------------------------------------------
# Объявления функций
# ---------------------------------------------------------------------------
def _decl(fn, restype, argtypes):
    fn.restype = restype
    fn.argtypes = argtypes


_decl(user32.GetAncestor, HWND, [HWND, UINT])
_decl(user32.ShowWindowAsync, BOOL, [HWND, ctypes.c_int])
_decl(user32.SendMessageTimeoutW, ctypes.c_ssize_t,
      [HWND, UINT, ctypes.c_size_t, ctypes.c_ssize_t, UINT, UINT, ctypes.POINTER(ctypes.c_size_t)])
_decl(user32.GetWindow, HWND, [HWND, UINT])
_decl(user32.GetWindowLongW, LONG, [HWND, ctypes.c_int])
_decl(user32.SetWindowLongW, LONG, [HWND, ctypes.c_int, LONG])
_decl(user32.SetWindowPos, BOOL,
      [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, UINT])
_decl(user32.GetWindowRect, BOOL, [HWND, ctypes.POINTER(wintypes.RECT)])
_decl(user32.IsWindow, BOOL, [HWND])
_decl(user32.IsWindowVisible, BOOL, [HWND])
_decl(user32.ShowWindow, BOOL, [HWND, ctypes.c_int])
_decl(user32.SetForegroundWindow, BOOL, [HWND])
_decl(user32.GetForegroundWindow, HWND, [])
_decl(user32.GetWindowTextLengthW, ctypes.c_int, [HWND])
_decl(user32.GetWindowTextW, ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
_decl(user32.GetClassNameW, ctypes.c_int, [HWND, LPWSTR, ctypes.c_int])
_decl(user32.GetWindowThreadProcessId, DWORD, [HWND, ctypes.POINTER(DWORD)])
_decl(user32.SystemParametersInfoW, BOOL, [UINT, UINT, ctypes.c_void_p, UINT])
_decl(user32.GetSystemMetrics, ctypes.c_int, [ctypes.c_int])
_decl(user32.SetLayeredWindowAttributes, BOOL, [HWND, DWORD, ctypes.c_ubyte, DWORD])
_decl(user32.SetWindowTextW, BOOL, [HWND, LPCWSTR])
_decl(user32.DestroyWindow, BOOL, [HWND])
_decl(user32.DefWindowProcW, LRESULT, [HWND, UINT, WPARAM, LPARAM])
_decl(user32.CallWindowProcW, LRESULT, [ctypes.c_void_p, HWND, UINT, WPARAM, LPARAM])
_decl(user32.SendMessageW, LRESULT, [HWND, UINT, WPARAM, LPARAM])
_decl(user32.PostMessageW, BOOL, [HWND, UINT, WPARAM, LPARAM])
_decl(user32.RegisterClassExW, wintypes.ATOM, [ctypes.POINTER(WNDCLASSEXW)])
_decl(user32.CreateWindowExW, HWND,
      [DWORD, LPCWSTR, LPCWSTR, DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
       ctypes.c_int, HWND, HMENU, HINSTANCE, ctypes.c_void_p])
_decl(user32.LoadImageW, HANDLE, [HINSTANCE, LPCWSTR, UINT, ctypes.c_int, ctypes.c_int, UINT])
_decl(user32.LoadIconW, HICON, [HINSTANCE, LPCWSTR])
_decl(user32.CreatePopupMenu, HMENU, [])
_decl(user32.DestroyMenu, BOOL, [HMENU])
_decl(user32.AppendMenuW, BOOL, [HMENU, UINT, ctypes.c_size_t, LPCWSTR])
_decl(user32.GetSystemMenu, HMENU, [HWND, BOOL])
_decl(user32.TrackPopupMenu, BOOL,
      [HMENU, UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, HWND, ctypes.c_void_p])
_decl(user32.GetCursorPos, BOOL, [ctypes.POINTER(POINT)])
_decl(user32.EnumWindows, BOOL, [WNDPROC, LPARAM])
_decl(user32.FindWindowW, HWND, [LPCWSTR, LPCWSTR])
_decl(user32.RegisterWindowMessageW, UINT, [LPCWSTR])
# Explorer перезапустился (краш/обновление оболочки) -> иконки трея стёрты,
# шелл шлёт это сообщение всем окнам верхнего уровня: добавляем иконку заново
WM_TASKBARCREATED = user32.RegisterWindowMessageW("TaskbarCreated")
_decl(user32.DestroyIcon, BOOL, [HICON])
_decl(user32.MonitorFromRect, HANDLE, [ctypes.POINTER(wintypes.RECT), DWORD])
_decl(kernel32.CreateMutexW, HANDLE, [ctypes.c_void_p, BOOL, LPCWSTR])

_decl(kernel32.GetModuleHandleW, HINSTANCE, [LPCWSTR])
_decl(kernel32.GetUserDefaultUILanguage, wintypes.WORD, [])
_decl(kernel32.OpenProcess, HANDLE, [DWORD, BOOL, DWORD])
_decl(kernel32.QueryFullProcessImageNameW, BOOL,
      [HANDLE, DWORD, LPWSTR, ctypes.POINTER(DWORD)])
_decl(kernel32.CloseHandle, BOOL, [HANDLE])
# ВАЖНО: без объявления HANDLE-аргумент усекается до 32 бит на x64 -> ожидание
# не работает и сторож «срабатывает» слишком рано. Объявляем явно.
_decl(kernel32.WaitForSingleObject, DWORD, [HANDLE, DWORD])
# снимок процессов (Toolhelp) — узнать «жив ли PID» без доступа к процессу:
# работает даже когда OpenProcess отказывает (иной токен/сессия у задачи)
_decl(kernel32.CreateToolhelp32Snapshot, HANDLE, [DWORD, DWORD])
_decl(kernel32.Process32FirstW, BOOL, [HANDLE, ctypes.c_void_p])
_decl(kernel32.Process32NextW, BOOL, [HANDLE, ctypes.c_void_p])

_decl(shell32.Shell_NotifyIconW, BOOL, [DWORD, ctypes.POINTER(NOTIFYICONDATAW)])

# ресурс версии exe -> отображаемое имя программы («Google Chrome» вместо chrome.exe)
_decl(version.GetFileVersionInfoSizeW, DWORD, [LPCWSTR, ctypes.POINTER(DWORD)])
_decl(version.GetFileVersionInfoW, BOOL, [LPCWSTR, DWORD, DWORD, ctypes.c_void_p])
_decl(version.VerQueryValueW, BOOL,
      [ctypes.c_void_p, LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
       ctypes.POINTER(UINT)])

_decl(user32.IsIconic, BOOL, [HWND])
_decl(user32.IsZoomed, BOOL, [HWND])
_decl(user32.FillRect, ctypes.c_int, [wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.HBRUSH])
_decl(user32.GetDC, wintypes.HDC, [HWND])
_decl(user32.ReleaseDC, ctypes.c_int, [HWND, wintypes.HDC])
_decl(user32.PrintWindow, BOOL, [HWND, wintypes.HDC, UINT])
_decl(user32.GetIconInfo, BOOL, [HICON, ctypes.POINTER(ICONINFO)])
_decl(user32.CreateIconIndirect, HICON, [ctypes.POINTER(ICONINFO)])
_decl(user32.DrawIconEx, BOOL,
      [wintypes.HDC, ctypes.c_int, ctypes.c_int, HICON, ctypes.c_int, ctypes.c_int,
       UINT, wintypes.HBRUSH, UINT])

_decl(gdi32.CreateCompatibleDC, wintypes.HDC, [wintypes.HDC])
_decl(gdi32.DeleteDC, BOOL, [wintypes.HDC])
_decl(gdi32.CreateCompatibleBitmap, wintypes.HBITMAP, [wintypes.HDC, ctypes.c_int, ctypes.c_int])
_decl(gdi32.CreateDIBSection, wintypes.HBITMAP,
      [wintypes.HDC, ctypes.POINTER(BITMAPINFO), UINT,
       ctypes.POINTER(ctypes.c_void_p), HANDLE, DWORD])
_decl(gdi32.CreateBitmap, wintypes.HBITMAP,
      [ctypes.c_int, ctypes.c_int, UINT, UINT, ctypes.c_void_p])
_decl(gdi32.SelectObject, wintypes.HGDIOBJ, [wintypes.HDC, wintypes.HGDIOBJ])
_decl(gdi32.DeleteObject, BOOL, [wintypes.HGDIOBJ])
_decl(gdi32.CreateRectRgn, wintypes.HRGN, [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int])
_decl(user32.SetWindowRgn, ctypes.c_int, [HWND, wintypes.HRGN, BOOL])
_decl(gdi32.StretchBlt, BOOL,
      [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
       wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, DWORD])
_decl(gdi32.SetStretchBltMode, ctypes.c_int, [wintypes.HDC, ctypes.c_int])
_decl(gdi32.GetDIBits, ctypes.c_int,
      [wintypes.HDC, wintypes.HBITMAP, UINT, UINT, ctypes.c_void_p,
       ctypes.POINTER(BITMAPINFO), UINT])
_decl(gdi32.GetObjectW, ctypes.c_int, [wintypes.HGDIOBJ, ctypes.c_int, ctypes.c_void_p])
_decl(gdi32.CreateSolidBrush, wintypes.HBRUSH, [DWORD])
_decl(gdi32.GdiFlush, BOOL, [])

_decl(shell32.SHGetPropertyStoreForWindow, ctypes.c_long,
      [HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])
_decl(ole32.PropVariantClear, ctypes.c_long, [ctypes.POINTER(PROPVARIANT)])
ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]

SRCCOPY = 0x00CC0020
HALFTONE = 4
DIB_RGB_COLORS = 0
BI_RGB = 0
PW_RENDERFULLCONTENT = 2
DI_NORMAL = 3

IID_IPropertyStore = GUID(0x886D8EEB, 0x8CF2, 0x4446,
                          (0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99))
PKEY_AppUserModel_ID = PROPERTYKEY(
    GUID(0x9F4C2855, 0x9F79, 0x4B39,
         (0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3)), 5)

# системные окна оболочки — НИКОГДА не трогаем (особенно рабочий стол Progman:
# сделать его членом контейнера = краш)
SHELL_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
    "TrayNotifyWnd", "DV2ControlHost", "Windows.UI.Core.CoreWindow",
    "ForegroundStaging", "XamlExplorerHostIslandWindow", "MSCTFIME UI",
    "Default IME", "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland",
}

# окна проводника-папки — для них запоминаем ПУТЬ, чтобы открыть ту же папку
FOLDER_CLASSES = {"CabinetWClass", "ExploreWClass"}

# SetWindowLongPtrW нужен на 64-бит, чтобы не обрезать указатели (HWND/WNDPROC)
_SetWindowLongPtr = (user32.SetWindowLongPtrW
                     if hasattr(user32, "SetWindowLongPtrW") else user32.SetWindowLongW)
_SetWindowLongPtr.restype = ctypes.c_void_p
_SetWindowLongPtr.argtypes = [HWND, ctypes.c_int, ctypes.c_void_p]

ENUMPROC = WNDPROC  # для EnumWindows используем BOOL(HWND,LPARAM)
_EnumProc = ctypes.WINFUNCTYPE(BOOL, HWND, LPARAM)
user32.EnumWindows.argtypes = [_EnumProc, LPARAM]

try:
    dwmapi = ctypes.WinDLL("dwmapi")
    _decl(dwmapi.DwmGetWindowAttribute, ctypes.c_long,
          [HWND, DWORD, ctypes.c_void_p, DWORD])
    _decl(dwmapi.DwmSetWindowAttribute, ctypes.c_long,
          [HWND, DWORD, ctypes.c_void_p, DWORD])
    # своё превью свёрнутого контейнера в таскбаре (вместо серой полоски)
    _decl(dwmapi.DwmSetIconicThumbnail, ctypes.c_long, [HWND, wintypes.HBITMAP, DWORD])
    _decl(dwmapi.DwmInvalidateIconicBitmaps, ctypes.c_long, [HWND])
    DWMWA_CLOAKED = 14
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    DWMWA_FORCE_ICONIC_REPRESENTATION = 7
    DWMWA_HAS_ICONIC_BITMAP = 10
    DWMWA_DISALLOW_PEEK = 11
except Exception:
    dwmapi = None


# ---------------------------------------------------------------------------
# Хелперы
# ---------------------------------------------------------------------------
def get_style(h):
    return user32.GetWindowLongW(h, GWL_STYLE) & 0xFFFFFFFF


def set_owner(hwnd, owner_hwnd):
    _SetWindowLongPtr(hwnd, GWLP_HWNDPARENT, ctypes.c_void_p(owner_hwnd or 0))


def get_window_text(h):
    n = user32.GetWindowTextLengthW(h)
    if n <= 0:
        return ""
    b = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(h, b, n + 1)
    return b.value


def get_class_name(h):
    b = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(h, b, 256)
    return b.value


def get_pid(h):
    pid = DWORD()
    user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


def exe_for_hwnd(h):
    pid = get_pid(h)
    if not pid:
        return ""
    hp = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hp:
        return ""
    try:
        size = DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(size)):
            return buf.value
    finally:
        kernel32.CloseHandle(hp)
    return ""


_APPNAME_CACHE = {}


def app_display_name(exe):
    """Человеческое имя программы: «Google Chrome» вместо chrome.exe.

    Берём поле FileDescription из ресурса версии exe — именно его показывает
    Проводник в колонке «Описание». Если ресурса нет (или файл недоступен) —
    откатываемся на имя файла без расширения."""
    if not exe:
        return ""
    key = exe.lower()
    if key in _APPNAME_CACHE:
        return _APPNAME_CACHE[key]
    name = ""
    try:
        size = version.GetFileVersionInfoSizeW(exe, None)
        if size:
            buf = ctypes.create_string_buffer(size)
            if version.GetFileVersionInfoW(exe, 0, size, buf):
                ptr = ctypes.c_void_p()
                ln = UINT()
                # какой язык/кодовую страницу несёт ресурс — узнаём из Translation
                if version.VerQueryValueW(buf, "\\VarFileInfo\\Translation",
                                          ctypes.byref(ptr), ctypes.byref(ln)) and ln.value >= 4:
                    lang, cp = ctypes.cast(
                        ptr, ctypes.POINTER(wintypes.WORD * 2)).contents
                    sub = "\\StringFileInfo\\%04x%04x\\FileDescription" % (lang, cp)
                    if version.VerQueryValueW(buf, sub, ctypes.byref(ptr),
                                              ctypes.byref(ln)) and ln.value:
                        name = ctypes.wstring_at(ptr, ln.value).strip("\x00 ").strip()
    except Exception:
        name = ""
    if not name:
        base = os.path.basename(exe)
        name = os.path.splitext(base)[0] or base
    _APPNAME_CACHE[key] = name
    return name


def group_targets_by_app(targets, min_windows=2, exe_of=None, name_of=None):
    """Сгруппировать окна по ПРОГРАММЕ (по её отображаемому имени, поэтому разные
    сборки одной программы склеиваются). Возвращает [(имя, [hwnd, ...]), ...],
    отсортированное по имени; группы меньше min_windows окон отбрасываются —
    ради одного окна кнопка «выбрать все» не нужна.

    exe_of/name_of вынесены в параметры, чтобы функцию можно было проверить
    без Windows-окон."""
    exe_of = exe_of or exe_for_hwnd
    name_of = name_of or app_display_name
    groups = {}
    for hwnd, _title in targets:
        try:
            name = name_of(exe_of(hwnd))
        except Exception:
            name = ""
        if not name:
            continue
        g = groups.setdefault(name.lower(), [name, []])
        g[1].append(hwnd)
    out = [(nm, hws) for nm, hws in groups.values() if len(hws) >= min_windows]
    out.sort(key=lambda p: p[0].lower())
    return out


def is_cloaked(h):
    if not dwmapi:
        return False
    val = ctypes.c_int(0)
    r = dwmapi.DwmGetWindowAttribute(h, DWMWA_CLOAKED, ctypes.byref(val),
                                     ctypes.sizeof(val))
    return r == 0 and val.value != 0


def get_rect(h):
    r = wintypes.RECT()
    user32.GetWindowRect(h, ctypes.byref(r))
    return r


def frame_insets(h):
    """Невидимые поля окна (тень/борта DWM): GetWindowRect больше реально видимой
    рамки. Возвращаем (left,top,right,bottom) — насколько визуальная рамка ужата
    внутрь оконного прямоугольника. Нужно, чтобы класть окна впритык, как Win+→."""
    if not dwmapi:
        return (0, 0, 0, 0)
    fb = wintypes.RECT()
    res = dwmapi.DwmGetWindowAttribute(h, DWMWA_EXTENDED_FRAME_BOUNDS,
                                       ctypes.byref(fb), ctypes.sizeof(fb))
    if res != 0:
        return (0, 0, 0, 0)
    wr = get_rect(h)
    li = fb.left - wr.left
    ti = fb.top - wr.top
    ri = wr.right - fb.right
    bi = wr.bottom - fb.bottom
    # подстраховка от мусора
    if min(li, ti, ri, bi) < 0 or max(li, ti, ri, bi) > 40:
        return (0, 0, 0, 0)
    return (li, ti, ri, bi)


def virtual_screen():
    g = user32.GetSystemMetrics
    return g(SM_XVIRTUALSCREEN), g(SM_YVIRTUALSCREEN), \
        g(SM_CXVIRTUALSCREEN), g(SM_CYVIRTUALSCREEN)


def work_area():
    r = wintypes.RECT()
    user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(r), 0)
    return r.left, r.top, r.right - r.left, r.bottom - r.top


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", DWORD)]


_decl(user32.GetMonitorInfoW, BOOL, [HANDLE, ctypes.POINTER(MONITORINFO)])


def clamp_to_screen(rect):
    """Сдвинуть сохранённую рамку [l,t,w,h] на ближайший монитор, если она
    оказалась за экраном (окно запомнили на отключённом/втором мониторе).
    Размер не меняем: лишь двигаем так, чтобы окно целиком было в рабочей
    области ближайшего монитора (или насколько влезает)."""
    try:
        l, t, w, h = [int(v) for v in rect]
        rc = wintypes.RECT(l, t, l + w, t + h)
        mon = user32.MonitorFromRect(ctypes.byref(rc), MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not mon or not user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            return rect
        wa = mi.rcWork
        # видимая часть: хотя бы 120x60 точек заголовка должны быть на экране
        vis_w = min(l + w, wa.right) - max(l, wa.left)
        vis_h = min(t + h, wa.bottom) - max(t, wa.top)
        if vis_w >= 120 and vis_h >= 60 and t >= wa.top - 8:
            return rect
        nl = min(max(l, wa.left), max(wa.left, wa.right - w))
        nt = min(max(t, wa.top), max(wa.top, wa.bottom - h))
        return [nl, nt, w, h]
    except Exception:
        return rect


def _layout_rects(kind, n):
    """Раскладка ВИДА `kind` для n окон -> список (x,y,w,h) в долях 0..1.
    Вид фиксирован, поэтому раскладку можно «переразложить» под любое число окон
    (закрыл одно из трёх колонок |_|_|_| -> два встают |__|__|)."""
    if n <= 0:
        return []
    if n == 1:
        return [(0.0, 0.0, 1.0, 1.0)]
    if kind == "rows":
        return [(0.0, i / n, 1.0, 1.0 / n) for i in range(n)]
    if kind == "grid":
        c = int(n ** 0.5)
        if c * c < n:
            c += 1
        rr = (n + c - 1) // c
        return [((i % c) / c, (i // c) / rr, 1.0 / c, 1.0 / rr) for i in range(n)]
    if kind == "master":
        k = n - 1
        return [(0.0, 0.0, 0.6, 1.0)] + [(0.6, i / k, 0.4, 1.0 / k) for i in range(k)]
    # "cols" (по умолчанию): n равных колонок
    return [(i / n, 0.0, 1.0 / n, 1.0) for i in range(n)]


def layouts_for(n):
    """Пресеты раскладки для n окон: список (kind, rects)."""
    if n <= 0:
        return []
    if n == 1:
        return [("cols", _layout_rects("cols", 1))]
    kinds = ["cols", "rows"]
    if n >= 3:
        kinds.append("master")
    if n >= 4:
        kinds.append("grid")
    return [(k, _layout_rects(k, n)) for k in kinds]


def load_icon_file(path, size=256):
    # грузим крупно (256) для чёткости на таскбаре; без LR_SHARED (он кэширует хэндл)
    if path and os.path.exists(path):
        h = user32.LoadImageW(None, path, IMAGE_ICON, size, size, LR_LOADFROMFILE)
        if h:
            return h
    return 0


def hex_rgb(s):
    try:
        s = (s or "").lstrip("#")
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except Exception:
        return None


def mix(hexc, other, f):
    """Смешать hexc -> other на долю f (0..1). Для мягкого «свечения» к фону."""
    a = hex_rgb(hexc) or (255, 255, 255)
    b = hex_rgb(other) or (0, 0, 0)
    return "#%02x%02x%02x" % tuple(
        max(0, min(255, int(a[i] + (b[i] - a[i]) * f))) for i in range(3))


def load_icon():
    return load_icon_file(_ICON) or \
        user32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(IDI_APPLICATION), LPCWSTR))


def load_tray_icon():
    # грузим точно в размер значка трея -> чётко и не мельче соседних
    cx = user32.GetSystemMetrics(49) or 16   # SM_CXSMICON
    cy = user32.GetSystemMetrics(50) or 16   # SM_CYSMICON
    if os.path.exists(_ICON):
        h = user32.LoadImageW(None, _ICON, IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
        if h:
            return h
    return load_icon()


def capture_thumb(hwnd, tw=260, th=150):
    """PPM-превью окна (как в Alt+Tab) или None. Чистый GDI, без Pillow."""
    scr = src = dst = hbsrc = hbdst = None
    o1 = o2 = None
    try:
        if not user32.IsWindow(hwnd) or user32.IsIconic(hwnd):
            return None                       # свёрнутое не снимаем (рискованно/бессмысленно)
        r = get_rect(hwnd)
        w, h = r.right - r.left, r.bottom - r.top
        vx, vy, vw, vh = virtual_screen()
        if w <= 0 or h <= 0 or w > vw + 64 or h > vh + 64:
            return None
        scr = user32.GetDC(0)
        src = gdi32.CreateCompatibleDC(scr)
        dst = gdi32.CreateCompatibleDC(scr)
        hbsrc = gdi32.CreateCompatibleBitmap(scr, w, h)
        hbdst = gdi32.CreateCompatibleBitmap(scr, tw, th)
        if not (scr and src and dst and hbsrc and hbdst):
            return None
        o1 = gdi32.SelectObject(src, hbsrc)
        user32.PrintWindow(hwnd, src, PW_RENDERFULLCONTENT)
        o2 = gdi32.SelectObject(dst, hbdst)
        gdi32.SetStretchBltMode(dst, HALFTONE)
        gdi32.StretchBlt(dst, 0, 0, tw, th, src, 0, 0, w, h, SRCCOPY)
        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = tw
        bi.bmiHeader.biHeight = -th          # top-down
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB
        buf = (ctypes.c_char * (tw * th * 4))()
        if not gdi32.GetDIBits(dst, hbdst, 0, th, buf, ctypes.byref(bi), DIB_RGB_COLORS):
            return None
        raw = bytes(buf)                      # BGRA
        rgb = bytearray(tw * th * 3)
        rgb[0::3] = raw[2::4]
        rgb[1::3] = raw[1::4]
        rgb[2::3] = raw[0::4]
        return b"P6\n%d %d\n255\n" % (tw, th) + bytes(rgb)
    except Exception as ex:
        log("thumb failed hwnd=%s: %r" % (hwnd, ex))
        return None
    finally:
        try:
            if o1:
                gdi32.SelectObject(src, o1)
            if o2:
                gdi32.SelectObject(dst, o2)
            if hbsrc:
                gdi32.DeleteObject(hbsrc)
            if hbdst:
                gdi32.DeleteObject(hbdst)
            if src:
                gdi32.DeleteDC(src)
            if dst:
                gdi32.DeleteDC(dst)
            if scr:
                user32.ReleaseDC(0, scr)
        except Exception:
            pass


def window_state(h):
    """(rect, maximized) окна для запоминания или None, если рамку брать нельзя.
    У свёрнутого окна GetWindowRect = (-32000,-32000,160,28) -> не берём вовсе;
    у развёрнутого на весь экран рамка «максимальная» -> важен флаг, а не она."""
    if not user32.IsWindow(h) or user32.IsIconic(h):
        return None
    r = get_rect(h)
    if r.right - r.left <= 0 or r.bottom - r.top <= 0 or r.left <= -30000:
        return None
    return [r.left, r.top, r.right - r.left, r.bottom - r.top], bool(user32.IsZoomed(h))


def _dib(w, h):
    """32-битный top-down DIB: (hbitmap, указатель на пиксели BGRA)."""
    bi = BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = BI_RGB
    bits = ctypes.c_void_p()
    hb = gdi32.CreateDIBSection(None, ctypes.byref(bi), DIB_RGB_COLORS,
                                ctypes.byref(bits), None, 0)
    return hb, bits.value


def _opaque(bits, w, h):
    # GDI не пишет альфу (остаётся 0), а DWM рисует превью с альфой -> без этого
    # картинка в таскбаре прозрачная, то есть «пустая»
    gdi32.GdiFlush()
    buf = (ctypes.c_ubyte * (w * h * 4)).from_address(bits)
    raw = bytearray(buf)
    raw[3::4] = b"\xff" * (w * h)
    ctypes.memmove(bits, bytes(raw), len(raw))


def snapshot_group(hwnds, area, max_w=640):
    """Снимок рабочего стола контейнера: окна hwnds (снизу вверх по Z) на своих
    местах в области area=(x,y,w,h), уменьшенный до max_w по ширине.
    Возвращает (hbitmap, w, h) или None. Свёрнутые/скрытые окна пропускаются."""
    ax, ay, aw, ah = area
    if aw <= 0 or ah <= 0:
        return None
    k = min(1.0, float(max_w) / aw)
    cw, ch = max(1, int(aw * k)), max(1, int(ah * k))
    scr = user32.GetDC(0)
    dst = gdi32.CreateCompatibleDC(scr)
    src = gdi32.CreateCompatibleDC(scr)
    hb, _bits = _dib(cw, ch)
    if not (scr and dst and src and hb):
        for o, f in ((hb, gdi32.DeleteObject), (dst, gdi32.DeleteDC), (src, gdi32.DeleteDC)):
            if o:
                f(o)
        if scr:
            user32.ReleaseDC(0, scr)
        return None
    o_dst = gdi32.SelectObject(dst, hb)
    got = 0
    try:
        rc = wintypes.RECT(0, 0, cw, ch)
        br = gdi32.CreateSolidBrush(0x1d1b1b)          # COL_BG в BGR
        user32.FillRect(dst, ctypes.byref(rc), br)
        gdi32.DeleteObject(br)
        gdi32.SetStretchBltMode(dst, HALFTONE)
        for h in hwnds:
            if not user32.IsWindow(h) or user32.IsIconic(h) \
                    or not user32.IsWindowVisible(h):
                continue
            r = get_rect(h)
            w, hh = r.right - r.left, r.bottom - r.top
            if w <= 0 or hh <= 0 or w > 16384 or hh > 16384:
                continue
            li, ti, ri, bi = frame_insets(h)            # без невидимых бортов/тени
            vw, vh = w - li - ri, hh - ti - bi
            if vw <= 0 or vh <= 0:
                continue
            tmp = gdi32.CreateCompatibleBitmap(scr, w, hh)
            if not tmp:
                continue
            o_src = gdi32.SelectObject(src, tmp)
            try:
                if user32.PrintWindow(h, src, PW_RENDERFULLCONTENT):
                    gdi32.StretchBlt(dst, int((r.left + li - ax) * k), int((r.top + ti - ay) * k),
                                     max(1, int(vw * k)), max(1, int(vh * k)),
                                     src, li, ti, vw, vh, SRCCOPY)
                    got += 1
            finally:
                gdi32.SelectObject(src, o_src)
                gdi32.DeleteObject(tmp)
    except Exception as ex:
        log("snapshot failed: %r" % ex)
    finally:
        gdi32.SelectObject(dst, o_dst)
        gdi32.DeleteDC(dst)
        gdi32.DeleteDC(src)
        user32.ReleaseDC(0, scr)
    if not got:
        gdi32.DeleteObject(hb)
        return None
    return hb, cw, ch


def iconic_thumbnail(snap, hicon, max_w, max_h):
    """Превью для таскбара в пределах max_w x max_h: снимок окон контейнера,
    а если его нет — значок контейнера на фоне. hbitmap (непрозрачный) или 0."""
    if snap:
        _sb, sw, sh = snap
        k = min(float(max_w) / sw, float(max_h) / sh)
        w, h = max(1, int(sw * k)), max(1, int(sh * k))
    else:
        w, h = max_w, max(1, min(max_h, int(max_w * 9 / 16)))
    hb, bits = _dib(w, h)
    if not hb or not bits:
        if hb:
            gdi32.DeleteObject(hb)
        return 0
    dc = gdi32.CreateCompatibleDC(None)
    o = gdi32.SelectObject(dc, hb)
    try:
        if snap:
            src = gdi32.CreateCompatibleDC(None)
            os_ = gdi32.SelectObject(src, snap[0])
            gdi32.SetStretchBltMode(dc, HALFTONE)
            gdi32.StretchBlt(dc, 0, 0, w, h, src, 0, 0, snap[1], snap[2], SRCCOPY)
            gdi32.SelectObject(src, os_)
            gdi32.DeleteDC(src)
        else:
            rc = wintypes.RECT(0, 0, w, h)
            br = gdi32.CreateSolidBrush(0x1d1b1b)
            user32.FillRect(dc, ctypes.byref(rc), br)
            gdi32.DeleteObject(br)
            if hicon:
                s = max(16, min(w, h) * 2 // 3)
                user32.DrawIconEx(dc, (w - s) // 2, (h - s) // 2, hicon, s, s,
                                  0, None, DI_NORMAL)
    finally:
        gdi32.SelectObject(dc, o)
        gdi32.DeleteDC(dc)
    _opaque(bits, w, h)
    return hb


def recolor_icon(base_hicon, rgb):
    """Перекрасить «синюю» левую панель логотипа в заданный цвет (сохраняя тени/градиент).
    Белые панели и тёмная плитка не трогаются. HICON или 0."""
    if not base_hicon or not rgb:
        return 0
    ii = ICONINFO()
    if not user32.GetIconInfo(base_hicon, ctypes.byref(ii)):
        log("recolor: GetIconInfo failed")
        return 0
    if not ii.hbmColor:
        # моно-иконка без цветного битмапа -> GetDIBits по NULL = краш; пропускаем
        log("recolor: no hbmColor (mono icon)")
        try:
            if ii.hbmMask:
                gdi32.DeleteObject(ii.hbmMask)
        except Exception:
            pass
        return 0
    memdc = dib = mask = 0
    try:
        bm = BITMAP()
        gdi32.GetObjectW(ii.hbmColor, ctypes.sizeof(BITMAP), ctypes.byref(bm))
        w = bm.bmWidth or 32
        h = bm.bmHeight or 32
        scr = user32.GetDC(0)
        memdc = gdi32.CreateCompatibleDC(scr)
        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = w
        bi.bmiHeader.biHeight = -h            # top-down
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB
        bits = ctypes.c_void_p()
        dib = gdi32.CreateDIBSection(memdc, ctypes.byref(bi), DIB_RGB_COLORS,
                                     ctypes.byref(bits), None, 0)
        user32.ReleaseDC(0, scr)
        if not dib or not bits:
            return 0
        # скопировать пиксели базовой иконки (с альфой) в DIB
        gdi32.GetDIBits(memdc, ii.hbmColor, 0, h, bits, ctypes.byref(bi), DIB_RGB_COLORS)
        ptr = ctypes.cast(bits, ctypes.POINTER(ctypes.c_ubyte))
        tr, tg, tb = rgb
        ref = 132.0          # яркость дефолтной синей панели (#4c8bf5)
        changed = 0
        total = w * h
        for p in range(total):
            i = p * 4
            b = ptr[i]
            g = ptr[i + 1]
            r = ptr[i + 2]
            # «синий» пиксель панели: синева доминирует (белые/тёмные не трогаем)
            if b > r * 1.25 and b > g * 1.05 and b > 80:
                f = (0.299 * r + 0.587 * g + 0.114 * b) / ref   # сохранить тень/градиент
                nb = int(tb * f)
                ng = int(tg * f)
                nr = int(tr * f)
                ptr[i] = nb if nb < 255 else 255
                ptr[i + 1] = ng if ng < 255 else 255
                ptr[i + 2] = nr if nr < 255 else 255
                changed += 1
        mask = gdi32.CreateBitmap(w, h, 1, 1, None)
        ii2 = ICONINFO()
        ii2.fIcon = 1
        ii2.hbmMask = mask
        ii2.hbmColor = dib
        res = user32.CreateIconIndirect(ctypes.byref(ii2)) or 0
        log("recolor: w=%d h=%d changed=%d -> hicon=%s" % (w, h, changed, res))
        return res
    except Exception as ex:
        log("recolor icon failed: %r" % ex)
        return 0
    finally:
        try:
            if ii.hbmColor:
                gdi32.DeleteObject(ii.hbmColor)
            if ii.hbmMask:
                gdi32.DeleteObject(ii.hbmMask)
            if dib:
                gdi32.DeleteObject(dib)
            if mask:
                gdi32.DeleteObject(mask)
            if memdc:
                gdi32.DeleteDC(memdc)
        except Exception:
            pass


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "HDContainer"


def autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            v, _t = winreg.QueryValueEx(k, _RUN_NAME)
            return bool(v)
    except OSError:
        return False


def set_autostart(on):
    try:
        exe = _app_exe()
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            if on:
                winreg.SetValueEx(k, _RUN_NAME, 0, winreg.REG_SZ, '"%s"' % exe)
            else:
                try:
                    winreg.DeleteValue(k, _RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception as ex:
        log("autostart failed: %r" % ex)
        return False


# the tray app's _defer (set in TrayApp.__init__): worker threads hand results to tk
_DEFER = [None]


def remember_folder_async(sig, hwnd):
    """Resolve the folder of an Explorer window on a worker thread and store it in sig
    on the tk thread (json dumps of the sigs run there)."""
    defer = _DEFER[0]
    if defer is None:
        path = folder_path_for_hwnd(hwnd)
        if path:
            sig["folder"] = path
        return

    def work():
        path = folder_path_for_hwnd(hwnd)
        if path:
            defer(lambda: sig.setdefault("folder", path))
    threading.Thread(target=work, daemon=True).start()


def folder_path_for_hwnd(hwnd):
    """Путь папки, открытой в окне проводника (через Shell.Application). '' если не вышло."""
    try:
        ps = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
              "$ErrorActionPreference='SilentlyContinue';"
              "$sh=New-Object -ComObject Shell.Application;"
              "foreach($w in $sh.Windows()){"
              "  try{ if([int64]$w.HWND -eq %dL){ $w.Document.Folder.Self.Path; break } }catch{} }"
              % int(hwnd))
        out = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, timeout=12, creationflags=CREATE_NO_WINDOW)
        path = out.stdout.decode("utf-8", "replace").strip()
        return path if path and os.path.isdir(path) else ""
    except Exception as ex:
        log("folder_path failed: %r" % ex)
        return ""


def set_app_id(hwnd, app_id):
    """Уникальный AppUserModelID окну -> Windows НЕ группирует хосты в одну кнопку
    на таскбаре, у каждого контейнера своя кнопка со своей иконкой."""
    try:
        store = ctypes.c_void_p()
        hr = shell32.SHGetPropertyStoreForWindow(
            hwnd, ctypes.byref(IID_IPropertyStore), ctypes.byref(store))
        if hr != 0 or not store:
            return
        try:
            n = (len(app_id) + 1) * 2
            mem = ole32.CoTaskMemAlloc(n)
            if not mem:
                return
            ctypes.memmove(mem, ctypes.create_unicode_buffer(app_id), n)
            pv = PROPVARIANT()
            pv.vt = VT_LPWSTR
            pv.pwszVal = mem
            vtbl = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            set_value = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(PROPERTYKEY),
                ctypes.POINTER(PROPVARIANT))(vtbl[6])
            commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[7])
            set_value(store, ctypes.byref(PKEY_AppUserModel_ID), ctypes.byref(pv))
            commit(store)
            ole32.PropVariantClear(ctypes.byref(pv))     # освободит mem
        finally:
            release = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(
                ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents[2])
            release(store)
    except Exception as ex:
        log("set_app_id failed: %r" % ex)


def run_task(task, command, arguments, unlimited=False):
    """Create (or replace) a one-shot Task Scheduler task for the current user and start it.
    Built from XML: schtasks /Create's defaults don't start a task on battery and stop it
    after 72 hours, which left laptops without the watchdog and without self-updates."""
    from xml.sax.saxutils import escape
    xml = ('<?xml version="1.0" encoding="UTF-16"?>\r\n'
           '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
           '<Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType>'
           '<RunLevel>LeastPrivilege</RunLevel></Principal></Principals>'
           '<Settings><MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>'
           '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>'
           '<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
           '<AllowHardTerminate>true</AllowHardTerminate><StartWhenAvailable>false</StartWhenAvailable>'
           '<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>'
           '<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>'
           '<AllowStartOnDemand>true</AllowStartOnDemand><Enabled>true</Enabled><Hidden>false</Hidden>'
           '<RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun>'
           '<ExecutionTimeLimit>%s</ExecutionTimeLimit><Priority>7</Priority></Settings>'
           '<Actions Context="Author"><Exec><Command>%s</Command><Arguments>%s</Arguments></Exec></Actions>'
           '</Task>' % ("PT0S" if unlimited else "PT2H", escape(command), escape(arguments)))
    path = os.path.join(tempfile.gettempdir(), task + ".xml")
    with open(path, "w", encoding="utf-16") as f:
        f.write(xml)
    try:
        subprocess.run(["schtasks", "/Create", "/XML", path, "/TN", task, "/F"],
                       creationflags=CREATE_NO_WINDOW, timeout=20)
        r = subprocess.run(["schtasks", "/Run", "/TN", task], creationflags=CREATE_NO_WINDOW, timeout=20)
        return r.returncode == 0
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def send_copydata(hwnd, text, kind=1):
    """Передать строку другому экземпляру через WM_COPYDATA."""
    buf = ctypes.create_unicode_buffer(text)
    cds = COPYDATASTRUCT()
    cds.dwData = kind
    cds.cbData = (len(text) + 1) * ctypes.sizeof(wintypes.WCHAR)
    cds.lpData = ctypes.cast(buf, ctypes.c_void_p)
    res = ctypes.c_size_t(0)
    # SMTO_ABORTIFHUNG: a hung main instance must not hang every later launch
    user32.SendMessageTimeoutW(hwnd, WM_COPYDATA, 0, ctypes.addressof(cds),
                               0x0002, 5000, ctypes.byref(res))


# ---------------------------------------------------------------------------
# Модель управляемого (owned) окна
# ---------------------------------------------------------------------------
class Managed:
    __slots__ = ("hwnd", "title", "o_owner", "o_style", "o_exstyle", "o_rect",
                 "sig", "min_detached", "group_hidden", "was_max", "last_rect")

    def __init__(self, hwnd, title):
        self.hwnd = hwnd
        self.title = title
        self.o_owner = 0
        self.o_style = 0
        self.o_exstyle = 0
        self.o_rect = (0, 0, 0, 0)
        self.sig = None
        self.min_detached = False
        self.group_hidden = False
        self.was_max = False          # последнее видимое состояние: «на весь экран»
        self.last_rect = None         # ...и обычная рамка (если не на весь экран)


# ---------------------------------------------------------------------------
# Контейнер
# ---------------------------------------------------------------------------
class Container:
    def __init__(self, name, title=None, apps=None, icon=None, color=None):
        self.name = name
        self.title = title or name
        self.apps = list(apps or [])      # [{"exe","title","cls","rect","max"}]
        self.icon = icon                  # путь к .ico контейнера (или None)
        self.color = color                # "#rrggbb" цветная метка (или None)
        self.layout = None                # вид раскладки (cols/rows/grid/master)
        self.members = {}                 # hwnd -> Managed
        self.active = False
        self.host_hwnd = 0
        self.hicon = 0                    # сгенерированный HICON (кэш)
        self.snap = None                  # (hbitmap, w, h) — снимок окон для превью
        self.snap_t = 0.0
        self.last_fg = 0                  # окно контейнера, где работали последним

    # --- сериализация ---
    def to_dict(self):
        return {"name": self.name, "title": self.title, "apps": self.apps,
                "icon": self.icon, "color": self.color, "layout": self.layout}

    @staticmethod
    def from_dict(d):
        c = Container(d.get("name", "Контейнер"), d.get("title"),
                      d.get("apps"), d.get("icon"), d.get("color"))
        c.layout = d.get("layout")
        return c

    # --- подписи приложений (для переоткрытия + восстановления позиций) ---
    def _find_sig(self, exe, title):
        for s in self.apps:
            if s.get("exe") == exe and s.get("title") == title:
                return s
        return None

    @staticmethod
    def _store_state(sig, hwnd):
        # «развёрнуто на весь экран» запоминаем флагом, а обычную рамку не
        # перетираем максимальной -> после «Восстановить» окно вернётся к своему
        # размеру; у свёрнутого окна ничего не берём (было бы -32000,-32000)
        st = window_state(hwnd)
        if st is None:
            return False
        rect, mx = st
        changed = False
        if (not mx or not sig.get("rect")) and sig.get("rect") != rect:
            sig["rect"] = rect
            changed = True
        if bool(sig.get("max")) != mx:
            sig["max"] = mx
            changed = True
        return changed

    def add_app_sig(self, hwnd):
        exe = exe_for_hwnd(hwnd)
        title = get_window_text(hwnd)
        sig = self._find_sig(exe, title)
        if sig is None:
            sig = {"exe": exe, "title": title, "cls": get_class_name(hwnd)}
            self.apps.append(sig)
        self._store_state(sig, hwnd)
        return sig

    def sync_app_rects(self):
        # держим в подписях актуальные позиции живых окон ("последнее состояние").
        # подпись привязана к окну (m.sig) -> смена заголовка не плодит дубли.
        # True, если что-то поменялось (есть что сохранять)
        changed = False
        for m in list(self.members.values()):
            if not user32.IsWindow(m.hwnd):
                continue
            title = get_window_text(m.hwnd)
            if m.sig is not None:
                if self._store_state(m.sig, m.hwnd):
                    changed = True
                if title and m.sig.get("title") != title:
                    m.sig["title"] = title
                    changed = True
            else:
                m.sig = self.add_app_sig(m.hwnd)
                changed = True
        return changed

    # --- членство ---
    def attach(self, hwnd, host_hwnd, place_rect=None, maximize=False, sig=None):
        if not user32.IsWindow(hwnd) or hwnd in self.members:
            return False
        # разворачиваем только свёрнутое: SW_RESTORE у окна «на весь экран»
        # сбрасывал его в обычный размер — контейнер «забывал» полный экран
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        m = Managed(hwnd, get_window_text(hwnd))
        m.o_owner = user32.GetWindow(hwnd, GW_OWNER) or 0
        m.o_style = get_style(hwnd)
        m.o_exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        r = get_rect(hwnd)
        m.o_rect = (r.left, r.top, r.right - r.left, r.bottom - r.top)
        # сделать owned-окном хоста; toggle видимости форсирует пересчёт таскбара.
        user32.ShowWindow(hwnd, SW_HIDE)
        set_owner(hwnd, host_hwnd)
        zoomed = bool(user32.IsZoomed(hwnd))
        if place_rect and len(place_rect) == 4 and not (maximize and zoomed):
            if zoomed:
                user32.ShowWindow(hwnd, SW_RESTORE)
            l, t, w, hh = clamp_to_screen(place_rect)
            # обычная рамка задаёт и монитор, на котором окно развернётся
            user32.SetWindowPos(hwnd, HWND_TOP, int(l), int(t), int(w), int(hh),
                                SWP_NOACTIVATE | SWP_NOOWNERZORDER)
        user32.ShowWindow(hwnd, SW_MAXIMIZE if maximize else SW_SHOW)
        user32.SetForegroundWindow(hwnd)
        self.members[hwnd] = m
        if sig is not None and any(a is sig for a in self.apps):
            # the saved entry this window was matched with: update it, never add a
            # second one (a relaunched window usually has another title)
            if not sig.get("exe"):
                sig["exe"] = exe_for_hwnd(hwnd)
            sig["title"] = m.title
            self._store_state(sig, hwnd)
            m.sig = sig
        else:
            m.sig = self.add_app_sig(hwnd)
        cls = get_class_name(hwnd)
        if cls in FOLDER_CLASSES and not m.sig.get("folder"):
            remember_folder_async(m.sig, hwnd)  # запомнить путь папки для переоткрытия
        log("ATTACH '%s' <- hwnd=%s cls=%r '%s'" % (
            self.name, hwnd, cls, m.title[:40]))
        return True

    def detach(self, hwnd):
        m = self.members.pop(hwnd, None)
        if m:
            self._restore(m)

    def detach_all(self):
        for m in list(self.members.values()):
            self._restore(m)
        self.members.clear()

    def _restore(self, m):
        h = m.hwnd
        if not user32.IsWindow(h):
            return
        try:
            set_owner(h, m.o_owner)                # вернуть исходного владельца
            # СБРОСИТЬ КЭШ владения: без этого система может ещё считать окно
            # принадлежащим хосту, и DestroyWindow(host) уничтожит его вместе с
            # хостом (окна приложения «пропадают», процесс жив) — это и был баг.
            user32.SetWindowPos(h, None, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER |
                                SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_FRAMECHANGED)
            if m.group_hidden:
                # это окно МЫ прятали при сворачивании группы -> обязательно вернуть
                user32.ShowWindow(h, SW_SHOWNA)
                m.group_hidden = False
            elif user32.IsWindowVisible(h) and not user32.IsIconic(h):
                # окно, спрятанное приложением в трей (Telegram и т.п.), НЕ трогаем —
                # иначе остаётся «призрачная» кнопка таскбара без видимого окна
                user32.ShowWindow(h, SW_HIDE)
                user32.ShowWindow(h, SW_SHOWNA)    # обновить таскбар, без кражи фокуса
        except Exception as ex:
            log("restore failed hwnd=%s: %r" % (h, ex))

    def prune(self):
        gone = [h for h in self.members if not user32.IsWindow(h)]
        for h in gone:
            self.members.pop(h, None)
        return bool(gone)


# ---------------------------------------------------------------------------
# Трей-приложение
# ---------------------------------------------------------------------------
HOST_CLASS = "WCInvisibleHost"


class TrayApp:
    def __init__(self, launch_name=None, torrent_files=()):
        self.my_pid = os.getpid()
        self.containers = []          # list[Container]
        self.current = None           # Container | None
        self.pending = []             # отложенный подхват после запуска приложения
        self._reassert = []           # повторная установка позиции только что добавленных окон
        self._menu_actions = {}
        self._native_q = []           # действия из нативных колбэков (см. _defer)
        _DEFER[0] = self._defer
        self.settings = load_settings()
        # hotkey exclusions used to belong to screenshots only (<= 1.13.0): carry them over once
        if "hotkey_exclude" not in self.settings and self.settings.get("screenshot", {}).get("exclude"):
            self.settings["hotkey_exclude"] = sorted({x.lower() for x in self.settings["screenshot"]["exclude"]})
        self._apply_hotkey_exclude()
        global LANG
        LANG = self.settings.get("lang") or detect_lang()
        self.hinst = kernel32.GetModuleHandleW(None)
        self.hicon = load_icon()
        self.tray_hicon = load_tray_icon()
        self._host_class_atom = 0
        enable_dark_menus()           # тёмное контекстное меню в стиле приложения

        # скрытый tk-root: единственный насос сообщений + источник диалогов.
        # Заголовок = IPC-маяк: по нему другой экземпляр нас находит (FindWindow).
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(IPC_TITLE)
        self.root.report_callback_exception = self._tk_exc
        install_edit_keys(self.root)
        self.root.update_idletasks()
        self.msg_hwnd = user32.GetAncestor(self.root.winfo_id(), GA_ROOT)
        self._init_wake()
        self._init_safe_image_del()

        # держим ссылки на колбэки, иначе GC их убьёт -> краш
        self._tray_wndproc = WNDPROC(self._on_message)
        self._host_wndproc = WNDPROC(self._host_proc)
        self._enum_cb = _EnumProc(self._enum_collect)
        self._enum_acc = []

        # подменяем wndproc нашего же окна, чтобы ловить сообщения трея
        self._old_proc = _SetWindowLongPtr(
            self.msg_hwnd, GWLP_WNDPROC,
            ctypes.cast(self._tray_wndproc, ctypes.c_void_p))
        self._old_proc = ctypes.cast(self._old_proc, ctypes.c_void_p)

        self._run_recovery()
        self._load_containers()
        self._add_tray()

        # голосовой ввод: горячая клавиша регистрируется на нашем же окне сообщений
        self.voice = None
        if voice is not None:
            try:
                self.voice = voice.VoiceController(self, lambda: LANG, log, _local_dir())
            except Exception:
                log("voice init failed:\n" + traceback.format_exc())
        else:
            log("voice import failed:\n" + globals().get("_VOICE_IMPORT_ERR", ""))

        # torrents: the session itself starts lazily, only when there is something to download
        self.torrents = None
        self._balloon_click = None
        if torrents is not None:
            try:
                self.torrents = torrents.TorrentController(self, lambda: LANG, log, _local_dir())
            except Exception:
                log("torrents init failed:\n" + traceback.format_exc())
        else:
            log("torrents import failed:\n" + globals().get("_TORRENTS_IMPORT_ERR", ""))
        for _p in torrent_files:
            self.root.after(600, lambda p=_p: self._open_torrent(p))

        # desktop boxes: windows inside the desktop icon layer, created on the boxes' own timer
        self.boxes = None
        if boxes is not None:
            try:
                self.boxes = boxes.BoxManager(self, lambda: LANG, log, _DIR)
            except Exception:
                log("boxes init failed:\n" + traceback.format_exc())
        else:
            log("boxes import failed:\n" + globals().get("_BOXES_IMPORT_ERR", ""))

        # screenshots: own keyboard hook (Ctrl+Shift+A); history in %LOCALAPPDATA%\HDContainer\screenshots
        self.screenshot = None
        if screenshot is not None:
            try:
                self.screenshot = screenshot.ScreenshotController(self, lambda: LANG, log, _local_dir())
            except Exception:
                log("screenshot init failed:\n" + traceback.format_exc())
        else:
            log("screenshot import failed:\n" + globals().get("_SCREENSHOT_IMPORT_ERR", ""))

        # recorder: own keyboard hook (Ctrl+Shift+D); WAVs in %LOCALAPPDATA%\HDContainer\recordings
        self.recorder = None
        if recorder is not None:
            try:
                self.recorder = recorder.RecorderController(self, lambda: LANG, log, _local_dir())
            except Exception:
                log("recorder init failed:\n" + traceback.format_exc())
        else:
            log("recorder import failed:\n" + globals().get("_RECORDER_IMPORT_ERR", ""))

        # internet radio: no thread, no timer until a station plays
        self.radio = None
        if radio is not None:
            try:
                self.radio = radio.RadioController(self, lambda: LANG, log)
            except Exception:
                log("radio init failed:\n" + traceback.format_exc())
        else:
            log("radio import failed:\n" + globals().get("_RADIO_IMPORT_ERR", ""))

        # screen recording: own keyboard hook (Ctrl+Shift+B); temp files in %LOCALAPPDATA%\HDContainer\screenrec
        self.screenrec = None
        if screenrec is not None:
            try:
                self.screenrec = screenrec.ScreenRecController(self, lambda: LANG, log, _local_dir())
            except Exception:
                log("screenrec init failed:\n" + traceback.format_exc())
        else:
            log("screenrec import failed:\n" + globals().get("_SCREENREC_IMPORT_ERR", ""))

        # key scripts: own keyboard hook, installed only while a script is active
        self.macros = None
        if macros is not None:
            try:
                self.macros = macros.MacroController(self, lambda: LANG, log)
            except Exception:
                log("macros init failed:\n" + traceback.format_exc())
        else:
            log("macros import failed:\n" + globals().get("_MACROS_IMPORT_ERR", ""))

        # LAN link: discovery + server threads run only while enabled in Settings -> Devices
        self.lan = None
        if lan_ui is not None:
            try:
                self.lan = lan_ui.LanController(self, lambda: LANG, log, _DIR, _local_dir(), VERSION)
            except Exception:
                log("lan init failed:\n" + traceback.format_exc())
        else:
            log("lan import failed:\n" + globals().get("_LAN_IMPORT_ERR", ""))

        # авто-восстановление контейнеров после краха: контейнеры, чьи окна выжили,
        # активируем заново — _activate пере-адаптирует выжившие окна (по сигнатуре)
        # и перезапустит только то, что не выжило. Никаких ручных действий.
        for _nm in getattr(self, "_recover_pending", []):
            _c = next((x for x in self.containers if x.name == _nm), None)
            if _c and not _c.active:
                self.root.after(1000, lambda c=_c: self._activate(c))

        # сторож: вернёт окна в норму, если нас резко убьют (без перезапуска)
        self.root.after(1500, lambda: threading.Thread(
            target=self._launch_watchdog, daemon=True).start())
        # пункт «Конвертировать в» в меню Проводника: ключи реестра HKCU; после
        # обновления в другую папку или смены языка перезаписываются
        self.root.after(6000, self._apply_convert_menu)
        # подчистить разовую задачу обновления, если осталась после установки
        # (задача не может удалить сама себя, пока выполняется её действие)
        self.root.after(3000, lambda: threading.Thread(
            target=self._cleanup_update_task, daemon=True).start())

        # внешний WM_CLOSE (напр. при обновлении) -> штатное завершение,
        # которое снимает владение со всех окон (а не убивает их)
        self.root.protocol("WM_DELETE_WINDOW", self._quit)
        self._watching = self._polling = False
        self._containers_wake()
        self.on_wake(self._drain_native, reentrant=True)

        # запуск по ярлыку: --launch "<имя>" -> поднять этот контейнер
        if launch_name:
            self.root.after(400, lambda: self._activate_by_name(launch_name))

        # автообновление: первая проверка через 2.5с, затем периодически
        self.root.after(2500, self._update_tick)

    # ===================================================================
    #  Оконные процедуры
    # ===================================================================
    def _on_message(self, hwnd, msg, wparam, lparam):
        # screens / work area changed: the boxes re-read them (a flag only, no tk here)
        if msg in (0x007E, 0x001A, 0x02E0) and getattr(self, "boxes", None) is not None:
            self.boxes.screens_dirty = True     # WM_DISPLAYCHANGE, WM_SETTINGCHANGE, WM_DPICHANGED
        if msg == WM_TRAY:
            low = lparam & 0xFFFF
            if low in (WM_LBUTTONUP, WM_RBUTTONUP, WM_CONTEXTMENU):
                self._defer(self._show_menu)
            elif low == NIN_BALLOONUSERCLICK and self._balloon_click:
                self._defer(self._balloon_click)
            return 0
        if msg == WM_TASKBARCREATED:
            self._defer(self._add_tray)
            if getattr(self, "boxes", None) is not None:
                self._defer(self.boxes.on_explorer_restart)      # Explorer restarted: boxes died with it
            return 0
        if msg == WM_HOTKEY and self.voice is not None:
            try:
                self.voice.on_hotkey(wparam)
            except Exception as ex:
                log("voice hotkey failed: %r" % ex)
            return 0
        if msg == WM_ENDSESSION and wparam and getattr(self, "torrents", None) is not None:
            # Windows shuts down / restarts and kills the process right after this:
            # save torrent progress now (end_session doesn't touch tk), then default handling
            try:
                self.torrents.end_session()
            except Exception as ex:
                log("torrents end_session failed: %r" % ex)
        if msg == WM_ENDSESSION and wparam:
            try:
                self._release_all_at_session_end()
            except Exception as ex:
                log("release at session end failed: %r" % ex)
        if msg == WM_ENDSESSION and wparam and getattr(self, "boxes", None) is not None:
            try:
                self.boxes.save()
            except Exception as ex:
                log("boxes save at session end failed: %r" % ex)
        if msg == WM_COPYDATA:
            try:
                cds = COPYDATASTRUCT.from_address(int(lparam))
                # читаем ровно cbData байт: wstring_at без длины искал NUL за
                # пределами буфера чужого процесса (любое окно может нам прислать)
                n = min(int(cds.cbData), 4096) // 2
                name = ctypes.wstring_at(cds.lpData, n).split("\0", 1)[0] \
                    if cds.lpData and n > 0 else ""
                if name and cds.dwData == COPYDATA_TORRENT:
                    self._defer(lambda p=name: self._open_torrent(p))
                elif name and cds.dwData == COPYDATA_LAN:
                    self._defer(lambda t=name: self.lan is not None and self.lan.command(t))
                elif name:
                    self._defer(lambda n=name: self._activate_by_name(n))
            except Exception as ex:
                log("copydata failed: %r" % ex)
            return 1
        return user32.CallWindowProcW(self._old_proc, hwnd, msg, wparam, lparam)

    # ⚠️ Оконные процедуры (_on_message, _host_proc) — нативные колбэки внутри
    # mainloop. Любой вызов tkinter оттуда (даже root.after) портит сохранённое
    # tkinter-ом состояние потока, и на следующем Tcl-колбэке интерпретатор
    # падает: «Fatal Python error: PyEval_RestoreThread … thread state is NULL».
    # Поэтому из колбэков только кладём действие в список, а выполняем его здесь,
    # в обычном таймере tk.
    def _defer(self, fn):
        self._native_q.append(fn)
        self.kick()

    def post(self, fn):
        """Run fn on the tk thread soon; callable from any thread."""
        self._native_q.append(fn)
        self.kick()

    # ---- waking the tk thread without polling ----
    # Worker threads, hook callbacks and window procedures must never call tkinter, so
    # they used to leave work in queues that tk timers polled every 20-50 ms: about 235
    # wakeups a second at idle, most of the program's idle CPU. Now they post WM_CLOSE to
    # a hidden Toplevel: Tk turns it into its WM_DELETE_WINDOW protocol call on the tk
    # thread (the same path an external close of the root takes), and that call runs the
    # registered drains. PostMessage is safe from any thread and never blocks.
    def _init_wake(self):
        self._wake_fns = []               # [(fn, reentrant)]
        self._wake_busy = set()
        self._wake_flag = False
        self._wake_missed = False
        w = tk.Toplevel(self.root)
        w.withdraw()
        w.title("HDContainer wake")
        w.update_idletasks()
        self._wake_win = w
        self._wake_hwnd = int(w.wm_frame(), 16)
        w.protocol("WM_DELETE_WINDOW", self._on_wake)
        if voice_sys is not None:
            voice_sys.WAKE[0] = self.kick

    def _init_safe_image_del(self):
        """Tk images freed by the garbage collector on a worker thread are deleted on
        the tk thread. A collection can run in any thread; there the image __del__ sent
        "image delete" to Tcl, which waits for the tk thread. Hang of 2026-12-04 on
        hdk-note: the tk thread was in Thread.start() waiting for a new thread, and that
        thread ran a collection in its bootstrap -> PIL ImageTk.PhotoImage.__del__ ->
        both waited forever (UI frozen, dictation dead). Off the tk thread the __del__
        now only appends to a deque and posts the wake message (no locks, no Tcl)."""
        from collections import deque
        tk_tid = threading.get_ident()
        pending = deque()

        def drain():
            while pending:
                interp, name = pending.popleft()
                try:
                    interp.call("image", "delete", name)
                except Exception:
                    pass

        def defer(interp, name):
            pending.append((interp, name))
            try:
                self.kick()
            except Exception:
                pass

        tk_del = tk.Image.__del__

        def image_del(img):
            if threading.get_ident() == tk_tid:
                return tk_del(img)
            name = getattr(img, "name", None)
            if name:
                img.name = None
                defer(img.tk, name)
        tk.Image.__del__ = image_del

        if HAVE_PIL:
            pil_del = ImageTk.PhotoImage.__del__

            def pil_image_del(img):
                if threading.get_ident() == tk_tid:
                    return pil_del(img)
                try:
                    photo = img._PhotoImage__photo
                    name = photo.name
                except AttributeError:
                    return
                if name:
                    photo.name = None
                    defer(photo.tk, name)
            ImageTk.PhotoImage.__del__ = pil_image_del
        self.on_wake(drain, reentrant=True)

    def kick(self, force=False):
        hwnd = getattr(self, "_wake_hwnd", 0)
        if hwnd and (force or not self._wake_flag):
            self._wake_flag = True
            if not user32.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                self._wake_flag = False

    def on_wake(self, fn, reentrant=False):
        """fn runs on the tk thread after every kick() (it drains its own queue, so it
        must be cheap when there is nothing to do). A non-reentrant fn is not called
        again while it is still running (a modal dialog opened from it pumps events)."""
        self._wake_fns.append((fn, reentrant))
        self.kick()

    def _on_wake(self):
        self._wake_flag = False
        for fn, reentrant in list(self._wake_fns):
            if not reentrant:
                if fn in self._wake_busy:
                    self._wake_missed = True
                    continue
                self._wake_busy.add(fn)
            try:
                fn()
            except Exception:
                log("wake handler failed:\n" + traceback.format_exc())
            finally:
                if not reentrant:
                    self._wake_busy.discard(fn)
        if self._wake_missed and not self._wake_busy:
            self._wake_missed = False
            self.kick()

    def _drain_native(self):
        # reentrant: an item that opens a modal dialog runs a nested event loop, and the
        # queue keeps draining inside it (tray clicks, WM_COPYDATA, recovery)
        while self._native_q:
            fn = self._native_q.pop(0)
            try:
                fn()
            except Exception:
                log("deferred call failed:\n" + traceback.format_exc())

    def _activate_by_name(self, name):
        c = next((x for x in self.containers if x.name == name), None)
        if c and c.active:
            # the shortcut promises to raise the container: restore it and its windows
            self._set_current(c)
            host = c.host_hwnd
            if host and user32.IsIconic(host):
                user32.ShowWindow(host, SW_RESTORE)
            self._show_group(c)
            target = c.last_fg if c.last_fg in c.members else 0
            if not target or not user32.IsWindowVisible(target):
                target = next((h for h, _t in self._enum_windows() if h in c.members), 0)
            if target:
                if user32.IsIconic(target):
                    user32.ShowWindow(target, SW_RESTORE)
                user32.SetForegroundWindow(target)
        elif c:
            self._activate(c)
        else:
            log("activate_by_name: no container %r" % name)

    def _host_proc(self, hwnd, msg, wparam, lparam):
        # пункт «Редактировать контейнер» из меню окна (ПКМ по кнопке в таскбаре)
        if msg == WM_SYSCOMMAND and (wparam & 0xFFF0) == IDM_EDIT:
            for c in self.containers:
                if c.host_hwnd == hwnd:
                    self._defer(lambda c=c: self._edit_container(c))
                    break
            return 0
        # хост активирован (клик по кнопке в таскбаре, Alt+Tab, разворот): фокус
        # сразу отдаём настоящему окну контейнера. Иначе активным остаётся
        # невидимый хост — клавиатура «в никуда», а таскбар путается в том,
        # открыт контейнер или свёрнут, и вместо переключения показывает превью
        # (флаг «ещё свёрнут» не проверяем: при развороте из таскбара активация
        # приходит, пока хост свёрнут; _bring_up сам проверит IsIconic позже)
        if msg == WM_ACTIVATE and (wparam & 0xFFFF) != WA_INACTIVE:
            c = next((x for x in self.containers if x.host_hwnd == hwnd), None)
            if c:
                self._defer(lambda c=c: self._bring_up(c))
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        # таскбар просит превью: отдаём снимок окон контейнера (без tkinter —
        # только GDI/DWM, это можно прямо в оконной процедуре)
        if msg == WM_DWMSENDICONICTHUMBNAIL and dwmapi:
            c = next((x for x in self.containers if x.host_hwnd == hwnd), None)
            try:
                hb = iconic_thumbnail(c.snap if c else None,
                                      self._container_icon(c) if c else self.hicon,
                                      (lparam >> 16) & 0xFFFF or 200, lparam & 0xFFFF or 120)
                if hb:
                    dwmapi.DwmSetIconicThumbnail(hwnd, hb, 0)
                    gdi32.DeleteObject(hb)
            except Exception as ex:
                log("iconic thumbnail failed: %r" % ex)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _tk_exc(self, exc, val, tb):
        log("TK EXC:\n" + "".join(traceback.format_exception(exc, val, tb)))

    # ===================================================================
    #  Трей
    # ===================================================================
    def _nid(self, flags):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.msg_hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self.tray_hicon
        nid.szTip = self._tip()
        return nid

    def _tip(self):
        return APP_NAME

    def _add_tray(self):
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(
            self._nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)))

    def _update_tray(self):
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(
            self._nid(NIF_TIP)))

    def _del_tray(self):
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(
            self._nid(NIF_MESSAGE)))

    def _notify(self, title, text, on_click=None, kind="done"):
        """Short message for the user: on the dictation indicator above the clock
        (kind "done" or "error"); without voice input — a tray notification.
        on_click runs if the user clicks it."""
        if self.voice is not None:
            try:
                self.voice.notify(kind, title, text, on_click)
                return
            except Exception:
                log("overlay notify failed:\n" + traceback.format_exc())
        nid = self._nid(NIF_INFO)
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        self._balloon_click = on_click
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _open_torrent(self, path):
        # WM_COPYDATA can come from any window: accept only an existing .torrent file
        if not (path.lower().endswith(".torrent") and os.path.isfile(path)):
            log("open torrent: ignored %r" % path)
            return
        if self.torrents is None:
            self._info("HDContainer", T("tor_unavailable"))
            return
        self.torrents.add_file(path)

    # ===================================================================
    #  Меню
    # ===================================================================
    def _make_check(self, parent, checked, command, accent=None, bg=None):
        """Аккуратный чекбокс в стиле приложения (рисуем на canvas)."""
        accent = accent or COL_ACCENT
        bg = bg or COL_SURFACE
        cv = tk.Canvas(parent, width=20, height=20, bg=bg,
                       highlightthickness=0, bd=0, cursor="hand2")
        st = {"v": bool(checked)}

        def draw():
            cv.delete("all")
            if st["v"]:
                cv.create_rectangle(3, 3, 17, 17, fill=accent, outline=accent)
                cv.create_line(6, 10, 9, 13, fill="white", width=2)
                cv.create_line(9, 13, 14, 6, fill="white", width=2)
            else:
                cv.create_rectangle(3, 3, 17, 17, fill="", outline=COL_TEXT_DIM, width=1)

        def click(_e):
            st["v"] = not st["v"]
            draw()
            if command:
                command(st["v"])
        draw()
        cv.bind("<Button-1>", click)
        return cv, st, draw

    def _show_menu(self):
        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        self._popup_hist_open = False          # every fresh menu starts with History folded
        self._popup_at(pt.x, pt.y)

    def _popup_at(self, px, py):
        # кастомное минималистичное меню в стиле приложения: нативное меню не умеет
        # в одной строке и чекбокс (вкл/выкл), и клик по имени (открыть редактор)
        old = getattr(self, "_popup", None)
        if old:
            try:
                old.destroy()
            except Exception:
                pass
        win = tk.Toplevel(self.root)
        self._popup = win
        self._popup_pos = (px, py)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=COL_BORDER)            # тонкая рамка по периметру
        frame = tk.Frame(win, bg=COL_SURFACE)
        frame.pack(padx=1, pady=1, fill="both", expand=True)

        def close():
            try:
                win.destroy()
            except Exception:
                pass
            if getattr(self, "_popup", None) is win:
                self._popup = None

        def act(fn):
            close()
            self.root.after(1, fn)

        W = 220                       # 1.17.1: narrower (user: «Всё меню нужно сделать уже»; was 268)

        def sep():
            tk.Frame(frame, bg=COL_BORDER, height=1).pack(fill="x", padx=12, pady=4)

        # 1. states: containers, key scripts, downloads (each under its own caption)
        if self.containers:
            self._popup_caption(frame, T("tray_containers"))
            for c in self.containers:
                self._popup_container_row(frame, c, W, close)
        items = self.macros.tray_items() if self.macros is not None else []
        if items:                       # no caption since 1.17.1 (user: «подпись ... убрать»)
            for it in items:
                self._popup_macro_row(frame, it, W)
        if self.torrents is not None and self.torrents.has_items():
            self._popup_caption(frame, T("tray_downloads"))
            self.torrents.build_popup(frame, W, close)
        if self.containers or items or (self.torrents is not None and self.torrents.has_items()):
            sep()
        # 2. capture tools: one row of tiles (a running recording shows its time in red)
        tools = []

        def rec_time(text):
            return text.split("·")[-1].strip() if "·" in text else text
        if self.screenshot is not None:
            # a pause lets the menu vanish from the screen before it is captured
            tools.append(((ICON_SHOT, "shot"), T("tray_shot"), False,
                          lambda: act(lambda: self.root.after(300, self.screenshot.shoot))))
        if self.screenrec is not None:
            on = self.screenrec.recording
            tools.append(((ICON_STOP if on else ICON_VIDEO, "video"),
                          rec_time(self.screenrec.menu_text()) if on else T("tray_video"), on,
                          lambda: act(lambda: self.root.after(300, self.screenrec.toggle))))
        if self.recorder is not None:
            on = self.recorder.recording
            tools.append(((ICON_STOP if on else ICON_REC, "rec"),
                          rec_time(self.recorder.menu_text()) if on else T("tray_rec"), on,
                          lambda: act(self.recorder.toggle)))
        dev_open = False
        if self.lan is not None:
            # linked devices unfold under the tiles (like History); with none linked or the
            # link off the tile opens Settings -> Devices
            has_dev = self.lan.has_tray_rows()
            dev_open = has_dev and bool(getattr(self, "_popup_dev_open", False))

            def devices(has_dev=has_dev, opened=dev_open):
                if not has_dev:
                    act(lambda: self._open_settings("lan"))
                    return
                self._popup_dev_open = not opened
                self.root.after(1, self._repopup)
            tools.append(((ICON_DEVICES, "devices"), lan_ui.L("tab"), False, devices, dev_open))
        if self.radio is not None:
            # the fifth tile (user 2026-12-04: «иконку радио пятой засунуть в ряд других иконок»):
            # click = on / off, right click = the radio window; while it plays the controls unfold below
            r_on = self.radio.state() is not None
            tools.append(((radio.ICON_MUSIC, "radio"), radio.R("tab"), False, self.radio.tray_toggle, r_on,
                          lambda: act(self.radio.open_window)))
        if tools:
            self._popup_tools_row(frame, W, tools)
            if dev_open:
                self.lan.build_popup(frame, W, close)
            if self.radio is not None:
                self.radio.build_popup(frame, W, {"sf": COL_SURFACE, "hv": COL_HOVER, "ac": COL_ACCENT,
                                                  "tx": COL_TEXT, "dim": COL_TEXT_DIM, "err": COL_DANGER},
                                       FONT, FONT_SM, ICON_FONT, close=act)
            sep()
        # 3. create
        self._popup_action_row(frame, ICON_ADD, T("create_container"), W,
                               lambda: act(self._create_container))
        if self.boxes is not None:
            self._popup_action_row(frame, ICON_BOX, boxes.B("new_box"), W,
                                   lambda: act(self.boxes.new_box_dialog))
        # 4. history: one row, unfolds in place
        hist = []
        if self.voice is not None:
            hist.append((T("tray_hist_voice"), self.voice.open_history))
        if self.screenshot is not None:
            hist.append((T("tray_hist_shots"), self.screenshot.open_history))
        if self.torrents is not None:
            hist.append((T("tray_hist_dl"), self.torrents.open_history))
        if hist:
            opened = bool(getattr(self, "_popup_hist_open", False))

            def fold():
                self._popup_hist_open = not opened
                self.root.after(1, self._repopup)
            self._popup_action_row(frame, ICON_HISTORY, T("tray_history"), W, fold,
                                   trail=chr(0xE70E) if opened else chr(0xE70D))
            if opened:
                for label, fn in hist:
                    self._popup_action_row(frame, "", label, W, lambda fn=fn: act(fn), indent=30)
        sep()
        # 5. footer: Settings on the left, Quit as a power glyph on the right
        self._popup_footer(frame, W, lambda: act(self._open_settings), lambda: act(self._quit))

        win.update_idletasks()
        w = frame.winfo_reqwidth() + 2
        h = frame.winfo_reqheight() + 2
        sx, sy, sw, sh = virtual_screen()
        x = max(sx, min(px, sx + sw - w - 4))
        y = py - h if py > sy + sh - h - 48 else py        # выше курсора у нижней грани
        y = max(sy, min(y, sy + sh - h - 4))
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        user32.SetForegroundWindow(self.msg_hwnd)
        win.lift()
        win.focus_force()
        # связываем закрытие по потере фокуса с задержкой: у overrideredirect-окна
        # фокус «устаканивается» не сразу, иначе меню схлопнулось бы мгновенно
        win.after(250, lambda: win.winfo_exists() and win.bind("<FocusOut>",
                                                               lambda e: close()))
        win.bind("<Escape>", lambda e: close())

    def _popup_container_row(self, parent, c, width, close):
        row = tk.Frame(parent, bg=COL_SURFACE, height=32, width=width)
        row.pack(fill="x")
        row.pack_propagate(False)
        accent = c.color or COL_ACCENT

        def on_toggle(want, c=c):
            self.root.after(1, lambda: self._popup_toggle(c, want))
        chk, st, draw = self._make_check(row, c.active, on_toggle, accent=accent)
        chk.pack(side="left", padx=(14, 10))
        cnt = ("  (%d)" % len(c.members)) if c.active else ""
        name = tk.Label(row, text=c.name + cnt, bg=COL_SURFACE,
                        fg=(COL_TEXT if c.active else COL_TEXT_DIM),
                        font=FONT, cursor="hand2", anchor="w")
        name.pack(side="left", fill="x", expand=True, padx=(0, 14))

        def open_editor(_e=None, c=c):
            close()
            self.root.after(1, lambda: self._edit_container(c))
        name.bind("<Button-1>", open_editor)

        def enter(_e):
            row.configure(bg=COL_HOVER)
            name.configure(bg=COL_HOVER)
            chk.configure(bg=COL_HOVER)
        def leave(_e):
            row.configure(bg=COL_SURFACE)
            name.configure(bg=COL_SURFACE)
            chk.configure(bg=COL_SURFACE)
        for wdg in (row, name):
            wdg.bind("<Enter>", enter)
            wdg.bind("<Leave>", leave)

    def _popup_caption(self, parent, text):
        tk.Label(parent, text=text.upper(), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=("Segoe UI Semibold", 8),
                 anchor="w").pack(fill="x", padx=16, pady=(8, 2))

    def _draw_switch(self, cv, on):
        """iOS-like switch on a 34x18 canvas."""
        cv.delete("all")
        fill = COL_ACCENT if on else "#4a4b50"
        r = 8
        cv.create_oval(1, 1, 1 + 2 * r, 1 + 2 * r, fill=fill, outline=fill)
        cv.create_oval(33 - 2 * r, 1, 33, 1 + 2 * r, fill=fill, outline=fill)
        cv.create_rectangle(1 + r, 1, 33 - r, 1 + 2 * r, fill=fill, outline=fill)
        x = 33 - r if on else 1 + r
        cv.create_oval(x - 6, 3, x + 6, 15, fill="white" if on else "#c9ccd1", outline="")

    def _popup_macro_row(self, parent, item, width):
        """Key script in the tray menu: a click anywhere on the row switches it, the menu stays open."""
        sid, name, on, runnable = item
        st = {"on": bool(on)}
        row = tk.Frame(parent, bg=COL_SURFACE, height=32, width=width, cursor="hand2")
        row.pack(fill="x")
        row.pack_propagate(False)
        cv = tk.Canvas(row, width=34, height=18, bg=COL_SURFACE, highlightthickness=0, bd=0, cursor="hand2")
        cv.pack(side="right", padx=(8, 14))
        lbl = tk.Label(row, text=name, bg=COL_SURFACE, font=FONT, anchor="w", cursor="hand2")
        lbl.pack(side="left", fill="x", expand=True, padx=(16, 0))

        def paint():
            self._draw_switch(cv, st["on"])
            lbl.configure(fg=COL_TEXT if (st["on"] and runnable) else COL_TEXT_DIM)

        def toggle(_e=None):
            st["on"] = not st["on"]
            paint()
            self.macros.set_enabled(sid, st["on"])
        paint()
        widgets = (row, cv, lbl)
        for w in widgets:
            w.bind("<Button-1>", toggle)
            w.bind("<Enter>", lambda _e: [x.configure(bg=COL_HOVER) for x in widgets])
            w.bind("<Leave>", lambda _e: [x.configure(bg=COL_SURFACE) for x in widgets])

    def _popup_tools_row(self, parent, width, tools):
        """Equal icon tiles side by side (no captions since 1.17.1: the name, or the time of
        a running recording, is the tooltip). ((font glyph, drawn icon), name, recording, cmd
        [, selected]); the drawn icons of tray_icons (1.17.1) are used when Pillow is there:
        a recording shows its icon in red, an unfolded list in the accent colour."""
        row = tk.Frame(parent, bg=COL_SURFACE, width=width)
        row.pack(fill="x", padx=8, pady=(4, 2))
        px = max(16, int(round(self.root.winfo_fpixels("15p"))))
        for i, tool in enumerate(tools):
            (glyph, drawn), label, on, cmd = tool[:4]
            sel = len(tool) > 4 and tool[4]
            rcmd = tool[5] if len(tool) > 5 else None
            color = COL_DANGER if on else (COL_ACCENT if sel else COL_TEXT_DIM)
            row.columnconfigure(i, weight=1, uniform="tools")
            tile = tk.Frame(row, bg=COL_SURFACE, cursor="hand2")
            tile.grid(row=0, column=i, sticky="nsew", padx=2)
            img = None
            if tray_icons is not None:
                try:
                    img = tray_icons.photo(self.root, drawn, px, color)
                except Exception as ex:
                    log("tray icon %s failed: %r" % (drawn, ex))
            if img is not None:
                g = tk.Label(tile, image=img, bg=COL_SURFACE, cursor="hand2")
            else:
                g = tk.Label(tile, text=glyph, bg=COL_SURFACE, fg=color, font=(ICON_FONT, 15), cursor="hand2")
            g.pack(pady=10)
            if lan_ui is not None:
                lan_ui.Tooltip(g, label, lan_ui.colors())
            parts = (tile, g)

            def paint(c, parts=parts):
                for w in parts:
                    w.configure(bg=c)
            for w in parts:                        # add="+": the tooltip binds these too
                w.bind("<Enter>", lambda _e, p=paint: p(COL_HOVER), add="+")
                w.bind("<Leave>", lambda _e, p=paint: p(COL_SURFACE), add="+")
                w.bind("<Button-1>", lambda _e, c=cmd: c(), add="+")
                if rcmd is not None:
                    w.bind("<Button-3>", lambda _e, c=rcmd: c(), add="+")

    def _popup_footer(self, parent, width, on_settings, on_quit):
        row = tk.Frame(parent, bg=COL_SURFACE, height=34, width=width)
        row.pack(fill="x")
        row.pack_propagate(False)
        q = tk.Label(row, text=ICON_POWER, bg=COL_SURFACE, fg=COL_TEXT_DIM, font=(ICON_FONT, 11),
                     cursor="hand2", padx=14)
        q.pack(side="right", fill="y")
        left = tk.Frame(row, bg=COL_SURFACE, cursor="hand2")
        left.pack(side="left", fill="both", expand=True)
        g = tk.Label(left, text=ICON_SETTINGS, bg=COL_SURFACE, fg=COL_TEXT_DIM, font=(ICON_FONT, 11), width=2,
                     cursor="hand2")
        g.pack(side="left", padx=(14, 8))
        t = tk.Label(left, text=T("settings"), bg=COL_SURFACE, fg=COL_TEXT, font=FONT, anchor="w", cursor="hand2")
        t.pack(side="left", fill="x", expand=True)
        for group, cmd in (((left, g, t), on_settings), ((q,), on_quit)):
            def paint(c, group=group):
                for w in group:
                    w.configure(bg=c)
            for w in group:
                w.bind("<Enter>", lambda _e, p=paint: p(COL_HOVER))
                w.bind("<Leave>", lambda _e, p=paint: p(COL_SURFACE))
                w.bind("<Button-1>", lambda _e, c=cmd: c())
        q.bind("<Enter>", lambda _e: (q.configure(bg=COL_HOVER, fg=COL_DANGER)))
        q.bind("<Leave>", lambda _e: (q.configure(bg=COL_SURFACE, fg=COL_TEXT_DIM)))

    def _popup_action_row(self, parent, glyph, text, width, command, indent=0, trail=""):
        row = tk.Frame(parent, bg=COL_SURFACE, height=32, width=width)
        row.pack(fill="x")
        row.pack_propagate(False)
        g = tk.Label(row, text=glyph, bg=COL_SURFACE, fg=COL_TEXT_DIM,
                     font=(ICON_FONT, 11), width=2, cursor="hand2")
        g.pack(side="left", padx=(14 + indent, 8))
        widgets = [row, g]
        if trail:
            tr = tk.Label(row, text=trail, bg=COL_SURFACE, fg=COL_TEXT_DIM, font=(ICON_FONT, 8), cursor="hand2")
            tr.pack(side="right", padx=(0, 16))
            widgets.append(tr)
        t = tk.Label(row, text=text, bg=COL_SURFACE, fg=COL_TEXT_DIM if indent else COL_TEXT, font=FONT,
                     anchor="w", cursor="hand2")
        t.pack(side="left", fill="x", expand=True, padx=(0, 14))
        widgets.append(t)

        def enter(_e):
            for w in widgets:
                w.configure(bg=COL_HOVER)
        def leave(_e):
            for w in widgets:
                w.configure(bg=COL_SURFACE)
        for w in widgets:
            w.bind("<Enter>", enter)
            w.bind("<Leave>", leave)
            w.bind("<Button-1>", lambda e: command())

    def _repopup(self):
        """Redraw the open tray menu at the same spot (its content changed)."""
        if getattr(self, "_popup", None) and getattr(self, "_popup_pos", None):
            self._popup_at(*self._popup_pos)

    def _popup_toggle(self, c, want_active):
        if want_active and not c.active:
            self._activate(c)
        elif not want_active and c.active:
            self._deactivate(c)
        # перерисовать меню на том же месте (обновить счётчик/состояние)
        if getattr(self, "_popup_pos", None):
            self._popup_at(*self._popup_pos)

    # ===================================================================
    #  Невидимый полноэкранный хост
    # ===================================================================
    def _ensure_class(self):
        if self._host_class_atom:
            return
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._host_wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = self.hinst
        wc.hIcon = self.hicon
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = HOST_CLASS
        wc.hIconSm = self.hicon
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        self._host_class_atom = atom or 1

    def _container_icon(self, c):
        # свой аватар используем КАК ЕСТЬ (без перекраски). Цвет-метка
        # перекрашивает только ДЕФОЛТНОЕ лого (его синюю панель).
        if not c.hicon:
            if c.icon and os.path.exists(c.icon):
                c.hicon = load_icon_file(c.icon) or 0     # свой аватар — как есть
            else:
                col = hex_rgb(c.color) if c.color else None
                if col:
                    c.hicon = recolor_icon(self.hicon, col) or 0
                # иначе c.hicon=0 -> общий дефолт
        return c.hicon or self.hicon

    def _apply_host_icon(self, c):
        if c.active and c.host_hwnd:
            ic = self._container_icon(c)
            user32.SendMessageW(c.host_hwnd, WM_SETICON, ICON_SMALL, ic)
            user32.SendMessageW(c.host_hwnd, WM_SETICON, ICON_BIG, ic)

    def _create_host(self, title, hicon=0, app_id=""):
        self._ensure_class()
        # КЛЮЧЕВОЕ для Win+D: Show Desktop (фаза 1) сворачивает только окна со стилем
        # WS_MINIMIZEBOX. Без него хост лишь «накрывается» рабочим столом, IsIconic
        # остаётся False, и наш каскад скрытия членов не срабатывает (док. Raymond
        # Chen, актуально и для Win11). Поэтому хост — НАСТОЯЩЕЕ сворачиваемое окно,
        # а невидимость даём слоем с alpha=0 (WS_EX_LAYERED), а не пустым регионом.
        ex = WS_EX_APPWINDOW | WS_EX_LAYERED
        style = WS_POPUP | WS_MINIMIZEBOX | WS_SYSMENU
        hwnd = user32.CreateWindowExW(
            ex, HOST_CLASS, title, style,
            0, 0, 1, 1, None, None, self.hinst, None)
        if not hwnd:
            log("CreateWindowExW host FAILED err=%s" % ctypes.get_last_error())
            return 0
        # alpha=0 -> полностью прозрачно, но это «настоящее» окно с кнопкой в
        # таскбаре и кандидат на сворачивание по Win+D / клику по кнопке
        user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        # сбросить кэш стилей, чтобы WS_MINIMIZEBOX точно учёлся
        user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER
                            | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        if app_id:
            set_app_id(hwnd, app_id)       # отдельная кнопка в таскбаре до показа
        # Превью в таскбаре. Сам хост — прозрачное окно 1x1, и свёрнутым DWM
        # рисовал его серой полоской 160px без содержимого (или не рисовал вовсе).
        # Просим DWM брать НАШУ картинку (WM_DWMSENDICONICTHUMBNAIL), а «подглядывание»
        # (Aero Peek) отключаем — показывать там всё равно нечего.
        if dwmapi:
            on = ctypes.c_int(1)
            for attr in (DWMWA_FORCE_ICONIC_REPRESENTATION, DWMWA_HAS_ICONIC_BITMAP,
                         DWMWA_DISALLOW_PEEK):
                try:
                    dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on),
                                                 ctypes.sizeof(on))
                except Exception as ex:
                    log("dwm attr %d failed: %r" % (attr, ex))
        ic = hicon or self.hicon
        if ic:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, ic)
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, ic)
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        # пункт «Редактировать контейнер» в меню окна -> доступен по ПКМ
        # (на Win11 — Shift+ПКМ) по кнопке контейнера в таскбаре
        try:
            sm = user32.GetSystemMenu(hwnd, False)
            if sm:
                user32.AppendMenuW(sm, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(sm, MF_STRING, IDM_EDIT, T("edit_container"))
        except Exception as ex:
            log("system menu add failed: %r" % ex)
        log("HOST created hwnd=%s '%s'" % (hwnd, title))
        return hwnd

    # ===================================================================
    #  Перечисление окон-кандидатов
    # ===================================================================
    def _enum_collect(self, hwnd, _l):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            if hwnd == self.msg_hwnd or get_pid(hwnd) == self.my_pid:
                return True
            if get_style(hwnd) & WS_CHILD:
                return True
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
                return True
            if get_class_name(hwnd) in SHELL_CLASSES:    # рабочий стол/таскбар и пр.
                return True
            title = get_window_text(hwnd)
            if not title.strip() or is_cloaked(hwnd):
                return True
            self._enum_acc.append((hwnd, title))
        except Exception:
            pass
        return True

    def _enum_windows(self):
        self._enum_acc = []
        user32.EnumWindows(self._enum_cb, 0)
        return list(self._enum_acc)

    def _all_member_hwnds(self):
        s = set()
        for c in self.containers:
            s.update(c.members.keys())
        return s

    def _pick_targets(self):
        busy = self._all_member_hwnds()
        res = [(h, t) for h, t in self._enum_windows() if h not in busy]
        res.sort(key=lambda x: x[1].lower())
        return res

    # ===================================================================
    #  Переоткрытие приложений при активации
    # ===================================================================
    def _find_match(self, sig, used):
        exe = (sig.get("exe") or "").lower()
        base = os.path.basename(exe)
        want_title = (sig.get("title") or "").lower()
        busy = self._all_member_hwnds() | set(used)
        # explorer.exe держит много окон (папки/рабочий стол) -> требуем совпадение
        # заголовка, иначе схватим не ту папку
        strict = base in ("explorer.exe",)
        best = None
        for hwnd, title in self._enum_windows():
            if hwnd in busy:
                continue
            ex = os.path.basename(exe_for_hwnd(hwnd).lower())
            if base and ex != base:
                continue
            if want_title and want_title[:24] in title.lower():
                return hwnd
            if best is None and not strict and base:
                best = hwnd
        return best

    def _launch(self, sig):
        folder = sig.get("folder")
        if folder and os.path.isdir(folder):
            try:
                subprocess.Popen(["explorer.exe", folder], close_fds=True)
                log("LAUNCH folder %s" % folder)
            except Exception as ex:
                log("launch folder failed %r: %r" % (folder, ex))
            return
        exe = sig.get("exe")
        if not exe or not os.path.exists(exe):
            log("launch skip (no exe): %r" % exe)
            return
        try:
            subprocess.Popen([exe], close_fds=True)
            log("LAUNCH %s" % exe)
        except Exception as ex:
            log("launch failed %r: %r" % (exe, ex))

    # ===================================================================
    #  Действия меню
    # ===================================================================
    def _set_current(self, c):
        self.current = c
        self._update_tray()

    def _toggle_active(self, c):
        if c.active:
            self._deactivate(c)
        else:
            self._activate(c)

    def _free_icon(self, c):
        # сгенерированный/загруженный HICON контейнера освобождаем (раньше каждая
        # смена цвета/аватара теряла иконку 256px навсегда в долгоживущем процессе).
        # Звать ПОСЛЕ того, как хост получил новую иконку (WM_SETICON)
        old = c.hicon
        c.hicon = 0
        if old and old != self.hicon:
            try:
                user32.DestroyIcon(old)
            except Exception:
                pass

    def _reset_look(self, c):
        c.icon = None
        c.color = None
        old = c.hicon
        c.hicon = 0
        self._apply_host_icon(c)
        if old and old != self.hicon:
            user32.DestroyIcon(old)
        self._save()
        self._update_tray()

    def _arrange(self, c, rects):
        # rects — нормализованные (x,y,w,h) в долях 0..1 из выбранного пресета.
        # Кладём окна ВПРИТЫК (как Win+← / Win+→): без зазора и с поправкой на
        # невидимые борта DWM, иначе между окнами и у краёв остаются щели.
        members = [h for h in c.members if user32.IsWindow(h) and not user32.IsIconic(h)]
        if not members or not rects:
            return
        x, y, w, h = work_area()
        placed = []
        for hwnd, (nx, ny, nw, nh) in zip(members, rects):
            # целевая ВИДИМАЯ рамка
            vx = x + int(round(nx * w))
            vy = y + int(round(ny * h))
            vw = max(160, int(round((nx + nw) * w)) - int(round(nx * w)))
            vh = max(120, int(round((ny + nh) * h)) - int(round(ny * h)))
            user32.ShowWindow(hwnd, SW_RESTORE)
            li, ti, ri, bi = frame_insets(hwnd)   # расширяем на невидимые поля
            user32.SetWindowPos(hwnd, HWND_TOP, vx - li, vy - ti,
                                vw + li + ri, vh + ti + bi,
                                SWP_NOACTIVATE | SWP_NOOWNERZORDER)
            placed.append(hwnd)
        # поднять разложенную группу над только что отвязанными/прочими окнами,
        # иначе визуально «ничего не поменялось» (старое окно перекрывает раскладку)
        for hwnd in placed:
            user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                                | SWP_NOOWNERZORDER)
        fg = user32.GetForegroundWindow()
        if placed and (not fg or fg == c.host_hwnd or fg in c.members):
            user32.SetForegroundWindow(placed[0])

    def _reflow(self, c):
        # переразложить ВИДИМЫЕ окна под запомненный вид раскладки c.layout —
        # вызывается при закрытии окна, чтобы оставшиеся заняли всё место
        if not getattr(c, "layout", None) or not c.active:
            return
        members = [h for h in c.members
                   if user32.IsWindow(h) and not user32.IsIconic(h)]
        if members:
            self._arrange(c, _layout_rects(c.layout, len(members)))

    def _toggle_autostart(self):
        set_autostart(not autostart_enabled())

    def _apply_convert_menu(self):
        if convert is None:
            return
        try:
            convert.LANG_GET = lambda: LANG
            exe = _app_exe()
            if self.settings.get("convert_menu", True):
                if not convert.menu_registered(exe):
                    convert.register_menu(exe)
                    log("convert menu registered for %s" % exe)
            elif convert.menu_present():
                convert.unregister_menu()
                log("convert menu unregistered")
        except Exception as ex:
            log("convert menu failed: %r" % ex)

    # ------- автообновление -------
    def _update_tick(self):
        # периодическая проверка релизов (раз в 3 часа), пока включено в настройках
        self.root.after(3 * 60 * 60 * 1000, self._update_tick)
        try:
            if self.settings.get("autoupdate", True):
                self._check_update_bg(False)
        except Exception:
            log("update tick failed:\n" + traceback.format_exc())

    def _check_update_bg(self, verbose):
        def worker():
            tag, url, sha = fetch_latest_release()
            newer = (tag and url and is_release_version(tag)
                     and version_tuple(tag) > version_tuple(VERSION))
            # a modal dialog: its own tk call, not inside the drain of other work
            if newer and (verbose or self.settings.get("skip_update") != tag):
                upd = (tag, url, sha, verbose)
            elif verbose:
                upd = ("__uptodate__", None, None, True)
            else:
                return
            self.post(lambda: self.root.after(0, lambda: self._handle_pending_update(upd)))
        threading.Thread(target=worker, daemon=True).start()

    def _update_busy(self):
        return getattr(self, "_update_dialog_open", False) or getattr(self, "_updating", False)

    def _handle_pending_update(self, upd):
        import webbrowser
        tag, url, sha, verbose = upd
        if self._update_busy():
            return                  # a dialog or a download for an update is already there
        if not verbose:
            # a background check never takes the focus from a fullscreen game or video:
            # the topmost dialog would minimise it. Ask again a minute later.
            fs = False
            try:
                fs = screenshot is not None and screenshot.foreground_fullscreen()
            except Exception:
                pass
            if fs:
                self.root.after(60 * 1000, lambda: self._handle_pending_update(upd))
                return
        self._update_dialog_open = True
        try:
            if tag == "__uptodate__":
                self._info(T("update_title"), T("up_to_date"))
                return
            yes = self._ask_yesno(T("update_title"), T("update_available", tag))
        finally:
            self._update_dialog_open = False
        if not yes:
            if not verbose:
                # «Нет» = пропустить ЭТУ версию, а не спрашивать каждые 3 часа
                self._set_setting("skip_update", tag, user=True)
            return
        if is_installed_copy():
            self._do_update(url, sha)
        else:
            # портативная копия: тихая установка поставила бы вторую копию
            # в Programs и не тронула бы этот exe — открываем страницу релиза
            try:
                webbrowser.open(GITHUB_URL + "/releases/latest")
            except Exception:
                pass

    def _do_update(self, url, sha=None):
        # окно прогресса + загрузка в фоне (UI не зависает) + ретраи на флоду сети.
        # Скачанное сверяем с SHA-256 из API релиза: без этого любой подменённый
        # файл (прокси с «доверенным» корневым сертификатом, ошибка сервера,
        # обрыв на границе блока) запускался бы тихо с /VERYSILENT.
        self._updating = True
        win = self._dialog(T("update_title"), 440, 184)
        status = tk.Label(win, text=T("updating"), bg=COL_SURFACE, fg=COL_TEXT,
                          font=FONT, justify="left", wraplength=400)
        status.pack(anchor="w", padx=20, pady=(24, 14))
        track = tk.Canvas(win, height=10, bg=COL_BG, highlightthickness=0, bd=0)
        track.pack(fill="x", padx=20)
        bar = track.create_rectangle(0, 0, 0, 10, fill=COL_ACCENT, outline="")
        pct = tk.Label(win, text="", bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM)
        pct.pack(anchor="e", padx=20, pady=(6, 0))
        st = {"done": False, "marquee": False}

        def set_bar(frac):
            if not win.winfo_exists():
                return
            w = max(1, track.winfo_width())
            frac = max(0.0, min(1.0, frac))
            track.coords(bar, 0, 0, int(w * frac), 10)
            pct.configure(text="%d%%" % int(frac * 100))

        def start_marquee():                    # once, however many download retries
            if not st["marquee"]:
                st["marquee"] = True
                marquee(0.0)

        def marquee(pos):                       # неизвестен размер -> бегущая полоса
            if st["done"] or not win.winfo_exists():
                return
            w = max(1, track.winfo_width())
            seg, x = 0.32, (pos % 1.3) - 0.32
            track.coords(bar, int(w * max(0.0, x)), 0,
                         int(w * min(1.0, x + seg)), 10)
            win.after(40, lambda: marquee(pos + 0.035))

        def fail():
            import webbrowser
            st["done"] = True
            self._updating = False
            try:
                win.destroy()
            except Exception:
                pass
            try:                                # запасной путь — страница релизов
                webbrowser.open(GITHUB_URL + "/releases/latest")
            except Exception:
                pass
            self._info(T("update_title"), T("update_fail_manual"))

        def succeed(dst):
            st["done"] = True
            try:
                set_bar(1.0)
                status.configure(text=T("installing"))
            except Exception:
                pass
            if self._launch_updater(dst):
                self.root.after(700, self._quit)
            else:
                self._updating = False
                try:
                    win.destroy()
                except Exception:
                    pass
                self._update_fallback()

        def worker():
            import hashlib
            import ssl
            import urllib.request
            # UI трогаем ТОЛЬКО через _defer (очередь, которую будит kick):
            # root.after из чужого потока — та же ошибка, что и в нативных колбэках
            if not sha:
                log("do_update: release has no sha256 digest -> manual")
                self._defer(fail)
                return
            fd, dst = tempfile.mkstemp(prefix="HDContainer-Setup-", suffix=".exe")
            os.close(fd)
            err = None
            for attempt in range(3):
                try:
                    ctx = ssl.create_default_context()
                    req = urllib.request.Request(
                        url, headers={"User-Agent": "HDContainer-Updater/%s" % VERSION})
                    h = hashlib.sha256()
                    with urllib.request.urlopen(req, timeout=90, context=ctx) as r:
                        total = int(r.getheader("Content-Length") or 0)
                        if total <= 0:
                            self._defer(start_marquee)
                        got, shown = 0, -1
                        with open(dst, "wb") as f:
                            while True:
                                chunk = r.read(65536)
                                if not chunk:
                                    break
                                f.write(chunk)
                                h.update(chunk)
                                got += len(chunk)
                                if total > 0 and got * 100 // total != shown:
                                    shown = got * 100 // total
                                    self._defer(lambda fr=got / total: set_bar(fr))
                    with open(dst, "rb") as f:
                        head = f.read(2)
                    if os.path.getsize(dst) < 1000000 or head != b"MZ":
                        raise IOError("bad download (size=%d)" % os.path.getsize(dst))
                    if h.hexdigest() != sha:
                        raise IOError("sha256 mismatch: got %s want %s" % (h.hexdigest(), sha))
                    self._defer(lambda: succeed(dst))
                    return
                except Exception as ex:
                    err = ex
                    log("do_update attempt %d failed: %r" % (attempt + 1, ex))
                    time.sleep(2)
            log("do_update gave up: %r" % err)
            try:
                os.remove(dst)
            except Exception:
                pass
            self._defer(fail)

        threading.Thread(target=worker, daemon=True).start()

    def _update_fallback(self):
        import webbrowser
        try:
            webbrowser.open(GITHUB_URL + "/releases/latest")
        except Exception:
            pass
        self._info(T("update_title"), T("update_fail_manual"))

    def _launch_updater(self, dst):
        # ПОЧЕМУ так: onefile-сборка держит процесс в Job-объекте с kill-on-close,
        # поэтому дочерний установщик умирает ВМЕСТЕ с приложением и установка не
        # запускается (CREATE_BREAKAWAY_FROM_JOB запрещён). Ставим через Планировщик
        # — задача выполняется ВНЕ нашего job и переживает выход приложения.
        #
        # ПОЛНОСТЬЮ НЕВИДИМО: действие задачи = wscript.exe <vbs> (у wscript нет окна
        # консоли -> никакого мелькающего cmd), а сам Setup vbs запускает скрыто
        # (sh.Run ..., 0). Проверено: установка проходит, окон не появляется. Путь к
        # Setup с пробелами безопасен — внутри vbs обрамляем его Chr(34). Setup сам
        # тихо закрывает старую копию (--quit + taskkill) и по завершении стартует
        # новую версию (postinstall [Run]).
        vbs = os.path.join(tempfile.gettempdir(), "hdc_update.vbs")
        task = "HDContainer_SelfUpdate"
        logf = os.path.join(_DIR, "update_setup.log")
        script = (
            'Set sh = CreateObject("WScript.Shell")\r\n'
            'WScript.Sleep 2500\r\n'                    # дать приложению выйти и дочиститься
            'sh.Run Chr(34) & "%s" & Chr(34) & '
            '" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG=" & '
            'Chr(34) & "%s" & Chr(34), 0, True\r\n'     # 0 = скрытое окно, True = ждать
            'sh.Run "schtasks /Delete /TN %s /F", 0, True\r\n'
            'On Error Resume Next\r\n'
            'CreateObject("Scripting.FileSystemObject").DeleteFile "%s"\r\n'
            'CreateObject("Scripting.FileSystemObject").DeleteFile WScript.ScriptFullName\r\n'
            % (dst, logf, task, dst)
        )
        try:
            with open(vbs, "w", encoding="utf-16") as f:   # wscript читает UTF-16 (BOM)
                f.write(script)
        except Exception as ex:
            log("update vbs write failed: %r" % ex)
            return False
        try:
            if run_task(task, "wscript.exe", '"%s"' % vbs):
                return True
            log("updater task did not start")
        except Exception as ex:
            log("schtasks updater failed: %r" % ex)
        # No direct wscript fallback: a child of this process dies with it (kill-on-close
        # job, see above), so the app would quit with nothing installed. False = the
        # caller opens the release page for a manual update instead.
        try:
            os.remove(vbs)
        except Exception:
            pass
        return False

    def _cleanup_update_task(self):
        # после обновления свежезапущенная копия убирает разовую задачу обновления
        try:
            subprocess.run(["schtasks", "/Delete", "/TN", "HDContainer_SelfUpdate",
                            "/F"], creationflags=CREATE_NO_WINDOW, timeout=10)
        except Exception:
            pass

    def _activate(self, c):
        if c.active:
            self._set_current(c)
            return
        app_id = "HDContainer." + "".join(
            ch if ch.isalnum() else "_" for ch in c.name)[:96]
        host = self._create_host(c.title or c.name, self._container_icon(c), app_id)
        if not host:
            return
        c.host_hwnd = host
        c.active = True
        self._containers_wake()
        self._set_current(c)
        used = set()
        for sig in list(c.apps):
            hw = self._find_match(sig, used)
            if hw and c.attach(hw, host, sig.get("rect"), sig.get("max"), sig=sig):
                used.add(hw)
                self._queue_reassert(hw, sig)
            else:
                self._launch(sig)
                # дольше ждём «тяжёлые»/поздно стартующие приложения (~30с)
                self.pending.append({"c": c, "sig": sig, "left": 42})
        self._save()
        self._update_tray()

    def _disown_owned_by(self, host):
        """Снять владение со ВСЕХ окон, ещё принадлежащих host, и вернуть скрытым
        видимость. Страховка перед DestroyWindow: иначе система уничтожит эти
        окна вместе с хостом (окна приложений «исчезают», процесс остаётся жив)."""
        if not host:
            return []
        owned = self._owned_by(host)
        for h in owned:
            try:
                set_owner(h, 0)
                user32.SetWindowPos(h, None, 0, 0, 0, 0,
                                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER |
                                    SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_FRAMECHANGED)
                if not user32.IsWindowVisible(h):
                    user32.ShowWindow(h, SW_SHOWNA)
            except Exception:
                pass
        return owned

    def _owned_by(self, host):
        # ТОЛЬКО чужие (других процессов) окна, ещё принадлежащие host — это и есть
        # окна приложений пользователя, которые нельзя уничтожать. Свои окна
        # (служебное «Default IME» и т.п.) система авто-переназначает на host и
        # держать из-за них хост живым нельзя — иначе в таскбаре висит «призрак».
        owned = []

        def _cb(hwnd, _l):
            try:
                if user32.GetWindow(hwnd, GW_OWNER) == host \
                        and get_pid(hwnd) != self.my_pid:
                    owned.append(hwnd)
            except Exception:
                pass
            return True
        try:
            user32.EnumWindows(_EnumProc(_cb), 0)
        except Exception as ex:
            log("owned-by enum failed: %r" % ex)
        return owned

    def _safe_destroy_host(self, host):
        # уничтожаем хост ТОЛЬКО когда им НИЧЕГО не владеет. Сначала пытаемся снять
        # владение; если что-то осталось — НЕ уничтожаем (прячем хост и «утекаем»
        # невидимым окном), лучше так, чем уничтожить окно пользователя.
        if not host:
            return
        left = self._disown_owned_by(host)
        if left:
            log("safe_destroy: force-disowned %d window(s) from host %s"
                % (len(left), host))
        stuck = self._owned_by(host)
        if stuck:
            # реально не смогли отвязать чужое окно пользователя (напр. UIPI/админ):
            # хост не уничтожаем, но УБИРАЕМ его кнопку из таскбара, чтобы не было
            # «призрака» — снимаем WS_EX_APPWINDOW и ставим WS_EX_TOOLWINDOW.
            log("safe_destroy: host %s still owns %d foreign win %r -> detab+hide"
                % (host, len(stuck), [get_class_name(h) for h in stuck]))
            try:
                ex = user32.GetWindowLongW(host, GWL_EXSTYLE) & 0xFFFFFFFF
                user32.SetWindowLongW(host, GWL_EXSTYLE,
                                      (ex & ~WS_EX_APPWINDOW) | WS_EX_TOOLWINDOW)
                user32.ShowWindow(host, SW_HIDE)
                user32.SetWindowPos(host, None, 0, 0, 0, 0,
                                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER |
                                    SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_FRAMECHANGED)
            except Exception:
                pass
            return
        try:
            # СНАЧАЛА прячем (шелл убирает кнопку таскбара), ПОТОМ уничтожаем
            user32.ShowWindow(host, SW_HIDE)
            user32.DestroyWindow(host)
        except Exception:
            pass

    def _deactivate(self, c):
        c.sync_app_rects()           # запомнить размеры окон ДО отвязки
        self._drop_snap(c)
        c.detach_all()
        self._safe_destroy_host(c.host_hwnd)
        c.host_hwnd = 0
        c.active = False
        self.pending = [p for p in self.pending if p["c"] is not c]
        self._save()
        self._update_tray()

    def _import_icon(self, c, src):
        # «аватар» контейнера: ЛЮБАЯ картинка -> квадратная .ico. Неквадратное
        # обрезаем по центру, прозрачность сохраняем. Готовый .ico -> копируем как есть.
        safe = "".join(ch if ch.isalnum() else "_" for ch in c.name)[:40] or "icon"
        dst = os.path.join(_ICONDIR, safe + ".ico")
        try:
            os.makedirs(_ICONDIR, exist_ok=True)
            if HAVE_PIL:
                im = Image.open(src).convert("RGBA")
                w, h = im.size
                m = min(w, h)                         # центр-кроп до квадрата
                im = im.crop(((w - m) // 2, (h - m) // 2,
                              (w - m) // 2 + m, (h - m) // 2 + m))
                im = im.resize((256, 256), Image.LANCZOS)
                im.save(dst, format="ICO",
                        sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                               (64, 64), (128, 128), (256, 256)])
                c.icon = dst
            elif src.lower().endswith(".ico"):
                with open(src, "rb") as s, open(dst, "wb") as o:
                    o.write(s.read())
                c.icon = dst
            else:
                c.icon = src
        except Exception as ex:
            log("import icon failed: %r" % ex)
            c.icon = src if src.lower().endswith(".ico") else c.icon

    def _avatar_photo(self, src, size):
        # квадратное превью картинки на фоне редактора (для окна-редактора)
        if not (HAVE_PIL and src and os.path.exists(src)):
            return None
        try:
            im = Image.open(src).convert("RGBA")
            w, h = im.size
            m = min(w, h)
            im = im.crop(((w - m) // 2, (h - m) // 2,
                          (w - m) // 2 + m, (h - m) // 2 + m)).resize(
                (size, size), Image.LANCZOS)
            bg = Image.new("RGBA", (size, size), hex_rgb(COL_BG) + (255,))
            bg.alpha_composite(im)
            return ImageTk.PhotoImage(bg)
        except Exception as ex:
            log("avatar preview failed: %r" % ex)
            return None

    def _swatch_photo(self, dot=None, sel=False, none=False, plus=False, size=30):
        # чёткая (сглаженная) иконка-кружок цвета; выделение — тонкое серое кольцо
        if not HAVE_PIL:
            return None
        S = 4
        n = size * S
        dim = hex_rgb(COL_TEXT_DIM)
        im = Image.new("RGBA", (n, n), hex_rgb(COL_SURFACE) + (255,))
        d = ImageDraw.Draw(im)
        c = n / 2.0
        r = n * 0.30
        if none:
            d.ellipse([c - r, c - r, c + r, c + r], outline=dim, width=S)
            o = r * 0.66
            d.line([c - o, c + o, c + o, c - o], fill=dim, width=S)
        elif plus:
            d.ellipse([c - r, c - r, c + r, c + r], outline=dim, width=S)
            a = r * 0.52
            w = int(S * 1.5)
            d.line([c - a, c, c + a, c], fill=dim, width=w)
            d.line([c, c - a, c, c + a], fill=dim, width=w)
        elif dot:
            d.ellipse([c - r, c - r, c + r, c + r], fill=hex_rgb(dot))
        if sel:
            rr = n * 0.42
            d.ellipse([c - rr, c - rr, c + rr, c + rr], outline=dim, width=int(S * 0.9))
        return ImageTk.PhotoImage(im.resize((size, size), Image.LANCZOS))

    def _close_badge_photo(self, size):
        # значок «удалить» (× в тёмном кружке) поверх аватара при наведении
        if not HAVE_PIL:
            return None
        S = 4
        n = size * S
        im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.ellipse([0, 0, n - 1, n - 1], fill=(20, 20, 22, 230),
                  outline=(230, 230, 230, 255), width=S)
        a = n * 0.28
        c = n / 2.0
        w = int(S * 1.3)
        d.line([c - a, c - a, c + a, c + a], fill=(235, 235, 235, 255), width=w)
        d.line([c - a, c + a, c + a, c - a], fill=(235, 235, 235, 255), width=w)
        return ImageTk.PhotoImage(im.resize((size, size), Image.LANCZOS))

    def _make_recolored_ico(self, color, dst):
        # дефолтное лого, перекрашенное в цвет метки -> .ico (тот же приём, что и
        # для иконки в таскбаре: красим синюю панель, сохраняя тени/градиент)
        if not (HAVE_PIL and os.path.exists(_ICON)):
            return None
        rgb = hex_rgb(color)
        if not rgb:
            return None
        try:
            tr, tg, tb = rgb
            ref = 132.0
            im = Image.open(_ICON).convert("RGBA").resize((256, 256), Image.LANCZOS)
            px = im.load()
            for y in range(im.height):
                for x in range(im.width):
                    r, g, b, a = px[x, y]
                    if b > r * 1.25 and b > g * 1.05 and b > 80:
                        f = (0.299 * r + 0.587 * g + 0.114 * b) / ref
                        px[x, y] = (min(255, int(tr * f)), min(255, int(tg * f)),
                                    min(255, int(tb * f)), a)
            im.save(dst, format="ICO",
                    sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                           (64, 64), (128, 128), (256, 256)])
            return dst
        except Exception as ex:
            log("recolor ico failed: %r" % ex)
            return None

    def _container_icon_file(self, c):
        # .ico, совпадающая с иконкой контейнера: свой аватар -> как есть;
        # только цвет -> перекрашенное дефолтное лого; иначе -> общее лого
        if c.icon and os.path.exists(c.icon):
            return c.icon
        if c.color:
            try:
                os.makedirs(_ICONDIR, exist_ok=True)
                safe = "".join(ch if ch.isalnum() else "_" for ch in c.name)[:40] or "label"
                dst = os.path.join(_ICONDIR, safe + "_label.ico")
                if self._make_recolored_ico(c.color, dst):
                    return dst
            except Exception:
                pass
        return _ICON

    def _color_popup(self, anchor, initial, on_pick):
        # компактный встроенный выбор цвета (HSV-полосы + hex) в стиле приложения
        import colorsys
        rgb = hex_rgb(initial) or (76, 139, 245)
        h, s, v = colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
        st = {"h": h, "s": s, "v": v}
        W, BH, PAD = 200, 14, 10
        win = tk.Toplevel(anchor.winfo_toplevel())   # дитя редактора -> закроется с ним
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=COL_BORDER)
        fr = tk.Frame(win, bg=COL_SURFACE)
        fr.pack(padx=1, pady=1)

        def cur_hex():
            r, g, b = colorsys.hsv_to_rgb(st["h"], st["s"], st["v"])
            return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))

        preview = tk.Canvas(fr, width=W, height=22, bg=COL_SURFACE,
                            highlightthickness=0, bd=0)
        pv = preview.create_rectangle(0, 0, W, 22, outline="", fill=initial)
        preview.pack(padx=12, pady=(12, 8))
        bars = {}

        def make_bar(key):
            cv = tk.Canvas(fr, width=W + 2 * PAD, height=BH + 8, bg=COL_SURFACE,
                           highlightthickness=0, bd=0, cursor="hand2")
            cv.pack(padx=12, pady=2)

            def onclick(e):
                st[key] = max(0.0, min(1.0, (e.x - PAD) / float(W)))
                redraw()
            cv.bind("<Button-1>", onclick)
            cv.bind("<B1-Motion>", onclick)
            bars[key] = cv

        def redraw():
            for key, cv in bars.items():
                cv.delete("all")
                for i in range(0, W, 2):
                    t = i / float(W)
                    if key == "h":
                        r, g, b = colorsys.hsv_to_rgb(t, 1, 1)
                    elif key == "s":
                        r, g, b = colorsys.hsv_to_rgb(st["h"], t, max(st["v"], 0.15))
                    else:
                        r, g, b = colorsys.hsv_to_rgb(st["h"], st["s"], t)
                    cv.create_line(PAD + i, 4, PAD + i, 4 + BH, width=2,
                                   fill="#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255)))
                x = PAD + st[key] * W
                cv.create_rectangle(x - 2, 1, x + 2, 4 + BH + 2, outline="white", width=2)
            preview.itemconfigure(pv, fill=cur_hex())
            hx.set(cur_hex())

        for k in ("h", "s", "v"):
            make_bar(k)

        row = tk.Frame(fr, bg=COL_SURFACE)
        row.pack(fill="x", padx=12, pady=(6, 10))
        hx = tk.StringVar()
        e = tk.Entry(row, textvariable=hx, width=9, font=FONT_SM, bg=COL_BG,
                     fg=COL_TEXT, insertbackground=COL_TEXT, relief="flat",
                     highlightthickness=1, highlightbackground=COL_BORDER,
                     highlightcolor=COL_ACCENT, justify="center")
        e.pack(side="left", ipady=3)

        def apply_hex(_=None):
            rr = hex_rgb(hx.get().strip())
            if rr:
                st["h"], st["s"], st["v"] = colorsys.rgb_to_hsv(
                    rr[0] / 255.0, rr[1] / 255.0, rr[2] / 255.0)
                redraw()
        e.bind("<Return>", apply_hex)
        e.bind("<FocusOut>", apply_hex)

        def ok():
            on_pick(cur_hex())
            win.destroy()
        self._accent_btn(row, T("ok"), ok).pack(side="right")
        self._ghost_btn(row, T("cancel"), win.destroy).pack(side="right", padx=(0, 8))

        redraw()
        anchor.update_idletasks()
        x = max(0, anchor.winfo_rootx() - 40)
        y = anchor.winfo_rooty() + anchor.winfo_height() + 6
        win.geometry("+%d+%d" % (x, y))
        win.lift()
        win.focus_force()
        win.bind("<Escape>", lambda e: win.destroy())

        def _close_outside(_e=None):
            # закрыть по ЛЮБОМУ клику мимо: фокус ушёл не на наш дочерний виджет
            try:
                f = win.focus_get()
            except Exception:
                f = None
            if f is not None and str(f).startswith(str(win)):
                return                       # клик по полю hex/полосам — не закрываем
            try:
                win.destroy()
            except Exception:
                pass
        win.after(300, lambda: win.winfo_exists()
                  and win.bind("<FocusOut>", _close_outside))

    def _apps_popup(self, anchor, groups, selected, on_toggle):
        """Выпадающий список «все окна программы»: строка на программу, у которой
        открыто несколько окон. Клик отмечает всю группу, повторный — снимает.
        Список НЕ закрывается после клика — чтобы отметить несколько программ."""
        win = tk.Toplevel(anchor.winfo_toplevel())   # дитя редактора -> закроется с ним
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=COL_BORDER)
        fr = tk.Frame(win, bg=COL_SURFACE)
        fr.pack(padx=1, pady=1)
        tk.Label(fr, text=T("apps_hint"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                 font=FONT_SM).pack(anchor="w", padx=12, pady=(9, 5))

        rows = []

        def refresh():
            for lbl, hwnds in rows:
                on = all(h in selected for h in hwnds)
                lbl.configure(fg=(COL_TEXT if on else COL_TEXT_DIM),
                              text=("✓  " if on else "     ") + lbl._caption)

        if not groups:
            tk.Label(fr, text=T("no_app_groups"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                     font=FONT_SM).pack(anchor="w", padx=12, pady=(0, 10))
        for name, hwnds in groups:
            lbl = tk.Label(fr, bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT,
                           cursor="hand2", anchor="w", padx=12, pady=6)
            lbl._caption = T("apps_row", name, len(hwnds))
            lbl.pack(fill="x")
            lbl.bind("<Enter>", lambda e, l=lbl: l.configure(bg=COL_HOVER))
            lbl.bind("<Leave>", lambda e, l=lbl: l.configure(bg=COL_SURFACE))

            def click(_e=None, hws=hwnds):
                on_toggle(hws)
                refresh()
            lbl.bind("<Button-1>", click)
            rows.append((lbl, hwnds))
        refresh()

        anchor.update_idletasks()
        win.update_idletasks()
        x = max(0, anchor.winfo_rootx() + anchor.winfo_width() - win.winfo_reqwidth())
        y = anchor.winfo_rooty() + anchor.winfo_height() + 6
        win.geometry("+%d+%d" % (x, y))
        win.lift()
        win.focus_force()
        win.bind("<Escape>", lambda e: win.destroy())

        def _close_outside(_e=None):
            try:
                f = win.focus_get()
            except Exception:
                f = None
            if f is not None and str(f).startswith(str(win)):
                return                       # клик внутри списка — не закрываем
            try:
                win.destroy()
            except Exception:
                pass
        win.after(300, lambda: win.winfo_exists()
                  and win.bind("<FocusOut>", _close_outside))

    def _create_container(self):
        names = {x.name for x in self.containers}
        n = len(self.containers) + 1
        while T("container_n", n) in names:
            n += 1
        c = Container(T("container_n", n))
        self._edit_container(c)            # is_new определяется по отсутствию в списке

    # единое окно: имя, иконка, цвет, окна (добавить/убрать), раскладка, сброс
    PALETTE = [None, "#4c8bf5", "#34c759", "#ff9f0a", "#ff453a",
               "#bf5af2", "#ffd60a", "#64d2ff", "#ff375f"]

    def _edit_container(self, c):
        is_new = c not in self.containers
        editors = self.__dict__.setdefault("_editors", {})
        old = editors.get(id(c))
        if old is not None:
            try:
                if old.winfo_exists():
                    old.lift()
                    old.focus_force()
                    return
            except Exception:
                pass
        win = self._dialog(T("edit_container"), 940, 700)
        editors[id(c)] = win
        win.bind("<Destroy>", lambda e: e.widget is win and editors.pop(id(c), None))
        draft = {"icon": c.icon, "layout": c.layout}
        color_state = {"v": c.color}
        cur_members = [h for h in c.members if user32.IsWindow(h)] if c.active else []
        selected = set(cur_members)
        tmpdir = tempfile.mkdtemp(prefix="hdc_thumb_")
        tmpfiles, imgs = [], []

        # ---------- имя ----------
        head = tk.Frame(win, bg=COL_SURFACE)
        head.pack(fill="x", padx=20, pady=(14, 2))
        tk.Label(head, text=T("lbl_name"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                 font=FONT_SM).pack(anchor="w")
        name_var = tk.StringVar(value=c.name)
        ent = tk.Entry(head, textvariable=name_var, font=FONT_H, bg=COL_BG,
                       fg=COL_TEXT, insertbackground=COL_TEXT, relief="flat",
                       highlightthickness=1, highlightbackground=COL_BORDER,
                       highlightcolor=COL_ACCENT)
        ent.pack(fill="x", ipady=5, pady=(3, 0))

        # ---------- иконка (аватар) + цвет ----------
        look = tk.Frame(win, bg=COL_SURFACE)
        look.pack(fill="x", padx=20, pady=(10, 4))

        ico_col = tk.Frame(look, bg=COL_SURFACE)
        ico_col.pack(side="left", anchor="n")
        tk.Label(ico_col, text=T("lbl_icon"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                 font=FONT_SM).pack(anchor="w")
        ico_row = tk.Frame(ico_col, bg=COL_SURFACE)
        ico_row.pack(anchor="w", pady=(4, 0))
        AV, BD = 46, 18
        prev = tk.Canvas(ico_row, width=AV, height=AV, bg=COL_BG, cursor="hand2",
                         highlightthickness=1, highlightbackground=COL_BORDER)
        prev_id = prev.create_image(AV // 2 + 1, AV // 2 + 1)
        badge_ph = self._close_badge_photo(BD)
        imgs.append(badge_ph)
        badge_id = prev.create_image(AV - BD // 2 - 1, BD // 2 + 1,
                                     image=(badge_ph or ""), state="hidden")
        prev.pack(side="left")
        av_ref = {"img": None, "has": False}

        def show_avatar(path):                 # сразу показать выбранную картинку
            ph = self._avatar_photo(path, AV - 2)
            av_ref["img"] = ph
            av_ref["has"] = bool(ph)
            prev.itemconfigure(prev_id, image=(ph or ""))
            if not ph:
                prev.itemconfigure(badge_id, state="hidden")

        def choose_icon():
            from tkinter import filedialog
            ftypes = [("Images", "*.png *.jpg *.jpeg *.ico *.bmp *.gif *.webp *.tiff *.tif"),
                      ("All files", "*.*")]
            path = filedialog.askopenfilename(parent=win, title=T("lbl_icon"),
                                              filetypes=ftypes)
            if not path:
                return
            if not HAVE_PIL and not path.lower().endswith(".ico"):
                self._info(T("need_ico_title"), T("need_ico_msg"))
                return
            draft["icon"] = path
            show_avatar(path)

        # навёл на превью -> в углу появляется крестик; клик по нему удаляет иконку
        def _on_enter(_e):
            if av_ref["has"] and badge_ph:
                prev.itemconfigure(badge_id, state="normal")

        def _on_leave(_e):
            prev.itemconfigure(badge_id, state="hidden")

        def _on_click(e):
            if av_ref["has"] and badge_ph and e.x >= AV - BD and e.y <= BD:
                draft["icon"] = None           # клик по крестику — убрать иконку
                show_avatar(None)
            else:
                choose_icon()                  # клик по превью — выбрать
        prev.bind("<Enter>", _on_enter)
        prev.bind("<Leave>", _on_leave)
        prev.bind("<Button-1>", _on_click)
        self._ghost_btn(ico_row, T("choose_ico"), choose_icon).pack(
            side="left", padx=(10, 0))
        show_avatar(c.icon)

        col_col = tk.Frame(look, bg=COL_SURFACE)
        col_col.pack(side="left", anchor="n", padx=(40, 0))
        tk.Label(col_col, text=T("lbl_color"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                 font=FONT_SM).pack(anchor="w")
        sw_row = tk.Frame(col_col, bg=COL_SURFACE)
        sw_row.pack(anchor="w", pady=(6, 0))
        swatches = {}          # key -> (widget, normal_img, selected_img)

        if HAVE_PIL:
            def _img(**kw):
                ph = self._swatch_photo(size=30, **kw)
                imgs.append(ph)            # держим ссылку (чистится в close)
                return ph

            def pick_color(col):
                color_state["v"] = col
                is_custom = col is not None and col not in self.PALETTE
                for key, (lbl, nrm, sel) in swatches.items():
                    lbl.configure(image=(sel if key == col else nrm))
                if col:
                    custom_lbl.configure(image=(_img(dot=col, sel=is_custom)
                                                if is_custom else cplus))
                else:
                    custom_lbl.configure(image=cplus)

            for key in self.PALETTE:
                if key is None:
                    nrm, sel = _img(none=True), _img(none=True, sel=True)
                else:
                    nrm, sel = _img(dot=key), _img(dot=key, sel=True)
                lbl = tk.Label(sw_row, image=nrm, bg=COL_SURFACE, cursor="hand2")
                lbl.bind("<Button-1>", lambda e, k=key: pick_color(k))
                lbl.pack(side="left", padx=(0, 3))
                swatches[key] = (lbl, nrm, sel)

            cplus = _img(plus=True)
            custom_lbl = tk.Label(sw_row, image=cplus, bg=COL_SURFACE, cursor="hand2")
            custom_lbl.bind("<Button-1>", lambda e: self._color_popup(
                custom_lbl, color_state["v"] or "#4c8bf5", pick_color))
            custom_lbl.pack(side="left", padx=(2, 0))
            pick_color(c.color)
        else:
            def pick_color(col):
                color_state["v"] = col
                for key, (cv, ring) in swatches.items():
                    cv.itemconfigure(ring, outline=(COL_TEXT_DIM if key == col else ""))
            for key in list(self.PALETTE) + ["__custom__"]:
                cv = tk.Canvas(sw_row, width=30, height=30, bg=COL_SURFACE,
                               highlightthickness=0, bd=0, cursor="hand2")
                ring = cv.create_oval(3, 3, 27, 27, outline="", width=1)
                if key == "__custom__":
                    cv.create_oval(9, 9, 21, 21, outline=COL_TEXT_DIM, width=1)
                    cv.create_text(15, 15, text="+", fill=COL_TEXT_DIM)
                    cv.bind("<Button-1>", lambda e: self._color_popup(
                        cv, color_state["v"] or "#4c8bf5", pick_color))
                elif key is None:
                    cv.create_oval(9, 9, 21, 21, outline=COL_TEXT_DIM, width=1)
                    cv.create_line(11, 19, 19, 11, fill=COL_TEXT_DIM, width=2)
                    cv.bind("<Button-1>", lambda e, k=key: pick_color(k))
                else:
                    cv.create_oval(8, 8, 22, 22, fill=key, outline="")
                    cv.bind("<Button-1>", lambda e, k=key: pick_color(k))
                cv.pack(side="left", padx=(0, 4))
                if key != "__custom__":
                    swatches[key] = (cv, ring)
            pick_color(c.color)

        # ---------- окна ----------
        tk.Frame(win, bg=COL_BORDER, height=1).pack(fill="x", padx=20, pady=(8, 0))
        win_head = tk.Frame(win, bg=COL_SURFACE)
        win_head.pack(fill="x", padx=20, pady=(6, 2))
        tk.Label(win_head, text=T("lbl_windows"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                 font=FONT_SM).pack(side="left")
        # кнопка «Выбрать ▾» пакуется ниже — ей нужен уже готовый список окон

        # ---------- низ: кнопки, разделитель, второстепенные действия ----------
        foot = tk.Frame(win, bg=COL_SURFACE)
        foot.pack(side="bottom", fill="x", padx=20, pady=(6, 10))
        tk.Frame(win, bg=COL_BORDER, height=1).pack(side="bottom", fill="x")
        links = tk.Frame(win, bg=COL_SURFACE)
        links.pack(side="bottom", fill="x", padx=20, pady=(5, 6))

        body = tk.Frame(win, bg=COL_SURFACE)
        canvas = tk.Canvas(body, bg=COL_SURFACE, highlightthickness=0)
        vsb = self._dark_scrollbar(body, canvas)
        vsb.pack(side="right", fill="y", padx=(2, 0))
        canvas.pack(side="left", fill="both", expand=True)
        grid = tk.Frame(canvas, bg=COL_SURFACE)
        canvas.create_window((0, 0), window=grid, anchor="nw")
        grid.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        # bound on the editor window itself (its children carry it in their bindtags):
        # bind_all scrolled this editor from every window of the app
        win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

        wa = work_area()
        aspect = wa[2] / max(wa[3], 1)
        presets_row = tk.Frame(foot, bg=COL_SURFACE)
        presets_row.pack(side="left")

        def rebuild_presets():
            for ch in presets_row.winfo_children():
                ch.destroy()
            pw = 56
            ph = max(34, int(pw / aspect))
            iw, ih = pw - 6, ph - 6
            for kind, rects in layouts_for(len(selected))[:6]:
                issel = (draft["layout"] == kind)
                cv = tk.Canvas(presets_row, width=pw, height=ph, bg=COL_BG,
                               highlightthickness=1, cursor="hand2", bd=0,
                               highlightbackground=(COL_ACCENT if issel else COL_BORDER))
                for (nx, ny, nw, nh) in rects:
                    cv.create_rectangle(
                        3 + nx * iw + 1, 3 + ny * ih + 1,
                        3 + (nx + nw) * iw - 1, 3 + (ny + nh) * ih - 1,
                        fill=(COL_ACCENT if issel else COL_SURFACE2),
                        outline=(COL_ACCENT_HI if issel else COL_TEXT_DIM), width=1)

                def choose(_e=None, K=kind):
                    draft["layout"] = None if draft["layout"] == K else K
                    rebuild_presets()
                cv.bind("<Button-1>", choose)
                cv.pack(side="left", padx=(0, 6))

        TW, TH, COLS = 264, 150, 3
        tiles = {}                     # hwnd -> плитка (чтобы подсвечивать снаружи)

        def set_sel(hwnd, on):
            """Единая точка изменения выбора: и клик по плитке, и выбор группы."""
            if on:
                selected.add(hwnd)
            else:
                selected.discard(hwnd)
            tile = tiles.get(hwnd)
            if tile is not None:
                tile.configure(highlightbackground=(COL_ACCENT if on else COL_BORDER))

        def make_tile(idx, hwnd, title):
            tile = tk.Frame(grid, bg=COL_BG, highlightthickness=2, cursor="hand2",
                            highlightbackground=(COL_ACCENT if hwnd in selected else COL_BORDER))
            tiles[hwnd] = tile
            thumb = None
            ppm = capture_thumb(hwnd, TW, TH)
            if ppm:
                try:
                    p = os.path.join(tmpdir, "t%d.ppm" % idx)
                    with open(p, "wb") as f:
                        f.write(ppm)
                    tmpfiles.append(p)
                    img = tk.PhotoImage(file=p)
                    imgs.append(img)
                    thumb = tk.Label(tile, image=img, bg=COL_BG)
                except Exception:
                    thumb = None
            if thumb is None:
                thumb = tk.Label(tile, text=T("no_preview"), bg=COL_BG,
                                 fg=COL_TEXT_DIM, width=34, height=8, font=FONT_SM)
            thumb.pack(padx=6, pady=(6, 2))
            cap = tk.Label(tile, text=(title[:46] or "—"), bg=COL_BG, fg=COL_TEXT,
                           font=FONT_SM, wraplength=TW, justify="left")
            cap.pack(padx=6, pady=(0, 6), anchor="w")

            def toggle(_=None, hwnd=hwnd):
                set_sel(hwnd, hwnd not in selected)
                rebuild_presets()
            for wdg in (tile, thumb, cap):
                wdg.bind("<Button-1>", toggle)
            tile.grid(row=idx // COLS, column=idx % COLS, padx=8, pady=8, sticky="n")

        def close():
            try:
                win.destroy()
            except Exception:
                pass
            imgs.clear()
            for p in tmpfiles:
                try:
                    os.remove(p)
                except Exception:
                    pass
            try:
                os.rmdir(tmpdir)
            except Exception:
                pass

        def do_reset():
            draft["icon"] = None
            show_avatar(None)
            pick_color(None)

        def do_delete():
            close()
            self.root.after(1, lambda: self._delete(c))

        def do_save():
            if not is_new and c not in self.containers:
                close()             # deleted while this editor was open
                return
            nm = name_var.get().strip() or c.name
            c.name, c.title = nm, nm
            if draft["icon"] != c.icon:
                if draft["icon"]:
                    self._import_icon(c, draft["icon"])
                else:
                    c.icon = None
            c.color = color_state["v"]
            old_icon = c.hicon
            c.hicon = 0
            if c not in self.containers:
                self.containers.append(c)
            want = set(h for h in selected if user32.IsWindow(h))
            if want and not c.active:
                self._activate(c)
            if c.active:
                if c.host_hwnd:
                    user32.SetWindowTextW(c.host_hwnd, nm)
                for h in list(c.members):
                    if h not in want:
                        m = c.members.get(h)
                        if m is not None and getattr(m, "sig", None) is not None:
                            c.apps = [a for a in c.apps if a is not m.sig]
                        c.detach(h)
                for h in want:
                    if h not in c.members and user32.IsWindow(h):
                        c.attach(h, c.host_hwnd)
                self._set_current(c)
            c.layout = draft["layout"]          # запомнить ВИД раскладки
            self._apply_host_icon(c)
            if old_icon and old_icon != self.hicon:
                user32.DestroyIcon(old_icon)
            self._save()
            self._update_tray()
            kind = c.layout
            close()
            if kind and c.active:
                self.root.after(60, lambda: self._reflow(c))

        # второстепенные действия (тихие ссылки). «Удалить» — КРАСНАЯ всегда, а не
        # только под курсором: опасное действие должно быть видно сразу.
        def link(parent, text, cmd, danger=False):
            base = COL_DANGER if danger else COL_TEXT_DIM
            hover = COL_DANGER_HI if danger else COL_TEXT
            l = tk.Label(parent, text=text, bg=COL_SURFACE, fg=base,
                         font=FONT_SM, cursor="hand2")
            l.bind("<Button-1>", lambda e: cmd())
            l.bind("<Enter>", lambda e: l.configure(fg=hover))
            l.bind("<Leave>", lambda e: l.configure(fg=base))
            return l

        def dot(parent):
            tk.Label(parent, text="·", bg=COL_SURFACE, fg=COL_TEXT_DIM).pack(
                side="left", padx=8)
        link(links, T("reset_look"), do_reset).pack(side="left")
        dot(links)
        link(links, T("shortcut_btn"), lambda: self._create_shortcut(c)).pack(side="left")
        if not is_new:
            dot(links)
            # «Удалить контейнер», а не просто «Удалить» — рядом лежат действия
            # над оформлением, и должно быть ясно, что удаляется весь контейнер
            link(links, T("delete_title"), do_delete, danger=True).pack(side="left")

        self._accent_btn(foot, "  " + T("save") + "  ", do_save).pack(side="right")
        self._ghost_btn(foot, T("cancel"), close).pack(side="right", padx=(0, 10))

        targets = [(h, get_window_text(h)) for h in cur_members] + self._pick_targets()
        if not targets:
            tk.Label(grid, text=T("no_windows"), bg=COL_SURFACE, fg=COL_TEXT_DIM,
                     font=FONT).grid(padx=20, pady=20)
        for i, (hwnd, title) in enumerate(targets):
            make_tile(i, hwnd, title)

        # быстрый выбор «все окна программы»: группы считаем по ПОКАЗАННЫМ окнам,
        # поэтому чужие (занятые другим контейнером) окна сюда не попадут в принципе
        groups = group_targets_by_app(targets)

        def toggle_group(hwnds):
            on = not all(h in selected for h in hwnds)
            for h in hwnds:
                set_sel(h, on)
            rebuild_presets()

        if groups:
            btn = tk.Label(win_head, text=T("pick_apps"), bg=COL_SURFACE,
                           fg=COL_TEXT_DIM, font=FONT_SM, cursor="hand2")
            btn.bind("<Enter>", lambda e: btn.configure(fg=COL_TEXT))
            btn.bind("<Leave>", lambda e: btn.configure(fg=COL_TEXT_DIM))
            btn.bind("<Button-1>",
                     lambda e: self._apps_popup(btn, groups, selected, toggle_group))
            btn.pack(side="right")

        body.pack(fill="both", expand=True, padx=14, pady=(0, 4))
        rebuild_presets()
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())

    def _create_shortcut(self, c):
        exe = _app_exe()
        # ярлык получает ТУ ЖЕ иконку, что и контейнер: свой аватар, либо
        # перекрашенное в цвет метки дефолтное лого, либо общее лого
        icon = self._container_icon_file(c)
        if not (icon and os.path.exists(icon)):
            icon = exe
        desktop = os.path.join(os.path.expanduser("~"), "Desktop")
        if not os.path.isdir(desktop):
            desktop = os.path.join(os.environ.get("USERPROFILE", _DIR), "Desktop")
        safe = "".join(ch for ch in c.name if ch not in '\\/:*?"<>|').strip() or "Container"
        lnk = os.path.join(desktop, safe + ".lnk")
        name_ps = c.name.replace("'", "''")
        ps = ("$w = New-Object -ComObject WScript.Shell\n"
              "$s = $w.CreateShortcut('%s')\n"
              "$s.TargetPath = '%s'\n"
              "$s.Arguments = '--launch \"%s\"'\n"
              "$s.IconLocation = '%s,0'\n"
              "$s.WorkingDirectory = '%s'\n"
              "$s.Description = 'HDContainer: %s'\n"
              "$s.Save()\n" % (lnk.replace("'", "''"), exe.replace("'", "''"),
                               name_ps, icon.replace("'", "''"),
                               os.path.dirname(exe).replace("'", "''"), name_ps))
        try:
            ps1 = os.path.join(_DIR, "_mk_shortcut.ps1")
            with open(ps1, "w", encoding="utf-8-sig") as f:
                f.write(ps)
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", ps1], creationflags=CREATE_NO_WINDOW, timeout=30)
            ok = os.path.exists(lnk)
        except Exception as ex:
            log("shortcut failed: %r" % ex)
            ok = False
        self._info(T("shortcut_title"),
                   T("shortcut_ok", lnk) if ok else T("shortcut_fail"))

    def _delete(self, c):
        if not self._ask_yesno(T("delete_title"), T("delete_msg", c.name)):
            return
        if c.active:
            self._deactivate(c)
        if c in self.containers:
            self.containers.remove(c)
        self._free_icon(c)
        if self.current is c:
            self.current = next((x for x in self.containers if x.active), None)
        self._save()
        self._update_tray()

    def _quit(self):
        if getattr(self, "voice", None) is not None:
            self.voice.shutdown()          # снять хоткей, погасить whisper-server
        if getattr(self, "torrents", None) is not None:
            try:
                self.torrents.shutdown()   # save resume data so downloads continue after restart
            except Exception:
                log("torrents shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "boxes", None) is not None:
            try:
                self.boxes.shutdown()
            except Exception:
                log("boxes shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "screenshot", None) is not None:
            try:
                self.screenshot.shutdown()
            except Exception:
                log("screenshot shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "recorder", None) is not None:
            try:
                self.recorder.shutdown()
            except Exception:
                log("recorder shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "radio", None) is not None:
            try:
                self.radio.shutdown()
            except Exception:
                log("radio shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "screenrec", None) is not None:
            try:
                self.screenrec.shutdown()
            except Exception:
                log("screenrec shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "macros", None) is not None:
            try:
                self.macros.shutdown()
            except Exception:
                log("macros shutdown failed:\n" + traceback.format_exc())
        if getattr(self, "lan", None) is not None:
            try:
                self.lan.shutdown()
            except Exception:
                log("lan shutdown failed:\n" + traceback.format_exc())
        for c in self.containers:
            if c.active:
                c.sync_app_rects()   # запомнить размеры окон ДО отвязки
            c.detach_all()
            self._safe_destroy_host(c.host_hwnd)
            c.host_hwnd = 0
            c.active = False
        self._save_recovery()      # пустой список
        self._save_containers()
        self._del_tray()
        # вернуть оригинальный wndproc до разрушения
        try:
            _SetWindowLongPtr(self.msg_hwnd, GWLP_WNDPROC, self._old_proc)
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ===================================================================
    #  Быстрый тик: вернуть свёрнутые в одиночку окна + дожать позицию
    # ===================================================================
    def _show_group(self, c):
        # вернуть окна, спрятанные при сворачивании группы — В ТОМ ЖЕ виде, что
        # были: Windows при сворачивании контейнера (кнопка таскбара, Win+D)
        # нередко сворачивает и сами окна, а простой показ возвращал их
        # свёрнутыми/в обычном размере вместо «на весь экран»
        for h in list(c.members):
            m = c.members.get(h)
            if not (m and m.group_hidden and user32.IsWindow(h)):
                continue
            m.group_hidden = False
            if m.was_max:
                # свёрнутое окно сразу разворачиваем на весь экран (а не «показываем
                # свёрнутым, потом разворачиваем»)
                if user32.IsIconic(h) or not user32.IsZoomed(h):
                    user32.ShowWindow(h, SW_MAXIMIZE)
                else:
                    user32.ShowWindow(h, SW_SHOWNA)
            elif user32.IsIconic(h):
                user32.ShowWindow(h, SW_SHOWNOACTIVATE)    # к обычной рамке
            else:
                user32.ShowWindow(h, SW_SHOWNA)
            if not m.was_max and m.last_rect and not user32.IsIconic(h):
                st = window_state(h)
                if st and st[0] != m.last_rect:
                    l, t, w, hh = m.last_rect
                    user32.SetWindowPos(h, None, l, t, w, hh,
                                        SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)

    def _bring_up(self, c):
        host = c.host_hwnd
        if not c.active or not host or user32.IsIconic(host):
            return
        if user32.GetForegroundWindow() != host:
            return                            # фокус уже ушёл сам — не перехватываем
        self._show_group(c)
        # НЕ разворачиваем свёрнутые окна: хост активируется и тогда, когда
        # пользователь сам свернул окно кнопкой «_» (Windows отдаёт фокус
        # владельцу) — развернув его, мы не давали окну свернуться
        target = c.last_fg if c.last_fg in c.members else 0
        if not target or user32.IsIconic(target) or not user32.IsWindowVisible(target):
            # верхнее по Z видимое окно контейнера
            target = next((h for h, _t in self._enum_windows()
                           if h in c.members and not user32.IsIconic(h)), 0)
        if target:
            user32.SetForegroundWindow(target)

    def _drop_snap(self, c):
        if c.snap:
            gdi32.DeleteObject(c.snap[0])
        c.snap = None
        c.snap_t = 0.0

    def _refresh_snap(self, c):
        # снимок окон для превью свёрнутого контейнера. Свёрнутые/спрятанные окна
        # снять нельзя, поэтому снимаем, пока с контейнером работают (окно в фокусе),
        # не чаще раза в 4с — к моменту сворачивания картинка уже свежая
        # 1.17.0: PrintWindow(PW_RENDERFULLCONTENT) makes every member window render itself
        # into a full-size bitmap (~33 ms for one 2560x1408 Chromium window), so the picture is
        # taken when the user leaves the container (its windows are still visible then) and
        # at most every 15 s while working in it, not every 4 s.
        now = time.time()
        fg_in = user32.GetForegroundWindow() in c.members
        left = getattr(c, "_fg_in", False) and not fg_in
        c._fg_in = fg_in
        if not dwmapi or getattr(c, "_snap_busy", False):
            return
        if not (left or (fg_in and now - c.snap_t >= 15.0)):
            return
        c.snap_t = now
        order = [h for h, _t in self._enum_windows() if h in c.members]
        order.reverse()                       # снизу вверх: верхние рисуются последними
        boxes = []
        for h in order:
            if user32.IsIconic(h) or not user32.IsWindowVisible(h):
                continue
            r = get_rect(h)
            li, ti, ri, bi = frame_insets(h)
            boxes.append((r.left + li, r.top + ti, r.right - ri, r.bottom - bi))
        if not boxes:
            return
        vx, vy, vw, vh = virtual_screen()
        l = max(vx, min(b[0] for b in boxes))
        t = max(vy, min(b[1] for b in boxes))
        rr = min(vx + vw, max(b[2] for b in boxes))
        bb = min(vy + vh, max(b[3] for b in boxes))
        area = (l, t, rr - l, bb - t)

        def apply(snap):
            c._snap_busy = False
            if not snap:
                return
            if not (c.active and c.host_hwnd):
                gdi32.DeleteObject(snap[0])
                return
            self._drop_snap(c)
            c.snap, c.snap_t = snap, now
            try:
                dwmapi.DwmInvalidateIconicBitmaps(c.host_hwnd)
            except Exception:
                pass

        def work():
            snap = None
            try:
                snap = snapshot_group(order, area)
            except Exception as ex:
                log("snapshot failed: %r" % ex)
            self._defer(lambda: apply(snap))

        c._snap_busy = True
        threading.Thread(target=work, daemon=True).start()

    def _queue_reassert(self, hwnd, sig):
        rect = sig.get("rect")
        if hwnd and rect and len(rect) == 4:
            self._reassert.append({"hwnd": hwnd, "rect": clamp_to_screen(list(rect)),
                                   "max": bool(sig.get("max")), "n": 4})
            self._containers_wake()

    def _watch(self):
        try:
            for c in self.containers:
                if not c.active or not c.host_hwnd:
                    continue
                if user32.IsIconic(c.host_hwnd):
                    # группа свёрнута (таскбар-кнопка / Win+D): прячем все окна явно —
                    # на Win11 авто-скрытие owned-окон срабатывает не всегда
                    for h in list(c.members):
                        m = c.members.get(h)
                        if m and not m.min_detached and user32.IsWindow(h) \
                                and user32.IsWindowVisible(h):
                            user32.ShowWindow(h, SW_HIDE)
                            m.group_hidden = True
                    continue
                self._refresh_snap(c)
                if user32.GetForegroundWindow() == c.host_hwnd:
                    self._bring_up(c)            # фокус на невидимом хосте -> в окно
                else:
                    self._show_group(c)          # группа развёрнута — вернуть окна
                fg = user32.GetForegroundWindow()
                if fg in c.members:
                    c.last_fg = fg
                for h in list(c.members):
                    m = c.members.get(h)
                    if not m or not user32.IsWindow(h):
                        continue
                    iconic = bool(user32.IsIconic(h))
                    if not iconic and user32.IsWindowVisible(h):
                        st = window_state(h)
                        if st:
                            m.was_max = st[1]
                            if not st[1]:
                                m.last_rect = st[0]
                    # свёрнутое в одиночку окно временно ОТВЯЗЫВАЕМ -> своя кнопка
                    # в таскбаре, его можно развернуть; развернул — вернулось в контейнер.
                    # Но если свернули ПОСЛЕДНЕЕ видимое окно — сворачиваем весь
                    # контейнер: окно прячем вместе с группой, и кнопка контейнера
                    # вернёт его как было (на весь экран — значит на весь экран)
                    if iconic and not m.min_detached:
                        others = any(
                            o is not m and not o.min_detached and not o.group_hidden
                            and user32.IsWindow(o.hwnd) and user32.IsWindowVisible(o.hwnd)
                            and not user32.IsIconic(o.hwnd)
                            for o in c.members.values())
                        if not others:
                            user32.ShowWindow(h, SW_HIDE)
                            m.group_hidden = True
                            user32.ShowWindow(c.host_hwnd, SW_SHOWMINNOACTIVE)
                            continue
                        set_owner(h, m.o_owner or 0)
                        m.min_detached = True
                    elif not iconic and m.min_detached:
                        set_owner(h, c.host_hwnd)
                        m.min_detached = False
            if self._reassert:
                keep = []
                for e in self._reassert:
                    h = e["hwnd"]
                    if user32.IsWindow(h) and not user32.IsIconic(h):
                        if e["max"]:
                            # приложение при старте могло само сбросить «на весь экран»
                            if not user32.IsZoomed(h):
                                user32.ShowWindow(h, SW_MAXIMIZE)
                        else:
                            l, t, w, hh = e["rect"]
                            user32.SetWindowPos(h, HWND_TOP, int(l), int(t), int(w), int(hh),
                                                SWP_NOACTIVATE | SWP_NOOWNERZORDER)
                    e["n"] -= 1
                    if e["n"] > 0:
                        keep.append(e)
                self._reassert = keep
        except Exception as ex:
            log("watch err: %r" % ex)
        if self._containers_busy():
            self.root.after(250, self._watch)
        else:
            self._watching = False

    # The container timers run only while a container is open (or windows are still
    # awaited): with none open they woke the program 5.5 times a second for nothing.
    def _containers_busy(self):
        return bool(self.pending or self._reassert or any(c.active for c in self.containers))

    def _containers_wake(self):
        if not self._watching:
            self._watching = True
            self.root.after(250, self._watch)
        if not self._polling:
            self._polling = True
            self.root.after(700, self._poll)

    # ===================================================================
    #  Поллинг: чистка закрытых окон + отложенный подхват
    # ===================================================================
    def _poll(self):
        try:
            self._poll_once()
        except Exception:
            log("poll failed:\n" + traceback.format_exc())
        finally:
            if self._containers_busy():
                self.root.after(700, self._poll)
            else:
                self._polling = False

    def _poll_once(self):
        changed = False
        for c in self.containers:
            if c.active and c.prune():       # окно закрыли -> убрали из контейнера
                changed = True
                self._reflow(c)              # оставшиеся занимают освободившееся место

        if self.pending:
            still = []
            for p in self.pending:
                c = p["c"]
                if not c.active:
                    continue
                used = self._all_member_hwnds()
                p["left"] -= 1          # before attach: an entry that raises still runs out
                hw = self._find_match(p["sig"], used)
                if hw and c.attach(hw, c.host_hwnd, p["sig"].get("rect"),
                                   p["sig"].get("max"), sig=p["sig"]):
                    self._queue_reassert(hw, p["sig"])
                    changed = True
                    continue
                if p["left"] > 0:
                    still.append(p)
                else:
                    log("pending give up: %r" % p["sig"].get("exe"))
            self.pending = still

        if changed:
            self._save()
            self._update_tray()
        else:
            # раз в ~5с запоминаем размеры/«на весь экран» открытых окон: раньше
            # они сохранялись лишь при открытии контейнера, и при следующем
            # запуске окна вставали в старый, «заранее заданный» размер
            self._sync_tick = getattr(self, "_sync_tick", 0) + 1
            if self._sync_tick >= 7 and not self._reassert:
                self._sync_tick = 0
                dirty = False
                for c in self.containers:
                    if c.active and c.host_hwnd and not user32.IsIconic(c.host_hwnd):
                        dirty = c.sync_app_rects() or dirty
                if dirty:
                    self._save_containers()

    # ===================================================================
    #  Хранилище контейнеров
    # ===================================================================
    def _save(self):
        for c in self.containers:
            if c.active:
                c.sync_app_rects()       # запомнить последние позиции окон
        self._save_containers()
        self._save_recovery()

    def _save_containers(self):
        if getattr(self, "_store_broken", False):
            if not self.containers:
                return      # never replace an unreadable store with an empty list
            self._store_broken = False      # the user made new containers: save them
        try:
            write_json_atomic(_STORE, [c.to_dict() for c in self.containers])
        except Exception as ex:
            log("save_containers failed: %r" % ex)

    def _load_containers(self):
        # unreadable file: a .broken-<ts> copy is kept, the last good .bak is tried,
        # and _save_containers refuses to overwrite it with an empty list
        data, st = jsonstore.load(_STORE, lambda x: isinstance(x, list), log)
        if st == jsonstore.BROKEN:
            self._store_broken = True
            return
        if data is None:
            return
        for d in data:
            try:
                if not isinstance(d, dict):
                    raise ValueError("entry is not an object")
                c = Container.from_dict(d)
                c.apps = [a for a in c.apps if isinstance(a, dict)]
                self.containers.append(c)
            except Exception as ex:
                # одна битая запись раньше обрывала загрузку ВСЕХ последующих
                # контейнеров, а ближайшее сохранение теряло их навсегда
                log("load_containers: skipped bad entry %r: %r" % (str(d)[:80], ex))
        log("loaded %d containers" % len(self.containers))

    # ===================================================================
    #  Страховка от потери окон (orphan recovery)
    # ===================================================================
    def _release_all_at_session_end(self):
        """Called from the window procedure (no tk). Owners go back to the originals,
        windows hidden by a group roll-up are shown again, then the stores are written."""
        for c in self.containers:
            if not c.active:
                continue
            for m in list(c.members.values()):
                h = m.hwnd
                if not user32.IsWindow(h):
                    continue
                try:
                    set_owner(h, m.o_owner)
                    if m.group_hidden:
                        user32.ShowWindowAsync(h, SW_SHOWNA)
                        m.group_hidden = False
                except Exception:
                    pass
        self._save_containers()
        try:                         # empty snapshot = clean exit for the watchdog
            write_json_atomic(_RECOVERY, {"containers": []})
        except Exception:
            pass

    def _save_recovery(self):
        # снимок активных контейнеров и их окон. Пишется при каждом изменении;
        # при штатном выходе перетирается пустым -> наличие записей = БЫЛ КРАШ.
        try:
            out = []
            for c in self.containers:
                if not (c.active and c.members):
                    continue
                mem = []
                for m in c.members.values():
                    sig = m.sig or {}
                    mem.append({"hwnd": m.hwnd, "owner": m.o_owner,
                                "exe": sig.get("exe", "")})
                out.append({"name": c.name, "members": mem})
            tmp = _RECOVERY + ".tmp"          # атомарная запись -> сторож не прочитает «обрывок»
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"containers": out}, f)
            os.replace(tmp, _RECOVERY)
        except Exception:
            pass

    def _launch_watchdog(self):
        # сторож в ОТДЕЛЬНОМ процессе (через Планировщик -> вне нашего job): он
        # переживёт наш краш и СРАЗУ вернёт окна в нормальный вид, не требуя
        # перезапуска приложения. (PyInstaller держит детей в kill-on-close job.)
        # Запускаем НЕВИДИМО: задача = wscript.exe <vbs> (у wscript нет окна
        # консоли -> при каждом старте никакого мелькающего cmd), vbs стартует
        # сторожа (HDContainer.exe --noconsole, тоже без окна). Имя задачи
        # фиксированное -> /Create /F перезаписывает прежнюю, задачи не копятся.
        exe = _app_exe()
        vbs = os.path.join(tempfile.gettempdir(), "hdc_watchdog.vbs")
        task = "HDContainer_Watchdog"
        script = (
            'CreateObject("WScript.Shell").Run '
            'Chr(34) & "%s" & Chr(34) & " --watchdog %d", 0, False\r\n'
            'On Error Resume Next\r\n'
            'CreateObject("Scripting.FileSystemObject").DeleteFile WScript.ScriptFullName\r\n'
            % (exe, self.my_pid)
        )
        try:
            with open(vbs, "w", encoding="utf-16") as f:
                f.write(script)
            run_task(task, "wscript.exe", '"%s"' % vbs, unlimited=True)   # the watchdog lives as long as we do
        except Exception as ex:
            log("launch watchdog failed: %r" % ex)

    def _run_recovery(self):
        # на запуске: если был краш (снимок не пуст), вернуть выжившие окна и
        # пометить контейнеры на авто-восстановление (сторож уже мог их вернуть —
        # это безвредно). Граф. выход пишет пустой снимок -> сюда не зайдём.
        self._recover_pending = []
        conts = _read_recovery_snapshot()
        try:
            os.remove(_RECOVERY)
        except Exception:
            pass
        for cd in (conts or []):
            survived = sum(1 for m in cd.get("members", []) if _restore_orphan(m))
            if survived:
                self._recover_pending.append(cd.get("name"))

    # ===================================================================
    #  Диалоги (tk)
    # ===================================================================
    def _dialog(self, title, w=420, h=180):
        win = tk.Toplevel(self.root)
        win.title(title)
        try:                                   # иконка приложения вместо пера Tk
            if os.path.exists(_ICON):
                win.iconbitmap(_ICON)
        except Exception:
            pass
        win.configure(bg=COL_SURFACE)
        win.geometry("%dx%d" % (w, h))
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()
        win.update_idletasks()
        # по центру экрана
        sx, sy, sw, sh = virtual_screen()
        win.geometry("+%d+%d" % (sx + (sw - w) // 2, sy + (sh - h) // 2))
        return win

    def _accent_btn(self, master, text, cmd):
        b = tk.Label(master, text=text, bg=COL_ACCENT, fg="white", font=FONT,
                     cursor="hand2", padx=14, pady=7)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.configure(bg=COL_ACCENT_HI))
        b.bind("<Leave>", lambda e: b.configure(bg=COL_ACCENT))
        return b

    def _ghost_btn(self, master, text, cmd):
        b = tk.Label(master, text=text, bg=COL_SURFACE2, fg=COL_TEXT, font=FONT,
                     cursor="hand2", padx=14, pady=7)
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.configure(bg=COL_HOVER))
        b.bind("<Leave>", lambda e: b.configure(bg=COL_SURFACE2))
        return b

    def _dark_scrollbar(self, parent, canvas):
        """Тонкий тёмный скроллбар в стиле приложения вместо нативного белого."""
        sb = tk.Canvas(parent, width=12, bg=COL_SURFACE, highlightthickness=0, bd=0)
        thumb = sb.create_rectangle(0, 0, 0, 0, fill=COL_SURFACE2, outline="")
        drag = {"y": None, "f": 0.0}

        def set_view(first, last):       # вызывается canvas как yscrollcommand
            first, last = float(first), float(last)
            ht = max(sb.winfo_height(), 1)
            if first <= 0.0 and last >= 1.0:
                sb.itemconfigure(thumb, state="hidden")
                return
            sb.itemconfigure(thumb, state="normal")
            sb.coords(thumb, 3, first * ht + 1, 10, last * ht - 1)

        def on_press(e):
            ht = max(sb.winfo_height(), 1)
            co = sb.coords(thumb)
            if not co or e.y < co[1] or e.y > co[3]:      # клик по дорожке — прыжок
                first, last = canvas.yview()
                span = last - first
                f = max(0.0, min(1.0 - span, e.y / ht - span / 2))
                canvas.yview_moveto(f)
            drag["y"] = e.y
            drag["f"] = canvas.yview()[0]

        def on_drag(e):
            if drag["y"] is None:
                return
            ht = max(sb.winfo_height(), 1)
            canvas.yview_moveto(max(0.0, drag["f"] + (e.y - drag["y"]) / ht))

        sb.bind("<Button-1>", on_press)
        sb.bind("<B1-Motion>", on_drag)
        sb.bind("<ButtonRelease-1>", lambda e: drag.update(y=None))
        sb.bind("<Enter>", lambda e: sb.itemconfigure(thumb, fill=COL_HOVER))
        sb.bind("<Leave>", lambda e: sb.itemconfigure(thumb, fill=COL_SURFACE2))
        sb.bind("<Configure>", lambda e: set_view(*canvas.yview()))
        canvas.configure(yscrollcommand=set_view)
        return sb

    def _ask_string(self, title, prompt, initial=""):
        res = {"v": None}
        win = self._dialog(title, 420, 170)
        tk.Label(win, text=prompt, bg=COL_SURFACE, fg=COL_TEXT,
                 font=FONT).pack(anchor="w", padx=18, pady=(18, 6))
        var = tk.StringVar(value=initial)
        ent = tk.Entry(win, textvariable=var, font=FONT, bg=COL_BG, fg=COL_TEXT,
                       insertbackground=COL_TEXT, relief="flat", highlightthickness=1,
                       highlightbackground=COL_BORDER, highlightcolor=COL_ACCENT)
        ent.pack(fill="x", padx=18, ipady=5)
        ent.focus_set()
        ent.select_range(0, "end")
        for combo in ("<Control-a>", "<Control-A>"):
            ent.bind(combo, lambda e: (ent.select_range(0, "end"), "break")[-1])

        def ok():
            res["v"] = var.get().strip()
            win.destroy()

        def cancel():
            win.destroy()

        ent.bind("<Return>", lambda e: ok())
        ent.bind("<Escape>", lambda e: cancel())
        row = tk.Frame(win, bg=COL_SURFACE)
        row.pack(fill="x", padx=18, pady=16)
        self._accent_btn(row, T("ok"), ok).pack(side="right")
        self._ghost_btn(row, T("cancel"), cancel).pack(side="right", padx=(0, 8))
        self.root.wait_window(win)
        return res["v"] or None

    def _ask_yesno(self, title, prompt):
        res = {"v": False}
        win = self._dialog(title, 440, 170)
        tk.Label(win, text=prompt, bg=COL_SURFACE, fg=COL_TEXT, font=FONT,
                 justify="left", wraplength=400).pack(anchor="w", padx=18, pady=(20, 10))

        def yes():
            res["v"] = True
            win.destroy()
        row = tk.Frame(win, bg=COL_SURFACE)
        row.pack(fill="x", padx=18, pady=16)
        self._accent_btn(row, T("yes"), yes).pack(side="right")
        self._ghost_btn(row, T("no"), win.destroy).pack(side="right", padx=(0, 8))
        win.bind("<Escape>", lambda e: win.destroy())
        self.root.wait_window(win)
        return res["v"]

    def _pick_program(self, exclude=()):
        """Modal picker of a program for a per-program setting: the running ones first (marked ●),
        then the installed ones (programs.py: Start menu, Steam, Epic, App Paths), a search field
        and «Choose an .exe file…». Returns the exe name in lower case, or None."""
        exclude = {e.lower() for e in exclude}
        res = {"v": None}
        state = {"ready": False}
        win = self._dialog(T("pp_title"), 560, 560)
        var = tk.StringVar()
        ent = tk.Entry(win, textvariable=var, font=FONT, bg=COL_BG, fg=COL_TEXT,
                       insertbackground=COL_TEXT, relief="flat", highlightthickness=1,
                       highlightbackground=COL_BORDER, highlightcolor=COL_ACCENT)
        ent.pack(fill="x", padx=18, pady=(18, 4), ipady=5)
        tk.Label(win, text=T("pp_search"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM,
                 anchor="w").pack(fill="x", padx=18)
        row = tk.Frame(win, bg=COL_SURFACE)
        row.pack(side="bottom", fill="x", padx=18, pady=(10, 16))
        hint = tk.Label(win, text=T("pp_hint"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM, anchor="w")
        hint.pack(side="bottom", fill="x", padx=18)
        box = tk.Frame(win, bg=COL_BG, highlightthickness=1, highlightbackground=COL_BORDER)
        box.pack(fill="both", expand=True, padx=18, pady=(8, 4))
        sb = tk.Scrollbar(box, orient="vertical")
        lb = tk.Listbox(box, font=FONT, bg=COL_BG, fg=COL_TEXT, selectbackground=COL_ACCENT,
                        selectforeground="white", relief="flat", bd=0, highlightthickness=0,
                        activestyle="none", exportselection=False, yscrollcommand=sb.set)
        sb.configure(command=lb.yview)
        sb.pack(side="right", fill="y")
        lb.pack(side="left", fill="both", expand=True, padx=(6, 0), pady=4)
        shown = []                                   # exe per listbox row (None = info row)
        running = [n for n in (voice_sys.running_programs() if voice_sys is not None else [])
                   if n not in exclude]

        def rows():
            inst = (programs.get(lambda: state.update(ready=True)) if programs is not None else None) or []
            names = {}
            for name, exe in inst:
                names.setdefault(exe, name)
            out = sorted(((names.get(e, os.path.splitext(e)[0]), e, True) for e in running),
                         key=lambda r: r[0].lower())
            run = set(running)
            out += [(n, e, False) for n, e in inst if e not in run and e not in exclude]
            return out, (programs is not None and programs.get() is None)

        def fill(*_a):
            q = var.get().strip().lower()
            items, loading = rows()
            lb.delete(0, "end")
            shown.clear()
            twice = {n for n in (r[0] for r in items) if sum(1 for r in items if r[0] == n) > 1}
            for name, exe, live in items:
                if q and q not in name.lower() and q not in exe:
                    continue
                label = "%s   ·  %s" % (name, exe) if name in twice else name
                lb.insert("end", ("●  " if live else "     ") + label)
                shown.append(exe)
            info = T("pp_loading") if loading else (T("pp_empty") if not shown else None)
            if info:
                lb.insert("end", "     " + info)
                lb.itemconfigure("end", fg=COL_TEXT_DIM, selectforeground=COL_TEXT_DIM,
                                 selectbackground=COL_BG)
                shown.append(None)
            if shown and shown[0]:
                lb.selection_set(0)

        def poll():
            try:
                if not win.winfo_exists():
                    return
            except tk.TclError:
                return
            if state["ready"]:
                state["ready"] = False
                fill()
            if programs is not None and (programs.get() is None or state["ready"]):
                win.after(150, poll)

        def ok(*_a):
            sel = lb.curselection()
            exe = shown[sel[0]] if sel and sel[0] < len(shown) else None
            if exe:
                res["v"] = exe
                win.destroy()

        def browse():
            from tkinter import filedialog
            p = filedialog.askopenfilename(parent=win, filetypes=[(T("hk_exe_files"), "*.exe")])
            if p:
                res["v"] = os.path.basename(p).lower()
                win.destroy()

        def move(d):
            sel = lb.curselection()
            i = max(0, min(lb.size() - 1, (sel[0] if sel else -1) + d))
            lb.selection_clear(0, "end")
            lb.selection_set(i)
            lb.see(i)
            return "break"
        var.trace_add("write", fill)
        ent.bind("<Return>", ok)
        ent.bind("<Down>", lambda e: move(1))
        ent.bind("<Up>", lambda e: move(-1))
        lb.bind("<Double-Button-1>", ok)
        lb.bind("<Return>", ok)
        win.bind("<Escape>", lambda e: win.destroy())
        self._accent_btn(row, T("pp_add"), ok).pack(side="right")
        self._ghost_btn(row, T("cancel"), win.destroy).pack(side="right", padx=(0, 8))
        self._ghost_btn(row, T("hk_exclude_file"), browse).pack(side="left")
        fill()
        poll()
        ent.focus_set()
        self.root.wait_window(win)
        return res["v"]

    def _set_setting(self, key, v, user=False):
        self.settings[key] = v
        save_settings(self.settings, force=user)

    def _setting_check(self, parent, text, val, setter, pad):
        row = tk.Frame(parent, bg=COL_SURFACE)
        row.pack(fill="x", padx=pad, pady=6)
        chk, st, draw = self._make_check(row, val, setter)
        chk.pack(side="left")
        lbl = tk.Label(row, text="   " + text, bg=COL_SURFACE, fg=COL_TEXT,
                       font=FONT, cursor="hand2")
        lbl.pack(side="left")

        def toggle(_e=None):
            st["v"] = not st["v"]
            draw()
            setter(st["v"])
        lbl.bind("<Button-1>", toggle)

    def _setting_lang(self, parent, pad):
        row = tk.Frame(parent, bg=COL_SURFACE)
        row.pack(fill="x", padx=pad, pady=6)
        tk.Label(row, text=T("language"), bg=COL_SURFACE, fg=COL_TEXT,
                 font=FONT).pack(side="left")
        val = tk.Label(row, text=LANG_NAMES.get(LANG, "English") + "   ⌄",
                       bg=COL_SURFACE, fg=COL_ACCENT, font=FONT, cursor="hand2")
        val.pack(side="right")
        val.bind("<Button-1>", lambda e: self._lang_dropdown(val))

    def _lang_dropdown(self, anchor):
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=COL_BORDER)
        fr = tk.Frame(win, bg=COL_SURFACE)
        fr.pack(padx=1, pady=1)

        def choose(code):
            global LANG
            LANG = code
            self.settings["lang"] = code
            save_settings(self.settings, force=True)
            try:
                win.destroy()
            except Exception:
                pass
            self._update_tray()
            self._reopen_settings()
        for code, nm in LANG_NAMES.items():
            r = tk.Label(fr, text=nm, bg=COL_SURFACE,
                         fg=(COL_ACCENT if code == LANG else COL_TEXT),
                         font=FONT, anchor="w", padx=16, pady=7, cursor="hand2",
                         width=14)
            r.pack(fill="x")
            r.bind("<Enter>", lambda e, r=r: r.configure(bg=COL_HOVER))
            r.bind("<Leave>", lambda e, r=r: r.configure(bg=COL_SURFACE))
            r.bind("<Button-1>", lambda e, code=code: choose(code))
        anchor.update_idletasks()
        x = max(0, anchor.winfo_rootx() - 60)
        y = anchor.winfo_rooty() + anchor.winfo_height() + 4
        win.geometry("+%d+%d" % (x, y))
        win.focus_force()
        win.after(250, lambda: win.winfo_exists() and win.bind(
            "<FocusOut>", lambda e: win.destroy()))

    def _reopen_settings(self):
        # смена языка: перерисовать окно, НЕ теряя несохранённых правок
        self._open_settings(self._settings_tab, rebuild=True)

    def _apply_hotkey_exclude(self):
        if voice_sys is not None:
            keep = self.settings.get("hotkey_keep") or {}
            voice_sys.HOTKEY_EXCLUDE = {x.lower(): frozenset(keep.get(x.lower()) or ())
                                        for x in self.settings.get("hotkey_exclude", []) if x}

    def _hotkey_ids(self):
        """(id, name) of every hotkey the per-program rules can let through (ids = KeyHook.hk_id)."""
        ids = [(mod.hook.hk_id, name) for name, mod in self._hotkey_rows() if getattr(mod, "hook", None)]
        if getattr(self, "radio", None) is not None:
            ids.append(("radio", radio.R("hk_row")))
        return [(i, n) for i, n in ids if i]

    def _hotkey_rows(self):
        """(name, module) of every feature that has a hotkey, in Settings order."""
        rows = []
        if self.voice is not None:
            rows.append((voice.V("menu"), self.voice))
        if self.recorder is not None:
            rows.append((recorder.R("tab"), self.recorder))
        if self.screenrec is not None:
            rows.append((screenrec.V("tab"), self.screenrec))
        if self.screenshot is not None:
            rows.append((screenshot.SS("tab"), self.screenshot))
        return rows

    def _settings_tabs(self):
        tabs = [("general", T("tab_general"))]
        if self._hotkey_rows():
            tabs.append(("hotkeys", T("tab_hotkeys")))
        if self.voice is not None:
            tabs.append(("voice", voice.V("menu")))
        if self.recorder is not None:
            tabs.append(("recorder", recorder.R("tab")))
        if self.screenrec is not None:
            tabs.append(("screenrec", screenrec.V("tab")))
        if self.screenshot is not None:
            tabs.append(("screenshot", screenshot.SS("tab")))
        if self.macros is not None:
            tabs.append(("macros", macros.M("tab")))
        if self.boxes is not None:
            tabs.append(("boxes", boxes.B("tab")))
        if convert is not None:
            convert.LANG_GET = lambda: LANG
            tabs.append(("convert", convert.C("tab")))
        if self.torrents is not None:
            tabs.append(("torrents", torrents.S("tab")))
        if self.lan is not None:
            tabs.append(("lan", lan_ui.L("tab")))
        return tabs

    def _open_settings(self, tab=None, rebuild=False):
        """Единое окно настроек с вкладками, внизу «Сохранить» / «Отмена».
        Правки копятся в черновике и применяются только по «Сохранить»;
        крестик и «Отмена» их отбрасывают. If the window is already open, only the
        tab switches; the window is recreated only with rebuild=True (language change)."""
        old = getattr(self, "_settings_win", None)
        try:
            alive = bool(old) and bool(old.winfo_exists())
        except Exception:
            alive = False
        if alive and not rebuild:
            self._settings_show(tab or self._settings_tab)
            old.lift()
            old.focus_force()
            return
        self._settings_win = None
        if old:
            try:
                old.destroy()
            except Exception:
                pass
        if getattr(self, "_gen_draft", None) is None:
            self._gen_draft = {"autostart": autostart_enabled(),
                               "autoupdate": self.settings.get("autoupdate", True),
                               "convert_menu": self.settings.get("convert_menu", True),
                               "hotkey_exclude": list(self.settings.get("hotkey_exclude", [])),
                               "hotkey_keep": {k: list(v) for k, v in
                                               (self.settings.get("hotkey_keep") or {}).items()}}
        if self.voice is not None and self.voice.draft is None:
            self.voice.begin_edit()
        if self.torrents is not None and self.torrents.draft is None:
            self.torrents.begin_edit()
        if self.boxes is not None and self.boxes.draft is None:
            self.boxes.begin_edit()
        if self.screenshot is not None and self.screenshot.draft is None:
            self.screenshot.begin_edit()
        if self.recorder is not None and self.recorder.draft is None:
            self.recorder.begin_edit()
        if self.screenrec is not None and self.screenrec.draft is None:
            self.screenrec.begin_edit()
        if self.macros is not None and self.macros.draft is None:
            self.macros.begin_edit()
        if self.lan is not None and self.lan.draft is None:
            self.lan.begin_edit()

        # layout: sidebar of sections on the left (a tab row ran out of room at 7 sections),
        # the section's page on the right, Save / Cancel along the bottom
        sh = virtual_screen()[3]
        win = self._dialog(T("settings_title"), SETTINGS_SIDE_W + 641, min(780, max(560, sh - 80)))
        win.resizable(False, True)
        self._settings_win = win
        win.protocol("WM_DELETE_WINDOW", self._settings_cancel)
        win.bind("<Escape>", lambda e: self._settings_cancel())

        bottom = tk.Frame(win, bg=COL_SURFACE)
        bottom.pack(side="bottom", fill="x")
        tk.Frame(bottom, bg=COL_BORDER, height=1).pack(fill="x")
        brow = tk.Frame(bottom, bg=COL_SURFACE)
        brow.pack(fill="x", padx=20, pady=12)
        self._accent_btn(brow, T("save"), self._settings_save).pack(side="right")
        self._ghost_btn(brow, T("cancel"), self._settings_cancel).pack(side="right", padx=(0, 8))

        side = tk.Frame(win, bg=COL_BG, width=SETTINGS_SIDE_W)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Frame(win, bg=COL_BORDER, width=1).pack(side="left", fill="y")
        page = tk.Frame(win, bg=COL_SURFACE)
        page.pack(side="left", fill="both", expand=True)
        title = tk.Label(page, text="", bg=COL_SURFACE, fg=COL_TEXT, font=("Segoe UI Semibold", 16), anchor="w")
        title.pack(fill="x", padx=24, pady=(18, 2))
        body = tk.Frame(page, bg=COL_SURFACE)
        body.pack(fill="both", expand=True)
        self._settings_bar, self._settings_body, self._settings_title = side, body, title
        self._settings_show(tab)

    def _settings_show(self, tab):
        """Fill the tab bar and the body for one tab, inside the existing window."""
        keys = [k for k, _ in self._settings_tabs()]
        if tab not in keys:
            tab = getattr(self, "_settings_tab", None)
            if tab not in keys:
                tab = "general"
        self._settings_tab = tab
        win, bar, body = self._settings_win, self._settings_bar, self._settings_body
        # the voice tab redraws itself and scrolls on the window's wheel: detach it first
        if self.voice is not None:
            self.voice.win = None
        if self.screenshot is not None:
            self.screenshot._tab = None
        if self.recorder is not None:
            self.recorder._tab = None
        if self.screenrec is not None:
            self.screenrec._tab = None
        if self.macros is not None:
            self.macros._tab = None
        win.unbind("<MouseWheel>")
        for w in bar.winfo_children() + body.winfo_children():
            w.destroy()
        tabs = self._settings_tabs()
        self._settings_sidebar(bar, tabs, tab)
        self._settings_title.configure(text=dict(tabs).get(tab, ""))
        pad = 24
        if tab == "voice":
            self.voice.build_into(body, win)
        elif tab == "convert":
            convert.LANG_GET = lambda: LANG
            convert.LOG = log
            convert.build_settings(self, body, win, pad)
        elif tab == "torrents":
            self.torrents.build_into(self._scroll_page(body, win), win, pad)
        elif tab == "boxes":
            self.boxes.build_into(body, win, pad)
        elif tab == "screenshot":
            self.screenshot.build_into(self._scroll_page(body, win), win, pad)
        elif tab == "recorder":
            self.recorder.build_into(self._scroll_page(body, win), win, pad)
        elif tab == "screenrec":
            self.screenrec.build_into(self._scroll_page(body, win), win, pad)
        elif tab == "macros":
            self.macros.build_into(self._scroll_page(body, win), win, pad)
        elif tab == "hotkeys":
            self._build_hotkeys(self._scroll_page(body, win), win, pad)
        elif tab == "lan":
            self.lan.build_into(self._scroll_page(body, win), win, pad)
        else:
            self._build_general(self._scroll_page(body, win), pad)

    def _hotkeys_refresh(self):
        """A module captured a new hotkey: redraw the Hotkeys page if it is the one shown."""
        try:
            if getattr(self, "_settings_win", None) and self._settings_tab == "hotkeys":
                self._settings_show("hotkeys")
        except Exception:
            log("hotkeys refresh:\n" + traceback.format_exc())

    def _hotkey_note(self, parent, pad, text):
        tk.Label(parent, text=text, bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM, justify="left",
                 wraplength=520, anchor="w").pack(anchor="w", fill="x", padx=(pad + 34, pad), pady=(0, 4))

    def _hotkey_voice_mode(self, parent, pad, keys):
        """Dictation key: hold to talk, or press / press again (was on the Voice input page)."""
        cur = self.voice.get("mode")
        for val, label in (("hold", voice.V("mode_hold")), ("toggle", voice.V("mode_toggle"))):
            on = val == cur
            row = tk.Frame(parent, bg=COL_SURFACE)
            row.pack(fill="x", padx=(pad + 34, pad), pady=1)
            dot = tk.Label(row, text="◉" if on else "○", bg=COL_SURFACE, fg=COL_ACCENT if on else COL_TEXT_DIM,
                           font=("Segoe UI Symbol", 11), cursor="hand2")
            dot.pack(side="left")
            lb = tk.Label(row, text=label, bg=COL_SURFACE, fg=COL_TEXT if on else COL_TEXT_DIM, font=FONT_SM,
                          cursor="hand2", anchor="w")
            lb.pack(side="left", padx=(6, 0))

            def pick(_e=None, v=val):
                self.voice.set("mode", v)
                self._settings_show("hotkeys")
            dot.bind("<Button-1>", pick)
            lb.bind("<Button-1>", pick)
        if cur == "hold" and voice_sys is not None and keys[0] == 0 and keys[1] in voice_sys.SIDED_MODIFIERS:
            self._hotkey_arm_delay(parent, pad)
        tk.Frame(parent, bg=COL_SURFACE, height=6).pack()

    def _hotkey_arm_delay(self, parent, pad):
        """Hold time of a single-modifier dictation key before recording starts, in ms."""
        row = tk.Frame(parent, bg=COL_SURFACE)
        row.pack(fill="x", padx=(pad + 34, pad), pady=(6, 1))
        tk.Label(row, text=T("hk_arm"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM).pack(side="left")
        var = tk.StringVar(value=str(self.voice.get("arm_ms")))
        ent = tk.Entry(row, textvariable=var, width=6, font=FONT_SM, bg=COL_BG, fg=COL_TEXT, justify="right",
                       insertbackground=COL_TEXT, relief="flat", highlightthickness=1,
                       highlightbackground=COL_BORDER, highlightcolor=COL_ACCENT)
        ent.pack(side="left", padx=(8, 4), ipady=2)
        tk.Label(row, text=T("hk_ms"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM).pack(side="left")

        def changed(*_a):
            txt = var.get().strip()
            ok = txt.isdigit() and 0 <= int(txt) <= voice.ARM_MS_MAX
            ent.configure(highlightbackground=COL_BORDER if ok else COL_DANGER)
            if ok:
                self.voice.set("arm_ms", int(txt))
        var.trace_add("write", changed)

    def _build_hotkeys(self, parent, win, pad):
        d = self._gen_draft
        tk.Frame(parent, bg=COL_SURFACE, height=8).pack()
        used = {}
        for name, mod in self._hotkey_rows():
            on = bool(mod.get("enabled"))
            keys = (mod.get("hk_mods"), mod.get("hk_vk"))
            if on:
                used.setdefault(keys, []).append(name)
            row = tk.Frame(parent, bg=COL_SURFACE)
            row.pack(fill="x", padx=pad, pady=5)

            def setter(v, mod=mod):
                mod.set("enabled", bool(v))
                self.root.after(1, lambda: self._settings_show("hotkeys"))
            chk, _st, _draw = self._make_check(row, on, setter)
            chk.pack(side="left")
            tk.Label(row, text=name, bg=COL_SURFACE, fg=COL_TEXT if on else COL_TEXT_DIM, font=FONT).pack(
                side="left", padx=(12, 0))
            self._ghost_btn(row, T("hk_change"), mod._capture_hotkey).pack(side="right")
            label = voice_sys.hotkey_label(*keys) if voice_sys is not None else "?"
            tk.Label(row, text=label, bg=COL_SURFACE2, fg=COL_TEXT if on else COL_TEXT_DIM,
                     font=("Consolas", 11), padx=12, pady=5).pack(side="right", padx=8)
            if on and mod is self.voice:
                self._hotkey_voice_mode(parent, pad, keys)
        if any(len(v) > 1 for v in used.values()):
            tk.Label(parent, text=T("hk_dup"), bg=COL_SURFACE, fg=COL_DANGER, font=FONT_SM, anchor="w").pack(
                anchor="w", padx=pad, pady=(4, 0))
        if getattr(self, "radio", None) is not None:
            # radio: fixed Alt+Numpad keys, only an on/off switch (applies at once)
            rd = self.radio
            row = tk.Frame(parent, bg=COL_SURFACE)
            row.pack(fill="x", padx=pad, pady=5)

            def set_radio(v):
                rd.set_keys(v)
                self.root.after(1, lambda: self._settings_show("hotkeys"))
            chk, _st, _draw = self._make_check(row, rd.keys_on, set_radio)
            chk.pack(side="left")
            tk.Label(row, text=radio.R("hk_row"), bg=COL_SURFACE, fg=COL_TEXT if rd.keys_on else COL_TEXT_DIM,
                     font=FONT).pack(side="left", padx=(12, 0))
            tk.Label(parent, text=radio.R("hk_keys"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM,
                     anchor="w").pack(anchor="w", padx=(pad + 34, pad), pady=(0, 4))

        tk.Label(parent, text=T("hk_exclude"), bg=COL_SURFACE, fg=COL_TEXT, font=("Segoe UI Semibold", 11)).pack(
            anchor="w", padx=pad, pady=(24, 6))

        tk.Label(parent, text=T("hk_keep_note"), bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM, justify="left",
                 wraplength=560, anchor="w").pack(anchor="w", fill="x", padx=pad, pady=(0, 8))

        def set_list(names):
            d["hotkey_exclude"] = sorted({n.lower() for n in names if n})
            self._settings_show("hotkeys")
        keep = d.setdefault("hotkey_keep", {})
        ids = self._hotkey_ids()
        for exe in d["hotkey_exclude"]:
            row = tk.Frame(parent, bg=COL_SURFACE)
            row.pack(fill="x", padx=pad, pady=(6, 1))
            tk.Label(row, text=exe, bg=COL_SURFACE2, fg=COL_TEXT, font=FONT, padx=10, pady=3).pack(side="left")
            x = tk.Label(row, text="✕", bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT, padx=8, cursor="hand2")
            x.pack(side="left")
            x.bind("<Button-1>", lambda _e, n=exe: set_list([v for v in d["hotkey_exclude"] if v != n]))
            # one chip per hotkey: lit = it still works in this program, grey = the program gets the key
            chips = tk.Frame(parent, bg=COL_SURFACE)
            chips.pack(fill="x", padx=(pad + 10, pad), pady=(2, 2))
            for hid, name in ids:
                c = tk.Label(chips, font=FONT_SM, padx=8, pady=2, cursor="hand2")
                c.pack(side="left", padx=(0, 6))

                def paint(c=c, exe=exe, hid=hid, name=name):
                    on = hid in keep.get(exe, ())
                    c.configure(text=("✓ " if on else "✕ ") + name, bg=COL_ACCENT if on else COL_SURFACE2,
                                fg="#ffffff" if on else COL_TEXT_DIM)

                def flip(_e, exe=exe, hid=hid, paint=paint):
                    keep[exe] = sorted(set(keep.get(exe, ())) ^ {hid})
                    paint()
                paint()
                c.bind("<Button-1>", flip)

        def menu():
            exe = self._pick_program(d["hotkey_exclude"])
            if exe:
                set_list(d["hotkey_exclude"] + [exe])
        row = tk.Frame(parent, bg=COL_SURFACE)
        row.pack(fill="x", padx=pad, pady=(8, 16))
        add = self._ghost_btn(row, T("hk_exclude_add"), menu)
        add.pack(side="left")

    def _settings_sidebar(self, side, tabs, current):
        """Section list of the Settings window: glyph + name; the current one is lit and joins the page."""
        tk.Label(side, text="HDContainer", bg=COL_BG, fg=COL_TEXT_DIM, font=("Segoe UI Semibold", 9),
                 anchor="w").pack(fill="x", padx=20, pady=(20, 10))
        for key, label in tabs:
            on = key == current
            bg = COL_SURFACE if on else COL_BG
            row = tk.Frame(side, bg=bg, height=40, cursor="hand2")
            row.pack(fill="x", padx=(8, 0), pady=1)
            row.pack_propagate(False)
            mark = tk.Frame(row, bg=COL_ACCENT if on else bg, width=3)
            mark.pack(side="left", fill="y", pady=9)
            g = tk.Label(row, text=SETTINGS_ICONS.get(key, ""), bg=bg, fg=COL_ACCENT if on else COL_TEXT_DIM,
                         font=(ICON_FONT, 12), width=2, cursor="hand2")
            g.pack(side="left", padx=(10, 8))
            t = tk.Label(row, text=label, bg=bg, fg=COL_TEXT if on else COL_TEXT_DIM, anchor="w",
                         font=("Segoe UI Semibold", 10) if on else FONT, cursor="hand2")
            t.pack(side="left", fill="x", expand=True, padx=(0, 8))
            if on:
                continue
            parts = (row, mark, g, t)

            def paint(c, parts=parts):
                for w in parts:
                    w.configure(bg=c)
            for w in parts:
                w.bind("<Enter>", lambda e, p=paint: p(COL_HOVER))
                w.bind("<Leave>", lambda e, p=paint: p(COL_BG))
                w.bind("<Button-1>", lambda e, k=key: self._settings_show(k))

    def _scroll_page(self, parent, win):
        """A scrollable frame for a settings page that does not scroll by itself."""
        cv = tk.Canvas(parent, bg=COL_SURFACE, highlightthickness=0, bd=0)
        sb = self._dark_scrollbar(parent, cv)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(cv, bg=COL_SURFACE)
        wid = cv.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
        cv.bind("<Configure>", lambda e: cv.itemconfigure(wid, width=e.width))

        def wheel(e):
            if cv.yview() != (0.0, 1.0):        # nothing to scroll: keep the page still
                cv.yview_scroll(int(-e.delta / 120) * 3, "units")
        win.bind("<MouseWheel>", wheel)
        return inner

    def _build_general(self, win, pad):
        tk.Frame(win, bg=COL_SURFACE, height=10).pack()
        d = self._gen_draft
        self._setting_check(win, T("run_with_windows"), d["autostart"],
                            lambda v: d.__setitem__("autostart", bool(v)), pad)
        self._setting_check(win, T("auto_update"), d["autoupdate"],
                            lambda v: d.__setitem__("autoupdate", bool(v)), pad)
        self._setting_lang(win, pad)
        upd = tk.Label(win, text=T("check_update"), bg=COL_SURFACE, fg=COL_ACCENT,
                       font=FONT_SM, cursor="hand2")
        upd.pack(anchor="w", padx=pad, pady=(10, 4))
        upd.bind("<Button-1>", lambda e: self._check_update_bg(True))

        tk.Frame(win, bg=COL_BORDER, height=1).pack(fill="x", padx=pad, pady=14)

        tk.Label(win, text=T("credits"), bg=COL_SURFACE, fg=COL_TEXT, font=FONT,
                 justify="left").pack(anchor="w", padx=pad)
        tk.Label(win, text=T("version_label", VERSION) + "   ·   " + GITHUB_URL,
                 bg=COL_SURFACE, fg=COL_TEXT_DIM, font=FONT_SM).pack(
            anchor="w", padx=pad, pady=(2, 12))

        tk.Label(win, text=T("donate_label", DONATE_NET), bg=COL_SURFACE,
                 fg=COL_TEXT_DIM, font=FONT_SM).pack(anchor="w", padx=pad)
        drow = tk.Frame(win, bg=COL_SURFACE)
        drow.pack(fill="x", padx=pad, pady=(4, 14))
        ent = tk.Entry(drow, font=FONT_SM, bg=COL_BG, fg=COL_TEXT, relief="flat",
                       readonlybackground=COL_BG, highlightthickness=1,
                       highlightbackground=COL_BORDER)
        ent.insert(0, DONATE_ADDR)
        ent.configure(state="readonly")
        ent.pack(side="left", fill="x", expand=True, ipady=5)

        def copy_addr():
            self.root.clipboard_clear()
            self.root.clipboard_append(DONATE_ADDR)
            cbtn.configure(text=T("copied"))
            self.root.after(1200, lambda: cbtn.configure(text=T("copy")))
        cbtn = self._accent_btn(drow, T("copy"), copy_addr)
        cbtn.pack(side="left", padx=(8, 0))

    def _settings_close_win(self):
        win, self._settings_win = getattr(self, "_settings_win", None), None
        if win:
            try:
                win.destroy()
            except Exception:
                pass
        self._gen_draft = None

    def _settings_save(self):
        d = getattr(self, "_gen_draft", None) or {}
        _SETTINGS_BROKEN[0] = False          # a deliberate Save by the user may write the file
        try:
            if "autostart" in d and d["autostart"] != autostart_enabled():
                set_autostart(d["autostart"])
            if "autoupdate" in d:
                self._set_setting("autoupdate", d["autoupdate"])
            if "convert_menu" in d:
                self._set_setting("convert_menu", d["convert_menu"])
                self._apply_convert_menu()
            if "hotkey_exclude" in d:
                ex = sorted({x.lower() for x in d["hotkey_exclude"] if x})
                keep = {k: sorted(set(v)) for k, v in (d.get("hotkey_keep") or {}).items() if k in ex and v}
                self._set_setting("hotkey_keep", keep)
                self._set_setting("hotkey_exclude", ex)
                self._apply_hotkey_exclude()
        except Exception:
            log("settings save failed:\n" + traceback.format_exc())
        # each module on its own: one failing commit must not leave the others' drafts stale
        for mod in (self.voice, self.torrents, self.boxes, self.screenshot, self.recorder, self.screenrec,
                    self.macros, self.lan):
            if mod is None:
                continue
            try:
                mod.commit()
            except Exception:
                log("settings save failed (%s):\n%s" % (type(mod).__name__, traceback.format_exc()))
                try:
                    mod.discard()
                except Exception:
                    pass
        self._settings_close_win()

    def _settings_cancel(self):
        if self.voice is not None:
            self.voice.discard()
        if self.torrents is not None:
            self.torrents.discard()
        if self.boxes is not None:
            self.boxes.discard()
        if self.screenshot is not None:
            self.screenshot.discard()
        if self.recorder is not None:
            self.recorder.discard()
        if self.screenrec is not None:
            self.screenrec.discard()
        if self.macros is not None:
            self.macros.discard()
        if self.lan is not None:
            self.lan.discard()
        self._settings_close_win()

    def _info(self, title, prompt):
        win = self._dialog(title, 460, 200)
        tk.Label(win, text=prompt, bg=COL_SURFACE, fg=COL_TEXT, font=FONT,
                 justify="left", wraplength=420).pack(anchor="w", padx=18, pady=(20, 10))
        row = tk.Frame(win, bg=COL_SURFACE)
        row.pack(fill="x", padx=18, pady=16)
        self._accent_btn(row, T("ok"), win.destroy).pack(side="right")
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<Return>", lambda e: win.destroy())
        self.root.wait_window(win)

    # ===================================================================
    def run(self):
        self._hang_watch()
        self.root.mainloop()

    # ---- giving memory back (hang-watch thread, no tk) ----
    # Windows leaves pages of the start, of a closed Settings window or screenshot editor in
    # the working set until memory gets tight. When it grew by TRIM_STEP since the last trim,
    # nobody works in an HDContainer window and nothing records, the pages go back to the
    # system (they come back on use as cheap soft faults).
    TRIM_STEP = 16 * 1024 * 1024

    def _trim_memory(self):
        try:
            ws = _working_set()
            if ws <= getattr(self, "_trim_base", 0) + self.TRIM_STEP:
                return
            pid = DWORD()
            user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
            if pid.value == self.my_pid and user32.IsWindowVisible(user32.GetForegroundWindow()):
                return                       # the user works in one of our windows
            for obj, attr in ((getattr(self, "voice", None), "sess"), (getattr(self, "recorder", None), "session"),
                              (getattr(self, "screenrec", None), "session")):
                if obj is not None and getattr(obj, attr, None) is not None:
                    return
            _psapi.EmptyWorkingSet(kernel32.GetCurrentProcess())
            self._trim_base = _working_set()
            log("memory: working set %d -> %d MB" % (ws >> 20, self._trim_base >> 20))
        except Exception:
            pass

    def _hang_watch(self):
        """A frozen UI thread leaves no trace (Windows just kills the 'not responding'
        program): a thread asks the tk thread for a beat every PROBE_S (a kick, no tk
        timer) and writes the stacks of all threads into the crash log when no beat
        came for HANG_S."""
        HANG_S, PROBE_S = 20, 5
        self._beat = time.monotonic()
        self._beat_ask = False

        def beat():
            if self._beat_ask:
                self._beat_ask = False
                self._beat = time.monotonic()
        self.on_wake(beat)

        def watch():
            reported, last = False, time.monotonic()
            t_start = last
            while True:
                self._beat_ask = True
                self.kick(force=True)       # also heals a lost wake message (flag stuck)
                time.sleep(PROBE_S)
                now = time.monotonic()
                if now - t_start > 60:
                    self._trim_memory()
                if now - last > 10:            # the PC slept: not a hang
                    self._beat = now
                last = now
                stale = now - self._beat
                if stale > HANG_S and not reported:
                    reported = True
                    log("UI thread not responding for %ds: stacks in the crash log" % stale)
                    f = globals().get("_CRASHF")
                    if f:
                        try:
                            f.write("\n==== UI HANG %ds at %s ====\n" % (stale, time.strftime("%Y-%m-%d %H:%M:%S")))
                            f.flush()
                            faulthandler.dump_traceback(f, all_threads=True)
                            f.flush()
                        except Exception:
                            pass
                elif reported and stale < PROBE_S + 3:
                    reported = False
                    log("UI thread responding again")
        threading.Thread(target=watch, daemon=True, name="hdc-hang-watch").start()


class _PMC(ctypes.Structure):
    _fields_ = [("cb", DWORD), ("PageFaultCount", DWORD)] + [(n, ctypes.c_size_t) for n in (
        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
        "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]


_psapi = ctypes.WinDLL("psapi")
_psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), DWORD]
_psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
kernel32.GetCurrentProcess.restype = wintypes.HANDLE


def _working_set():
    m = _PMC()
    m.cb = ctypes.sizeof(m)
    _psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(m), m.cb)
    return m.WorkingSetSize


def _read_recovery_snapshot():
    try:
        if not os.path.exists(_RECOVERY):
            return None
        with open(_RECOVERY, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("containers") if isinstance(data, dict) else None
    except Exception:
        return None


def _restore_orphan(m):
    """Вернуть «осиротевшее» (после смерти хоста) окно в нормальный вид: снять
    владельца, обновить рамку, показать и вернуть кнопку таскбара."""
    h = m.get("hwnd")
    if not h or not user32.IsWindow(h):
        return False
    try:
        if m.get("exe") and exe_for_hwnd(h).lower() != m["exe"].lower():
            return False                  # переиспользованный hwnd — не наше окно
    except Exception:
        pass
    cur = user32.GetWindow(h, GW_OWNER)
    if cur and user32.IsWindow(cur):
        return False                      # ещё кому-то принадлежит — не трогаем
    try:
        set_owner(h, m.get("owner") or 0)
        user32.SetWindowPos(h, None, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER |
                            SWP_NOACTIVATE | SWP_FRAMECHANGED)
        user32.ShowWindow(h, SW_HIDE)
        ex = user32.GetWindowLongW(h, GWL_EXSTYLE) & 0xFFFFFFFF
        user32.SetWindowLongW(h, GWL_EXSTYLE,
                              (ex | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW)
        user32.ShowWindow(h, SW_SHOW)     # видимость + кнопка таскбара
        log("RESTORED orphan hwnd=%s" % h)
        return True
    except Exception as ex:
        log("restore orphan failed: %r" % ex)
        return False


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", DWORD), ("cntUsage", DWORD), ("th32ProcessID", DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", DWORD),
                ("cntThreads", DWORD), ("th32ParentProcessID", DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def _pid_alive(pid):
    # есть ли процесс с таким PID. Снимок Toolhelp не требует доступа к процессу,
    # поэтому работает даже там, где OpenProcess отказывает (иной токен/сессия).
    INVALID = ctypes.c_void_p(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)   # TH32CS_SNAPPROCESS
    if not snap or snap == INVALID:
        return True                       # не смогли проверить -> считаем живым
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.th32ProcessID == pid:
                return True
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
        return False
    finally:
        kernel32.CloseHandle(snap)


def _pids_of_exe(name):
    """PID всех процессов с таким именем exe (Toolhelp, без доступа к процессам)."""
    INVALID = ctypes.c_void_p(-1).value
    out = []
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == INVALID:
        return out
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == name.lower():
                out.append(pe.th32ProcessID)
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        kernel32.CloseHandle(snap)
    return out


def _run_watchdog(args):
    """Процесс-сторож (запущен через Планировщик -> ВНЕ нашего job, переживает
    наш краш). Ждёт смерти основного процесса; если это был КРАШ (снимок не
    пустой) — возвращает окна в нормальный вид СРАЗУ, без перезапуска приложения."""
    try:
        pid = int(args[args.index("--watchdog") + 1])
    except Exception:
        return
    SYNCHRONIZE = 0x00100000
    try:
        hp = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        log("watchdog waiting on pid=%s hp=%s" % (pid, hp))
        _psapi.EmptyWorkingSet(kernel32.GetCurrentProcess())     # it only waits from here on
        if hp:
            rc = kernel32.WaitForSingleObject(hp, 0xFFFFFFFF)   # ждём выхода процесса
            kernel32.CloseHandle(hp)
            log("watchdog wait returned rc=%s (main exited)" % rc)
        else:
            # OpenProcess недоступен (иной токен/сессия) -> опрос существования pid
            log("watchdog: OpenProcess failed, polling pid")
            while _pid_alive(pid):
                time.sleep(1.0)
            log("watchdog: pid gone (main exited)")
    except Exception as ex:
        log("watchdog wait failed: %r" % ex)
    time.sleep(0.5)                        # дать ОС осиротить окна умершего хоста
    try:
        conts = _read_recovery_snapshot() or []
        n = sum(len(cd.get("members", [])) for cd in conts)
        log("watchdog snapshot: %d container(s), %d member(s)" % (len(conts), n))
        for cd in conts:
            for m in cd.get("members", []):
                _restore_orphan(m)
    except Exception as ex:
        log("watchdog failed: %r" % ex)
    # убрать свою разовую задачу (её действие — wscript — давно вышло, удаление ОК)
    try:
        subprocess.run(["schtasks", "/Delete", "/TN", "HDContainer_Watchdog", "/F"],
                       creationflags=CREATE_NO_WINDOW, timeout=10)
    except Exception:
        pass


def _is_elevated():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _relaunch_unelevated():
    """Started as administrator (e.g. by an elevated Claude session): start again at
    normal rights through the shell and exit. Elevated, the boxes refuse drag-and-drop
    from Explorer (UIPI) and every program started from a box is elevated too, so voice
    input could not reach it (The Sims 4, 2026-11-15). A marker file stops a loop on
    PCs where the shell itself runs elevated (UAC off)."""
    if not getattr(sys, "frozen", False) or not _is_elevated():
        return False
    mark = os.path.join(tempfile.gettempdir(), "HDContainer_unelevate.mark")
    try:
        if time.time() - os.path.getmtime(mark) < 60:
            log("elevated start: relaunched a moment ago, staying elevated")
            return False
    except OSError:
        pass
    try:
        open(mark, "w").close()
        subprocess.Popen(["explorer.exe", sys.executable], creationflags=CREATE_NO_WINDOW)
        log("elevated start: relaunching at normal rights through explorer")
        return True
    except Exception as ex:
        log("elevated start: relaunch failed: %r" % ex)
        return False


_launch_guard = None


def _start_detached_self():
    """Start the tray app from a helper process (Explorer "Send to device" while it is closed).
    Explorer starts one helper per selected file: only the first one launches, the rest wait."""
    global _launch_guard
    _launch_guard = kernel32.CreateMutexW(None, False, "HDContainer_send_launch")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return
    try:
        if getattr(sys, "frozen", False):
            subprocess.Popen([sys.executable], creationflags=CREATE_NO_WINDOW)
        else:
            subprocess.Popen([sys.executable, os.path.abspath(sys.argv[0])], creationflags=CREATE_NO_WINDOW)
        log("send to device: the app was closed, starting it")
    except Exception as ex:
        log("send to device: start failed: %r" % ex)


def _parse_launch(argv):
    if "--launch" in argv:
        i = argv.index("--launch")
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def main():
    args = sys.argv[1:]
    # режим сторожа: ждём смерти основного процесса и возвращаем окна в норму
    if "--watchdog" in args:
        _run_watchdog(args)
        return
    # конвертация из меню Проводника: отдельный процесс со своим окошком,
    # основной экземпляр (трей) не нужен
    if "--convert" in args and convert is not None:
        i = args.index("--convert")
        if i + 2 < len(args):
            global LANG
            LANG = load_settings(probe=True).get("lang") or detect_lang()
            convert.LANG_GET = lambda: LANG
            convert.LOG = log
            convert.run_cli(args[i + 1], args[i + 2])
        return
    if "--unregister-convert" in args:          # деинсталлятор
        if convert is not None:
            try:
                convert.unregister_menu()
            except Exception as ex:
                log("unregister convert failed: %r" % ex)
        if lan_ui is not None:
            try:
                lan_ui.remove_send_menu()           # Explorer "Send to device"
            except Exception as ex:
                log("unregister send menu failed: %r" % ex)
        return
    # штатно закрыть запущенный экземпляр (для деинсталлятора): WM_CLOSE -> _quit,
    # который снимает владение со всех окон, и ждём, пока процесс действительно выйдет
    if "--quit" in args:
        h = user32.FindWindowW(None, IPC_TITLE)
        if h:
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
            for _ in range(40):
                if not user32.FindWindowW(None, IPC_TITLE):
                    break
                time.sleep(0.25)
        # подождать и сторожа (HDContainer.exe --watchdog): он ещё ~1-2с держит
        # наш exe открытым, из-за чего деинсталлятор не мог удалить файл, а
        # taskkill установщика убивал его раньше, чем он вернёт окна в норму
        me = os.getpid()
        for _ in range(24):
            if not [p for p in _pids_of_exe(os.path.basename(_app_exe())) if p != me]:
                break
            time.sleep(0.25)
        return

    if not args and _relaunch_unelevated():
        return

    # LAN link commands for the running instance: --lan pair NAME | accept CODE | open NAME | enable
    if "--lan" in args:
        i = args.index("--lan")
        cmd = " ".join(args[i + 1:i + 3]) or "settings"
        existing = user32.FindWindowW(None, IPC_TITLE)
        if args[i + 1:i + 2] == ["send"] and i + 3 < len(args):
            # Explorer "Send to device": "send <device id> <path>"; start the app if it is closed
            cmd = "send %s %s" % (args[i + 2], os.path.abspath(args[i + 3]))
            if not existing:
                _start_detached_self()
                for _ in range(120):
                    time.sleep(0.25)
                    existing = user32.FindWindowW(None, IPC_TITLE)
                    if existing:
                        time.sleep(1.0)             # let the link start (it reads the linked devices)
                        break
        if existing:
            if cmd.startswith("send "):
                # we were started by Explorer and may take the foreground: pass that right on,
                # so the file window of the device comes up in front and not behind Explorer
                try:
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(existing, ctypes.byref(pid))
                    user32.AllowSetForegroundWindow(pid.value)
                except Exception:
                    pass
            send_copydata(existing, cmd, COPYDATA_LAN)
        return

    launch_name = _parse_launch(args)
    # .torrent files opened with HDContainer (file association / "Open with")
    torrent_files = [os.path.abspath(a) for a in args
                     if a.lower().endswith(".torrent") and os.path.isfile(a)]
    # единственный экземпляр: если уже запущен — отдать ему команду и выйти
    existing = user32.FindWindowW(None, IPC_TITLE)
    if existing:
        if launch_name:
            send_copydata(existing, launch_name)
        for p in torrent_files:
            send_copydata(existing, p, COPYDATA_TORRENT)
        return
    # именованный мьютекс держим всё время работы: по нему установщик (AppMutex)
    # понимает, что программа запущена, и закрывает её перед обновлением
    try:
        kernel32.CreateMutexW(None, False, "HDContainer_singleton_mutex")
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            # гонка двух запусков (автозапуск + ярлык при входе): оба прошли
            # FindWindow до того, как первый создал окно -> второй уступает
            log("second instance (mutex) -> exit")
            for _ in range(40):
                existing = user32.FindWindowW(None, IPC_TITLE)
                if existing:
                    if launch_name:
                        send_copydata(existing, launch_name)
                    for p in torrent_files:
                        send_copydata(existing, p, COPYDATA_TORRENT)
                    return
                time.sleep(0.25)
            return
    except Exception:
        pass
    TrayApp(launch_name=launch_name, torrent_files=torrent_files).run()


if __name__ == "__main__":
    main()
