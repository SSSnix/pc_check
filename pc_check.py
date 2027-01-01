#!/usr/bin/env python3
"""Быстрая проверка состояния ПК.

Запуск из терминала:
    py pc_check.py            # базовый режим
    py pc_check.py quick      # только главное, 1-2 секунды
    py pc_check.py full       # расширенный режим
    py pc_check.py base --no-color

Коды выхода: 0 - всё в норме, 1 - есть предупреждения, 2 - есть проблемы.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import ctypes
    import winreg
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    kernel32.GetSystemTimes.argtypes = [ctypes.POINTER(FILETIME)] * 3
    kernel32.GetSystemTimes.restype = wintypes.BOOL
    kernel32.GetTickCount64.argtypes = []
    kernel32.GetTickCount64.restype = ctypes.c_ulonglong
    kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetDriveTypeW.restype = wintypes.UINT
    kernel32.GetDiskFreeSpaceExW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.POINTER(ctypes.c_ulonglong),
        ctypes.c_void_p,
    ]
    kernel32.GetDiskFreeSpaceExW.restype = wintypes.BOOL

CREATE_NO_WINDOW = 0x08000000

COLORS = {
    "OK": "\033[32m",
    "ВНИМАНИЕ": "\033[33m",
    "ПРОБЛЕМА": "\033[1;31m",
    "ИНФО": "\033[36m",
    "Н/Д": "\033[90m",
}
RESET = "\033[0m"

MODE_TITLES = {"quick": "быстрый", "base": "базовый", "full": "расширенный", "record": "запись"}

TASK_NAME = "pc_check_elevated"
TEMP_CACHE_MAX_AGE = 120.0
RECORD_INTERVAL = 0.5
RECORD_FILE = Path(__file__).resolve().parent / "record.csv"


@dataclass
class Check:
    name: str
    value: str
    status: str  # OK | ВНИМАНИЕ | ПРОБЛЕМА | ИНФО | Н/Д


# ---------------------------------------------------------------- helpers


def configure_stdio() -> None:
    """Перевести stdout/stderr в UTF-8, чтобы русский текст не ломался в пайпах и IDE."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def run_ps(script: str, timeout: float = 15.0) -> str | None:
    """Выполнить команду PowerShell и вернуть stdout. None при ошибке."""
    if not IS_WIN:
        return None
    full = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", full],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def fmt_gb(num_bytes: float) -> str:
    gb = num_bytes / (1024 ** 3)
    return f"{gb:.1f} ГБ" if gb < 100 else f"{gb:.0f} ГБ"


def fmt_uptime(seconds: float) -> str:
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} д")
    if hours or days:
        parts.append(f"{hours} ч")
    parts.append(f"{minutes} мин")
    return " ".join(parts)


def memory_status() -> "MEMORYSTATUSEX | None":
    if not IS_WIN:
        return None
    mem = MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
        return None
    return mem


def _memory_percent() -> float | None:
    mem = memory_status()
    if mem is None or mem.ullTotalPhys == 0:
        return None
    return (mem.ullTotalPhys - mem.ullAvailPhys) / mem.ullTotalPhys * 100


def _pagefile_percent() -> float | None:
    mem = memory_status()
    if mem is None or mem.ullTotalPageFile == 0:
        return None
    return (mem.ullTotalPageFile - mem.ullAvailPageFile) / mem.ullTotalPageFile * 100


# ---------------------------------------------------------------- checks


def _system_times() -> tuple[int, int, int] | None:
    if not IS_WIN:
        return None
    idle, kern, user = FILETIME(), FILETIME(), FILETIME()
    if not kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return None
    return tuple((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (idle, kern, user))


def _cpu_percent(first: tuple[int, int, int], second: tuple[int, int, int]) -> float | None:
    idle = second[0] - first[0]
    total = (second[1] - first[1]) + (second[2] - first[2])
    if total <= 0:
        return None
    return max(0.0, min(100.0, (1 - idle / total) * 100))


def check_cpu(sample: float) -> list[Check]:
    if not IS_WIN:
        return [Check("Загрузка процессора", "Только Windows", "Н/Д")]
    first = _system_times()
    time.sleep(sample)
    second = _system_times()
    if first is None or second is None:
        return [Check("Загрузка процессора", "Не удалось измерить", "Н/Д")]
    load = _cpu_percent(first, second)
    if load is None:
        return [Check("Загрузка процессора", "Не удалось измерить", "Н/Д")]
    status = "ПРОБЛЕМА" if load >= 95 else "ВНИМАНИЕ" if load >= 85 else "OK"
    return [Check("Загрузка процессора", f"{load:.0f}%", status)]


def check_memory() -> list[Check]:
    mem = memory_status()
    if mem is None:
        return [Check("Оперативная память", "Только Windows", "Н/Д") if not IS_WIN else
                Check("Оперативная память", "Не удалось получить данные", "Н/Д")]
    used = mem.ullTotalPhys - mem.ullAvailPhys
    load = used / mem.ullTotalPhys * 100
    status = "ПРОБЛЕМА" if load >= 92 else "ВНИМАНИЕ" if load >= 80 else "OK"
    value = f"{load:.0f}% ({fmt_gb(used)} из {fmt_gb(mem.ullTotalPhys)})"
    return [Check("Оперативная память", value, status)]


def check_pagefile() -> list[Check]:
    mem = memory_status()
    if mem is None or mem.ullTotalPageFile == 0:
        return [Check("Виртуальная память", "Нет данных", "Н/Д")]
    used = mem.ullTotalPageFile - mem.ullAvailPageFile
    load = used / mem.ullTotalPageFile * 100
    status = "ПРОБЛЕМА" if load >= 92 else "ВНИМАНИЕ" if load >= 80 else "OK"
    value = f"{load:.0f}% ({fmt_gb(used)} из {fmt_gb(mem.ullTotalPageFile)})"
    return [Check("Виртуальная память", value, status)]


def _disk_usage() -> list[tuple[str, int, int]]:
    if not IS_WIN:
        return []
    result: list[tuple[str, int, int]] = []
    for code in range(ord("C"), ord("Z") + 1):
        letter = chr(code)
        root = f"{letter}:\\"
        if kernel32.GetDriveTypeW(root) != 3:  # 3 = DRIVE_FIXED
            continue
        free, total = ctypes.c_ulonglong(), ctypes.c_ulonglong()
        if not kernel32.GetDiskFreeSpaceExW(root, ctypes.byref(free), ctypes.byref(total), None):
            continue
        if total.value == 0:
            continue
        result.append((letter, free.value, total.value))
    return result


def check_disks() -> list[Check]:
    if not IS_WIN:
        return [Check("Диски", "Только Windows", "Н/Д")]
    checks: list[Check] = []
    for letter, free, total in _disk_usage():
        pct = free / total * 100
        status = "ПРОБЛЕМА" if pct < 5 else "ВНИМАНИЕ" if pct < 12 else "OK"
        value = f"{pct:.0f}% свободно ({fmt_gb(free)} из {fmt_gb(total)})"
        checks.append(Check(f"Диск {letter}:", value, status))
    if not checks:
        checks.append(Check("Диски", "Не найдены", "Н/Д"))
    return checks


def _ping_ms() -> float | None:
    for host in ("1.1.1.1", "8.8.8.8"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1.0)
        started = time.perf_counter()
        try:
            sock.connect((host, 53))
            return (time.perf_counter() - started) * 1000
        except OSError:
            continue
        finally:
            sock.close()
    return None


def _dns_ok(wait: float = 2.0) -> bool:
    result = [False]

    def run() -> None:
        try:
            socket.getaddrinfo("www.msftconnecttest.com", 443, type=socket.SOCK_STREAM)
            result[0] = True
        except OSError:
            pass

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(wait)
    return result[0]


def check_network() -> list[Check]:
    ms = _ping_ms()
    if ms is None:
        return [Check("Сеть", "Нет доступа в интернет", "ВНИМАНИЕ")]
    if not _dns_ok():
        return [Check("Сеть", f"Интернет есть ({ms:.0f} мс), DNS не отвечает", "ВНИМАНИЕ")]
    value = f"Интернет и DNS работают, задержка {ms:.0f} мс"
    status = "OK" if ms < 300 else "ВНИМАНИЕ"
    if ms >= 300:
        value += " (высокая задержка)"
    return [Check("Сеть", value, status)]


def check_uptime() -> list[Check]:
    if not IS_WIN:
        return [Check("Время работы", "Только Windows", "Н/Д")]
    seconds = kernel32.GetTickCount64() / 1000
    days = int(seconds // 86400)
    value = fmt_uptime(seconds)
    if days >= 14:
        return [Check("Время работы", f"{value} (давно не перезагружали)", "ВНИМАНИЕ")]
    return [Check("Время работы", value, "ИНФО")]


def is_admin() -> bool:
    if not IS_WIN:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _temp_cache_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "pc_check", "temperature.txt")


def _cache_mtime() -> float | None:
    try:
        return os.path.getmtime(_temp_cache_path())
    except OSError:
        return None


def _read_temp_cache(max_age: float | None = None) -> float | None:
    path = _temp_cache_path()
    try:
        if max_age is not None and time.time() - os.path.getmtime(path) > max_age:
            return None
        with open(path, encoding="utf-8") as handle:
            return float(handle.read().strip())
    except (OSError, ValueError):
        return None


def _wait_cache_update(old_mtime: float | None, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        mtime = _cache_mtime()
        if mtime is not None and mtime != old_mtime:
            return True
        time.sleep(0.1)
    return False


def _task_exists() -> bool:
    if not IS_WIN:
        return False
    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _run_task() -> bool:
    if not IS_WIN:
        return False
    try:
        proc = subprocess.run(
            ["schtasks", "/Run", "/TN", TASK_NAME],
            capture_output=True,
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _register_task() -> bool:
    if not IS_WIN:
        return False
    script = os.path.abspath(__file__)
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pythonw if os.path.exists(pythonw) else sys.executable
    domain = os.environ.get("USERDOMAIN", "")
    user = os.environ.get("USERNAME", "")
    user_id = f"{domain}\\{user}" if domain else user
    args = f'"{script}" --write-temp'
    xml = f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers />
  <Principals>
    <Principal id="Author">
      <UserId>{xml_escape(user_id)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT1M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml_escape(exe)}</Command>
      <Arguments>{xml_escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>
'''
    xml_path = os.path.join(tempfile.gettempdir(), "pc_check_task.xml")
    try:
        with open(xml_path, "w", encoding="utf-16") as handle:
            handle.write(xml)
        proc = subprocess.run(
            ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"],
            capture_output=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _write_temp_cache() -> int:
    temp, error = _query_temperature()
    path = _temp_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(f"{temp:.1f}\n" if temp is not None else f"ERR:{error}\n")
        os.replace(tmp, path)
    except OSError:
        return 1
    return 0


def _elevate(script_args: str) -> bool:
    if not IS_WIN:
        return False
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            sys.executable,
            f'"{os.path.abspath(__file__)}" {script_args}',
            os.path.dirname(os.path.abspath(__file__)) or None,
            0,
        )
    except Exception:
        return False
    return result > 32


def _setup_elevated() -> int:
    if not IS_WIN:
        print("Только Windows")
        return 1
    if is_admin():
        ok = _register_task()
        if ok:
            before = _cache_mtime()
            _run_task()
            _wait_cache_update(before, 10.0)
        print("Задача создана" if ok else "Не удалось создать задачу")
        return 0 if ok else 1
    before = _cache_mtime()
    print("Запуск с правами администратора: подтвердите запрос UAC...")
    if not _elevate("--setup-elevated"):
        print("Запрос прав администратора отменён.")
        return 1
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if _cache_mtime() not in (None, before):
            temp = _read_temp_cache()
            if temp is not None:
                print(f"Готово. Температура: {temp:.0f} °C. Права администратора больше не нужны.")
            else:
                print("Задача создана, но датчик температуры недоступен.")
            return 0
        time.sleep(0.3)
    if _task_exists():
        print("Задача создана, но температуру получить не удалось.")
        return 0
    print("Не удалось настроить: запрос прав не подтверждён.")
    return 1


def _query_temperature() -> tuple[float | None, str]:
    out = run_ps(
        r"try { (Get-CimInstance -Namespace root/WMI -ClassName MSAcpi_ThermalZoneTemperature "
        r"-ErrorAction Stop | ForEach-Object { [math]::Round($_.CurrentTemperature / 10 - 273.15, 1) }) -join ',' } "
        r"catch { 'ERR:' + $_.CategoryInfo.Category }"
    )
    if out and out.startswith("ERR:"):
        if "PermissionDenied" in out:
            return None, "admin"
        return None, "unavailable"
    temps: list[float] = []
    if out:
        for part in out.split(","):
            try:
                temps.append(float(part.replace(",", ".")))
            except ValueError:
                pass
    if not temps:
        return None, "unavailable"
    return max(temps), ""


def check_temperature() -> list[Check]:
    if not IS_WIN:
        return [Check("Температура", "Только Windows", "Н/Д")]
    hottest: float | None = None
    if is_admin():
        hottest, error = _query_temperature()
        if hottest is None:
            text = "Нужны права администратора" if error == "admin" else "Датчик недоступен"
            return [Check("Температура", text, "Н/Д")]
    else:
        hottest = _read_temp_cache(max_age=TEMP_CACHE_MAX_AGE)
        if hottest is None and _task_exists():
            before = _cache_mtime()
            if _run_task() and _wait_cache_update(before, 5.0):
                hottest = _read_temp_cache()
        if hottest is None:
            return [Check(
                "Температура",
                "Нужны права администратора (разово: --setup-elevated)",
                "Н/Д",
            )]
    status = "ПРОБЛЕМА" if hottest >= 85 else "ВНИМАНИЕ" if hottest >= 75 else "OK"
    return [Check("Температура", f"{hottest:.0f} °C (максимум зон)", status)]


def check_top_processes() -> list[Check]:
    out = run_ps(
        '''Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 3 | '''
        '''ForEach-Object { "$($_.ProcessName)|$([math]::Round($_.WorkingSet64 / 1MB))" }'''
    )
    if not out:
        return [Check("Топ процессов", "Нет данных", "Н/Д")]
    items = []
    for line in out.splitlines():
        if "|" in line:
            name, _, mb = line.partition("|")
            if mb.strip().isdigit():
                items.append(f"{name} {mb.strip()} МБ")
    if not items:
        return [Check("Топ процессов", "Нет данных", "Н/Д")]
    return [Check("Топ процессов (память)", ", ".join(items), "ИНФО")]


def check_smart() -> list[Check]:
    out = run_ps(
        '''Get-PhysicalDisk -ErrorAction Stop | '''
        '''ForEach-Object { "$($_.FriendlyName)|$($_.HealthStatus)|$($_.OperationalStatus)" }'''
    )
    if not out:
        return [Check("Здоровье дисков (SMART)", "Нет данных", "Н/Д")]
    checks: list[Check] = []
    for line in out.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue
        name, health, state = parts[0].strip(), parts[1].strip(), parts[2].strip()
        status = "OK" if health.lower() == "healthy" and state.lower() == "ok" else "ПРОБЛЕМА"
        checks.append(Check(f"SMART: {name or 'диск'}", f"состояние {health}, {state}", status))
    if not checks:
        return [Check("Здоровье дисков (SMART)", "Нет данных", "Н/Д")]
    return checks


def check_startup() -> list[Check]:
    if not IS_WIN:
        return [Check("Автозагрузка", "Только Windows", "Н/Д")]
    paths = [
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run"),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
    ]
    total = 0
    for root, path in paths:
        try:
            with winreg.OpenKey(root, path) as key:
                index = 0
                while True:
                    try:
                        winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                total += index
        except OSError:
            continue
    status = "ВНИМАНИЕ" if total > 12 else "ИНФО"
    value = f"{total} программ в автозагрузке (реестр)"
    if total > 12:
        value += ", много"
    return [Check("Автозагрузка", value, status)]


def check_services() -> list[Check]:
    out = run_ps(
        r"Get-CimInstance Win32_Service -ErrorAction Stop | "
        r"Where-Object { $_.StartMode -eq 'Auto' -and $_.State -ne 'Running' } | "
        r"ForEach-Object { $_.Name }"
    )
    if out is None:
        return [Check("Службы", "Нет данных", "Н/Д")]
    names = [line.strip() for line in out.splitlines() if line.strip()]
    if not names:
        return [Check("Службы (авто)", "Все автоматические службы работают", "OK")]
    shown = ", ".join(names[:3])
    if len(names) > 3:
        shown += f" и ещё {len(names) - 3}"
    return [Check("Службы (авто)", f"Не запущены {len(names)}: {shown}", "ВНИМАНИЕ")]


def check_battery() -> list[Check]:
    out = run_ps(
        "(Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | "
        "Select-Object -First 1).EstimatedChargeRemaining"
    )
    if not out or not out.strip().isdigit():
        return [Check("Батарея", "Не найдена (настольный ПК)", "Н/Д")]
    charge = int(out.strip())
    status = "ВНИМАНИЕ" if charge < 15 else "OK"
    return [Check("Батарея", f"заряд {charge}%", status)]


def check_eventlog() -> list[Check]:
    out = run_ps(
        "(Get-WinEvent -FilterHashtable @{LogName='System','Application'; Level=1,2; "
        "StartTime=(Get-Date).AddDays(-1)} -ErrorAction SilentlyContinue | Measure-Object).Count",
        timeout=20.0,
    )
    if out is None or not out.strip().isdigit():
        return [Check("Ошибки в журнале (24 ч)", "Нет данных", "Н/Д")]
    count = int(out.strip())
    if count == 0:
        return [Check("Ошибки в журнале (24 ч)", "0 ошибок и критических событий", "OK")]
    status = "ВНИМАНИЕ" if count > 20 else "ИНФО"
    return [Check("Ошибки в журнале (24 ч)", f"{count} ошибок и критических событий", status)]


# ---------------------------------------------------------------- record


def _fmt_sample(value: float | None) -> str:
    return "" if value is None else f"{value:.1f}"


def _fill_gaps(values: list[float | None]) -> list[float]:
    result: list[float] = []
    last = 0.0
    for value in values:
        if value is not None:
            last = value
        result.append(last)
    return result


def _resample(values: list[float], width: int) -> list[float]:
    if len(values) <= width:
        return list(values)
    step = len(values) / width
    result: list[float] = []
    for index in range(width):
        start = int(index * step)
        end = max(start + 1, int((index + 1) * step))
        result.append(max(values[start:end]))
    return result


def vertical_chart(
    title: str,
    values: list[float],
    times: list[float],
    width: int,
    height: int = 8,
    vmax: float = 100.0,
) -> list[str]:
    if not values:
        return []
    cols = _resample(values, width)
    lines = [title]
    for row in range(height, 0, -1):
        threshold = vmax * (row - 1) / height
        bar = "".join("█" if value >= threshold else " " for value in cols)
        lines.append(f"{vmax * row / height:4.0f} |" + bar)
    lines.append(" " * 5 + "+" + "-" * len(cols))
    if times:
        left = f"{times[0]:.0f}с"
        right = f"{times[-1]:.0f}с"
        inner = max(0, len(cols) - len(left) - len(right))
        lines.append(" " * 6 + left + " " * inner + right)
    return lines


def _stat_check(
    name: str,
    values: list[float | None],
    unit: str,
    warn: float,
    problem: float,
) -> Check:
    known = [v for v in values if v is not None]
    if not known:
        return Check(name, "Нет данных", "Н/Д")
    low, high = min(known), max(known)
    avg = sum(known) / len(known)
    status = "ПРОБЛЕМА" if high >= problem else "ВНИМАНИЕ" if high >= warn else "OK"
    if unit == "%":
        value = f"ср {avg:.0f}%, макс {high:.0f}% (мин {low:.0f}%)"
    else:
        value = f"ср {avg:.1f} {unit}, макс {high:.1f} {unit} (мин {low:.1f})"
    return Check(name, value, status)


def run_record(color: bool, path: str | os.PathLike[str] = RECORD_FILE) -> int:
    stop = threading.Event()

    def wait_stop() -> None:
        try:
            for line in sys.stdin:
                if line.strip().lower() == "stop":
                    break
        except (OSError, ValueError):
            pass
        stop.set()

    threading.Thread(target=wait_stop, daemon=True).start()

    letters = [letter for letter, _, _ in _disk_usage()]
    abs_path = os.path.abspath(path)
    print(f"Запись каждые {RECORD_INTERVAL:.1f} с в {abs_path}.")
    print("Введите stop и нажмите Enter, чтобы закончить (или Ctrl+C).")

    times: list[float] = []
    rows: list[dict[str, float | None]] = []
    prev = _system_times()
    started = time.perf_counter()
    next_tick = started + RECORD_INTERVAL
    try:
        with open(abs_path, "w", encoding="utf-8", newline="\n") as handle:
            while not stop.is_set():
                now = time.perf_counter()
                if now < next_tick:
                    stop.wait(next_tick - now)
                    if stop.is_set():
                        break
                    now = time.perf_counter()
                if next_tick < now - RECORD_INTERVAL:
                    next_tick = now
                next_tick += RECORD_INTERVAL
                cur = _system_times()
                cpu = _cpu_percent(prev, cur) if prev is not None and cur is not None else None
                if cur is not None:
                    prev = cur
                disks = {
                    letter: free / total * 100
                    for letter, free, total in _disk_usage()
                }
                row: dict[str, float | None] = {
                    "cpu": cpu,
                    "mem": _memory_percent(),
                    "page": _pagefile_percent(),
                    "temp": _read_temp_cache(),
                }
                for letter in letters:
                    row[f"disk_{letter}"] = disks.get(letter)
                elapsed = now - started
                times.append(elapsed)
                rows.append(row)
                fields = [f"{elapsed:.1f}"] + [
                    _fmt_sample(row[key]) for key in ("cpu", "mem", "page", "temp")
                ] + [_fmt_sample(row[f"disk_{letter}"]) for letter in letters]
                handle.write(";".join(fields) + "\n")
                handle.flush()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f"Не удалось писать файл: {exc}")
        return 1

    print(f"Запись остановлена. Замеров: {len(rows)}.")
    if not rows:
        print("Нет данных для графиков.")
        return 0

    checks = [
        _stat_check("ЦП (запись)", [r["cpu"] for r in rows], "%", 85, 95),
        _stat_check("Память (запись)", [r["mem"] for r in rows], "%", 80, 92),
        _stat_check("Подкачка (запись)", [r["page"] for r in rows], "%", 80, 92),
    ]
    if any(r["temp"] is not None for r in rows):
        checks.append(_stat_check("Температура (запись)", [r["temp"] for r in rows], "°C", 75, 85))
    for letter in letters:
        known = [r[f"disk_{letter}"] for r in rows if r[f"disk_{letter}"] is not None]
        if not known:
            continue
        low = min(known)
        status = "ПРОБЛЕМА" if low < 5 else "ВНИМАНИЕ" if low < 12 else "OK"
        checks.append(Check(
            f"Диск {letter}: (запись)",
            f"свободно {known[0]:.1f}% → {known[-1]:.1f}% (мин {low:.1f}%)",
            status,
        ))

    print()
    render(checks, color)

    cols, _ = shutil.get_terminal_size((100, 24))
    width = max(20, min(60, cols - 12))
    for title, key in (("Загрузка ЦП, %", "cpu"), ("Память, %", "mem")):
        values = [r[key] for r in rows]
        if any(v is not None for v in values):
            print()
            print("\n".join(vertical_chart(title, _fill_gaps(values), times, width)))
    temp_values = [r["temp"] for r in rows]
    if any(v is not None for v in temp_values):
        print()
        print("\n".join(vertical_chart("Температура, °C", _fill_gaps(temp_values), times, width)))
    print()
    print(f"Файл с данными: {abs_path}")
    return 0


# ---------------------------------------------------------------- output


def enable_ansi() -> None:
    if not IS_WIN:
        return
    try:
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def summarize(checks: list[Check]) -> tuple[dict[str, int], int]:
    """Посчитать статусы и код выхода без печати."""
    counts = {"OK": 0, "ВНИМАНИЕ": 0, "ПРОБЛЕМА": 0, "Н/Д": 0, "ИНФО": 0}
    for check in checks:
        counts[check.status] = counts.get(check.status, 0) + 1
    if counts["ПРОБЛЕМА"]:
        code = 2
    elif counts["ВНИМАНИЕ"]:
        code = 1
    else:
        code = 0
    return counts, code


def format_summary(counts: dict[str, int]) -> str:
    """Строка итога: все категории, кроме OK, только если они не нулевые."""
    parts = [f"OK: {counts.get('OK', 0)}"]
    for key, label in (
        ("ИНФО", "инфо"),
        ("ВНИМАНИЕ", "внимание"),
        ("ПРОБЛЕМА", "проблемы"),
        ("Н/Д", "нет данных"),
    ):
        if counts.get(key):
            parts.append(f"{label}: {counts[key]}")
    return "Итог: " + ", ".join(parts)


def truncate(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: width - 3] + "..."


def render(checks: list[Check], color: bool) -> None:
    name_w = max(len("Проверка"), max(len(c.name) for c in checks)) if checks else len("Проверка")
    name_w = min(name_w, 28)
    cols, _ = shutil.get_terminal_size((100, 24))
    val_w = max(28, min(64, cols - name_w - 18))
    val_w = max(val_w, max(len(c.value) for c in checks) if checks else 28)
    val_w = min(val_w, 64)
    val_w = max(val_w, 28)

    def paint(text: str, code: str) -> str:
        return f"{code}{text}{RESET}" if color else text

    border = "+" + "-" * (name_w + 2) + "+" + "-" * (val_w + 2) + "+" + "-" * 10 + "+"
    print(border)
    print(f"| {paint('Проверка'.ljust(name_w), '')} | {paint('Значение'.ljust(val_w), '')} | {paint('Статус'.ljust(8), '')} |")
    print(border)
    for check in checks:
        name = truncate(check.name, name_w).ljust(name_w)
        value = truncate(check.value, val_w).ljust(val_w)
        status = check.status.ljust(8)
        status = paint(status, COLORS.get(check.status, ""))
        print(f"| {name} | {value} | {status} |")
    print(border)


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(
        description="Быстрая проверка состояния ПК.",
        epilog="Коды выхода: 0 - всё в норме, 1 - есть предупреждения, 2 - есть проблемы.",
    )
    parser.add_argument(
        "mode",
        nargs="?",
        default="base",
        choices=["quick", "base", "full", "record"],
        help="quick - только главное; base - базовый набор (по умолчанию); full - расширенный набор; record - запись показаний в файл и графики после stop",
    )
    parser.add_argument("--no-color", action="store_true", help="отключить цвет")
    parser.add_argument(
        "--setup-elevated",
        action="store_true",
        help="разово настроить чтение температуры без запроса прав администратора",
    )
    parser.add_argument("--write-temp", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.write_temp:
        return _write_temp_cache()
    if args.setup_elevated:
        return _setup_elevated()

    color = (not args.no_color) and os.environ.get("NO_COLOR") is None and sys.stdout.isatty()
    if color:
        enable_ansi()
    if args.mode == "record":
        return run_record(color)

    started = time.perf_counter()
    checks: list[Check] = []

    checks += check_cpu(0.35 if args.mode == "quick" else 0.8)
    checks += check_memory()
    checks += check_disks()
    checks += check_network()
    checks += check_uptime()

    if args.mode in ("base", "full"):
        checks += check_pagefile()
        checks += check_temperature()
        checks += check_top_processes()

    if args.mode == "full":
        checks += check_smart()
        checks += check_startup()
        checks += check_services()
        checks += check_battery()
        checks += check_eventlog()

    elapsed = time.perf_counter() - started

    print(f"Проверка ПК | режим: {MODE_TITLES[args.mode]}")
    render(checks, color)

    counts, code = summarize(checks)
    print(format_summary(counts))
    print(f"Время: {elapsed:.2f} с")
    return code


if __name__ == "__main__":
    sys.exit(main())
