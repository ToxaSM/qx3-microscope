#!/usr/bin/env python3
"""Live preview, lamp controls, and PNG capture for the Intel Play QX3."""

import hashlib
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
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from PIL import Image, ImageChops, ImageDraw, ImageFilter


WIDTH, HEIGHT = 352, 288
FRAME_BYTES = WIDTH * HEIGHT * 3
VIDEO_FPS = 12
VIDEO_LIMIT = 1024 ** 3
SHUTTER_HOLD_MS = 600
PPM_HEADER = f"P6\n{WIDTH} {HEIGHT}\n255\n".encode("ascii")
LAMPS = ("illuminator_1", "illuminator_2")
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
VERSION = "1.3.2"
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
MAX_UPDATE_BYTES = 100 * 1024 ** 2
MOTION_MASK = tuple(min(255, max(0, (value - 6) * 255 // 22)) for value in range(256))

WINDOWS_UPDATE = r"""
$ErrorActionPreference = 'Stop'
$application = $env:QX3_UPDATE_EXE
$stage = $env:QX3_UPDATE_STAGE
$candidate = Join-Path $stage 'QX3-Microscope.exe'
$backup = Join-Path $stage 'previous.exe'
$installed = $false
try {
    $previous = Get-Process -Id ([int]$env:QX3_UPDATE_PID) -ErrorAction SilentlyContinue
    if ($previous -and -not $previous.WaitForExit(30000)) {
        throw 'QX3 is still running.'
    }
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        try {
            [IO.File]::Replace($candidate, $application, $backup)
            $installed = $true
            break
        } catch [IO.IOException] {
            if ($attempt -eq 39) { throw }
            Start-Sleep -Milliseconds 250
        }
    }
    Start-Process -FilePath $application
} catch {
    $failure = $_.Exception.Message
    if ($installed -and [IO.File]::Exists($backup)) {
        try { [IO.File]::Replace($backup, $application, $null) }
        catch { $failure = $failure + [Environment]::NewLine + $_.Exception.Message }
    }
    Add-Type -AssemblyName System.Windows.Forms
    [void][Windows.Forms.MessageBox]::Show($failure, 'QX3 update')
} finally {
    if ([IO.File]::Exists($candidate)) { [IO.File]::Delete($candidate) }
    if ([IO.File]::Exists($backup) -and $installed -and -not $failure) { [IO.File]::Delete($backup) }
    if (-not [IO.File]::Exists($backup)) { [IO.Directory]::Delete($stage) }
}
"""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int
    digest: str


@lru_cache(maxsize=101)
def brightness_lut(level):
    exponent = 2 ** ((DEFAULT_BRIGHTNESS - level) / 30)
    return tuple(round(255 * (sample / 255) ** exponent) for sample in range(256)) * 3


def frame_image(pixels, brightness):
    frame = Image.frombytes("RGB", (WIDTH, HEIGHT), pixels)
    return frame if brightness == DEFAULT_BRIGHTNESS else frame.point(brightness_lut(brightness))


def denoise_frame(current, previous):
    # Keep moving edges sharp and average quieter areas over consecutive frames.
    motion = ImageChops.difference(current, previous).convert("L").filter(ImageFilter.MaxFilter(3))
    smoothed = Image.blend(current, previous, 0.65)
    return Image.composite(current, smoothed, motion.point(MOTION_MASK))


def riff_chunk(kind, data):
    return kind + struct.pack("<I", len(data)) + data + (b"\0" if len(data) % 2 else b"")


def avi_header(frame_count, largest_frame):
    main = struct.pack("<14I", round(1_000_000 / VIDEO_FPS), largest_frame * VIDEO_FPS,
                       0, 0x10, frame_count, 0, 1, largest_frame, WIDTH, HEIGHT, 0, 0, 0, 0)
    stream = struct.pack("<4s4sIHH8I4h", b"vids", b"MJPG", 0, 0, 0, 0, 1, VIDEO_FPS,
                         0, frame_count, largest_frame, 0xFFFFFFFF, 0, 0, 0, WIDTH, HEIGHT)
    bitmap = struct.pack("<IiiHH4sIiiII", 40, WIDTH, HEIGHT, 1, 24, b"MJPG", WIDTH * HEIGHT * 3,
                         0, 0, 0, 0)
    video_stream = riff_chunk(b"LIST", b"strl" + riff_chunk(b"strh", stream) + riff_chunk(b"strf", bitmap))
    return riff_chunk(b"LIST", b"hdrl" + riff_chunk(b"avih", main) + video_stream)


class VideoRecording:
    """Write a real-time MJPEG AVI using Pillow on both platforms."""

    def __init__(self, path, frame):
        self.path = path
        self.frame = frame
        self.started = time.monotonic()
        self.stopped = threading.Event()
        self.result = None
        self.worker = threading.Thread(target=self.write, daemon=True)
        self.worker.start()

    def write(self):
        temporary = None
        limited = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, suffix=".part", delete=False) as file:
                temporary = Path(file.name)
                file.write(b"RIFF\0\0\0\0AVI ")
                file.write(avi_header(0, 0))
                movi_start = file.tell()
                file.write(b"LIST\0\0\0\0movi")
                index = bytearray()
                previous = None
                count = largest_frame = 0
                due = self.started
                # The camera frame rate varies. Repeat the latest frame on a fixed time base.
                while True:
                    frame = self.frame
                    if frame is not previous:
                        jpeg = io.BytesIO()
                        frame_image(*frame).save(jpeg, format="JPEG", quality=85)
                        image = jpeg.getvalue()
                        chunk = riff_chunk(b"00dc", image)
                        previous = frame
                    offset = file.tell()
                    if offset + len(chunk) + len(index) + 24 > VIDEO_LIMIT:
                        limited = True
                        break
                    file.write(chunk)
                    index.extend(struct.pack("<4s3I", b"00dc", 0x10, offset - (movi_start + 8), len(image)))
                    largest_frame = max(largest_frame, len(image))
                    count += 1
                    due += 1 / VIDEO_FPS
                    if self.stopped.wait(max(0, due - time.monotonic())):
                        break
                    # Resume without writing a backlog after a long scheduler pause.
                    if time.monotonic() - due > 1:
                        due = time.monotonic()
                end_of_video = file.tell()
                file.write(riff_chunk(b"idx1", bytes(index)))
                end_of_file = file.tell()
                file.seek(4)
                file.write(struct.pack("<I", end_of_file - 8))
                file.seek(12)
                file.write(avi_header(count, largest_frame))
                file.seek(movi_start + 4)
                file.write(struct.pack("<I", end_of_video - movi_start - 8))
            if WINDOWS:
                os.rename(temporary, self.path)
            else:
                os.link(temporary, self.path)
        except (OSError, ValueError, struct.error) as error:
            result = (False, str(error), False)
        else:
            result = (True, "", limited)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    LOGGER.exception("Could not remove temporary video")
        self.result = result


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


def latest_release():
    request = Request(f"https://api.github.com/repos/{REPOSITORY}/releases/latest", headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{REPOSITORY_NAME}/{VERSION}",
    })
    with urlopen(request, timeout=6) as response:
        metadata = json.loads(response.read(2_000_000))
    if not isinstance(metadata, dict):
        raise ValueError("GitHub вернул неожиданный ответ.")
    tag = metadata.get("tag_name")
    version = version_number(tag)
    number = ".".join(map(str, version))
    name = (f"{REPOSITORY_NAME}-{number}-windows-x64.zip" if WINDOWS
            else f"{REPOSITORY_NAME}-{number}-1.noarch.rpm")
    url = f"{PROJECT_URL}/releases/download/{quote(tag, safe='')}/{name}"
    for asset in metadata.get("assets", []):
        if not isinstance(asset, dict) or asset.get("name") != name:
            continue
        digest, size = asset.get("digest"), asset.get("size")
        if (asset.get("browser_download_url") == url
                and isinstance(digest, str) and re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
                and type(size) is int and 0 < size <= MAX_UPDATE_BYTES):
            return version, ReleaseAsset(name, url, size, digest[7:])
    return version, None


def download_update(asset, destination):
    digest = hashlib.sha256()
    size = 0
    request = Request(asset.url, headers={"User-Agent": f"{REPOSITORY_NAME}/{VERSION}"})
    with urlopen(request, timeout=20) as response, destination.open("xb") as file:
        final = urlsplit(response.geturl())
        if final.scheme != "https" or final.hostname not in (
            "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com",
        ):
            raise ValueError("GitHub перенаправил загрузку на неожиданный адрес.")
        while chunk := response.read(256 * 1024):
            size += len(chunk)
            if size > asset.size:
                raise ValueError("Размер файла не совпадает с данными выпуска.")
            digest.update(chunk)
            file.write(chunk)
    if size != asset.size or digest.hexdigest() != asset.digest:
        raise ValueError("Контрольная сумма или размер файла не совпадают с данными выпуска.")


def stage_windows_update(asset, application):
    stage = Path(tempfile.mkdtemp(prefix=".qx3-update-", dir=application.parent))
    archive_path = stage / asset.name
    executable = stage / "QX3-Microscope.exe"
    try:
        download_update(asset, archive_path)
        with ZipFile(archive_path) as archive:
            member = archive.getinfo(executable.name)
            if not 0 < member.file_size <= MAX_UPDATE_BYTES:
                raise ValueError("Размер программы в ZIP превышает допустимый.")
            with archive.open(member) as source, executable.open("xb") as destination:
                if source.read(2) != b"MZ":
                    raise ValueError("В ZIP отсутствует исполняемый файл Windows.")
                destination.write(b"MZ")
                shutil.copyfileobj(source, destination)
        archive_path.unlink()
    except Exception:
        archive_path.unlink(missing_ok=True)
        executable.unlink(missing_ok=True)
        stage.rmdir()
        raise
    return stage


def launch_windows_update(application, stage):
    environment = dict(os.environ, QX3_UPDATE_EXE=str(application), QX3_UPDATE_STAGE=str(stage),
                       QX3_UPDATE_PID=str(os.getpid()), PYINSTALLER_RESET_ENVIRONMENT="1")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen([str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                      "-Command", WINDOWS_UPDATE], env=environment, creationflags=NO_CONSOLE)


def install_linux_update(asset):
    pkexec = shutil.which("pkexec")
    dnf, rpm = shutil.which("dnf"), shutil.which("rpm")
    if not pkexec or not (dnf or rpm):
        raise OSError("Для установки нужны pkexec и dnf или rpm.")
    with tempfile.TemporaryDirectory(prefix="qx3-update-") as directory:
        package = Path(directory) / asset.name
        download_update(asset, package)
        installer = [dnf, "-y", "install"] if dnf else [rpm, "-U"]
        result = subprocess.run([pkexec, *installer, str(package)], capture_output=True,
                                text=True, errors="replace", timeout=600)
        if result.returncode:
            LOGGER.warning("RPM update failed (%s): %s", result.returncode, result.stderr[-1500:])
            if result.returncode in (126, 127):
                raise OSError("Установка отменена или системе не удалось запросить права администратора.")
            raise OSError("Пакетный менеджер не установил обновление. Подробности в журнале.")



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
    elif action == "record":
        draw.ellipse((25, 25, 103, 103), fill=color)
    elif action == "stop":
        draw.rounded_rectangle((24, 24, 104, 104), radius=13, fill=color)
    elif action == "denoise":
        draw.polygon(((51, 15), (60, 42), (88, 52), (60, 62),
                      (51, 90), (42, 62), (15, 52), (42, 42)), fill=color)
        draw.polygon(((99, 72), (105, 88), (121, 94), (105, 100),
                      (99, 116), (93, 100), (77, 94), (93, 88)), fill=color)
    elif action == "folder":
        draw.line(((15, 98), (15, 34), (47, 34), (57, 48), (108, 48), (108, 58)),
                  fill=color, width=8, joint="curve")
        draw.line(((15, 98), (31, 62), (118, 62), (106, 98), (15, 98)),
                  fill=color, width=8, joint="curve")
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


class HoverHint:
    def __init__(self, root):
        self.root = root
        self.target = None
        self.timer = None
        self.label = None

    def bind(self, button, text):
        button.bind("<Enter>", lambda _event: self.show_after_delay(button, text), add="+")
        for sequence in ("<Leave>", "<ButtonPress>", "<Unmap>", "<Destroy>"):
            button.bind(sequence, lambda _event: self.hide(button), add="+")

    def show_after_delay(self, target, text, bounds=None):
        self.hide()
        self.target = target
        self.timer = self.root.after(450, self.show, target, text, bounds)

    def show(self, target, text, bounds):
        self.timer = None
        if not target.winfo_exists() or not target.winfo_viewable():
            return
        window = target.winfo_toplevel()
        self.label = tk.Label(window, text=text, padx=8, pady=4, background=FRAME_BLUE,
                              foreground=WHITE, highlightbackground="#3874b5", highlightthickness=1,
                              font=("DejaVu Sans", 9))
        left, top, right, bottom = bounds or (0, 0, target.winfo_width(), target.winfo_height())
        left += target.winfo_rootx() - window.winfo_rootx()
        right += target.winfo_rootx() - window.winfo_rootx()
        top += target.winfo_rooty() - window.winfo_rooty()
        bottom += target.winfo_rooty() - window.winfo_rooty()
        width, height = self.label.winfo_reqwidth(), self.label.winfo_reqheight()
        x = max(4, min((left + right - width) // 2, window.winfo_width() - width - 4))
        y = bottom + 5 if bottom + height + 5 <= window.winfo_height() else max(4, top - height - 5)
        self.label.place(x=x, y=y)
        self.label.lift()

    def hide(self, target=None):
        if target is not None and target is not self.target:
            return
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self.label is not None:
            self.label.destroy()
            self.label = None
        self.target = None


class Microscope:
    def __init__(self, root, logging_error=""):
        self.root = root
        self.hover_hint = HoverHint(root)
        self.settings_file = settings_path()
        self.settings = read_settings(self.settings_file)
        self.normal_geometry = self.settings["geometry"]
        self.settings_window = None
        self.diagnostic_trace = None
        self.update_status = tk.StringVar(root)
        self.diagnostic_status = tk.StringVar(root, logging_error)
        self.update_events = queue.SimpleQueue()
        self.update_in_progress = False
        self.update_install_events = queue.SimpleQueue()
        self.update_installing = False
        self.update_asset = None
        self.settings_update_button = None
        self.device = None
        self.process = None
        self.capture_errors = None
        self.shutter = None
        self.shutter_held = False
        self.shutter_timer = None
        self.recording = None
        self.recording_from_shutter = False
        self.windows_capture = None
        self.windows_events = queue.SimpleQueue()
        self.connection_events = queue.SimpleQueue()
        self.notice_timer = None
        self.save_popup = None
        self.picture_folder = picture_folder() / "Микроскоп QX3"
        self.frames = deque(maxlen=1)
        self.display_photo = tk.PhotoImage(master=root)
        self.last_raw_frame = None
        self.last_frame = None
        self.denoise_enabled = tk.BooleanVar(root)
        self.denoise_history = None
        self.preview_needs_update = False
        self.preview_size = (0, 0)
        self.resize_deadline = 0
        self.rendered_frame = None
        self.rendered_size = None
        self.rendered_brightness = None
        self.fit_window = tk.BooleanVar(
            root, self.settings["remember_window"] and self.settings["fit_window"],
        )
        self.lamps = [tk.BooleanVar(root) for _ in LAMPS]
        self.lamp_state = (False, False)
        self.brightness = DEFAULT_BRIGHTNESS
        self.brightness_timer = None
        self.brightness_value = tk.DoubleVar(root, self.brightness)
        self.brightness_text = tk.StringVar(root, f"{self.brightness}%")
        self.status = tk.StringVar(root)
        self.shutter_status = tk.StringVar(root)
        self.capture_error = tk.StringVar(root)
        self.video_error = tk.StringVar(root)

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
        settings_button = ttk.Button(status_row, text="Настройки", image=self.gear_icon,
                                     command=self.open_settings, style="Gear.TButton")
        settings_button.pack(side="right", fill="y")
        self.hover_hint.bind(settings_button, "Настройки")
        self.connection_label = tk.Label(
            header, background=FRAME_BLUE, foreground=MUTED_BLUE, font=("DejaVu Sans", 10),
        )
        self.retry_icon = action_icon(root, "retry", "#d0efff", size=20)
        self.connect_button = ttk.Button(
            header, text="Подключить микроскоп", image=self.retry_icon, command=self.connect,
            style="Retry.TButton",
        )
        self.hover_hint.bind(self.connect_button, "Подключить микроскоп")
        self.connection_label.pack(side="right")
        self.show_connection(False)

        self.update_banner = ttk.Frame(panel, style="QX3.TFrame")
        self.update_banner_label = ttk.Label(self.update_banner, style="Update.TLabel")
        self.update_banner_label.pack(side="left")
        self.update_release_button = ttk.Button(self.update_banner, text="Обновить",
                                                command=self.install_update, style="Media.TButton")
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
            (action_icon(root, direction, "#d0efff", size=26),
             action_icon(root, direction, "#e5ffbd", size=26, lit=True))
            for direction in ("upper", "lower")
        )
        self.capture_icon = action_icon(root, "camera", "#122e19", size=24)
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
        brightness_panel = ttk.Frame(self.preview, style="Brightness.TFrame", padding=(3, 5))
        self.denoise_icons = (
            action_icon(root, "denoise", "#d0efff", size=20),
            action_icon(root, "denoise", "#e5ffbd", size=20),
        )
        self.denoise_button = ttk.Checkbutton(
            brightness_panel, text="Шумоподавление", compound="image",
            image=(self.denoise_icons[0], "selected", self.denoise_icons[1]), variable=self.denoise_enabled,
            command=self.toggle_denoise, style="Denoise.TCheckbutton",
        )
        self.denoise_button.pack(pady=(0, 4))
        self.hover_hint.bind(self.denoise_button, "Шумоподавление")
        ttk.Label(brightness_panel, text="Яркость\nкадра", justify="center",
                  style="Brightness.TLabel").pack()
        self.brightness_reset_icon = action_icon(root, "refresh", "#d0efff", size=18)
        self.brightness_reset = ttk.Button(
            brightness_panel, image=self.brightness_reset_icon, style="Reset.TButton", width=0,
            command=lambda: self.brightness_slider.set(DEFAULT_BRIGHTNESS),
        )
        self.brightness_reset.pack(side="bottom")
        self.hover_hint.bind(self.brightness_reset, "Сбросить яркость до 50%")
        ttk.Label(brightness_panel, textvariable=self.brightness_text,
                  style="Brightness.TLabel").pack(side="bottom", pady=(0, 4))
        self.brightness_slider = ttk.Scale(
            brightness_panel, from_=100, to=0, orient="vertical", length=24,
            variable=self.brightness_value, style="Brightness.Vertical.TScale",
            command=self.brightness_changed,
        )
        self.brightness_slider.pack(fill="y", expand=True, pady=4)
        self.set_brightness_controls(False)
        self.brightness_overlay = self.preview.create_window(0, 0, window=brightness_panel, anchor="n")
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
        media = ttk.Frame(panel, style="QX3.TFrame")
        media.pack(fill="x")
        self.record_icon = action_icon(root, "record", RED, size=20)
        self.stop_icon = action_icon(root, "stop", RED, size=20)
        self.folder_icon = action_icon(root, "folder", "#d0efff", size=22)
        self.save_button = ttk.Button(
            media, text="Снимок", image=self.capture_icon, compound="left",
            command=self.save, style="Capture.TButton", width=0,
        )
        self.record_button = ttk.Button(
            media, text="Видео", image=self.record_icon, compound="left",
            command=self.toggle_recording, style="Media.TButton", width=0,
        )
        folder_button = ttk.Button(
            media, image=self.folder_icon, command=self.open_picture_folder, style="Media.TButton", width=0,
        )
        self.hover_hint.bind(folder_button, "Открыть папку со снимками и видео")
        for column, button, weight in ((0, self.save_button, 4), (2, self.record_button, 4), (4, folder_button, 2)):
            media.columnconfigure(column, weight=weight, uniform="media")
            button.grid(row=0, column=column, sticky="nsew")
        media.columnconfigure(1, minsize=6)
        media.columnconfigure(3, minsize=6)
        self.messages = ttk.Frame(panel, style="QX3.TFrame")
        for row, message in enumerate((self.status, self.shutter_status, self.capture_error, self.video_error)):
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
        style.configure("Brightness.TFrame", background=VIEW_DARK)
        style.configure("Brightness.TLabel", background=VIEW_DARK, foreground=MUTED_BLUE,
                        font=("DejaVu Sans", 9))
        style.configure("Brightness.Vertical.TScale", troughcolor="#193458",
                        background="#28619f", bordercolor=VIEW_DARK, lightcolor="#28619f",
                        darkcolor="#28619f", sliderlength=16)
        style.map("Brightness.Vertical.TScale",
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
            ("Lamp.TCheckbutton", 10, (9, 7), WHITE, NAVY,
             ("#174586", "#2159a5", "#237962", "#12294f")),
            ("Denoise.TCheckbutton", 9, (4, 2), WHITE, VIEW_DARK,
             ("#193c70", "#2159a5", "#237962", "#12294f")),
            ("Capture.TButton", 10, (6, 8), "#122e19", NAVY,
             (GREEN, "#b7f46c", "#8dcc38", "#446336")),
            ("Media.TButton", 10, (8, 5), WHITE, NAVY,
             ("#174586", "#2159a5", "#1a5097", "#12294f")),
            ("Gear.TButton", 10, (7, 5), WHITE, NAVY,
             ("#1a427e", "#2159a5", "#2159a5", "#12294f")),
            ("Retry.TButton", 10, (4, 2), WHITE, FRAME_BLUE,
             ("#1a427e", "#2159a5", "#2159a5", "#12294f")),
            ("Reset.TButton", 10, (2, 2), WHITE, VIEW_DARK,
             ("#193c70", "#2159a5", "#237962", "#12294f")),
            ("SettingsAction.TButton", 10, (8, 7), WHITE, SETTINGS_PANEL,
             ("#174586", "#2159a5", "#1a5097", "#12294f")),
            ("SettingsToggle.TCheckbutton", 10, (10, 7), WHITE, SETTINGS_PANEL,
             ("#174586", "#2159a5", "#237962", "#12294f")),
            ("SettingsSave.TButton", 12, (10, 8), "#122e19", NAVY,
             (GREEN, "#b7f46c", "#8dcc38", "#446336")),
        ):
            # ttk tiles the centre and edges instead of scaling them. A wide source tile
            # avoids thousands of small GDI draws when the window is resized on Windows.
            tile_size = 28 if name in (
                "Gear.TButton", "Retry.TButton", "Denoise.TCheckbutton", "Reset.TButton",
            ) else (512, 96)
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
        self.settings_update_button = ttk.Button(
            github_panel, text="Обновить", command=self.install_update, style="SettingsAction.TButton",
        )
        self.refresh_update_buttons()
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
        if self.update_installing:
            return
        self.update_status.set("Проверяем GitHub…")
        self.check_updates()

    def startup_update_check(self):
        self.startup_update_timer = None
        self.check_updates()

    def check_updates(self):
        if self.update_in_progress or self.update_installing:
            return
        self.update_in_progress = True
        threading.Thread(target=self.fetch_update, daemon=True).start()

    def fetch_update(self):
        release, error = None, ""
        try:
            release = latest_release()
        except HTTPError as failure:
            error = ("Репозиторий или опубликованный выпуск не найден."
                     if failure.code == 404 else f"GitHub ответил ошибкой {failure.code}.")
        except (URLError, OSError):
            error = "Не удалось подключиться к GitHub."
        except (ValueError, KeyError, TypeError) as failure:
            error = f"Не удалось прочитать версию выпуска: {failure}"
        self.update_events.put((release, error))

    def show_update_result(self):
        try:
            release, error = self.update_events.get_nowait()
        except queue.Empty:
            return
        self.update_in_progress = False
        if release is not None and release[0] > version_number(VERSION):
            version, self.update_asset = release
            tag = ".".join(map(str, version))
            message = f"Доступна версия {tag}."
            if self.update_asset is None:
                message += " Проверенный пакет для этой системы пока недоступен."
            self.set_update_status(message, banner=True)
        else:
            if not error:
                self.update_asset = None
                self.update_banner.pack_forget()
            self.set_update_status(error or f"Установлена актуальная версия {VERSION}.")
        self.refresh_update_buttons()

    def set_update_status(self, message, banner=False):
        self.update_status.set(message)
        if banner:
            self.update_banner_label.configure(text=message, wraplength=310)
            self.update_banner.pack(before=self.stage, fill="x", pady=(0, 8))

    def refresh_update_buttons(self):
        update = self.settings_update_button
        if self.update_asset is None:
            self.update_release_button.pack_forget()
            if update is not None and update.winfo_exists():
                update.pack_forget()
            return
        state = "disabled" if self.update_installing else "!disabled"
        self.update_release_button.pack(side="right", padx=(5, 0))
        self.update_release_button.state([state])
        if update is not None and update.winfo_exists():
            update.pack(anchor="w", pady=(8, 0))
            update.state([state])

    def install_update(self):
        if self.update_asset is None or self.update_installing or self.update_in_progress:
            return
        if self.recording is not None:
            self.set_update_status("Завершите запись видео перед обновлением.", banner=True)
            return
        if WINDOWS and not getattr(sys, "frozen", False):
            self.set_update_status("Запустите собранный EXE для обновления.", banner=True)
            return
        self.update_installing = True
        self.record_button.state(["disabled"])
        message = ("Скачиваем обновление…" if WINDOWS
                   else "Скачиваем обновление. Для установки система запросит подтверждение.")
        self.set_update_status(message, banner=True)
        self.refresh_update_buttons()
        threading.Thread(target=self.prepare_update, args=(self.update_asset,), daemon=True).start()

    def prepare_update(self, asset):
        stage, error = None, ""
        try:
            if WINDOWS:
                stage = stage_windows_update(asset, Path(sys.executable).resolve())
            else:
                install_linux_update(asset)
        except (OSError, ValueError, KeyError, BadZipFile, RuntimeError, subprocess.TimeoutExpired) as failure:
            LOGGER.warning("Could not install update: %s", failure)
            error = str(failure)
        self.update_install_events.put((stage, error))

    def finish_update(self):
        try:
            stage, error = self.update_install_events.get_nowait()
        except queue.Empty:
            return
        self.update_installing = False
        if stage is not None:
            try:
                launch_windows_update(Path(sys.executable).resolve(), stage)
            except (OSError, KeyError) as failure:
                LOGGER.warning("Could not launch Windows updater: %s", failure)
                (stage / "QX3-Microscope.exe").unlink(missing_ok=True)
                stage.rmdir()
                error = str(failure)
            else:
                self.close()
                return True
        if not error:
            self.update_asset = None
            self.set_update_status("Обновление установлено. Перезапустите программу.", banner=True)
        else:
            self.set_update_status(f"Обновление не установлено. {error}", banner=True)
        if self.last_frame is not None:
            self.record_button.state(["!disabled"])
        self.refresh_update_buttons()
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
        self.last_raw_frame = None
        self.last_frame = None
        self.denoise_history = None
        self.rendered_frame = None
        self.preview.itemconfigure(self.preview_image, image="")
        self.save_button.state(["disabled"])
        self.record_button.state(["disabled"])
        for button in self.lamp_buttons:
            button.state(["disabled"])
        self.set_brightness_controls(False)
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
                self.lamp_state = value
                self.denoise_history = None
                LOGGER.info("Lights: lower=%s upper=%s", *self.lamp_state)
                self.status.set("")
                for button in self.lamp_buttons:
                    button.state(["!disabled"])
            elif event == "shutter":
                self.handle_shutter(value)

    def probe_connection(self):
        try:
            for program in ("v4l2-ctl", "ffmpeg"):
                if not shutil.which(program):
                    raise RuntimeError(f"В системе отсутствует {program}.")
            device = find_qx3()
            lamp_values = v4l2(device, "--get-ctrl=" + ",".join(LAMPS))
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
        for _, _, kind, code, value in INPUT_EVENT.iter_unpack(events):
            if (kind, code) == (EV_KEY, KEY_CAMERA) and value in (0, 1):
                self.handle_shutter(bool(value))

    def handle_shutter(self, down):
        if down:
            if not self.shutter_held and self.last_frame is not None:
                self.shutter_held = True
                self.shutter_timer = self.root.after(SHUTTER_HOLD_MS, self.record_from_shutter)
        elif self.shutter_held:
            self.shutter_held = False
            if self.shutter_timer is not None:
                self.root.after_cancel(self.shutter_timer)
                self.shutter_timer = None
                self.save()
            elif self.recording_from_shutter:
                self.stop_recording()

    def record_from_shutter(self):
        self.shutter_timer = None
        self.start_recording(from_shutter=True)

    def disconnect_shutter(self):
        if self.shutter_timer is not None:
            self.root.after_cancel(self.shutter_timer)
            self.shutter_timer = None
        self.shutter_held = False
        if self.recording_from_shutter:
            self.stop_recording()
        if self.shutter is not None:
            self.root.deletefilehandler(self.shutter)
            os.close(self.shutter)
            self.shutter = None
        self.shutter_status.set("")

    def invalidate_preview(self, _event=None):
        self.preview_needs_update = True

    def toggle_denoise(self):
        self.denoise_history = None
        if self.last_raw_frame is not None:
            self.accept_frame(self.last_raw_frame)
        LOGGER.info("Noise reduction: %s", self.denoise_enabled.get())

    def accept_frame(self, pixels):
        self.last_raw_frame = pixels
        self.last_frame = pixels
        if self.denoise_enabled.get():
            current = Image.frombytes("RGB", (WIDTH, HEIGHT), pixels)
            if self.denoise_history is not None:
                current = denoise_frame(current, self.denoise_history)
                self.last_frame = current.tobytes()
            self.denoise_history = current
        if self.recording is not None and not self.recording.stopped.is_set():
            self.recording.frame = (self.last_frame, self.brightness)
        self.invalidate_preview()

    def resize_preview(self, event):
        size = (event.width, event.height)
        if size == self.preview_size:
            return
        self.preview_size = size
        self.resize_deadline = time.monotonic() + RESIZE_SETTLE_SECONDS
        self.preview.coords(self.preview_image, event.width // 2, event.height // 2)
        brightness_bounds = self.preview.bbox(self.brightness_overlay)
        brightness_width = brightness_bounds[2] - brightness_bounds[0]
        controls_x = event.width - max(27, (brightness_width + 1) // 2 + 3)
        self.preview.coords(self.fit_background, controls_x, 27)
        self.preview.coords(self.fit_icon, controls_x, 27)
        overlay_top = 55
        self.preview.coords(self.brightness_overlay, controls_x, overlay_top)
        self.preview.itemconfigure(self.brightness_overlay, height=max(1, event.height - overlay_top - 8))
        self.hover_hint.hide()
        self.invalidate_preview()

    def highlight_fit(self, highlighted):
        self.fit_highlight = highlighted
        self.preview.configure(cursor="hand2" if highlighted else "")
        self.refresh_fit()
        if highlighted:
            text = "Вернуть исходный масштаб" if self.fit_window.get() else "Подогнать под размер окна"
            self.hover_hint.show_after_delay(self.preview, text, self.preview.bbox("fit"))
        else:
            self.hover_hint.hide(self.preview)

    def refresh_fit(self, _event=None):
        highlighted = self.fit_highlight or self.root.focus_get() == self.preview
        self.preview.itemconfigure(self.fit_background,
                                   image=self.fit_tiles[self.fit_window.get(), highlighted])

    def toggle_fit(self, _event=None):
        self.hover_hint.hide(self.preview)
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
        brightness = self.brightness
        if (self.last_frame is self.rendered_frame and size == self.rendered_size
                and brightness == self.rendered_brightness):
            return
        started = time.monotonic()
        if size != (WIDTH, HEIGHT):
            frame = frame_image(self.last_frame, brightness)
            resized = frame.resize(size, Image.Resampling.BILINEAR)
            header = f"P6\n{size[0]} {size[1]}\n255\n".encode("ascii")
            self.display_photo.configure(data=header + resized.tobytes(), format="PPM")
        else:
            pixels = self.last_frame if brightness == DEFAULT_BRIGHTNESS else frame_image(
                self.last_frame, brightness,
            ).tobytes()
            self.display_photo.configure(data=PPM_HEADER + pixels, format="PPM")
        self.preview.itemconfigure(self.preview_image, image=self.display_photo)
        self.rendered_frame = self.last_frame
        self.rendered_size = size
        self.rendered_brightness = brightness
        if resized_view:
            LOGGER.info("Preview %sx%s, video %sx%s rendered in %.1f ms",
                        width, height, *size, (time.monotonic() - started) * 1000)

    def update_preview(self):
        self.show_update_result()
        if self.finish_update():
            return
        self.update_recording()
        if WINDOWS:
            self.handle_windows_events()
        if self.process is not None and self.process.poll() is not None:
            self.capture_errors.seek(0)
            error = self.capture_errors.read(4096).decode(errors="replace").strip()
            self.capture_failed(error)
        if (self.process is not None or self.windows_capture is not None) and self.frames:
            self.accept_frame(self.frames.pop())
            if self.save_button.instate(["disabled"]):
                self.save_button.state(["!disabled"])
                if self.recording is None and not self.update_installing:
                    self.record_button.state(["!disabled"])
                for button in self.lamp_buttons:
                    button.state(["!disabled"])
                self.set_brightness_controls(True)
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
        self.last_raw_frame = None
        self.last_frame = None
        self.denoise_history = None
        self.preview.itemconfigure(self.preview_image, image="")
        self.show_disconnected(error or "Видеопоток остановлен. Проверьте подключение микроскопа.")
        self.save_button.state(["disabled"])
        self.record_button.state(["disabled"])
        for button, lamp, enabled in zip(self.lamp_buttons[::-1], self.lamps, self.lamp_state):
            button.state(["disabled"])
            lamp.set(enabled)
        self.set_brightness_controls(False)

    def set_lamps(self):
        requested = tuple(lamp.get() for lamp in self.lamps)
        if self.windows_capture is not None:
            for button in self.lamp_buttons:
                button.state(["disabled"])
            self.windows_capture.set_lights(*requested)
            return
        settings = ",".join(f"{name}={int(enabled)}" for name, enabled in zip(LAMPS, requested))
        try:
            v4l2(self.device, f"--set-ctrl={settings}")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            LOGGER.warning("Could not change light settings: %s", error)
            for lamp, enabled in zip(self.lamps, self.lamp_state):
                lamp.set(enabled)
            self.status.set(f"Подсветка: {error}")
        else:
            self.lamp_state = requested
            self.denoise_history = None
            self.status.set("")
            LOGGER.info("Lights: lower=%s upper=%s", *requested)

    def set_brightness_controls(self, available):
        state = "disabled" if not available else "!disabled"
        self.brightness_slider.state([state])
        self.brightness_reset.state([state])

    def brightness_changed(self, value):
        if self.brightness_slider.instate(["disabled"]):
            return
        brightness = round(float(value))
        if brightness == self.brightness:
            return
        self.brightness = brightness
        if self.recording is not None and not self.recording.stopped.is_set():
            self.recording.frame = (self.last_frame, brightness)
        self.brightness_text.set(f"{brightness}%")
        self.invalidate_preview()
        self.cancel_brightness()
        self.brightness_timer = self.root.after(120, self.log_brightness)

    def cancel_brightness(self):
        if self.brightness_timer is not None:
            self.root.after_cancel(self.brightness_timer)
            self.brightness_timer = None

    def log_brightness(self):
        self.brightness_timer = None
        LOGGER.info("Image brightness: %s", self.brightness)

    def start_recording(self, from_shutter=False):
        if self.recording is not None or self.last_frame is None or self.update_installing:
            return
        path = self.picture_folder / datetime.now().strftime("QX3-%Y%m%d-%H%M%S-%f.avi")
        self.close_save_notice()
        self.video_error.set("")
        self.recording = VideoRecording(path, (self.last_frame, self.brightness))
        self.recording_from_shutter = from_shutter
        self.record_button.configure(text="Стоп · 0:00", image=self.stop_icon)
        LOGGER.info("Started AVI recording by %s", "shutter" if from_shutter else "interface")

    def toggle_recording(self):
        if self.recording is None:
            self.start_recording()
        else:
            self.stop_recording()

    def stop_recording(self):
        if self.recording is not None:
            self.recording.stopped.set()
            self.recording_from_shutter = False
            self.record_button.configure(text="Сохранение…")
            self.record_button.state(["disabled"])

    def update_recording(self, notify=True):
        recording = self.recording
        if recording is None:
            return
        if recording.result is None:
            if not recording.stopped.is_set():
                minutes, seconds = divmod(int(time.monotonic() - recording.started), 60)
                label = f"Стоп · {minutes}:{seconds:02d}"
                if self.record_button.cget("text") != label:
                    self.record_button.configure(text=label)
            return
        self.recording = None
        self.recording_from_shutter = False
        self.record_button.configure(text="Видео", image=self.record_icon)
        self.record_button.state(["!disabled" if self.last_frame is not None else "disabled"])
        success, error, limited = recording.result
        if not success:
            LOGGER.warning("Could not save AVI: %s", error)
            self.video_error.set(f"Видео не сохранено: {error}")
        else:
            LOGGER.info("Saved AVI recording")
            if limited:
                self.video_error.set("Запись остановлена при достижении 1 ГиБ. Видео сохранено.")
            if notify:
                self.show_save_notice(recording.path, "Видео сохранено")

    def open_picture_folder(self):
        try:
            self.picture_folder.mkdir(parents=True, exist_ok=True)
            if WINDOWS:
                os.startfile(str(self.picture_folder))
            else:
                subprocess.Popen(["xdg-open", str(self.picture_folder)], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            LOGGER.warning("Could not open pictures folder: %s", error)
            self.capture_error.set(f"Не удалось открыть папку: {error}")

    def save(self):
        if self.last_frame is None:
            return
        destination = self.picture_folder / datetime.now().strftime("QX3-%Y%m%d-%H%M%S-%f.png")
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            frame = frame_image(self.last_frame, self.brightness)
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

    def show_save_notice(self, destination, title="Снимок сохранён"):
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
        tk.Label(header, text=title, font=("DejaVu Sans", 12, "bold"),
                 foreground=GREEN, background=FRAME_BLUE).pack(side="left")
        close = tk.Button(header, text="×", command=self.close_save_notice,
                          relief="flat", borderwidth=0, highlightthickness=0,
                          background=FRAME_BLUE, foreground=WHITE,
                          activebackground="#2159a5", activeforeground=WHITE,
                          font=("DejaVu Sans", 13, "bold"), padx=7)
        close.pack(side="right")
        self.hover_hint.bind(close, "Закрыть уведомление")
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
        if self.save_popup == popup and popup.winfo_viewable() and self.recording is None:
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
        self.stop_recording()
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
        if self.update_installing:
            self.set_update_status("Дождитесь завершения обновления.", banner=True)
            return
        if self.recording is not None:
            self.stop_recording()
            if self.recording.result is None:
                self.root.after(50, self.close)
                return
            self.update_recording(notify=False)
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
