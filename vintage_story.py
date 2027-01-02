"""Вспомогательный модуль поддержки Vintage Story:
- создание %APPDATA%/VintagestoryData/clientsettings.json (если отсутствует)
- поиск исполняемого файла (по умолчанию PlayVintageStory.exe)
- проверка наличия .NET 8 Desktop Runtime (x64)
- скачивание и установка .NET 8 Desktop Runtime с UAC-повышением (ShellExecuteExW)
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import requests

log = logging.getLogger("vintage_story")

DEFAULT_EXE = "PlayVintageStory.exe"
DOTNET8_DESKTOP_URL = "https://aka.ms/dotnet/8.0/windowsdesktop-runtime-win-x64.exe"

ProgressCallback = Callable[[str, float], None] | None

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SW_SHOWNORMAL = 1
_ERROR_CANCELLED = 1223
_INFINITE = 0xFFFFFFFF
_ERROR_SUCCESS_REBOOT_REQUIRED = 3010


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def get_clientsettings_path(appdata_dir: Path | None = None) -> Path:
    """Возвращает путь к %APPDATA%/VintagestoryData/clientsettings.json."""
    if appdata_dir is None:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        appdata_dir = Path(base)
    return Path(appdata_dir) / "VintagestoryData" / "clientsettings.json"


def ensure_clientsettings(
    username: str | None = None,
    uuid: str | None = None,
    appdata_dir: Path | None = None,
) -> Path:
    """Проверяет %APPDATA%/VintagestoryData/clientsettings.json:
    - если файла нет — создаёт его с UUID и ником игрока;
    - если файл есть, но playeruid или playername отличаются — обновляет их,
      сохраняя все остальные настройки игры.
    """
    path = get_clientsettings_path(appdata_dir)

    settings: dict = {}
    if username is None or uuid is None:
        try:
            import auth_client
            settings = auth_client._load_settings() or {}
        except Exception as e:
            log.warning("[vs] не удалось загрузить настройки auth_client: %s", e)

    player_uid = str(uuid if uuid is not None else settings.get("uuid", ""))
    player_name = str(username if username is not None else settings.get("username", ""))

    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                data = {}
        except Exception as e:
            log.warning("[vs] повреждён clientsettings.json (%s) — пересоздаём", e)
            data = {}

        str_settings = data.get("stringSettings")
        if not isinstance(str_settings, dict):
            str_settings = {}
            data["stringSettings"] = str_settings

        changed = False
        if player_uid and str_settings.get("playeruid") != player_uid:
            str_settings["playeruid"] = player_uid
            changed = True
        if player_name and str_settings.get("playername") != player_name:
            str_settings["playername"] = player_name
            changed = True

        if changed:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            log.info("[vs] обновлён clientsettings.json: %s (playername=%s)", path, player_name)
        else:
            log.debug("[vs] clientsettings.json актуален: %s", path)
        return path

    payload = {
        "stringSettings": {
            "playeruid": player_uid,
            "playername": player_name,
        }
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("[vs] создан clientsettings.json: %s (playername=%s)", path, player_name)
    return path


def find_executable(mode_dir: Path, exe_name: str = DEFAULT_EXE) -> Path | None:
    """Ищет исполняемый файл в корне mode_dir или внутри вложенных папок."""
    if not mode_dir.exists():
        return None
    direct = mode_dir / exe_name
    if direct.is_file():
        return direct

    for cand in mode_dir.rglob(exe_name):
        if cand.is_file():
            return cand

    target_lower = exe_name.lower()
    for cand in mode_dir.rglob("*.exe"):
        if cand.is_file() and cand.name.lower() == target_lower:
            return cand
    return None


def is_dotnet8_installed() -> bool:
    """Проверяет наличие .NET 8 Windows Desktop Runtime (x64)."""
    candidates: list[Path] = []
    dotnet_root = os.environ.get("DOTNET_ROOT")
    if dotnet_root:
        candidates.append(Path(dotnet_root))
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates.append(Path(program_files) / "dotnet")
    candidates.append(Path(r"C:\Program Files\dotnet"))

    seen: set[Path] = set()
    for root in candidates:
        if root in seen:
            continue
        seen.add(root)
        desktop_dir = root / "shared" / "Microsoft.WindowsDesktop.App"
        if desktop_dir.is_dir():
            try:
                for entry in desktop_dir.iterdir():
                    if entry.is_dir() and entry.name.startswith("8."):
                        return True
            except OSError:
                pass

    try:
        proc = subprocess.run(
            ["dotnet", "--list-runtimes"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.strip().startswith("Microsoft.WindowsDesktop.App 8."):
                    return True
    except Exception:
        pass

    return False


def _run_elevated_and_wait(exe_path: Path, params: str) -> int:
    """Запускает установщик с запросом UAC через ShellExecuteExW и ждёт завершения."""
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = _SEE_MASK_NOCLOSEPROCESS
    sei.hwnd = None
    sei.lpVerb = "runas"
    sei.lpFile = str(exe_path)
    sei.lpParameters = params
    sei.lpDirectory = str(exe_path.parent)
    sei.nShow = _SW_SHOWNORMAL
    sei.hInstApp = None
    sei.lpIDList = None
    sei.lpClass = None
    sei.hkeyClass = None
    sei.dwHotKey = 0
    sei.hIconOrMonitor = None
    sei.hProcess = None

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    ok = shell32.ShellExecuteExW(ctypes.byref(sei))
    if not ok:
        err = ctypes.GetLastError()
        if err == _ERROR_CANCELLED:
            raise RuntimeError("Установка .NET 8 отменена пользователем (UAC).")
        raise RuntimeError(f"Не удалось запустить установщик .NET 8 (код ошибки Windows: {err}).")

    if not sei.hProcess:
        raise RuntimeError("Не удалось получить дескриптор процесса установщика .NET 8.")

    try:
        kernel32.WaitForSingleObject(sei.hProcess, _INFINITE)
        exit_code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
        return int(exit_code.value)
    finally:
        kernel32.CloseHandle(sei.hProcess)


def download_and_install_dotnet8(on_progress: ProgressCallback = None) -> bool:
    """Скачивает и устанавливает .NET 8 Desktop Runtime (x64)."""
    installer_path = Path(tempfile.gettempdir()) / "windowsdesktop-runtime-8-win-x64.exe"
    try:
        if on_progress:
            on_progress("Скачивание .NET 8 Desktop Runtime...", 0.0)

        with requests.get(DOTNET8_DESKTOP_URL, stream=True, timeout=60, allow_redirects=True) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length", 0))
            done = 0
            with open(installer_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        done += len(chunk)
                        if on_progress:
                            frac = (done / total) if total else -1.0
                            on_progress("Скачивание .NET 8 Desktop Runtime...", frac)

        if on_progress:
            on_progress("Установка .NET 8 Desktop Runtime...", -1.0)

        exit_code = _run_elevated_and_wait(installer_path, "/install /passive /norestart")
        installed = is_dotnet8_installed()
        if exit_code not in (0, _ERROR_SUCCESS_REBOOT_REQUIRED) and not installed:
            raise RuntimeError(
                f"Установщик .NET 8 завершился с ошибкой (код {exit_code})."
            )
        return installed
    finally:
        installer_path.unlink(missing_ok=True)
