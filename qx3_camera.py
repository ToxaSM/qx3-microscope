#!/usr/bin/env python3
"""Live preview, lamp controls, and PNG capture for the Intel Play QX3."""

import io
import json
import logging
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw


WIDTH, HEIGHT = 352, 288
FRAME_BYTES = WIDTH * HEIGHT * 3
PPM_HEADER = f"P6\n{WIDTH} {HEIGHT}\n255\n".encode("ascii")
LAMPS = ("illuminator_1", "illuminator_2")
SOLO_LAMPS = ((True, False), (False, True))
DEFAULT_BRIGHTNESS = 50
INPUT_EVENT = struct.Struct("@llHHi")
EV_KEY, KEY_CAMERA = 1, 212
NAVY = "#091831"
FRAME_BLUE = "#132f62"
SETTINGS_PANEL = "#10284e"
VIEW_DARK = "#071022"
WHITE = "#f1f7ff"
MUTED_BLUE = "#a9c5e8"
GREEN = "#9ce343"
RED = "#ff666e"
SAVE_NOTICE_SECONDS = 3
RESIZE_SETTLE_SECONDS = 0.12
PROGRAM_NAME = "Микроскоп QX3"
VERSION = "1.2.2"
REPOSITORY_NAME = "qx3-microscope"
REPOSITORY = "ToxaSM/qx3-microscope"
PROJECT_URL = f"https://github.com/{REPOSITORY}"
APP_ICON = Path(__file__).resolve().with_name("qx3-icon.png")
WINDOWS = os.name == "nt"
NO_CONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WINDOW_PATTERN = re.compile(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)")
LOGGER = logging.getLogger("qx3")
LOG_FILENAME = "qx3.log"
LOG_BACKUPS = 2


def settings_path():
    location = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not location.is_absolute():
        folder = os.environ.get("LOCALAPPDATA") if WINDOWS else None
        location = Path(folder) if folder else Path.home() / ".config"
    return location / "qx3-camera" / "settings.json"


def logs_directory():
    location = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not location.is_absolute():
        windows_state = os.environ.get("LOCALAPPDATA") if WINDOWS else None
        location = Path(windows_state) if windows_state else Path.home() / ".local" / "state"
    return location / "qx3-camera" / "logs"


def start_logging():
    directory = logs_directory()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            directory / LOG_FILENAME, maxBytes=512 * 1024, backupCount=LOG_BACKUPS, encoding="utf-8",
        )
    except OSError as error:
        return f"Не удалось открыть журнал: {error}"
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S",
    ))
    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(handler)
    LOGGER.propagate = False
    LOGGER.info("Started %s on %s", VERSION, sys.platform)
    return ""


def export_logs(destination):
    directory = logs_directory()
    candidates = [directory / LOG_FILENAME]
    candidates.extend(directory / f"{LOG_FILENAME}.{index}" for index in range(1, LOG_BACKUPS + 1))
    logs = [file for file in candidates if file.is_file()]
    if not logs:
        raise FileNotFoundError("Нет записей для экспорта.")
    descriptor, temporary_name = tempfile.mkstemp(dir=Path(destination).parent, suffix=".zip")
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
            for file in logs:
                try:
                    archive.write(file, file.name)
                except FileNotFoundError:
                    # A rotation can replace a backup while an archive is being written.
                    continue
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def read_settings(path):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    return {
        "remember_window": saved.get("remember_window") is True,
        "geometry": str(saved.get("geometry", "")),
        "maximized": saved.get("maximized") is True,
        "fit_window": saved.get("fit_window") is True,
    }


def write_settings(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as file:
            temporary = Path(file.name)
            json.dump(values, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def version_number(tag):
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:\+[0-9A-Za-z.-]+)?", str(tag))
    if not match:
        raise ValueError("Тег выпуска должен иметь вид v1.2.3.")
    return tuple(map(int, match.groups()))


def latest_version():
    request = Request(f"https://api.github.com/repos/{REPOSITORY}/releases/latest", headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{REPOSITORY_NAME}/{VERSION}",
    })
    with urlopen(request, timeout=6) as response:
        metadata = json.loads(response.read(2_000_000))
    if not isinstance(metadata, dict):
        raise ValueError("GitHub вернул неожиданный ответ.")
    return version_number(metadata.get("tag_name"))



def v4l2(device, *options):
    result = subprocess.run(
        ["v4l2-ctl", "-d", str(device), *options],
        capture_output=True, encoding="utf-8", errors="replace", timeout=4,
        creationflags=NO_CONSOLE,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Ошибка обращения к микроскопу.")
    return result.stdout


def find_qx3():
    for node in sorted(Path("/sys/class/video4linux").glob("video*")):
        driver = (node / "device/driver").resolve().name
        if driver == "cpia1":
            device = Path("/dev") / node.name
            if "Intel Play QX3 Microscope" in v4l2(device, "--info"):
                return device
    raise RuntimeError("Intel Play QX3 не найден. Проверьте подключение USB.")


def read_frames(process, frames):
    with process.stdout as stream:
        while True:
            frame = stream.read(FRAME_BYTES)
            if len(frame) != FRAME_BYTES:
                return
            frames.append(frame)


def picture_folder():
    if WINDOWS:
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                directory, _ = winreg.QueryValueEx(key, "My Pictures")
            return Path(os.path.expandvars(directory))
        except OSError:
            return Path.home() / "Pictures"
    fallback = Path.home() / "Изображения"
    try:
        result = subprocess.run(
            ["xdg-user-dir", "PICTURES"], capture_output=True, text=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return fallback
    directory = Path(result.stdout.strip())
    if result.returncode or not directory.is_absolute() or directory == Path.home():
        return fallback
    return directory


def smoothed_photo(root, image, size):
    buffer = io.BytesIO()
    dimensions = (size, size) if isinstance(size, int) else size
    image.resize(dimensions, Image.Resampling.LANCZOS).save(buffer, format="PNG")
    return tk.PhotoImage(master=root, data=buffer.getvalue(), format="PNG")


def rounded_image(root, color, size=28, radius=12, outline=None, matte=None):
    scale = 4
    width, height = (size, size) if isinstance(size, int) else size
    dimensions = (width * scale, height * scale)
    bounds = (0, 0, dimensions[0] - 1, dimensions[1] - 1)
    image = Image.new("RGBA", dimensions)
    ImageDraw.Draw(image).rounded_rectangle(
        bounds, radius=radius * scale, fill=color, outline=outline, width=2 * scale,
    )
    if matte is not None:
        # Match the toolbar background so Tk can draw stretched button tiles without alpha blending.
        background = Image.new("RGBA", image.size, matte)
        background.alpha_composite(image)
        image = background.convert("RGB")
    return smoothed_photo(root, image, size)


def action_icon(root, action, color, size=30, lit=False):
    image = Image.new("RGBA", (128, 128))
    draw = ImageDraw.Draw(image)
    if action in ("upper", "lower"):
        if lit:
            draw.pieslice((24, 21, 104, 96), 180, 360, fill=color)
        else:
            draw.arc((24, 21, 104, 96), 180, 360, fill=color, width=8)
        draw.rounded_rectangle((15, 56, 113, 64), radius=4, fill=color)
        draw.rounded_rectangle((60, 12, 68, 23), radius=4, fill=color)
        if lit:
            for start, end in (((39, 82), (27, 105)), ((64, 83), (64, 111)),
                               ((89, 82), (101, 105))):
                draw.line((start, end), fill=color, width=7)
                for x, y in (start, end):
                    draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=color)
        if action == "lower":
            image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    elif action == "camera":
        draw.rounded_rectangle((10, 36, 118, 102), radius=16, outline=color, width=8)
        draw.arc((38, 20, 89, 50), 180, 360, fill=color, width=8)
        draw.ellipse((44, 49, 84, 89), outline=color, width=8)
        draw.ellipse((94, 49, 104, 59), fill=color)
    elif action == "gear":
        # A toothed outline with an open centre stays legible at toolbar size.
        points = []
        for index in range(32):
            angle = index * math.tau / 32
            radius = 48 if index % 4 in (0, 3) else 59
            points.append((64 + radius * math.cos(angle), 64 + radius * math.sin(angle)))
        draw.line(points + points[:1], fill=color, width=8, joint="curve")
        draw.ellipse((41, 41, 87, 87), outline=color, width=8)
    elif action == "link":
        draw.line(((71, 21), (107, 21), (107, 57)), width=8, fill=color, joint="curve")
        draw.line(((60, 68), (106, 22)), width=8, fill=color)
        draw.line(((53, 27), (24, 27), (24, 104), (101, 104), (101, 74)),
                  width=8, fill=color, joint="curve")
    elif action in ("refresh", "retry"):
        draw.arc((21, 21, 107, 107), 18, 320, fill=color, width=8)
        draw.line(((106, 22), (106, 52), (78, 52)), fill=color, width=8, joint="curve")
    elif action in ("checked", "unchecked"):
        draw.rounded_rectangle((24, 24, 104, 104), radius=16, outline=color, width=8)
        if action == "checked":
            draw.line(((41, 65), (57, 82), (87, 49)), fill=color, width=10, joint="curve")
    else:
        for x, y in ((22, 23), (105, 23), (22, 104), (105, 104)):
            inside_x = x + (27 if x < 64 else -27)
            inside_y = y + (27 if y < 64 else -27)
            draw.line(((x, inside_y), (x, y), (inside_x, y)), fill=color, width=8, joint="curve")
    return smoothed_photo(root, image, size)


class Microscope:
    def __init__(self, root, logging_error=""):
        self.root = root
        self.settings_file = settings_path()
        self.settings = read_settings(self.settings_file)
        self.normal_geometry = self.settings["geometry"]
        self.settings_window = None
        self.diagnostic_trace = None
        self.update_status = tk.StringVar(root)
        self.diagnostic_status = tk.StringVar(root, logging_error)
        self.update_events = queue.SimpleQueue()
        self.update_in_progress = False
        self.device = None
        self.process = None
        self.capture_errors = None
        self.shutter = None
        self.windows_capture = None
        self.windows_events = queue.SimpleQueue()
        self.connection_events = queue.SimpleQueue()
        self.notice_timer = None
        self.save_popup = None
        self.picture_folder = picture_folder() / "Микроскоп QX3"
        self.frames = deque(maxlen=1)
        self.display_photo = tk.PhotoImage(master=root)
        self.last_frame = None
        self.preview_needs_update = False
        self.preview_size = (0, 0)
        self.resize_deadline = 0
        self.rendered_frame = None
        self.rendered_size = None
        self.fit_window = tk.BooleanVar(
            root, self.settings["remember_window"] and self.settings["fit_window"],
        )
        self.lamps = [tk.BooleanVar(root) for _ in LAMPS]
        self.lamp_state = (False, False)
        self.brightness_levels = {mode: DEFAULT_BRIGHTNESS for mode in (*SOLO_LAMPS, (True, True))}
        self.brightness_applied = DEFAULT_BRIGHTNESS
        self.brightness_timer = None
        self.brightness_values = [tk.DoubleVar(root, DEFAULT_BRIGHTNESS) for _ in LAMPS]
        self.brightness_text = [tk.StringVar(root) for _ in LAMPS]
        self.status = tk.StringVar(root)
        self.shutter_status = tk.StringVar(root)
        self.capture_error = tk.StringVar(root)

        root.title(PROGRAM_NAME)
        root.configure(background=NAVY)
        root.minsize(480, 535)
        self.window_icons = ()
        if APP_ICON.is_file():
            try:
                with Image.open(APP_ICON) as icon:
                    self.window_icons = tuple(smoothed_photo(root, icon, size) for size in (32, 64, 128))
                root.iconphoto(True, *self.window_icons)
            except (OSError, tk.TclError):
                pass
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self.report_callback_exception
        self.configure_styles()
        panel = ttk.Frame(root, padding=(18, 14), style="QX3.TFrame")
        panel.pack(fill="both", expand=True)

        status_row = ttk.Frame(panel, style="QX3.TFrame")
        status_row.pack(fill="x", pady=(0, 12))
        header = tk.Frame(status_row, background=FRAME_BLUE, padx=14, pady=8)
        header.pack(side="left", fill="both", expand=True, padx=(0, 8))
        self.indicator_images = {
            connected: rounded_image(root, color, size=14, radius=7)
            for connected, color in ((False, RED), (True, GREEN))
        }
        self.indicator = tk.Label(header, background=FRAME_BLUE)
        self.indicator.pack(side="left", padx=(0, 9))
        tk.Label(header, text="Микроскоп", background=FRAME_BLUE, foreground=WHITE,
                 font=("DejaVu Sans", 15, "bold")).pack(side="left")
        self.gear_icon = action_icon(root, "gear", "#d0efff", size=22)
        ttk.Button(status_row, text="Настройки", image=self.gear_icon, command=self.open_settings,
                   style="Gear.TButton").pack(side="right", fill="y")
        self.connection_label = tk.Label(
            header, background=FRAME_BLUE, foreground=MUTED_BLUE, font=("DejaVu Sans", 10),
        )
        self.retry_icon = action_icon(root, "retry", "#d0efff", size=20)
        self.connect_button = ttk.Button(
            header, text="Подключить микроскоп", image=self.retry_icon, command=self.connect,
            style="Retry.TButton",
        )
        self.connection_label.pack(side="right")
        self.show_connection(False)

        self.update_banner = ttk.Frame(panel, style="QX3.TFrame")
        self.update_banner_label = ttk.Label(self.update_banner, style="Update.TLabel")
        self.update_banner_label.pack(side="left")
        self.update_release_button = ttk.Button(self.update_banner, text="Открыть выпуск")
        self.update_release_button.pack(side="right")

        self.stage = tk.Frame(panel, background=VIEW_DARK, padx=8, pady=8,
                              highlightbackground="#265294", highlightthickness=2)
        self.stage.pack(fill="both", expand=True)
        self.preview = tk.Canvas(self.stage, background=VIEW_DARK, width=WIDTH, height=HEIGHT,
                                 borderwidth=0, highlightthickness=0, takefocus=True)
        self.preview.pack(fill="both", expand=True)
        self.preview_image = self.preview.create_image(0, 0)
        self.preview.bind("<Configure>", self.resize_preview)
        self.preview.bind("<Map>", self.invalidate_preview)

        self.lamp_icons = tuple(
            (action_icon(root, direction, "#d0efff"),
             action_icon(root, direction, "#e5ffbd", lit=True))
            for direction in ("upper", "lower")
        )
        self.capture_icon = action_icon(root, "camera", "#122e19", size=34)
        self.fit_symbol = action_icon(root, "fit", "#d0efff", size=20)
        self.fit_highlight = False
        self.fit_tiles = {
            (False, False): rounded_image(root, "#193c70", size=40),
            (False, True): rounded_image(root, "#2159a5", size=40, outline="#a9c5e8"),
            (True, False): rounded_image(root, "#237962", size=40),
            (True, True): rounded_image(root, "#267f66", size=40, outline="#a9c5e8"),
        }
        self.fit_background = self.preview.create_image(0, 0, tags="fit")
        self.fit_icon = self.preview.create_image(0, 0, image=self.fit_symbol, tags="fit")
        self.preview.tag_bind("fit", "<Enter>", lambda _event: self.highlight_fit(True))
        self.preview.tag_bind("fit", "<Leave>", lambda _event: self.highlight_fit(False))
        self.preview.tag_bind("fit", "<Button-1>", self.toggle_fit)
        self.preview.bind("<Return>", self.toggle_fit)
        self.preview.bind("<space>", self.toggle_fit)
        self.preview.bind("<FocusIn>", self.refresh_fit)
        self.preview.bind("<FocusOut>", self.refresh_fit)
        self.refresh_fit()
        controls = ttk.Frame(panel, style="QX3.TFrame")
        controls.pack(fill="x", pady=(12, 8))
        self.lamp_buttons = [
            ttk.Checkbutton(controls, text=label, image=(off, "selected", on),
                            compound="left", variable=lamp,
                            command=self.set_lamps, style="Lamp.TCheckbutton")
            for label, (off, on), lamp in zip(
                ("Верхняя подсветка", "Нижняя подсветка"), self.lamp_icons, self.lamps[::-1],
            )
        ]
        for index, button in enumerate(self.lamp_buttons):
            controls.columnconfigure(index, weight=1, uniform="lamps")
            button.grid(row=0, column=index, sticky="ew", padx=(0, 4) if index == 0 else (4, 0))
        self.brightness_sliders = []
        for lamp_index, column in enumerate((1, 0)):
            slider_panel = ttk.Frame(controls, style="QX3.TFrame")
            slider_panel.grid(row=1, column=column, sticky="ew", pady=(5, 0),
                              padx=(4, 0) if column else (0, 4))
            ttk.Label(slider_panel, textvariable=self.brightness_text[lamp_index],
                      style="Brightness.TLabel").pack(anchor="w", padx=8)
            slider = ttk.Scale(
                slider_panel, from_=0, to=100, orient="horizontal",
                variable=self.brightness_values[lamp_index], style="Brightness.Horizontal.TScale",
                command=lambda value, index=lamp_index: self.brightness_changed(index, value),
            )
            slider.pack(fill="x", padx=8, pady=(2, 0))
            self.brightness_sliders.append(slider)
        self.refresh_brightness_sliders(adjustable=False)
        self.save_button = ttk.Button(
            panel, text="Сделать снимок", image=self.capture_icon, compound="left",
            command=self.save, style="Capture.TButton",
        )
        self.save_button.pack(fill="x")
        self.messages = ttk.Frame(panel, style="QX3.TFrame")
        for row, message in enumerate((self.status, self.shutter_status, self.capture_error)):
            label = ttk.Label(self.messages, textvariable=message, wraplength=430, justify="left",
                              padding=(10, 7), style="Error.TLabel")
            label.grid(row=row, column=0, sticky="ew", pady=(0, 5))
            label.grid_remove()
            message.trace_add("write", lambda *_args, label=label, message=message:
                              self.update_message(label, message))
        self.messages.columnconfigure(0, weight=1)
        self.connect()
        root.bind("<Configure>", self.track_window)
        self.restore_timer = root.after_idle(self.restore_window)
        self.preview_timer = root.after(40, self.update_preview)
        self.startup_update_timer = None
        self.startup_update_timer = root.after(500, self.startup_update_check)

    def configure_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("QX3.TFrame", background=NAVY)
        style.configure("QX3.TLabel", background=NAVY, foreground=MUTED_BLUE,
                        font=("DejaVu Sans", 10))
        style.configure("Title.TLabel", background=NAVY, foreground=WHITE,
                        font=("DejaVu Sans", 16, "bold"))
        style.configure("Update.TLabel", background=NAVY, foreground=GREEN,
                        font=("DejaVu Sans", 10, "bold"))
        style.configure("Error.TLabel", background="#45263e", foreground="#ffe0e4",
                        font=("DejaVu Sans", 10))
        style.configure("Brightness.TLabel", background=NAVY, foreground=MUTED_BLUE,
                        font=("DejaVu Sans", 9))
        style.configure("Brightness.Horizontal.TScale", troughcolor="#193458",
                        background="#28619f", bordercolor=NAVY, lightcolor="#28619f",
                        darkcolor="#28619f")
        style.map("Brightness.Horizontal.TScale",
                  background=[("disabled", "#314358"), ("active", GREEN)])
        style.configure("SettingsTitle.TLabel", background=SETTINGS_PANEL, foreground=WHITE,
                        font=("DejaVu Sans", 12, "bold"))
        style.configure("SettingsText.TLabel", background=SETTINGS_PANEL, foreground=MUTED_BLUE,
                        font=("DejaVu Sans", 10))
        style.configure("Notice.Horizontal.TProgressbar", troughcolor="#0e2347",
                        background=GREEN, borderwidth=0, thickness=4,
                        lightcolor=GREEN, darkcolor=GREEN)
        self.button_tiles = []
        for name, font_size, padding, foreground, matte, colors in (
            ("Lamp.TCheckbutton", 10, (9, 10), WHITE, NAVY,
             ("#174586", "#2159a5", "#237962", "#12294f")),
            ("Capture.TButton", 14, (10, 12), "#122e19", NAVY,
             (GREEN, "#b7f46c", "#8dcc38", "#446336")),
            ("Gear.TButton", 10, (7, 5), WHITE, NAVY,
             ("#1a427e", "#2159a5", "#2159a5", "#12294f")),
            ("Retry.TButton", 10, (4, 2), WHITE, FRAME_BLUE,
             ("#1a427e", "#2159a5", "#2159a5", "#12294f")),
            ("SettingsAction.TButton", 10, (8, 7), WHITE, SETTINGS_PANEL,
             ("#174586", "#2159a5", "#1a5097", "#12294f")),
            ("SettingsToggle.TCheckbutton", 10, (10, 7), WHITE, SETTINGS_PANEL,
             ("#174586", "#2159a5", "#237962", "#12294f")),
            ("SettingsSave.TButton", 12, (10, 8), "#122e19", NAVY,
             (GREEN, "#b7f46c", "#8dcc38", "#446336")),
        ):
            # ttk tiles the centre and edges instead of scaling them. A wide source tile
            # avoids thousands of small GDI draws when the window is resized on Windows.
            tile_size = (512, 96) if name not in ("Gear.TButton", "Retry.TButton") else 28
            base, hover, pressed, disabled = [
                rounded_image(self.root, color, size=tile_size, matte=matte) for color in colors
            ]
            focused = rounded_image(self.root, colors[0], size=tile_size, outline="#eef7ff", matte=matte)
            focused_selected = rounded_image(
                self.root, colors[2], size=tile_size, outline="#eef7ff", matte=matte,
            )
            self.button_tiles.extend((base, hover, pressed, disabled, focused, focused_selected))
            tile = name + ".tile"
            style.element_create(tile, "image", base, ("disabled", disabled),
                                 ("pressed", pressed), ("focus", "selected", focused_selected),
                                 ("focus", focused), ("selected", pressed),
                                 ("active", hover), border=12, width=28, height=28, sticky="nsew")
            style.layout(name, [(tile, {"sticky": "nsew", "children": [
                ("Button.padding", {"sticky": "nsew", "children": [
                    ("Button.label", {"sticky": "nsew"}),
                ]}),
            ]})])
            style.configure(name, foreground=foreground, background=matte,
                            font=("DejaVu Sans", font_size, "bold"),
                            padding=padding, anchor="center")
            style.map(name, foreground=[("disabled", MUTED_BLUE)],
                      background=[("active", matte), ("pressed", matte), ("focus", matte)])

    def show_connection(self, connected):
        self.indicator.configure(image=self.indicator_images[connected])
        self.connection_label.configure(text="Подключён" if connected else "Не подключён")
        if connected:
            self.connect_button.pack_forget()

    def show_disconnected(self, message):
        LOGGER.warning("Camera disconnected: %s", message)
        self.show_connection(False)
        self.connect_button.pack(side="right", before=self.connection_label, padx=(8, 0))
        self.status.set(message)

    def restore_window(self):
        self.restore_timer = None
        if not self.settings["remember_window"]:
            return
        geometry = WINDOW_PATTERN.fullmatch(self.settings["geometry"])
        if geometry:
            width, height, x, y = map(int, geometry.groups())
            screen_width, screen_height = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            width = min(max(width, 480), screen_width)
            height = min(max(height, 535), screen_height)
            x = max(0, min(x, screen_width - width))
            y = max(0, min(y, screen_height - height))
            self.root.geometry(f"{width}x{height}+{x}+{y}")
        if self.settings["maximized"]:
            if WINDOWS:
                self.root.state("zoomed")
            else:
                self.root.attributes("-zoomed", True)

    def window_is_maximized(self):
        if WINDOWS:
            return self.root.state() == "zoomed"
        return bool(self.root.attributes("-zoomed"))

    def track_window(self, event):
        if event.widget is self.root and self.root.state() == "normal" and not self.window_is_maximized():
            self.normal_geometry = self.root.geometry()

    def persist_settings(self, remember):
        maximized = self.window_is_maximized()
        values = {
            "remember_window": remember,
            "geometry": (self.normal_geometry if maximized else self.root.geometry()) if remember else "",
            "maximized": remember and maximized,
            "fit_window": remember and self.fit_window.get(),
        }
        write_settings(self.settings_file, values)
        self.settings = values

    def open_settings(self):
        if self.settings_window is not None:
            self.settings_window.lift()
            self.settings_window.focus_set()
            return
        dialog = tk.Toplevel(self.root)
        self.settings_window = dialog
        dialog.title(f"Настройки · {PROGRAM_NAME}")
        dialog.configure(background=NAVY)
        dialog.transient(self.root)
        if self.window_icons:
            dialog.iconphoto(False, *self.window_icons)
        dialog.protocol("WM_DELETE_WINDOW", self.close_settings)
        dialog.bind("<Escape>", lambda _event: self.close_settings())
        dialog.minsize(520, 460)

        panel = ttk.Frame(dialog, padding=16, style="QX3.TFrame")
        panel.pack(fill="both", expand=True)
        title = ttk.Frame(panel, style="QX3.TFrame")
        title.pack(fill="x", pady=(0, 14))
        if self.window_icons:
            ttk.Label(title, image=self.window_icons[0], style="QX3.TLabel").pack(
                side="left", padx=(0, 8),
            )
        ttk.Label(title, text=PROGRAM_NAME, style="Title.TLabel").pack(side="left")
        tk.Label(title, text=f"v{VERSION}", background=FRAME_BLUE, foreground="#c9e6ff",
                 font=("DejaVu Sans", 10, "bold"), padx=10, pady=4).pack(side="right")

        self.settings_icons = {
            action: action_icon(self.root, action, color, size=20)
            for action, color in (("unchecked", "#d0efff"), ("checked", "#e5ffbd"),
                                  ("refresh", "#d0efff"), ("link", "#d0efff"))
        }
        window_panel = tk.Frame(panel, background=SETTINGS_PANEL, padx=12, pady=10)
        window_panel.pack(fill="x", pady=(0, 10))
        ttk.Label(window_panel, text="Окно и предпросмотр", style="SettingsTitle.TLabel").pack(
            anchor="w", pady=(0, 7),
        )
        remember = tk.BooleanVar(dialog, self.settings["remember_window"])
        ttk.Checkbutton(
            window_panel, variable=remember, style="SettingsToggle.TCheckbutton",
            text="Запоминать размер, положение и масштаб",
            image=(self.settings_icons["unchecked"], "selected", self.settings_icons["checked"]),
            compound="left",
        ).pack(fill="x")

        github_panel = tk.Frame(panel, background=SETTINGS_PANEL, padx=12, pady=10)
        github_panel.pack(fill="both", expand=True, pady=(0, 10))
        ttk.Label(github_panel, text="Обновления", style="SettingsTitle.TLabel").pack(
            anchor="w", pady=(0, 6),
        )
        ttk.Label(github_panel, text=f"github.com/{REPOSITORY}",
                  style="SettingsText.TLabel").pack(anchor="w", pady=(0, 4))
        row = tk.Frame(github_panel, background=SETTINGS_PANEL)
        row.pack(fill="x", pady=(8, 0))
        for index, (text, icon, command) in enumerate((
            ("Проверить обновления", "refresh", self.check_updates_manually),
            ("Открыть GitHub", "link", lambda: self.open_link(PROJECT_URL)),
        )):
            row.columnconfigure(index, weight=1)
            ttk.Button(row, text=text, image=self.settings_icons[icon], compound="left",
                       command=command, style="SettingsAction.TButton").grid(
                row=0, column=index, sticky="ew", padx=(0, 4) if index == 0 else (4, 0),
            )
        self.update_status.set("")
        ttk.Label(github_panel, textvariable=self.update_status, wraplength=455,
                  style="SettingsText.TLabel").pack(anchor="w", pady=(5, 0))

        diagnostic_panel = tk.Frame(panel, background=SETTINGS_PANEL, padx=12, pady=10)
        diagnostic_panel.pack(fill="x", pady=(0, 10))
        ttk.Label(diagnostic_panel, text="Диагностика", style="SettingsTitle.TLabel").pack(
            side="left", padx=(0, 8),
        )
        ttk.Button(diagnostic_panel, text="Скачать журнал", command=self.download_logs,
                   style="SettingsAction.TButton").pack(side="right")
        diagnostic_notice = ttk.Label(panel, textvariable=self.diagnostic_status, wraplength=455,
                                      style="QX3.TLabel")
        save = ttk.Button(panel, text="Сохранить", command=lambda: self.save_preferences(remember.get()),
                          style="SettingsSave.TButton")
        save.pack(fill="x")
        self.diagnostic_trace = self.diagnostic_status.trace_add(
            "write", lambda *_args: self.toggle_diagnostic_notice(diagnostic_notice, save),
        )
        self.toggle_diagnostic_notice(diagnostic_notice, save)

    def toggle_diagnostic_notice(self, label, save_button):
        if self.diagnostic_status.get():
            label.pack(before=save_button, anchor="w", pady=(0, 8))
        else:
            label.pack_forget()

    def download_logs(self):
        destination = filedialog.asksaveasfilename(
            parent=self.settings_window, title="Скачать журнал",
            defaultextension=".zip", initialfile=datetime.now().strftime("qx3-журнал-%Y%m%d-%H%M.zip"),
            filetypes=[("Архив ZIP", "*.zip")],
        )
        if not destination:
            return
        try:
            export_logs(destination)
        except OSError as error:
            LOGGER.warning("Log export failed: %s", error)
            self.diagnostic_status.set(f"Не удалось сохранить журнал: {error}")
        else:
            LOGGER.info("Exported diagnostic log archive")
            self.diagnostic_status.set(f"Журнал сохранён: {destination}")

    def report_callback_exception(self, kind, error, traceback):
        LOGGER.error("Interface callback failed", exc_info=(kind, error, traceback))
        self.status.set("Ошибка интерфейса. Подробности в журнале программы.")

    def close_settings(self):
        if self.settings_window is not None:
            if self.diagnostic_trace is not None:
                self.diagnostic_status.trace_remove("write", self.diagnostic_trace)
                self.diagnostic_trace = None
            self.settings_window.destroy()
            self.settings_window = None

    def save_preferences(self, remember):
        try:
            self.persist_settings(remember)
        except OSError as error:
            LOGGER.warning("Could not save preferences: %s", error)
            self.update_status.set(f"Не удалось сохранить настройки: {error}")
            return
        LOGGER.info("Remember window state: %s", remember)
        self.close_settings()

    def open_link(self, url):
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    def check_updates_manually(self):
        self.update_status.set("Проверяем GitHub…")
        self.check_updates()

    def startup_update_check(self):
        self.startup_update_timer = None
        self.check_updates()

    def check_updates(self):
        if self.update_in_progress:
            return
        self.update_in_progress = True
        threading.Thread(target=self.fetch_update, daemon=True).start()

    def fetch_update(self):
        release, error = None, ""
        try:
            release = latest_version()
        except HTTPError as failure:
            error = ("Репозиторий или опубликованный выпуск не найден."
                     if failure.code == 404 else f"GitHub ответил ошибкой {failure.code}.")
        except (URLError, OSError):
            error = "Не удалось подключиться к GitHub."
        except (ValueError, KeyError) as failure:
            error = f"Не удалось прочитать версию выпуска: {failure}"
        self.update_events.put((release, error))

    def show_update_result(self):
        try:
            release, error = self.update_events.get_nowait()
        except queue.Empty:
            return
        self.update_in_progress = False
        newer = release is not None and release > version_number(VERSION)
        if newer:
            tag = ".".join(map(str, release))
            message = f"Доступна версия {tag}"
            self.update_banner_label.configure(text=message)
            self.update_release_button.configure(
                command=lambda: self.open_link(f"{PROJECT_URL}/releases/latest"),
            )
            self.update_banner.pack(before=self.stage, fill="x", pady=(0, 8))
        else:
            message = error or f"Установлена актуальная версия {VERSION}."
            if not error:
                self.update_banner.pack_forget()
        if self.settings_window is not None:
            self.update_status.set(message)
        if error:
            LOGGER.warning("Release check failed: %s", error)
        else:
            LOGGER.info("Latest release: %s", ".".join(map(str, release)))

    def update_message(self, label, message):
        if message.get():
            label.grid()
        else:
            label.grid_remove()
        if self.messages.grid_slaves():
            self.messages.pack(before=self.stage, fill="x", pady=(0, 8))
        else:
            self.messages.pack_forget()

    def connect(self):
        LOGGER.info("Connecting to QX3 using %s", "Windows USB/IP" if WINDOWS else "V4L2")
        self.cancel_brightness()
        self.show_connection(False)
        self.connect_button.pack_forget()
        self.connection_label.configure(text="Подключение…")
        self.status.set("")
        self.last_frame = None
        self.rendered_frame = None
        self.preview.itemconfigure(self.preview_image, image="")
        self.save_button.state(["disabled"])
        for button in self.lamp_buttons:
            button.state(["disabled"])
        self.refresh_brightness_sliders(adjustable=False)
        if WINDOWS:
            self.connect_windows()
        else:
            self.probe_connection()
            self.finish_connection()

    def connect_windows(self):
        try:
            from qx3_windows import Capture
        except ImportError:
            self.show_disconnected("Этот выпуск предназначен для МОС 12.")
            return
        self.frames = deque(maxlen=1)
        self.windows_events = queue.SimpleQueue()
        self.lamp_state = (False, False)
        self.brightness_applied = DEFAULT_BRIGHTNESS
        for lamp in self.lamps:
            lamp.set(False)
        self.windows_capture = Capture(self.frames, self.windows_events)

    def handle_windows_events(self):
        while True:
            try:
                event, value = self.windows_events.get_nowait()
            except queue.Empty:
                return
            if event == "error":
                self.capture_failed(value)
                return
            if event == "lights":
                self.lamp_state, self.brightness_applied = value
                LOGGER.info("Lights: lower=%s upper=%s", *self.lamp_state)
                self.status.set("")
                for button in self.lamp_buttons:
                    button.state(["!disabled"])
                self.refresh_brightness_sliders()
            elif event == "brightness":
                self.brightness_applied = value
                LOGGER.info("Camera brightness: %s", value)
            elif event == "shot" and self.save_button.instate(["!disabled"]):
                self.save()

    def probe_connection(self):
        try:
            for program in ("v4l2-ctl", "ffmpeg"):
                if not shutil.which(program):
                    raise RuntimeError(f"В системе отсутствует {program}.")
            device = find_qx3()
            lamp_values = v4l2(device, "--get-ctrl=" + ",".join((*LAMPS, "brightness")))
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            self.connection_events.put((None, "", str(error)))
        else:
            self.connection_events.put((device, lamp_values, ""))

    def finish_connection(self):
        try:
            device, lamp_values, error = self.connection_events.get_nowait()
        except queue.Empty:
            return
        if error:
            self.show_disconnected(error)
            return
        self.device = device
        LOGGER.info("Using video device %s", device)
        try:
            self.lamp_state = tuple(
                bool(re.search(rf"^{name}: 1$", lamp_values, re.MULTILINE)) for name in LAMPS
            )
            brightness = re.search(r"^brightness: (\d+)$", lamp_values, re.MULTILINE)
            self.brightness_applied = int(brightness[1]) if brightness else DEFAULT_BRIGHTNESS
            if any(self.lamp_state):
                self.brightness_levels[self.lamp_state] = self.brightness_applied
            for lamp, enabled in zip(self.lamps, self.lamp_state):
                lamp.set(enabled)
            self.frames = deque(maxlen=1)
            self.capture_errors = tempfile.TemporaryFile()
            self.process = subprocess.Popen(
                ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                 "-f", "v4l2", "-use_libv4l2", "1", "-input_format", "yuv420p",
                 "-video_size", f"{WIDTH}x{HEIGHT}", "-i", str(self.device),
                 "-pix_fmt", "rgb24", "-vsync", "0", "-threads", "1",
                 "-f", "rawvideo", "pipe:1"],
                stdout=subprocess.PIPE, stderr=self.capture_errors,
                creationflags=NO_CONSOLE,
            )
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            self.stop_capture()
            self.show_disconnected(str(error))
            return
        threading.Thread(target=read_frames, args=(self.process, self.frames), daemon=True).start()
        self.connect_shutter()

    def connect_shutter(self):
        usb_device = (Path("/sys/class/video4linux") / self.device.name / "device").resolve().parent
        try:
            for node in Path("/sys/class/input").glob("event*"):
                if usb_device not in node.resolve().parents:
                    continue
                if (node / "device/name").read_text().strip() != "cpia1":
                    continue
                self.shutter = os.open(Path("/dev/input") / node.name, os.O_RDONLY | os.O_NONBLOCK)
                self.root.createfilehandler(self.shutter, tk.READABLE, self.read_shutter)
                self.shutter_status.set("")
                return
        except OSError as error:
            LOGGER.warning("Camera button is not available: %s", error)
            self.shutter_status.set(f"Кнопка микроскопа недоступна: {error.strerror}")
            return
        LOGGER.warning("QX3 button input device not found")
        self.shutter_status.set("Устройство кнопки микроскопа не найдено.")

    def read_shutter(self, descriptor, _mask):
        try:
            events = os.read(descriptor, INPUT_EVENT.size * 32)
        except BlockingIOError:
            return
        except OSError:
            events = b""
        if not events:
            self.disconnect_shutter()
            return
        if self.save_button.instate(["!disabled"]):
            if any((kind, code, value) == (EV_KEY, KEY_CAMERA, 1)
                   for _, _, kind, code, value in INPUT_EVENT.iter_unpack(events)):
                self.save()

    def disconnect_shutter(self):
        if self.shutter is not None:
            self.root.deletefilehandler(self.shutter)
            os.close(self.shutter)
            self.shutter = None
        self.shutter_status.set("")

    def invalidate_preview(self, _event=None):
        self.preview_needs_update = True

    def resize_preview(self, event):
        size = (event.width, event.height)
        if size == self.preview_size:
            return
        self.preview_size = size
        self.resize_deadline = time.monotonic() + RESIZE_SETTLE_SECONDS
        self.preview.coords(self.preview_image, event.width // 2, event.height // 2)
        self.preview.coords(self.fit_background, event.width - 27, 27)
        self.preview.coords(self.fit_icon, event.width - 27, 27)
        self.invalidate_preview()

    def highlight_fit(self, highlighted):
        self.fit_highlight = highlighted
        self.preview.configure(cursor="hand2" if highlighted else "")
        self.refresh_fit()

    def refresh_fit(self, _event=None):
        highlighted = self.fit_highlight or self.root.focus_get() == self.preview
        self.preview.itemconfigure(self.fit_background,
                                   image=self.fit_tiles[self.fit_window.get(), highlighted])

    def toggle_fit(self, _event=None):
        self.preview.focus_set()
        self.fit_window.set(not self.fit_window.get())
        self.refresh_fit()
        self.invalidate_preview()
        return "break"

    def render_preview(self):
        if self.resize_deadline > time.monotonic() or not self.preview.winfo_viewable():
            return
        self.preview_needs_update = False
        width, height = self.preview_size
        resized_view = self.resize_deadline != 0
        self.resize_deadline = 0
        if self.last_frame is None:
            return
        scale = min(width / WIDTH, height / HEIGHT)
        size = (max(1, round(WIDTH * scale)), max(1, round(HEIGHT * scale))) if (
            self.fit_window.get() or scale < 1
        ) else (WIDTH, HEIGHT)
        if self.last_frame is self.rendered_frame and size == self.rendered_size:
            return
        started = time.monotonic()
        if size != (WIDTH, HEIGHT):
            frame = Image.frombytes("RGB", (WIDTH, HEIGHT), self.last_frame)
            resized = frame.resize(size, Image.Resampling.BILINEAR)
            header = f"P6\n{size[0]} {size[1]}\n255\n".encode("ascii")
            self.display_photo.configure(data=header + resized.tobytes(), format="PPM")
        else:
            self.display_photo.configure(data=PPM_HEADER + self.last_frame, format="PPM")
        self.preview.itemconfigure(self.preview_image, image=self.display_photo)
        self.rendered_frame = self.last_frame
        self.rendered_size = size
        if resized_view:
            LOGGER.info("Preview %sx%s, video %sx%s rendered in %.1f ms",
                        width, height, *size, (time.monotonic() - started) * 1000)

    def update_preview(self):
        self.show_update_result()
        if WINDOWS:
            self.handle_windows_events()
        if self.process is not None and self.process.poll() is not None:
            self.capture_errors.seek(0)
            error = self.capture_errors.read(4096).decode(errors="replace").strip()
            self.capture_failed(error)
        if (self.process is not None or self.windows_capture is not None) and self.frames:
            self.last_frame = self.frames.pop()
            self.invalidate_preview()
            if self.save_button.instate(["disabled"]):
                self.save_button.state(["!disabled"])
                for button in self.lamp_buttons:
                    button.state(["!disabled"])
                self.refresh_brightness_sliders()
                self.show_connection(True)
                self.status.set("")
                LOGGER.info("Received first camera frame")
        if self.preview_needs_update:
            self.render_preview()
        self.preview_timer = self.root.after(40, self.update_preview)

    def capture_failed(self, error):
        self.stop_capture()
        if "Device or resource busy" in error:
            error = "Микроскоп занят. Закройте другую программу, использующую его, и повторите подключение."
        elif "No such device" in error:
            error = "Микроскоп отключился. Проверьте USB и нажмите значок подключения."
        self.last_frame = None
        self.preview.itemconfigure(self.preview_image, image="")
        self.show_disconnected(error or "Видеопоток остановлен. Проверьте подключение микроскопа.")
        self.save_button.state(["disabled"])
        for button, lamp, enabled in zip(self.lamp_buttons[::-1], self.lamps, self.lamp_state):
            button.state(["disabled"])
            lamp.set(enabled)
        self.refresh_brightness_sliders(adjustable=False)

    def set_lamps(self):
        self.cancel_brightness()
        requested = tuple(lamp.get() for lamp in self.lamps)
        brightness = self.brightness_levels.get(requested, self.brightness_applied)
        if self.windows_capture is not None:
            for button in self.lamp_buttons:
                button.state(["disabled"])
            self.refresh_brightness_sliders(adjustable=False)
            self.windows_capture.set_lights(*requested, brightness)
            return
        settings = ",".join(f"{name}={int(enabled)}" for name, enabled in zip(LAMPS, requested))
        try:
            v4l2(self.device, f"--set-ctrl={settings},brightness={brightness}")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            LOGGER.warning("Could not change light settings: %s", error)
            for lamp, enabled in zip(self.lamps, self.lamp_state):
                lamp.set(enabled)
            self.status.set(f"Подсветка: {error}")
        else:
            self.lamp_state = requested
            self.brightness_applied = brightness
            self.status.set("")
            LOGGER.info("Lights: lower=%s upper=%s", *requested)
        self.refresh_brightness_sliders()

    def refresh_brightness_sliders(self, adjustable=True):
        for index, enabled in enumerate(self.lamp_state):
            mode = self.lamp_state if enabled else SOLO_LAMPS[index]
            brightness = self.brightness_levels[mode]
            self.brightness_values[index].set(brightness)
            self.brightness_text[index].set(f"Яркость изображения · {brightness}%")
            self.brightness_sliders[index].state(["!disabled" if adjustable and enabled else "disabled"])

    def brightness_changed(self, index, value):
        if not self.lamp_state[index] or self.brightness_sliders[index].instate(["disabled"]):
            return
        brightness = round(float(value))
        self.brightness_levels[self.lamp_state] = brightness
        self.refresh_brightness_sliders()
        self.cancel_brightness()
        self.brightness_timer = self.root.after(120, self.apply_brightness)

    def cancel_brightness(self):
        if self.brightness_timer is not None:
            self.root.after_cancel(self.brightness_timer)
            self.brightness_timer = None

    def apply_brightness(self):
        self.brightness_timer = None
        brightness = self.brightness_levels.get(self.lamp_state, self.brightness_applied)
        if brightness == self.brightness_applied:
            return
        if self.windows_capture is not None:
            self.windows_capture.set_brightness(brightness)
            return
        try:
            v4l2(self.device, f"--set-ctrl=brightness={brightness}")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            LOGGER.warning("Could not change camera brightness: %s", error)
            self.status.set(f"Яркость: {error}")
            self.brightness_levels[self.lamp_state] = self.brightness_applied
            self.refresh_brightness_sliders()
        else:
            self.brightness_applied = brightness
            self.status.set("")
            LOGGER.info("Camera brightness: %s", brightness)

    def save(self):
        if self.last_frame is None:
            return
        destination = self.picture_folder / datetime.now().strftime("QX3-%Y%m%d-%H%M%S-%f.png")
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            frame = Image.frombytes("RGB", (WIDTH, HEIGHT), self.last_frame)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as file:
                    temporary = Path(file.name)
                    frame.save(file, format="PNG", compress_level=3)
                if WINDOWS:
                    os.rename(temporary, destination)
                else:
                    os.link(temporary, destination)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        except OSError as error:
            LOGGER.warning("Could not save PNG: %s", error)
            self.capture_error.set(f"Снимок не сохранён: {error}")
        else:
            LOGGER.info("Saved PNG snapshot")
            self.capture_error.set("")
            self.show_save_notice(destination)

    def show_save_notice(self, destination):
        self.close_save_notice()
        popup = tk.Toplevel(self.root)
        self.save_popup = popup
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(self.root)
        popup.configure(background=FRAME_BLUE, highlightbackground="#3874b5", highlightthickness=1)
        popup.bind("<Escape>", self.close_save_notice)
        popup.protocol("WM_DELETE_WINDOW", self.close_save_notice)

        header = tk.Frame(popup, background=FRAME_BLUE)
        header.pack(fill="x", padx=13, pady=(9, 2))
        tk.Label(header, text="Снимок сохранён", font=("DejaVu Sans", 12, "bold"),
                 foreground=GREEN, background=FRAME_BLUE).pack(side="left")
        close = tk.Button(header, text="×", command=self.close_save_notice,
                          relief="flat", borderwidth=0, highlightthickness=0,
                          background=FRAME_BLUE, foreground=WHITE,
                          activebackground="#2159a5", activeforeground=WHITE,
                          font=("DejaVu Sans", 13, "bold"), padx=7)
        close.pack(side="right")
        popup_width = min(390, self.root.winfo_width() - 24)
        tk.Label(popup, text=str(destination), justify="left", anchor="w",
                 wraplength=popup_width - 30, foreground=WHITE, background=FRAME_BLUE,
                 font=("DejaVu Sans", 9)).pack(fill="x", padx=13, pady=(0, 12))
        countdown = ttk.Progressbar(
            popup, mode="determinate", maximum=SAVE_NOTICE_SECONDS, value=SAVE_NOTICE_SECONDS,
            style="Notice.Horizontal.TProgressbar",
        )
        countdown.pack(fill="x", padx=13, pady=(0, 10))

        popup.update_idletasks()
        x = self.root.winfo_rootx() + self.root.winfo_width() - popup_width - 12
        y = self.root.winfo_rooty() + 12
        popup.geometry(f"{popup_width}x{popup.winfo_reqheight()}{x:+d}{y:+d}")
        popup.bind("<Map>", lambda _event: self.activate_save_notice(popup))
        popup.deiconify()
        self.update_save_countdown(countdown, time.monotonic() + SAVE_NOTICE_SECONDS)

    def update_save_countdown(self, countdown, deadline):
        self.notice_timer = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.close_save_notice()
            return
        countdown.configure(value=remaining)
        self.notice_timer = self.root.after(33, self.update_save_countdown, countdown, deadline)

    def activate_save_notice(self, popup):
        if self.save_popup == popup and popup.winfo_viewable():
            popup.grab_set()
            popup.focus_set()

    def close_save_notice(self, _event=None):
        if self.notice_timer is not None:
            self.root.after_cancel(self.notice_timer)
            self.notice_timer = None
        if self.save_popup is not None:
            self.save_popup.destroy()
            self.save_popup = None

    def stop_capture(self):
        self.cancel_brightness()
        self.disconnect_shutter()
        if self.windows_capture is not None:
            self.windows_capture.stop()
            self.windows_capture = None
        if self.process is not None:
            self.stop_process(self.process)
            self.process = None
        if self.capture_errors is not None:
            self.capture_errors.close()
            self.capture_errors = None

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def close(self):
        for timer in (self.restore_timer, self.preview_timer, self.startup_update_timer):
            if timer is not None:
                self.root.after_cancel(timer)
        if self.settings["remember_window"]:
            try:
                self.persist_settings(True)
            except OSError as error:
                LOGGER.warning("Could not save window position: %s", error)
        self.close_save_notice()
        self.stop_capture()
        LOGGER.info("Closed application")
        self.root.destroy()


if __name__ == "__main__":
    logging_error = start_logging()
    try:
        window = tk.Tk(className="QX3Camera")
        Microscope(window, logging_error)
        window.mainloop()
    except Exception:
        LOGGER.exception("Application startup or main loop failed")
        raise
