#!/usr/bin/env python3
"""PhoneCam — пульт управления камерой телефона, которая отдаётся на ПК
через scrcpy → v4l2loopback (виртуальная вебка для Discord/OBS/браузера)."""

import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

APP_ID = "xyz.konzumik.PhoneCam"
CONFIG_DIR = Path(GLib.get_user_config_dir()) / "phonecam"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
PRESETS_FILE = CONFIG_DIR / "presets.json"
CACHE_FILE = CONFIG_DIR / "cameras.json"

DEFAULTS = {
    "device": "",
    "model": "",
    "sink": "",
    "camera_id": "0",
    "facing": "back",
    "size": "1920x1080",
    "fps": 30,
    "high_speed": False,
    "zoom": 1.0,
    "torch": False,
    "rotation": 0,
    "mirror": False,
    "bitrate": 8,
    "codec": "auto",
    "buffer": 0,
    "preview": False,
    "reconnect": True,
}

PRESET_KEYS = ["camera_id", "facing", "size", "fps", "high_speed", "zoom", "torch",
               "rotation", "mirror", "bitrate", "codec", "buffer"]

DEFAULT_PRESETS = {
    "Дискорд · 720p30": {"facing": "back", "camera_id": "0", "size": "1280x720", "fps": 30,
                         "high_speed": False, "zoom": 1.0, "bitrate": 4, "codec": "auto"},
    "Стрим · 1080p60": {"facing": "back", "camera_id": "0", "size": "1920x1080", "fps": 60,
                        "high_speed": False, "zoom": 1.0, "bitrate": 12, "codec": "auto"},
    "Ультраширик · 1080p": {"facing": "back", "camera_id": "0", "size": "1920x1080", "fps": 30,
                            "high_speed": False, "zoom": 0.0, "bitrate": 10, "codec": "auto"},
    "Селфи · фронталка 1080p": {"facing": "front", "camera_id": "1", "size": "1920x1080",
                                "fps": 30, "high_speed": False, "zoom": 1.0, "bitrate": 8,
                                "codec": "auto"},
}

FACING_RU = {"back": "Основная", "front": "Фронталка", "external": "Внешняя"}
CODEC_NAMES = {"auto": "Авто", "h264": "H.264", "h265": "H.265", "vp9": "VP9",
               "vp8": "VP8", "av1": "AV1"}
# лимиты H.264 level 5.2 — OpenH264 (декодер в ffmpeg-free) дальше не декодирует
H264_MAX_MB = 36864
H264_MAX_MBPS = 2073600
ROTATIONS = [0, 90, 180, 270]

CSS = """
.hero { padding: 18px; }
.status-dot { font-size: 26px; transition: color 300ms; }
.status-stopped { color: alpha(currentColor, .3); }
.status-starting { color: @warning_color; animation: pc-pulse 0.9s ease-in-out infinite; }
.status-live { color: #e01b24; animation: pc-pulse 1.6s ease-in-out infinite; }
.status-error { color: @warning_color; }
@keyframes pc-pulse { 0% { opacity: 1; } 50% { opacity: .25; } 100% { opacity: 1; } }
.logview { font-family: monospace; font-size: 9pt; padding: 8px; }
.zoom-value { font-feature-settings: "tnum"; font-weight: bold; }
"""


# ───────────────────────── utils ─────────────────────────

def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save_json(path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        tmp.replace(path)
    except OSError:
        pass


def _nums(text):
    """'15, 30, 60' -> [15.0, 30.0, 60.0]; '0,67, 20' (локаль с запятой) -> [0.67, 20.0]"""
    out = []
    for part in re.split(r",\s+", text.strip()):
        part = part.strip().replace(",", ".")
        try:
            out.append(float(part))
        except ValueError:
            pass
    return out


def size_key(s):
    w, h = map(int, s.split("x"))
    return w * h, w


def size_label(s):
    w, h = map(int, s.split("x"))
    g = math.gcd(w, h)
    a, b = w // g, h // g
    known = {(16, 9): "16:9", (4, 3): "4:3", (1, 1): "1:1", (2, 1): "2:1", (3, 2): "3:2",
             (21, 9): "21:9", (11, 9): "11:9", (5, 4): "5:4", (85, 64): "4:3", (17, 9): "16:9",
             (64, 27): "21:9"}
    ar = known.get((a, b))
    if ar is None:
        r = w / h
        ar = min([("16:9", 16 / 9), ("4:3", 4 / 3), ("1:1", 1), ("2:1", 2), ("3:2", 1.5)],
                 key=lambda x: abs(x[1] - r))[0]
        ar = "≈" + ar
    return f"{w}×{h}  ({ar})"


def parse_cameras(text):
    cams, cur, hs = [], None, False
    for line in text.splitlines():
        m = re.search(r"--camera-id=(\S+)\s+\((.*)\)\s*$", line)
        if m:
            info = m.group(2)
            ms = re.search(r"(\d+)x(\d+)", info)
            mf = re.search(r"fps=\{([^}]*)\}", info)
            mz = re.search(r"zoom-range=\[([^\]]*)\]", info)
            zoom = _nums(mz.group(1)) if mz else []
            cur = {
                "id": m.group(1),
                "facing": info.split(",")[0].strip(),
                "max": f"{ms.group(1)}x{ms.group(2)}" if ms else "",
                "fps": sorted({int(x) for x in _nums(mf.group(1))}) if mf else [30],
                "zoom": zoom if len(zoom) == 2 and zoom[0] > 0 else [1.0, 1.0],
                "sizes": [],
                "hs_sizes": [],
            }
            cams.append(cur)
            hs = False
            continue
        if cur is None:
            continue
        if "High speed" in line:
            hs = True
            continue
        m = re.match(r"^\s*-\s*(\d+)x(\d+)(?:\s*\(fps=\{([^}]*)\}\))?", line)
        if m:
            size = f"{m.group(1)}x{m.group(2)}"
            if hs:
                fps = sorted({int(x) for x in _nums(m.group(3))}) if m.group(3) else []
                cur["hs_sizes"].append({"size": size, "fps": fps})
            elif size not in cur["sizes"]:
                cur["sizes"].append(size)
    for c in cams:
        c["sizes"].sort(key=size_key, reverse=True)
    return cams


def list_adb_devices():
    try:
        out = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True,
                             timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2 or parts[0].startswith("*"):
            continue
        serial, state = parts[0], parts[1]
        props = dict(p.split(":", 1) for p in parts[2:] if ":" in p)
        model = props.get("model", serial).replace("_", " ")
        wifi = "._tcp" in serial or re.match(r"^[\d.]+:\d+$", serial) is not None
        devs.append({"serial": serial, "state": state, "model": model,
                     "kind": "Wi-Fi" if wifi else "USB"})
    return devs


def list_sinks():
    sinks = []
    base = Path("/sys/class/video4linux")
    nodes = sorted(base.glob("video*"), key=lambda p: int(p.name[5:]) if p.name[5:].isdigit() else 0)
    for p in nodes:
        if not (p / "max_openers").exists():  # есть только у v4l2loopback
            continue
        try:
            name = (p / "name").read_text().strip()
        except OSError:
            name = p.name
        sinks.append({"dev": f"/dev/{p.name}", "name": name})
    return sinks


def device_users(dev):
    users = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    if os.readlink(f"{fd_dir}/{fd}") == dev:
                        users.add(Path(f"/proc/{pid}/comm").read_text().strip())
                        break
                except OSError:
                    pass
        except OSError:
            pass
    return sorted(users)


def pc_decoders():
    """Какие кодеки умеет декодировать libavcodec на ПК (scrcpy использует ту же либу)."""
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-decoders"], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    names, codecs = set(), set()
    for line in out.splitlines():
        m = re.match(r"^\s*V\S{5}\s+(\S+)\s+(.*)$", line)
        if not m:
            continue
        names.add(m.group(1))
        mc = re.search(r"\(codec (\w+)\)", m.group(2))
        codecs.add(mc.group(1) if mc else m.group(1))
    return {"codecs": codecs, "openh264_only": "h264" not in names and "libopenh264" in names}


def parse_encoders(text):
    enc = {}
    for m in re.finditer(r"--video-codec=(\w+)\s+--video-encoder=\S+\s+\((hw|sw)\)", text):
        codec, kind = m.group(1), m.group(2)
        if enc.get(codec) != "hw":
            enc[codec] = kind
    return enc


def macroblocks(size):
    w, h = map(int, size.split("x"))
    return math.ceil(w / 16) * math.ceil(h / 16)


def fmt_zoom(z):
    return f"{z:.2f}".rstrip("0").rstrip(".") + "×"


# ───────────────────────── window ─────────────────────────

class PhoneCamWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="PhoneCam")
        self.set_default_size(540, 880)

        self.s = {**DEFAULTS, **load_json(SETTINGS_FILE, {})}
        self.presets = load_json(PRESETS_FILE, None)
        if self.presets is None:
            self.presets = DEFAULT_PRESETS
            save_json(PRESETS_FILE, self.presets)
        self.cache = load_json(CACHE_FILE, {})
        if self.s.get("cfg_version", 1) < 2:  # v2: появился «Авто»-кодек
            self.s["codec"] = "auto"
            for name, p in self.presets.items():
                if name in DEFAULT_PRESETS and p.get("codec") == "h264":
                    p["codec"] = "auto"
            save_json(PRESETS_FILE, self.presets)
        self.s["cfg_version"] = 2
        self.decoders = pc_decoders()
        self.codecs = ["auto", "h264"]

        self.devices, self.sinks, self.cameras = [], [], []
        self.cur_sizes, self.cur_fps = [], []
        self._quiet = 0

        self.proc = None
        self.gen = 0
        self.state = "stopped"
        self.user_stop = False
        self.pending_start = False
        self.err_kind = None
        self.last_error = ""
        self.last_cmd = []
        self.retry_count = 0
        self.restart_src = 0
        self.retry_src = 0
        self.save_src = 0
        self.loading_cams = False
        self.banner_kind = None

        self._build_ui()
        self._build_actions()
        self.connect("close-request", self._on_close)
        self.set_state("stopped")
        self.refresh(fetch_cams=False)

    # ── UI ──
    def _build_ui(self):
        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                             tooltip_text="Обновить телефоны и виртуальные камеры")
        refresh.connect("clicked", lambda *_: self.refresh(fetch_cams=False))
        header.pack_start(refresh)
        self.preset_btn = Gtk.MenuButton(icon_name="starred-symbolic", tooltip_text="Пресеты")
        header.pack_end(self.preset_btn)
        tv.add_top_bar(header)

        self.banner = Adw.Banner()
        self.banner.connect("button-clicked", self._on_banner_button)
        tv.add_top_bar(self.banner)

        page = Adw.PreferencesPage()

        # hero / status
        g = Adw.PreferencesGroup()
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                       css_classes=["card", "hero"])
        top = Gtk.Box(spacing=14)
        self.dot = Gtk.Label(label="●", css_classes=["status-dot"], valign=Gtk.Align.CENTER)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                      valign=Gtk.Align.CENTER)
        self.st_title = Gtk.Label(xalign=0, css_classes=["title-2"])
        self.st_sub = Gtk.Label(xalign=0, wrap=True, css_classes=["dim-label"])
        col.append(self.st_title)
        col.append(self.st_sub)
        top.append(self.dot)
        top.append(col)
        self.go_btn = Gtk.Button(css_classes=["pill"], height_request=44)
        self.go_btn.connect("clicked", self._on_go)
        hero.append(top)
        hero.append(self.go_btn)
        g.add(hero)
        page.add(g)

        # подключение
        g = Adw.PreferencesGroup(title="Подключение")
        self.row_device = Adw.ComboRow(title="Телефон", model=Gtk.StringList())
        self.row_device.connect("notify::selected", self._on_device_changed)
        self.row_sink = Adw.ComboRow(title="Виртуальная камера",
                                     subtitle="так она будет называться в Discord/OBS",
                                     model=Gtk.StringList())
        self.row_sink.connect("notify::selected", self._changed)
        g.add(self.row_device)
        g.add(self.row_sink)
        page.add(g)

        # камера
        g = Adw.PreferencesGroup(title="Камера")
        hs = Gtk.Box(spacing=6)
        self.cam_spinner = Adw.Spinner(visible=False)
        reread = Gtk.Button(icon_name="view-refresh-symbolic", css_classes=["flat"],
                            tooltip_text="Заново считать камеры с телефона")
        reread.connect("clicked", lambda *_: self.fetch_cameras(force=True))
        hs.append(self.cam_spinner)
        hs.append(reread)
        g.set_header_suffix(hs)

        self.row_cam = Adw.ComboRow(title="Объектив", model=Gtk.StringList())
        self.row_cam.connect("notify::selected", self._on_cam_changed)
        self.row_hs = Adw.SwitchRow(title="Скоростная съёмка",
                                    subtitle="120/240 fps, только 720p/1080p")
        self.row_hs.connect("notify::active", self._on_hs_changed)
        self.row_size = Adw.ComboRow(title="Разрешение", model=Gtk.StringList())
        self.row_size.connect("notify::selected", self._on_size_changed)
        self.row_fps = Adw.ComboRow(title="Частота кадров", model=Gtk.StringList())
        self.row_fps.connect("notify::selected", self._changed)

        zr = Adw.PreferencesRow(activatable=False)
        zb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=12,
                     margin_bottom=8, margin_start=12, margin_end=12)
        zh = Gtk.Box(spacing=8)
        zt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        zt.append(Gtk.Label(label="Зум", xalign=0))
        zt.append(Gtk.Label(label="меньше 1× — ультраширик, дальше — телевик и цифра",
                            xalign=0, wrap=True, css_classes=["dim-label", "caption"]))
        self.zoom_lbl = Gtk.Label(css_classes=["title-3", "zoom-value"])
        zreset = Gtk.Button(icon_name="edit-undo-symbolic", css_classes=["flat", "circular"],
                            valign=Gtk.Align.CENTER, tooltip_text="Сбросить зум")
        zreset.connect("clicked", lambda *_: self._set_zoom(1.0))
        zh.append(zt)
        zh.append(self.zoom_lbl)
        zh.append(zreset)
        self.zoom_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.005)
        self.zoom_scale.set_draw_value(False)
        self.zoom_scale.connect("value-changed", self._on_zoom_changed)
        zb.append(zh)
        zb.append(self.zoom_scale)
        zr.set_child(zb)

        self.row_torch = Adw.SwitchRow(title="Фонарик")
        self.row_torch.connect("notify::active", self._changed)
        for r in (self.row_cam, self.row_hs, self.row_size, self.row_fps, zr, self.row_torch):
            g.add(r)
        page.add(g)

        # картинка
        g = Adw.PreferencesGroup(title="Картинка")
        self.row_rot = Adw.ComboRow(title="Поворот",
                                    model=Gtk.StringList.new([f"{r}°" for r in ROTATIONS]))
        self.row_rot.connect("notify::selected", self._changed)
        self.row_mirror = Adw.SwitchRow(title="Зеркало", subtitle="отразить по горизонтали")
        self.row_mirror.connect("notify::active", self._changed)
        g.add(self.row_rot)
        g.add(self.row_mirror)
        page.add(g)

        # поток
        g = Adw.PreferencesGroup(title="Поток")
        self.row_bitrate = Adw.SpinRow.new_with_range(1, 60, 1)
        self.row_bitrate.set_title("Битрейт, Мбит/с")
        self.row_bitrate.set_subtitle("по Wi-Fi лучше 4–10, по кабелю можно больше")
        self.row_bitrate.connect("notify::value", self._changed)
        self.row_codec = Adw.ComboRow(title="Кодек", model=Gtk.StringList())
        self.row_codec.connect("notify::selected", self._changed)
        self.row_buffer = Adw.SpinRow.new_with_range(0, 1000, 10)
        self.row_buffer.set_title("Буфер, мс")
        self.row_buffer.set_subtitle("сглаживает рывки по Wi-Fi ценой задержки")
        self.row_buffer.connect("notify::value", self._changed)
        self.row_preview = Adw.SwitchRow(title="Окно предпросмотра",
                                         subtitle="показывать картинку ещё и в окне scrcpy")
        self.row_preview.connect("notify::active", self._changed)
        self.row_reconnect = Adw.SwitchRow(title="Автопереподключение",
                                           subtitle="если телефон отвалился — поднять заново")
        self.row_reconnect.connect("notify::active", self._changed)
        for r in (self.row_bitrate, self.row_codec, self.row_buffer, self.row_preview,
                  self.row_reconnect):
            g.add(r)
        page.add(g)

        # лог
        g = Adw.PreferencesGroup()
        exp = Adw.ExpanderRow(title="Лог scrcpy", subtitle="и команда, которой всё запущено")
        lb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6,
                     margin_bottom=6, margin_start=6, margin_end=6)
        self.logbuf = Gtk.TextBuffer()
        logview = Gtk.TextView(buffer=self.logbuf, editable=False, monospace=True,
                               wrap_mode=Gtk.WrapMode.WORD_CHAR, css_classes=["logview"])
        self.logscroll = Gtk.ScrolledWindow(child=logview, min_content_height=220)
        copy = Gtk.Button(label="Скопировать команду", halign=Gtk.Align.END,
                          css_classes=["flat"])
        copy.connect("clicked", self._copy_cmd)
        lb.append(self.logscroll)
        lb.append(copy)
        exp.add_row(lb)
        g.add(exp)
        page.add(g)

        tv.set_content(page)
        self.toasts.set_child(tv)
        self.set_content(self.toasts)
        self._apply_settings_to_static_widgets()

    def _build_actions(self):
        a = Gio.SimpleAction.new("preset-load", GLib.VariantType.new("s"))
        a.connect("activate", lambda _a, v: self.apply_preset(v.get_string()))
        self.add_action(a)
        a = Gio.SimpleAction.new("preset-delete", GLib.VariantType.new("s"))
        a.connect("activate", lambda _a, v: self.delete_preset(v.get_string()))
        self.add_action(a)
        a = Gio.SimpleAction.new("preset-save", None)
        a.connect("activate", lambda *_: self.ask_save_preset())
        self.add_action(a)
        self._rebuild_preset_menu()

    def _rebuild_preset_menu(self):
        menu = Gio.Menu()
        load = Gio.Menu()
        for name in self.presets:
            it = Gio.MenuItem.new(name, None)
            it.set_action_and_target_value("win.preset-load", GLib.Variant.new_string(name))
            load.append_item(it)
        menu.append_section("Пресеты", load)
        tail = Gio.Menu()
        tail.append("Сохранить текущие настройки…", "win.preset-save")
        if self.presets:
            dele = Gio.Menu()
            for name in self.presets:
                it = Gio.MenuItem.new(name, None)
                it.set_action_and_target_value("win.preset-delete",
                                               GLib.Variant.new_string(name))
                dele.append_item(it)
            tail.append_submenu("Удалить пресет", dele)
        menu.append_section(None, tail)
        self.preset_btn.set_menu_model(menu)

    @contextmanager
    def quiet(self):
        self._quiet += 1
        try:
            yield
        finally:
            self._quiet -= 1

    def toast(self, text, timeout=4):
        t = Adw.Toast.new(text)
        t.set_timeout(timeout)
        self.toasts.add_toast(t)

    # ── состояние ──
    def set_state(self, state, title=None, sub=None):
        self.state = state
        for c in ("status-stopped", "status-starting", "status-live", "status-error"):
            self.dot.remove_css_class(c)
        cls = {"stopped": "status-stopped", "starting": "status-starting",
               "reconnecting": "status-starting", "stopping": "status-starting",
               "live": "status-live", "error": "status-error"}[state]
        self.dot.add_css_class(cls)
        default_title = {"stopped": "Выключено", "starting": "Запускаю…",
                         "reconnecting": "Переподключаюсь…", "stopping": "Останавливаю…",
                         "live": "В эфире", "error": "Не завелось"}[state]
        self.st_title.set_label(title or default_title)
        self.st_sub.set_label(sub if sub is not None else self.summary())
        for c in ("suggested-action", "destructive-action"):
            self.go_btn.remove_css_class(c)
        if state in ("stopped", "error"):
            self.go_btn.set_label("Запустить камеру")
            self.go_btn.add_css_class("suggested-action")
        elif state == "reconnecting":
            self.go_btn.set_label("Перестать переподключаться")
        else:
            self.go_btn.set_label("Остановить")
            self.go_btn.add_css_class("destructive-action")
        self._update_go_sensitive()

    def _update_go_sensitive(self):
        ok = self.state not in ("stopped", "error") or bool(self.build_cmd())
        self.go_btn.set_sensitive(ok and self.state != "stopping")

    def summary(self):
        dev = self.cur_device()
        cam = self.cur_camera()
        sink = self.cur_sink()
        if not dev:
            return "Телефон не найден — включи «Беспроводную отладку» или воткни кабель"
        if not cam:
            return f"{dev['model']} — читаю камеры…" if self.loading_cams else \
                f"{dev['model']} — камеры не считаны"
        if not sink:
            return "Нет виртуальной камеры (v4l2loopback)"
        s = self.read_settings()
        parts = [FACING_RU.get(cam["facing"], cam["facing"]).lower(),
                 s["size"].replace("x", "×"), f"{s['fps']} fps"]
        if abs(s["zoom"] - 1) > 1e-3:
            parts.append(fmt_zoom(s["zoom"]))
        if s["torch"]:
            parts.append("фонарик")
        codec, why = self.resolve_codec(s) if self.cur_sizes else ("h264", None)
        if codec != "h264":
            parts.append(CODEC_NAMES.get(codec, codec))
        self.row_codec.set_subtitle(f"сейчас {CODEC_NAMES.get(codec, codec)}: {why}"
                                    if why and s["codec"] == "auto" else "")
        return f"{dev['model']} ({dev['kind']}) · " + " · ".join(parts) + f"  →  {sink['name']}"

    # ── текущие значения ──
    def cur_device(self):
        i = self.row_device.get_selected()
        return self.devices[i] if 0 <= i < len(self.devices) else None

    def cur_sink(self):
        i = self.row_sink.get_selected()
        return self.sinks[i] if 0 <= i < len(self.sinks) else None

    def cur_camera(self):
        i = self.row_cam.get_selected()
        return self.cameras[i] if 0 <= i < len(self.cameras) else None

    def cur_zoom(self):
        z = 2 ** self.zoom_scale.get_value()
        cam = self.cur_camera()
        lo, hi = cam["zoom"] if cam else (1.0, 1.0)
        for snap in (lo, 1, 2, 4, 5, 10, hi):
            if snap > 0 and abs(math.log2(z) - math.log2(snap)) < 0.035:
                z = snap
        return round(min(max(z, lo), hi), 2)

    def read_settings(self):
        s = dict(self.s)
        dev, sink, cam = self.cur_device(), self.cur_sink(), self.cur_camera()
        if dev:
            s["device"], s["model"] = dev["serial"], dev["model"]
        if sink:
            s["sink"] = sink["dev"]
        if cam:
            s["camera_id"], s["facing"] = cam["id"], cam["facing"]
            i = self.row_size.get_selected()
            if 0 <= i < len(self.cur_sizes):
                s["size"] = self.cur_sizes[i]
            i = self.row_fps.get_selected()
            if 0 <= i < len(self.cur_fps):
                s["fps"] = self.cur_fps[i]
            s["zoom"] = self.cur_zoom()
        s["high_speed"] = self.row_hs.get_active()
        s["torch"] = self.row_torch.get_active()
        s["rotation"] = ROTATIONS[max(0, self.row_rot.get_selected())]
        s["mirror"] = self.row_mirror.get_active()
        s["bitrate"] = int(self.row_bitrate.get_value())
        i = self.row_codec.get_selected()
        s["codec"] = self.codecs[i] if 0 <= i < len(self.codecs) else "auto"
        s["buffer"] = int(self.row_buffer.get_value())
        s["preview"] = self.row_preview.get_active()
        s["reconnect"] = self.row_reconnect.get_active()
        return s

    # ── заполнение виджетов ──
    def _apply_settings_to_static_widgets(self):
        s = self.s
        with self.quiet():
            self.row_hs.set_active(bool(s["high_speed"]))
            self.row_torch.set_active(bool(s["torch"]))
            self.row_rot.set_selected(ROTATIONS.index(s["rotation"])
                                      if s["rotation"] in ROTATIONS else 0)
            self.row_mirror.set_active(bool(s["mirror"]))
            self.row_bitrate.set_value(s["bitrate"])
            self._populate_codecs()
            self.row_buffer.set_value(s["buffer"])
            self.row_preview.set_active(bool(s["preview"]))
            self.row_reconnect.set_active(bool(s["reconnect"]))

    def phone_encoders(self):
        dev = self.cur_device()
        return self.cache.get("_encoders", {}).get(dev["model"]) if dev else None

    def available_codecs(self):
        enc = self.phone_encoders() or {"h264": "hw", "h265": "hw"}
        dec = self.decoders["codecs"] if self.decoders else {"h264"}
        order = ["h264", "h265", "vp9", "av1", "vp8"]
        return [c for c in order if c in enc and (c if c != "h265" else "hevc") in dec]

    def h264_ok(self, size, fps):
        if not (self.decoders and self.decoders["openh264_only"]):
            return True
        mb = macroblocks(size)
        return mb <= H264_MAX_MB and mb * fps <= H264_MAX_MBPS

    def resolve_codec(self, s):
        """'auto' → конкретный кодек; возвращает (codec, причина или None)."""
        avail = self.available_codecs()
        if s["codec"] != "auto" and s["codec"] in avail:
            return s["codec"], None
        if "h264" in avail and self.h264_ok(s["size"], s["fps"]):
            return "h264", None
        enc = self.phone_encoders() or {}
        for c in sorted([c for c in ("vp9", "h265", "av1") if c in avail],
                        key=lambda c: enc.get(c) != "hw"):
            return c, "H.264 на этом ПК такое разрешение не декодирует"
        return "h264", None

    def _populate_codecs(self):
        self.codecs = ["auto"] + self.available_codecs()
        enc = self.phone_encoders() or {}
        labels = ["Авто — H.264, а где он не тянет — VP9"]
        for c in self.codecs[1:]:
            note = ""
            if c == "h264" and self.decoders and self.decoders["openh264_only"]:
                note = " — до ~4032×2268 (OpenH264)"
            elif enc.get(c) == "sw":
                note = " — на телефоне программный, медленно"
            labels.append(CODEC_NAMES.get(c, c) + note)
        with self.quiet():
            self.row_codec.set_model(Gtk.StringList.new(labels))
            want = self.s.get("codec", "auto")
            self.row_codec.set_selected(self.codecs.index(want) if want in self.codecs else 0)

    def _populate_devices(self, devs):
        self.devices = devs
        labels = []
        for d in devs:
            extra = "" if d["state"] == "device" else \
                {"unauthorized": " — разреши отладку на телефоне", "offline": " — офлайн"}.get(
                    d["state"], f" — {d['state']}")
            labels.append(f"{d['model']} · {d['kind']}{extra}")
        with self.quiet():
            self.row_device.set_model(Gtk.StringList.new(labels or ["— нет устройств —"]))
            idx = next((i for i, d in enumerate(devs) if d["serial"] == self.s["device"]), None)
            if idx is None:
                idx = next((i for i, d in enumerate(devs) if d["model"] == self.s["model"]), 0)
            self.row_device.set_selected(idx)
        self.row_device.set_subtitle("" if devs else "adb не видит телефон")
        self._populate_codecs()

    def _populate_sinks(self, sinks):
        self.sinks = sinks
        with self.quiet():
            self.row_sink.set_model(Gtk.StringList.new(
                [f"{s['name']}  ({s['dev']})" for s in sinks] or ["— нет —"]))
            idx = next((i for i, s in enumerate(sinks) if s["dev"] == self.s["sink"]), None)
            if idx is None:  # первый запуск — берём вебку, которую никто не держит
                idx = next((i for i, s in enumerate(sinks) if not device_users(s["dev"])), 0)
            self.row_sink.set_selected(idx)
        if not sinks:
            self.banner.set_title("Нет виртуальных камер — модуль v4l2loopback не загружен")
            self.banner.set_button_label("Как починить")
            self.banner_kind = "nosink"
            self.banner.set_revealed(True)
        elif self.banner_kind == "nosink":
            self._hide_banner()

    def _populate_cameras(self, cams):
        self.cameras = cams
        with self.quiet():
            labels = []
            for c in cams:
                try:
                    w, h = map(int, c["max"].split("x"))
                    mp = " · " + f"{w * h / 1e6:.1f}".rstrip("0").rstrip(".") + " Мп"
                except ValueError:
                    mp = ""
                labels.append(f"{FACING_RU.get(c['facing'], c['facing'])}{mp}")
            self.row_cam.set_model(Gtk.StringList.new(labels or ["— не считаны —"]))
            idx = next((i for i, c in enumerate(cams) if c["id"] == str(self.s["camera_id"])
                        and c["facing"] == self.s["facing"]), None)
            if idx is None:
                idx = next((i for i, c in enumerate(cams) if c["facing"] == self.s["facing"]), 0)
            self.row_cam.set_selected(idx)
            self._populate_for_camera()

    def _populate_for_camera(self):
        cam = self.cur_camera()
        with self.quiet():
            if not cam:
                self.cur_sizes, self.cur_fps = [], []
                self.row_size.set_model(Gtk.StringList())
                self.row_fps.set_model(Gtk.StringList())
                return
            has_hs = bool(cam["hs_sizes"])
            self.row_hs.set_sensitive(has_hs)
            if not has_hs:
                self.row_hs.set_active(False)
            if self.row_hs.get_active():
                self.cur_sizes = [h["size"] for h in cam["hs_sizes"]]
            else:
                self.cur_sizes = list(cam["sizes"])
            self.row_size.set_model(Gtk.StringList.new([size_label(x) for x in self.cur_sizes]))
            want = self.s["size"]
            idx = self.cur_sizes.index(want) if want in self.cur_sizes else (
                self.cur_sizes.index("1920x1080") if "1920x1080" in self.cur_sizes else 0)
            self.row_size.set_selected(idx)
            self._populate_fps()

            lo, hi = cam["zoom"]
            self.zoom_scale.clear_marks()
            self.zoom_scale.set_range(math.log2(lo), math.log2(hi) if hi > lo else math.log2(lo) + 1e-3)
            self.zoom_scale.set_sensitive(hi > lo)
            for m in sorted({lo, 1, 2, 5, 10, hi}):
                if lo <= m <= hi:
                    self.zoom_scale.add_mark(math.log2(m), Gtk.PositionType.BOTTOM, fmt_zoom(m))
            z = self.s["zoom"]
            z = lo if z <= 0 else min(max(z, lo), hi)  # 0 в пресете = «самый широкий»
            self.zoom_scale.set_value(math.log2(z))
            self.zoom_lbl.set_label(fmt_zoom(self.cur_zoom()))

    def _populate_fps(self):
        cam = self.cur_camera()
        if not cam:
            return
        with self.quiet():
            if self.row_hs.get_active():
                i = self.row_size.get_selected()
                hs = cam["hs_sizes"][i] if 0 <= i < len(cam["hs_sizes"]) else {"fps": [120]}
                self.cur_fps = hs["fps"] or [120]
            else:
                self.cur_fps = cam["fps"] or [30]
            self.row_fps.set_model(Gtk.StringList.new([f"{f} fps" for f in self.cur_fps]))
            want = int(self.s["fps"])
            idx = self.cur_fps.index(want) if want in self.cur_fps else (
                self.cur_fps.index(30) if 30 in self.cur_fps else len(self.cur_fps) - 1)
            self.row_fps.set_selected(idx)

    # ── обновление данных ──
    def refresh(self, fetch_cams=False, then=None):
        def work():
            devs = list_adb_devices()
            sinks = list_sinks()
            GLib.idle_add(done, devs, sinks)

        def done(devs, sinks):
            if devs is None:
                self.toast("adb не запускается — он вообще установлен?")
                devs = []
            self._populate_devices(devs)
            self._populate_sinks(sinks)
            self.fetch_cameras(force=fetch_cams)
            self.set_state(self.state, *self._state_texts())
            if then:
                then()
            return False

        threading.Thread(target=work, daemon=True).start()

    def _state_texts(self):
        # при обновлении списка не затираем текст ошибки
        if self.state in ("error", "reconnecting"):
            return self.st_title.get_label(), self.st_sub.get_label()
        return None, None

    def fetch_cameras(self, force=False):
        dev = self.cur_device()
        if not dev or dev["state"] != "device":
            self._populate_cameras([])
            self._update_go_sensitive()
            return
        cached = self.cache.get(dev["model"])
        if cached and dev["model"] not in self.cache.get("_encoders", {}):
            force = True  # старый кэш без списка кодеков — перечитаем один раз
        if cached and not force:
            self._populate_cameras(cached)
            self._update_go_sensitive()
            if self.state in ("stopped", "live"):
                self.set_state(self.state)
            return
        if self.loading_cams:
            return
        if self.state in ("starting", "live", "stopping"):
            self.toast("Камеры перечитываю только когда трансляция выключена")
            return
        self.loading_cams = True
        self.cam_spinner.set_visible(True)
        serial, model = dev["serial"], dev["model"]

        def work():
            try:
                r = subprocess.run(["scrcpy", "-s", serial, "--list-camera-sizes"],
                                   capture_output=True, text=True, timeout=40)
                out = r.stdout + r.stderr
                r2 = subprocess.run(["scrcpy", "-s", serial, "--list-encoders"],
                                    capture_output=True, text=True, timeout=40)
                enc = parse_encoders(r2.stdout + r2.stderr)
                if enc:
                    GLib.idle_add(self._set_encoders, model, enc)
            except (OSError, subprocess.TimeoutExpired) as e:
                out = f"ERROR: {e}"
            GLib.idle_add(done, out)

        def done(out):
            self.loading_cams = False
            self.cam_spinner.set_visible(False)
            cams = parse_cameras(out)
            if cams:
                self.cache[model] = cams
                save_json(CACHE_FILE, self.cache)
                self._populate_cameras(cams)
            else:
                self.log("Не удалось считать камеры:\n" + out.strip())
                self.toast("Не смог считать камеры с телефона — подробности в логе")
                self._populate_cameras(cached or [])
            self._update_go_sensitive()
            if self.state in ("stopped", "live"):
                self.set_state(self.state)
            return False

        if self.state in ("stopped", "error"):
            self.st_sub.set_label(f"{model} — читаю камеры…")
        threading.Thread(target=work, daemon=True).start()

    # ── обработчики настроек ──
    def _set_encoders(self, model, enc):
        self.cache.setdefault("_encoders", {})[model] = enc
        save_json(CACHE_FILE, self.cache)
        self._populate_codecs()
        return False

    def _on_device_changed(self, *_):
        if self._quiet:
            return
        self._populate_codecs()
        self.fetch_cameras()
        self._changed()

    def _on_cam_changed(self, *_):
        if self._quiet:
            return
        cam = self.cur_camera()
        if cam:
            self.s["camera_id"], self.s["facing"] = cam["id"], cam["facing"]
        self._populate_for_camera()
        self._changed()

    def _on_hs_changed(self, *_):
        if self._quiet:
            return
        if self.row_hs.get_active():
            self.s["fps"] = 120
            self.s["size"] = "1920x1080"
        else:
            self.s["fps"] = 30
        self._populate_for_camera()
        self._changed()

    def _on_size_changed(self, *_):
        if self._quiet:
            return
        if self.row_hs.get_active():
            self._populate_fps()
        self._changed()

    def _on_zoom_changed(self, *_):
        self.zoom_lbl.set_label(fmt_zoom(self.cur_zoom()))
        if not self._quiet:
            self._changed()

    def _set_zoom(self, z):
        cam = self.cur_camera()
        if cam:
            lo, hi = cam["zoom"]
            self.zoom_scale.set_value(math.log2(min(max(z, lo), hi)))

    def _changed(self, *_):
        if self._quiet:
            return
        self.s = self.read_settings()
        if self.save_src:
            GLib.source_remove(self.save_src)
        self.save_src = GLib.timeout_add(400, self._save_settings)
        if self.state in ("live", "starting"):
            if self.restart_src:
                GLib.source_remove(self.restart_src)
            self.restart_src = GLib.timeout_add(750, self._do_restart)
            self.st_sub.set_label("применю через секунду…")
        elif self.state == "reconnecting":
            pass
        else:
            self.set_state(self.state, *self._state_texts())

    def _save_settings(self):
        self.save_src = 0
        save_json(SETTINGS_FILE, self.s)
        return False

    def _do_restart(self):
        self.restart_src = 0
        if self.state in ("live", "starting"):
            self.stop(then_start=True)
        return False

    # ── запуск/остановка ──
    def build_cmd(self):
        dev, sink, cam = self.cur_device(), self.cur_sink(), self.cur_camera()
        if not (dev and sink and cam and dev["state"] == "device" and self.cur_sizes):
            return []
        s = self.read_settings()
        cmd = ["scrcpy", "-s", dev["serial"], "--video-source=camera",
               f"--camera-id={cam['id']}", f"--camera-size={s['size']}",
               f"--camera-fps={s['fps']}", "--no-audio", f"--v4l2-sink={sink['dev']}",
               f"--video-bit-rate={s['bitrate']}M",
               f"--video-codec={self.resolve_codec(s)[0]}"]
        if s["high_speed"]:
            cmd.append("--camera-high-speed")
        if abs(s["zoom"] - 1) > 1e-3:
            cmd.append(f"--camera-zoom={s['zoom']:.2f}")
        if s["torch"]:
            cmd.append("--camera-torch")
        if s["rotation"] or s["mirror"]:
            cmd.append(f"--capture-orientation={'flip' if s['mirror'] else ''}{s['rotation']}")
        if s["buffer"]:
            cmd.append(f"--v4l2-buffer={s['buffer']}")
        if s["preview"]:
            cmd.append("--window-title=PhoneCam · предпросмотр")
        else:
            cmd.append("--no-window")
        return cmd

    def _on_go(self, *_):
        if self.state in ("stopped", "error"):
            self.retry_count = 0
            self.start()
        elif self.state == "reconnecting":
            self._cancel_retry()
            self.set_state("stopped")
        else:
            self.stop()

    def _cancel_retry(self):
        if self.retry_src:
            GLib.source_remove(self.retry_src)
            self.retry_src = 0

    def start(self):
        if self.proc:
            return
        self._cancel_retry()
        cmd = self.build_cmd()
        if not cmd:
            self.set_state("error", sub="Не хватает данных: телефон, камера или виртуальная камера")
            return
        sink = self.cur_sink()["dev"]
        busy = device_users(sink)
        if busy:
            self.log(f"⚠ {sink} уже открыт в: {', '.join(busy)}")
        self.gen += 1
        gen = self.gen
        self.user_stop = False
        self.pending_start = False
        self.err_kind = None
        self.last_error = ""
        self.last_cmd = cmd
        self.log("$ " + shlex.join(cmd))
        self.set_state("starting")
        try:
            # scrcpy буферизует stdout в pipe — без stdbuf статус узнаём только на выходе
            line_buf = ["stdbuf", "-oL", "-eL"] if shutil.which("stdbuf") else []
            proc = subprocess.Popen(line_buf + cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, bufsize=1,
                                    start_new_session=True)
        except OSError as e:
            self.set_state("error", sub=f"scrcpy не запустился: {e}")
            return
        self.proc = proc
        threading.Thread(target=self._reader, args=(proc, gen), daemon=True).start()
        GLib.timeout_add(7000, self._confirm_live, gen)  # подстраховка, если строку не поймали

    def _reader(self, proc, gen):
        for line in proc.stdout:
            GLib.idle_add(self._on_line, line.rstrip("\n"), gen)
        rc = proc.wait()
        GLib.idle_add(self._on_exit, rc, gen)

    def _on_line(self, line, gen):
        if gen != self.gen or not line.strip():
            return False
        if "Could not disable minimize on focus loss" in line or "file pushed" in line:
            return False
        self.log(line)
        low = line.lower()
        if "v4l2 sink started" in low:
            GLib.timeout_add(1500, self._confirm_live, gen)
        elif "failed to write header" in low or "could not send frame to v4l2" in low \
                or "vidioc" in low:
            if self.err_kind != "sink":
                self.err_kind = "sink"
                self._kill(gen)
        elif "decoder error" in low or "decoding (video) failed" in low \
                or "decodeframe failed" in low:
            if self.err_kind != "decoder":
                self.err_kind = "decoder"
                self._kill(gen)
        elif "could not find any adb device" in low or "device disconnected" in low \
                or "server connection failed" in low or "could not connect" in low:
            self.err_kind = self.err_kind or "conn"
        elif "camera" in low and ("error" in low or "disconnect" in low or "in use" in low):
            self.err_kind = self.err_kind or "camera"
            self.last_error = line.split("ERROR:", 1)[-1].strip()
        elif line.startswith("ERROR:") or "] ERROR:" in line:
            self.last_error = line.split("ERROR:", 1)[-1].strip()
        return False

    def _confirm_live(self, gen):
        if gen == self.gen and self.state == "starting" and self.err_kind is None and self.proc:
            self.retry_count = 0
            self.set_state("live")
            GLib.timeout_add(1500, self._check_format, gen)
        return False

    def _check_format(self, gen):
        """v4l2loopback не даёт сменить разрешение, пока вебку кто-то читает: тогда
        кадры нового размера пишутся в буфер старого и получается зелёная каша."""
        if gen != self.gen or self.state != "live":
            if self.banner_kind == "stuck":
                self._hide_banner()
            return False
        sink = self.cur_sink()
        s = self.read_settings()
        try:
            fmt = Path(f"/sys/class/video4linux/{Path(sink['dev']).name}/format").read_text()
            m = re.search(r"(\d+)x(\d+)", fmt)
            cur = (int(m.group(1)), int(m.group(2))) if m else None
        except (OSError, TypeError):
            cur = None
        w, h = map(int, s["size"].split("x"))
        want = (h, w) if s["rotation"] in (90, 270) else (w, h)
        if cur and cur != want:
            if self.banner_kind != "stuck":
                users = [u for u in device_users(sink["dev"]) if u != "scrcpy"]
                who = ", ".join(users) or "другая программа"
                self.banner.set_title(
                    f"Вебка застряла в {cur[0]}×{cur[1]} вместо {want[0]}×{want[1]} — её держит "
                    f"{who}, там будет каша. Выключи камеру в {who}, нажми «Перезапустить», "
                    "потом включи обратно.")
                self.banner.set_button_label("Перезапустить")
                self.banner_kind = "stuck"
                self.banner.set_revealed(True)
                self.log(f"⚠ формат вебки {cur[0]}x{cur[1]}, а камера отдаёт {want[0]}x{want[1]}")
        elif self.banner_kind == "stuck":
            self._hide_banner()
        return True  # проверяем дальше, пока этот запуск в эфире

    def _hide_banner(self):
        self.banner.set_revealed(False)
        self.banner_kind = None

    def _kill(self, gen):
        proc = self.proc
        if proc and gen == self.gen:
            try:
                os.killpg(proc.pid, signal.SIGINT)
            except OSError:
                pass

    def stop(self, then_start=False):
        if self.restart_src:
            GLib.source_remove(self.restart_src)
            self.restart_src = 0
        if not self.proc:
            if then_start:
                self.start()
            return
        self.user_stop = True
        self.pending_start = then_start
        self.set_state("stopping", title="Применяю…" if then_start else None)
        proc = self.proc

        def work():
            for sig, wait in ((signal.SIGINT, 4), (signal.SIGTERM, 2), (signal.SIGKILL, 2)):
                try:
                    os.killpg(proc.pid, sig)
                except OSError:
                    return
                try:
                    proc.wait(wait)
                    return
                except subprocess.TimeoutExpired:
                    continue

        threading.Thread(target=work, daemon=True).start()

    def _on_exit(self, rc, gen):
        if gen != self.gen:
            return False
        self.proc = None
        self.log(f"— scrcpy завершился (код {rc})")
        if self.user_stop:
            self.user_stop = False
            if self.pending_start:
                self.pending_start = False
                self.start()
            else:
                self.set_state("stopped")
            return False

        sink = self.cur_sink()
        if self.err_kind == "sink":
            users = device_users(sink["dev"]) if sink else []
            who = f" Её сейчас держит: {', '.join(users)}." if users else ""
            self.set_state("error", title="Виртуальная камера занята",
                           sub=f"{sink['dev'] if sink else ''} открыта в другой программе "
                               f"без потока.{who} Отключи там эту камеру (в OBS — выключи "
                               "источник), запусти тут, потом включи обратно. "
                               "Или выбери другую виртуальную камеру.")
            return False
        if self.err_kind == "decoder":
            self.set_state("error", title="ПК не может декодировать поток",
                           sub="ffmpeg на этом ПК не тянет такое разрешение в выбранном кодеке. "
                               "Поставь «Кодек: Авто» или VP9, либо разрешение поменьше.")
            return False
        if self.err_kind == "camera":
            self.set_state("error", title="Камера телефона занята",
                           sub=f"{self.last_error or 'Ошибка камеры'}. Закрой приложение камеры "
                               "на телефоне и попробуй ещё раз.")
            return False
        if self.row_reconnect.get_active() and self.err_kind in (None, "conn"):
            self.retry_count += 1
            delay = min(2 + 2 * (self.retry_count - 1), 10)
            why = "Телефон отвалился" if self.err_kind == "conn" else \
                (self.last_error or "scrcpy завершился")
            self.set_state("reconnecting",
                           sub=f"{why}. Попытка {self.retry_count} через {delay} с…")
            self.retry_src = GLib.timeout_add_seconds(delay, self._retry)
            return False
        msg = {"conn": "Телефон не найден по adb. Проверь «Беспроводную отладку» или кабель."}.get(
            self.err_kind, self.last_error or f"scrcpy вышел с кодом {rc}")
        self.set_state("error", sub=msg)
        return False

    def _retry(self):
        self.retry_src = 0
        if self.state != "reconnecting":
            return False

        def after():
            if self.state != "reconnecting":
                return
            if self.build_cmd():
                self.start()
            else:
                self._on_exit_no_device()

        self.refresh(then=after)
        return False

    def _on_exit_no_device(self):
        self.retry_count += 1
        delay = min(2 + 2 * (self.retry_count - 1), 10)
        self.set_state("reconnecting",
                       sub=f"Телефона пока нет в adb. Попытка {self.retry_count} через {delay} с…")
        self.retry_src = GLib.timeout_add_seconds(delay, self._retry)

    # ── пресеты ──
    def apply_preset(self, name):
        p = self.presets.get(name)
        if not p:
            return
        self.s.update({k: v for k, v in p.items() if k in PRESET_KEYS})
        self._apply_settings_to_static_widgets()
        self._populate_cameras(self.cameras)
        self._changed()
        self.toast(f"Пресет «{name}»")

    def ask_save_preset(self):
        d = Adw.AlertDialog.new("Сохранить пресет", "Текущие настройки камеры и потока")
        entry = Gtk.Entry(placeholder_text="Название", activates_default=True)
        cam = self.cur_camera()
        s = self.read_settings()
        if cam:
            entry.set_text(f"{FACING_RU.get(cam['facing'], cam['facing'])} · "
                           f"{s['size'].split('x')[1]}p{s['fps']}")
        d.set_extra_child(entry)
        d.add_response("cancel", "Отмена")
        d.add_response("save", "Сохранить")
        d.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("save")
        d.set_close_response("cancel")

        def on_resp(_d, resp):
            name = entry.get_text().strip()
            if resp == "save" and name:
                cur = self.read_settings()
                self.presets[name] = {k: cur[k] for k in PRESET_KEYS}
                save_json(PRESETS_FILE, self.presets)
                self._rebuild_preset_menu()
                self.toast(f"Сохранил «{name}»")

        d.connect("response", on_resp)
        d.present(self)

    def delete_preset(self, name):
        if self.presets.pop(name, None) is not None:
            save_json(PRESETS_FILE, self.presets)
            self._rebuild_preset_menu()
            self.toast(f"Удалил «{name}»")

    # ── разное ──
    def _on_banner_button(self, *_):
        if self.banner_kind == "stuck":
            self._hide_banner()
            if self.state == "live":
                self.stop(then_start=True)
            return
        d = Adw.AlertDialog.new(
            "Загрузить v4l2loopback",
            "Выполни в терминале:\n\nsudo modprobe v4l2loopback devices=1 "
            "video_nr=10 card_label=\"Phone Cam\" exclusive_caps=1\n\n"
            "и нажми «Обновить» в заголовке.")
        d.add_response("ok", "Понял")
        d.present(self)

    def log(self, text):
        buf = self.logbuf
        buf.insert(buf.get_end_iter(), text + "\n")
        if buf.get_line_count() > 800:
            buf.delete(buf.get_start_iter(), buf.get_iter_at_line(200)[1])
        adj = self.logscroll.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()) or False)

    def _copy_cmd(self, *_):
        cmd = self.last_cmd or self.build_cmd()
        if cmd:
            data = GLib.Bytes.new(shlex.join(cmd).encode())
            Gdk.Display.get_default().get_clipboard().set_content(
                Gdk.ContentProvider.new_for_bytes("text/plain;charset=utf-8", data))
            self.toast("Команда скопирована")

    def _on_close(self, *_):
        save_json(SETTINGS_FILE, self.read_settings())
        proc = self.proc
        if proc:
            self.gen += 1
            try:
                os.killpg(proc.pid, signal.SIGINT)
                proc.wait(3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        return False


class PhoneCamApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)

    def do_startup(self):
        Adw.Application.do_startup(self)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self):
        win = self.props.active_window or PhoneCamWindow(self)
        win.present()


if __name__ == "__main__":
    raise SystemExit(PhoneCamApp().run(None))
