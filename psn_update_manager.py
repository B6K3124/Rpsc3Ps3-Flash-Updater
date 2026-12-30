#!/usr/bin/env python3
"""
PSN Update Manager for RPCS3
============================
Connects to Sony's public PS3 title-update service, compares every game's
installed version with the latest patch offered on PSN, downloads the official
PKG update files (SHA-1 verified) and can install them into RPCS3.

No PSN account is needed: this uses the same public update feed a real PS3
(and rusty-psn / PySN) uses.

Usage:
    python psn_update_manager.py             (GUI)
    python psn_update_manager.py gui
    python psn_update_manager.py status      (offline, from cache)
    python psn_update_manager.py check       (connect to PSN, refresh versions)
    python psn_update_manager.py download --all
    python psn_update_manager.py download BLES01951 BLES01699
    python psn_update_manager.py install --all --yes
    python psn_update_manager.py install BLES01951
"""
from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import hashlib
import json
import ntpath
import os
import queue
import re
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Optional

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except Exception:  # pragma: no cover - GUI unavailable
    tk = None
    messagebox = None
    ttk = None


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
CACHE_DIR = APP_DIR / "cache" / "psn"
LOG_PATH = APP_DIR / "psn_update_manager.log"
PSN_UPDATE_URL = "https://a0.ww.np.dl.playstation.net/tpl/np/{0}/{0}-ver.xml"
USER_AGENT = "PSNUpdateManager/1.0 (RPCS3 companion)"
SERIAL_RE = re.compile(r"^[A-Z]{4}\d{5}$")
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Sony's update XML stores the SHA-1 of a PS3 PKG with the trailing 32-byte
# footer excluded (the footer itself holds that SHA-1 followed by zeros).
PS3_PKG_FOOTER = 32

DEFAULT_CONFIG = {
    "rpcs3_dir": r"C:\Users\B6k\Desktop\Spil\Rpsc3",
    "downloads_dir": "pkgs",
    "auto_connect_on_start": True,
    "include_unlisted_hdd0_games": False,
    "psn_timeout_seconds": 20,
    "max_parallel_checks": 8,
    "verify_tls": False,
}


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
_log_lock = threading.Lock()
_log_listener: Optional[Callable[[str], None]] = None


def set_log_listener(listener: Optional[Callable[[str], None]]) -> None:
    global _log_listener
    _log_listener = listener


def log(msg: str, level: str = "INFO") -> None:
    line = f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} [{level}] {msg}"
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 3_000_000:
            try:
                os.replace(LOG_PATH, LOG_PATH.with_suffix(".log.old"))
            except OSError:
                pass
    except OSError:
        pass
    try:
        with _log_lock:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        pass
    listener = _log_listener
    if listener is not None:
        try:
            listener(line)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if not k.startswith("_")})
        except Exception as exc:
            log(f"Could not read config.json ({exc}); using defaults", "WARN")
    else:
        save_config(cfg)
    return cfg


def save_config(cfg: dict) -> None:
    try:
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError as exc:
        log(f"Could not write config.json: {exc}", "WARN")


def version_tuple(v) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(v or ""))
    return tuple(int(p) for p in parts) if parts else (0,)


def norm_version(v) -> tuple[int, ...]:
    """Version key with trailing zero groups removed: '01.01.00' == '01.01'."""
    t = list(version_tuple(v))
    while len(t) > 1 and t[-1] == 0:
        t.pop()
    return tuple(t)


def fmt_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    unit = "B"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            break
        n /= 1024.0
    if unit == "B":
        return f"{int(n)} B"
    return f"{n:.1f} {unit}"


def fmt_checked(iso: str) -> str:
    if not iso:
        return "never"
    try:
        return dt.datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso


def read_sfo(path: Path) -> dict:
    """Parse a PlayStation PARAM.SFO (PSF) file into a string dictionary."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return {}
    if len(data) < 20 or data[:4] != b"\x00PSF":
        return {}
    out: dict[str, str] = {}
    try:
        _ver, key_start, data_start, count = struct.unpack_from("<IIII", data, 4)
        for i in range(count):
            key_off, fmt, plen, _pmax, data_off = struct.unpack_from("<HHIII", data, 20 + i * 16)
            kstart = key_start + key_off
            kend = data.find(b"\x00", kstart)
            if kend < 0:
                kend = len(data)
            key = data[kstart:kend].decode("utf-8", "replace")
            raw = data[data_start + data_off:data_start + data_off + plen]
            if fmt == 0x0404 and plen == 4:
                out[key] = str(struct.unpack("<I", raw)[0])
            else:
                out[key] = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
    except Exception:
        return {}
    return out


def parse_games_yml(path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        serial, _, value = line.partition(":")
        serial = serial.strip().strip('"').strip("'").upper()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if SERIAL_RE.match(serial):
            entries.append((serial, value))
    return entries


def title_from_filename(path: str) -> str:
    name = ntpath.basename(path.replace("/", "\\"))
    name = re.sub(r"\.(dec\.)?iso$", "", name, flags=re.I)
    name = re.sub(r"\.pkg$", "", name, flags=re.I)
    name = re.sub(r"\s*\([^)]*\)", "", name).strip()
    name = name.replace("_", " ")
    return re.sub(r"\s{2,}", " ", name).strip(" -")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class Package:
    version: str
    size: int
    sha1: str
    url: str
    min_fw: str = ""
    title: str = ""

    @property
    def filename(self) -> str:
        name = ntpath.basename(urllib.parse.urlparse(self.url).path)
        return name or f"update_v{self.version}.pkg"

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "size": self.size,
            "sha1": self.sha1,
            "url": self.url,
            "min_fw": self.min_fw,
            "title": self.title,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Package":
        return cls(
            version=str(d["version"]),
            size=int(d.get("size", 0) or 0),
            sha1=str(d.get("sha1", "") or "").lower(),
            url=str(d["url"]),
            min_fw=str(d.get("min_fw", "") or ""),
            title=str(d.get("title", "") or ""),
        )


@dataclasses.dataclass
class Game:
    serial: str
    title: str
    path: str = ""
    source: str = "games.yml"
    base_version: str = "01.00"
    installed_update: str = ""      # APP_VER from dev_hdd0/game/<serial>/PARAM.SFO
    installed_version: str = "01.00"
    psn_status: str = "unknown"     # unknown | ok | no_updates | not_found | error
    psn_error: str = ""
    checked_at: str = ""
    packages: list[Package] = dataclasses.field(default_factory=list)

    def sorted_packages(self) -> list[Package]:
        return sorted(self.packages, key=lambda p: version_tuple(p.version))

    def latest_version(self) -> str:
        if not self.packages:
            return ""
        return max(self.packages, key=lambda p: version_tuple(p.version)).version

    def missing_packages(self) -> list[Package]:
        if self.psn_status != "ok" or not self.packages:
            return []
        pkgs = self.sorted_packages()
        if self.installed_update:
            iv = norm_version(self.installed_update)
            return [p for p in pkgs if norm_version(p.version) > iv]
        return pkgs

    def status_info(self) -> tuple[str, str]:
        """Return (tag, display text) for the current state."""
        if self.psn_status == "unknown":
            return ("unknown", "Not checked")
        if self.psn_status == "error":
            return ("error", "PSN error")
        if self.psn_status == "not_found":
            return ("not_listed", "Not listed on PSN")
        if self.psn_status == "no_updates":
            return ("no_updates", "No updates")
        if not self.missing_packages():
            return ("up_to_date", "Up to date")
        return ("update_available", "Update available")


class DownloadCancelled(Exception):
    pass


class DownloadError(Exception):
    pass


class InstallError(Exception):
    pass


# ---------------------------------------------------------------------------
# Core manager: library scan, PSN queries, cache, download, install
# ---------------------------------------------------------------------------
class Manager:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.rpcs3_dir = Path(cfg["rpcs3_dir"])
        dl = Path(cfg["downloads_dir"])
        self.pkgs_dir = dl if dl.is_absolute() else (APP_DIR / dl)
        self.ssl_ctx = ssl.create_default_context() if cfg.get("verify_tls") else ssl._create_unverified_context()
        self.games: dict[str, Game] = {}
        self._verified: dict[str, tuple[int, int, bool]] = {}
        self._vlock = threading.Lock()
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # ----- library ---------------------------------------------------------
    def read_installed(self, serial: str) -> dict:
        base = "01.00"
        sfo = read_sfo(self.rpcs3_dir / "dev_hdd0" / "game" / serial / "PARAM.SFO")
        app_ver = (sfo.get("APP_VER") or "").strip()
        sfo_version = (sfo.get("VERSION") or "").strip()
        sfo_title = (sfo.get("TITLE") or "").strip()
        if app_ver:
            return {
                "base_version": sfo_version or base,
                "installed_update": app_ver,
                "installed_version": app_ver,
                "sfo_title": sfo_title,
            }
        return {
            "base_version": sfo_version or base,
            "installed_update": "",
            "installed_version": base,
            "sfo_title": sfo_title,
        }

    @staticmethod
    def _apply_installed(game: Game, info: dict) -> None:
        game.base_version = info.get("base_version") or "01.00"
        game.installed_update = info.get("installed_update") or ""
        game.installed_version = info.get("installed_version") or "01.00"

    def refresh_installed(self, game: Game) -> str:
        self._apply_installed(game, self.read_installed(game.serial))
        return game.installed_version

    def load_library(self) -> list[Game]:
        games: dict[str, Game] = {}
        games_yml = self.rpcs3_dir / "config" / "games.yml"
        for serial, path in parse_games_yml(games_yml):
            if serial in games:
                continue
            info = self.read_installed(serial)
            title = title_from_filename(path) or info.get("sfo_title") or serial
            game = Game(serial=serial, title=title, path=path, source="games.yml")
            self._apply_installed(game, info)
            self._apply_cache(game)
            games[serial] = game

        if self.cfg.get("include_unlisted_hdd0_games"):
            hdd = self.rpcs3_dir / "dev_hdd0" / "game"
            if hdd.is_dir():
                for folder in sorted(hdd.iterdir()):
                    if not folder.is_dir():
                        continue
                    sfo = read_sfo(folder / "PARAM.SFO")
                    serial = (sfo.get("TITLE_ID") or "").strip().upper()
                    if not SERIAL_RE.match(serial) or serial in games:
                        continue
                    info = self.read_installed(serial)
                    title = (sfo.get("TITLE") or serial).strip() or serial
                    game = Game(serial=serial, title=title, path="", source="dev_hdd0")
                    self._apply_installed(game, info)
                    self._apply_cache(game)
                    games[serial] = game

        self.games = games
        return list(games.values())

    # ----- PSN cache -------------------------------------------------------
    @staticmethod
    def _cache_path(serial: str) -> Path:
        return CACHE_DIR / f"{serial}.json"

    def save_cache(self, serial: str, data: dict) -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path = self._cache_path(serial)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            log(f"Could not cache PSN data for {serial}: {exc}", "WARN")

    def _apply_cache(self, game: Game) -> None:
        path = self._cache_path(game.serial)
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or data.get("serial") != game.serial:
            return
        self.apply_psn_data(game, data)

    @staticmethod
    def apply_psn_data(game: Game, data: dict) -> None:
        status = str(data.get("status") or "error")
        game.psn_status = status
        game.psn_error = str(data.get("error") or "")
        game.checked_at = str(data.get("checked_at") or "")
        pkgs: list[Package] = []
        for item in data.get("packages") or []:
            try:
                pkgs.append(Package.from_dict(item))
            except Exception:
                continue
        pkgs.sort(key=lambda p: version_tuple(p.version))
        game.packages = pkgs
        if game.psn_status == "ok" and not pkgs:
            game.psn_status = "no_updates"

    # ----- PSN query -------------------------------------------------------
    def fetch_psn(self, serial: str) -> dict:
        serial = serial.strip().upper()
        url = PSN_UPDATE_URL.format(serial)
        checked_at = dt.datetime.now().isoformat(timespec="seconds")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=float(self.cfg.get("psn_timeout_seconds", 20)), context=self.ssl_ctx) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:
                body = b""
            if b"not found" in body.lower():
                return {"serial": serial, "checked_at": checked_at, "status": "not_found", "error": "", "packages": []}
            return {"serial": serial, "checked_at": checked_at, "status": "error", "error": f"HTTP {exc.code} {exc.reason}", "packages": []}
        except Exception as exc:
            return {"serial": serial, "checked_at": checked_at, "status": "error", "error": f"{type(exc).__name__}: {exc}", "packages": []}

        text = body.decode("utf-8", "replace").strip()
        if not text:
            return {"serial": serial, "checked_at": checked_at, "status": "no_updates", "error": "", "packages": []}
        low = text.lower()
        if low.startswith("not found") or "nosuchkey" in low:
            return {"serial": serial, "checked_at": checked_at, "status": "not_found", "error": "", "packages": []}
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return {"serial": serial, "checked_at": checked_at, "status": "error", "error": "Unexpected (non-XML) response from PSN", "packages": []}

        packages: list[Package] = []
        for tag in root.findall("tag"):
            for pkg_el in tag.findall("package"):
                version = (pkg_el.get("version") or "").strip()
                pkg_url = (pkg_el.get("url") or "").strip()
                if not version or not pkg_url:
                    continue
                title_el = pkg_el.find("paramsfo/TITLE")
                packages.append(
                    Package(
                        version=version,
                        size=int(pkg_el.get("size") or 0),
                        sha1=(pkg_el.get("sha1sum") or "").strip().lower(),
                        url=pkg_url,
                        min_fw=(pkg_el.get("ps3_system_ver") or "").strip(),
                        title=(title_el.text or "").strip() if title_el is not None else "",
                    )
                )
        packages.sort(key=lambda p: version_tuple(p.version))
        uniq: list[Package] = []
        seen: set[tuple[str, str]] = set()
        for pkg in packages:
            key = (pkg.version, pkg.url)
            if key in seen:
                continue
            seen.add(key)
            uniq.append(pkg)
        if not uniq:
            return {"serial": serial, "checked_at": checked_at, "status": "no_updates", "error": "", "packages": []}
        return {
            "serial": serial,
            "checked_at": checked_at,
            "status": "ok",
            "error": "",
            "packages": [p.to_dict() for p in uniq],
        }

    def check_serial(self, serial: str) -> dict:
        data = self.fetch_psn(serial)
        # Keep the last successful answer cached if this attempt failed (e.g. offline).
        if data.get("status") != "error":
            self.save_cache(serial, data)
        return data

    # ----- package files ---------------------------------------------------
    def pkg_path(self, serial: str, pkg: Package) -> Path:
        return self.pkgs_dir / serial / pkg.filename

    def pkg_present(self, serial: str, pkg: Package) -> bool:
        try:
            path = self.pkg_path(serial, pkg)
            return path.is_file() and path.stat().st_size == pkg.size
        except OSError:
            return False

    @staticmethod
    def pkg_sha1(path: Path, cancel_event: Optional[threading.Event] = None) -> str:
        """SHA-1 of a PS3 PKG as Sony's update XML defines it:
        every byte except the trailing 32-byte PKG footer."""
        remaining = max(0, path.stat().st_size - PS3_PKG_FOOTER)
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            while remaining > 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled()
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
        return h.hexdigest()

    def verify_file(self, path: Path, pkg: Package) -> bool:
        try:
            st = path.stat()
        except OSError:
            return False
        if st.st_size != pkg.size:
            return False
        key = str(path)
        with self._vlock:
            cached = self._verified.get(key)
        if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
            return cached[2]
        try:
            ok = (not pkg.sha1) or (self.pkg_sha1(path).lower() == pkg.sha1.lower())
        except OSError:
            ok = False
        with self._vlock:
            self._verified[key] = (st.st_size, st.st_mtime_ns, ok)
        return ok

    def download_package(
        self,
        game: Game,
        pkg: Package,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        attempts: int = 3,
    ) -> tuple[Path, bool]:
        """Download a package. Returns (path, already_existed)."""
        dest_dir = self.pkgs_dir / game.serial
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / pkg.filename

        if dest.exists() and self.verify_file(dest, pkg):
            if progress_cb:
                progress_cb(pkg.size, pkg.size)
            return dest, True

        part = dest.with_name(dest.name + ".part")
        last_err: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled()
                existing = part.stat().st_size if part.exists() else 0
                if existing > pkg.size:
                    part.unlink()
                    existing = 0
                headers = {"User-Agent": USER_AGENT}
                if existing > 0:
                    headers["Range"] = f"bytes={existing}-"
                req = urllib.request.Request(pkg.url, headers=headers)
                ctx = self.ssl_ctx if pkg.url.lower().startswith("https") else None
                with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
                    status = getattr(resp, "status", 200)
                    if existing > 0 and status == 206:
                        mode = "ab"
                        done = existing
                    else:
                        mode = "wb"
                        done = 0
                    total = pkg.size or int(resp.headers.get("Content-Length") or 0)
                    with open(part, mode) as fh:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                raise DownloadCancelled()
                            chunk = resp.read(256 * 1024)
                            if not chunk:
                                break
                            fh.write(chunk)
                            done += len(chunk)
                            if progress_cb:
                                progress_cb(min(done, total) if total else done, total or done)
                if part.stat().st_size != pkg.size:
                    raise DownloadError(f"size mismatch (got {part.stat().st_size}, expected {pkg.size})")
                if pkg.sha1:
                    digest = self.pkg_sha1(part, cancel_event).lower()
                    if digest != pkg.sha1.lower():
                        part.unlink(missing_ok=True)
                        raise DownloadError("SHA-1 mismatch")
                os.replace(part, dest)
                st = dest.stat()
                with self._vlock:
                    self._verified[str(dest)] = (st.st_size, st.st_mtime_ns, True)
                return dest, False
            except DownloadCancelled:
                raise
            except Exception as exc:
                last_err = exc
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled() from exc
                if attempt < attempts:
                    log(f"Download attempt {attempt} failed for {game.serial} v{pkg.version}: {exc}; retrying…", "WARN")
                    time.sleep(min(2 * attempt, 5))
        raise DownloadError(f"Download failed after {attempts} attempts: {last_err}")

    # ----- RPCS3 installation ---------------------------------------------
    def rpcs3_running(self) -> bool:
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq rpcs3.exe", "/NH"],
                capture_output=True, text=True, errors="replace", timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
            return "rpcs3.exe" in (proc.stdout or "").lower()
        except Exception:
            return False

    def install_package(self, game: Game, pkg: Package, timeout: int = 900) -> dict:
        exe = self.rpcs3_dir / "rpcs3.exe"
        if not exe.is_file():
            raise InstallError(f"rpcs3.exe not found in {self.rpcs3_dir}")
        pkg_path = self.pkg_path(game.serial, pkg)
        if not pkg_path.is_file():
            raise InstallError(f"PKG not downloaded: {pkg_path.name}")
        if not self.verify_file(pkg_path, pkg):
            raise InstallError(f"PKG failed SHA-1 verification: {pkg_path.name}")
        if self.rpcs3_running():
            raise InstallError("RPCS3 is running - close it first")

        cmd = [str(exe), "--headless", "--installpkg", str(pkg_path)]
        log(f"Installing {game.serial} v{pkg.version}: {' '.join(cmd)}")
        exit_code: Optional[int] = None
        output = ""
        try:
            proc = subprocess.run(
                cmd, cwd=str(self.rpcs3_dir), capture_output=True, text=True,
                errors="replace", timeout=timeout, creationflags=CREATE_NO_WINDOW,
            )
            exit_code = proc.returncode
            output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        except subprocess.TimeoutExpired:
            # Installation may still have completed; verify below before failing.
            log(f"RPCS3 install command timed out after {timeout}s for {game.serial} v{pkg.version}", "WARN")
        except OSError as exc:
            raise InstallError(f"Could not run rpcs3.exe: {exc}")

        info = self.read_installed(game.serial)
        installed = info.get("installed_update") or ""
        if installed and norm_version(installed) >= norm_version(pkg.version):
            if exit_code not in (0, None):
                log(f"RPCS3 exited with code {exit_code} after installing {game.serial} v{pkg.version}, but the update is verified as installed (APP_VER={installed}).")
            return {"exit_code": exit_code, "installed": installed, "output": output}
        tail = output[-400:].replace("\r", " ").strip()
        raise InstallError(
            f"Installation not confirmed for {game.serial} v{pkg.version} "
            f"(exit {exit_code}, APP_VER={installed or 'missing'}). "
            f"See {self.rpcs3_dir / 'log' / 'RPCS3.log'} for details."
            + (f" Output: {tail}" if tail else "")
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def selection_from_args(manager: Manager, serials: list[str], use_all: bool) -> list[str]:
    available = list(manager.games)
    chosen: list[str] = []
    if use_all:
        chosen.extend(available)
    for s in serials:
        u = s.strip().upper()
        if u not in manager.games:
            raise SystemExit(f"Unknown serial: {s} (not found in library)")
        if u not in chosen:
            chosen.append(u)
    return chosen


def _cli_table(games: list[Game]) -> str:
    headers = ("SERIAL", "INSTALLED", "LATEST", "STATUS", "UPDATE SIZE", "GAME")
    rows: list[tuple[str, ...]] = []
    for g in games:
        _key, text = g.status_info()
        missing = g.missing_packages() if g.psn_status == "ok" else []
        latest = g.latest_version() or "-"
        size = fmt_size(sum(p.size for p in missing)) if missing else "-"
        if g.psn_status == "error" and g.psn_error:
            text = "PSN error"
        rows.append((g.serial, g.installed_version, latest, text, size, g.title))
    widths = []
    for i in range(6):
        w = len(headers[i])
        for r in rows:
            w = max(w, len(str(r[i])))
        widths.append(w)
    right = {4}
    def line(vals) -> str:
        parts = []
        for i, v in enumerate(vals):
            v = str(v)
            parts.append(f"{v:>{widths[i]}}" if i in right else f"{v:<{widths[i]}}")
        return "  ".join(parts)
    out = [line(headers), line(tuple("-" * w for w in widths))]
    out.extend(line(r) for r in rows)
    counts = {k: 0 for k in ("update_available", "up_to_date", "no_updates", "not_listed", "error", "unknown")}
    total_bytes = 0
    for g in games:
        k, _ = g.status_info()
        counts[k] = counts.get(k, 0) + 1
        if k == "update_available":
            total_bytes += sum(p.size for p in g.missing_packages())
    last = max((g.checked_at for g in games if g.checked_at), default="")
    out.append("")
    out.append(
        f"{counts['update_available']} with updates ({fmt_size(total_bytes)} to download), "
        f"{counts['up_to_date']} up to date, {counts['no_updates']} without updates, "
        f"{counts['not_listed']} not listed on PSN, {counts['error']} errors, "
        f"{counts['unknown']} unchecked | last checked: {fmt_checked(last)}"
    )
    return "\n".join(out)


def cli_check(manager: Manager) -> int:
    manager.load_library()
    games = list(manager.games.values())
    if not games:
        print(f"No games found in {manager.rpcs3_dir / 'config' / 'games.yml'}")
        return 1
    print(f"Connecting to PSN for {len(games)} game(s)…")
    workers = max(1, int(manager.cfg.get("max_parallel_checks", 8)))
    results: dict[str, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(manager.check_serial, s): s for s in manager.games}
        for fut in concurrent.futures.as_completed(futs):
            serial = futs[fut]
            try:
                data = fut.result()
            except Exception as exc:
                data = {"serial": serial, "checked_at": dt.datetime.now().isoformat(timespec="seconds"), "status": "error", "error": f"{type(exc).__name__}: {exc}", "packages": []}
            results[serial] = data
    for serial, data in results.items():
        manager.apply_psn_data(manager.games[serial], data)
    log(f"CLI check finished: {len(results)} serial(s) queried")
    print()
    print(_cli_table(games))
    errors = sum(1 for g in games if g.psn_status == "error")
    return 0 if errors < len(games) else 1


def cli_status(manager: Manager) -> int:
    manager.load_library()
    games = list(manager.games.values())
    if not games:
        print(f"No games found in {manager.rpcs3_dir / 'config' / 'games.yml'}")
        return 1
    print(_cli_table(games))
    print("\n(offline view — PSN results come from the local cache; run 'check' to refresh)")
    return 0


def cli_download(manager: Manager, args) -> int:
    manager.load_library()
    chosen = selection_from_args(manager, args.serials or [], args.all)
    if not chosen:
        print("Nothing selected. Pass one or more serials or --all.", file=sys.stderr)
        return 2
    jobs: list[tuple[Game, Package]] = []
    for serial in chosen:
        g = manager.games[serial]
        if g.psn_status == "ok":
            for pkg in g.missing_packages():
                if not manager.pkg_present(serial, pkg):
                    jobs.append((g, pkg))
    if not jobs:
        print("Nothing to download for the selected games (no PSN data, already up to date, or PKGs already present).")
        return 0
    total = sum(p.size for _, p in jobs)
    print(f"Downloading {len(jobs)} package(s), {fmt_size(total)} total, to {manager.pkgs_dir}")
    done_count = failed = 0
    for g, pkg in jobs:
        dest = manager.pkg_path(g.serial, pkg)
        print(f"\n[{g.serial}] {g.title} — v{pkg.version} ({fmt_size(pkg.size)}) -> {dest.name}")
        last_pct = {"pct": -1}
        def cb(done_b: int, total_b: int, _lp=last_pct) -> None:
            pct = int(done_b * 100 / total_b) if total_b else 0
            if pct >= _lp["pct"] + 5 or pct == 100:
                _lp["pct"] = pct
                print(f"\r  {pct:3d}%  {fmt_size(done_b)} / {fmt_size(total_b)}", end="", flush=True)
        try:
            path, skipped = manager.download_package(g, pkg, progress_cb=cb)
            print()
            print("  already present, SHA-1 verified" if skipped else "  downloaded, SHA-1 verified")
            log(f"Downloaded {g.serial} v{pkg.version} -> {path}" + (" (already present)" if skipped else ""))
            done_count += 1
        except DownloadCancelled:
            print("\n  cancelled")
            failed += 1
            break
        except Exception as exc:
            print()
            print(f"  FAILED: {exc}")
            log(f"Download failed: {g.serial} v{pkg.version}: {exc}", "ERROR")
            failed += 1
    print(f"\nDone: {done_count} package(s) ready, {failed} failed.")
    return 0 if failed == 0 else 1


def cli_install(manager: Manager, args) -> int:
    manager.load_library()
    chosen = selection_from_args(manager, args.serials or [], args.all)
    if not chosen:
        print("Nothing selected. Pass one or more serials or --all.", file=sys.stderr)
        return 2
    plan: list[tuple[Game, list[Package]]] = []
    not_ready: list[str] = []
    for serial in chosen:
        g = manager.games[serial]
        if g.psn_status != "ok":
            continue
        missing = g.missing_packages()
        if not missing:
            continue
        plan.append((g, missing))
        for pkg in missing:
            if not manager.pkg_present(serial, pkg):
                not_ready.append(f"{serial} v{pkg.version}")
    if not plan:
        print("Nothing to install for the selected games (already up to date, not checked, or no updates offered).")
        return 0
    if not_ready:
        print("These packages are not downloaded yet:")
        for item in not_ready:
            print(f"  - {item}")
        print("Download them first with the 'download' command.")
        return 1
    if manager.rpcs3_running():
        print("RPCS3 is running. Close it before installing updates.", file=sys.stderr)
        return 1
    count = sum(len(pkgs) for _, pkgs in plan)
    if not args.yes:
        print("About to install into RPCS3 (dev_hdd0/game/<Serial>):")
        for g, pkgs in plan:
            vers = ", ".join(p.version for p in pkgs)
            print(f"  {g.serial}  {g.title}: {g.installed_version} -> {vers}")
        try:
            answer = input(f"Install {count} package(s)? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 0
    installed = failed = 0
    for g, pkgs in plan:
        for pkg in sorted(pkgs, key=lambda p: version_tuple(p.version)):
            print(f"[{g.serial}] installing v{pkg.version} … ", end="", flush=True)
            try:
                res = manager.install_package(g, pkg)
                manager.refresh_installed(g)
                print(f"ok (APP_VER {res['installed']}, exit {res['exit_code']})")
                installed += 1
            except Exception as exc:
                print("FAILED")
                print(f"  {exc}")
                failed += 1
                break
    print(f"\nDone: {installed} package(s) installed, {failed} failed.")
    return 0 if failed == 0 else 1


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
class UpdateManagerApp:
    COLS = (
        ("game", "Game", 300, "w"),
        ("serial", "Serial", 92, "center"),
        ("installed", "Installed", 82, "center"),
        ("latest", "Latest (PSN)", 96, "center"),
        ("status", "Status", 152, "w"),
        ("size", "Update size", 96, "e"),
        ("downloaded", "Downloaded", 96, "center"),
    )
    TAG_COLORS = {
        "up_to_date": {"background": "#e6f4ea", "foreground": "#1e6b34"},
        "update_available": {"background": "#fff1d6", "foreground": "#8a4b00"},
        "no_updates": {"background": "#f1f1f1", "foreground": "#666666"},
        "not_listed": {"background": "#f1f1f1", "foreground": "#666666"},
        "error": {"background": "#fde7e9", "foreground": "#a61b29"},
        "unknown": {"background": "#ffffff", "foreground": "#444444"},
    }

    def __init__(self, manager: Manager, auto_connect: Optional[bool] = None):
        self.manager = manager
        self.cfg = manager.cfg
        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.busy_check = False
        self.busy_download = False
        self.busy_install = False
        self.cancel_event = threading.Event()
        self._closing = False

        self.root = tk.Tk()
        self.root.title("PSN Update Manager for RPCS3")
        self.root.geometry("1220x790")
        self.root.minsize(1000, 640)
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=26, font=("Segoe UI", 10))
        style.configure("Treeview.Heading", font=("Segoe UI Semibold", 10))

        self._build_widgets()
        set_log_listener(lambda line: self.q.put(("log", line)))
        self.reload_library()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._poll_queue()

        start_auto = self.cfg.get("auto_connect_on_start", True) if auto_connect is None else auto_connect
        if start_auto:
            self.root.after(350, self.on_connect)
        log("PSN Update Manager GUI started")

    # ----- widgets ---------------------------------------------------------
    def _build_widgets(self) -> None:
        top = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        top.pack(fill="x")
        self.btn_connect = ttk.Button(top, text="Connect / Refresh", command=self.on_connect)
        self.btn_connect.pack(side="left")
        self.lbl_conn = ttk.Label(top, text="● Not connected", foreground="#888888")
        self.lbl_conn.pack(side="left", padx=(12, 0))
        self.lbl_last = ttk.Label(top, text="Last checked: never", foreground="#555555")
        self.lbl_last.pack(side="left", padx=(12, 0))
        ttk.Label(top, text=f"RPCS3: {self.manager.rpcs3_dir}", foreground="#777777").pack(side="right")

        bar = ttk.Frame(self.root, padding=(10, 2, 10, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text="Filter:").pack(side="left")
        self.var_filter = tk.StringVar()
        self.var_filter.trace_add("write", lambda *_: self.refresh_table())
        ttk.Entry(bar, textvariable=self.var_filter, width=30).pack(side="left", padx=(6, 14))
        self.var_only_updates = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Only show games with updates available", variable=self.var_only_updates, command=self.refresh_table).pack(side="left")
        ttk.Button(bar, text="Select all with updates", command=self.select_updates).pack(side="right")

        tree_frame = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        tree_frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(
            tree_frame,
            columns=[c[0] for c in self.COLS],
            show="headings",
            selectmode="extended",
        )
        for col, label, width, anchor in self.COLS:
            self.tree.heading(col, text=label, anchor=anchor)
            self.tree.column(col, width=width, minwidth=60, anchor=anchor, stretch=(col == "game"))
        for tag, colors in self.TAG_COLORS.items():
            self.tree.tag_configure(tag, **colors)
        tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.update_details())

        det_frame = ttk.LabelFrame(self.root, text="Details", padding=(8, 4))
        det_frame.pack(fill="x", padx=10)
        self.details = tk.Text(
            det_frame, height=8, wrap="word", font=("Consolas", 9), relief="flat",
            background="#f7f7f7", foreground="#222222", state="disabled", padx=6, pady=4,
        )
        det_scroll = ttk.Scrollbar(det_frame, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=det_scroll.set)
        self.details.pack(side="left", fill="both", expand=True)
        det_scroll.pack(side="right", fill="y")

        ctrl = ttk.Frame(self.root, padding=(10, 6, 10, 2))
        ctrl.pack(fill="x")
        self.btn_download = ttk.Button(ctrl, text="Download selected", command=self.on_download)
        self.btn_download.pack(side="left")
        self.btn_install = ttk.Button(ctrl, text="Install downloaded", command=self.on_install)
        self.btn_install.pack(side="left", padx=(6, 0))
        self.btn_stop = ttk.Button(ctrl, text="Stop", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=(6, 0))
        self.btn_open = ttk.Button(ctrl, text="Open PKG folder", command=self.open_pkg_folder)
        self.btn_open.pack(side="right")

        prog = ttk.Frame(self.root, padding=(10, 2, 10, 2))
        prog.pack(fill="x")
        self.lbl_task = ttk.Label(prog, text="Ready.", foreground="#333333")
        self.lbl_task.pack(anchor="w")
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=1000, value=0)
        self.progress.pack(fill="x", pady=(2, 0))

        log_frame = ttk.Frame(self.root, padding=(10, 4, 10, 8))
        log_frame.pack(fill="x")
        self.txt_log = tk.Text(
            log_frame, height=5, wrap="word", font=("Consolas", 9), state="disabled",
            background="#1e1e1e", foreground="#d4d4d4", relief="flat", padx=6, pady=4,
        )
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    # ----- helpers ---------------------------------------------------------
    def reload_library(self) -> None:
        self.manager.load_library()
        games = list(self.manager.games.values())
        self.refresh_table()
        last = max((g.checked_at for g in games if g.checked_at), default="")
        if last:
            self.lbl_conn.configure(text="● Offline view — cached PSN data", foreground="#b7791f")
            self.lbl_last.configure(text=f"Last checked: {fmt_checked(last)}")
        else:
            self.lbl_conn.configure(text="● Not connected", foreground="#888888")
            self.lbl_last.configure(text="Last checked: never")
        self.lbl_task.configure(text=f"Loaded {len(games)} game(s) from {self.manager.rpcs3_dir / 'config' / 'games.yml'}")

    def log_line(self, text: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", text + "\n")
        try:
            lines = int(self.txt_log.index("end-1c").split(".")[0])
            if lines > 400:
                self.txt_log.delete("1.0", f"{lines - 400}.0")
        except Exception:
            pass
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _row_for(self, game: Game) -> tuple[tuple, str]:
        key, text = game.status_info()
        latest = game.latest_version() or "—"
        missing = game.missing_packages() if game.psn_status == "ok" else []
        size = fmt_size(sum(p.size for p in missing)) if missing else "—"
        if game.psn_status == "ok" and game.packages and missing:
            have = sum(1 for p in missing if self.manager.pkg_present(game.serial, p))
            downloaded = f"{have}/{len(missing)}"
        else:
            downloaded = "—"
        return (game.title, game.serial, game.installed_version, latest, text, size, downloaded), key

    def _visible_games(self) -> list[Game]:
        query = self.var_filter.get().strip().lower()
        only_updates = bool(self.var_only_updates.get())
        result = []
        for game in self.manager.games.values():
            if only_updates and game.status_info()[0] != "update_available":
                continue
            if query and query not in game.title.lower() and query not in game.serial.lower():
                continue
            result.append(game)
        return result

    def refresh_table(self) -> None:
        selected = [s for s in self.tree.selection() if s]
        self.tree.delete(*self.tree.get_children())
        for game in self._visible_games():
            values, tag = self._row_for(game)
            self.tree.insert("", "end", iid=game.serial, values=values, tags=(tag,))
        keep = [s for s in selected if self.tree.exists(s)]
        if keep:
            self.tree.selection_set(keep)
        else:
            self.tree.yview_moveto(0.0)
        self.update_details()

    def update_row(self, serial: str) -> None:
        game = self.manager.games.get(serial)
        if game is None or not self.tree.exists(serial):
            return
        values, tag = self._row_for(game)
        self.tree.item(serial, values=values, tags=(tag,))

    def _detail_text(self, game: Game) -> str:
        lines = [
            f"{game.title}",
            f"Serial {game.serial}   •   Source: {game.source}   •   {game.path or 'no library path'}",
            f"Base version {game.base_version}   •   Installed update {game.installed_update or 'none'}   •   Effective version {game.installed_version}",
        ]
        status, text = game.status_info()
        checked = fmt_checked(game.checked_at)
        if game.psn_status == "error":
            lines.append(f"PSN: {text} — {game.psn_error or 'connection failed'} (last successful check: {checked})")
        else:
            lines.append(f"PSN: {text} (last checked: {checked})")
        lines.append("")
        if game.psn_status == "ok" and game.packages:
            lines.append("Packages offered by PSN (oldest → newest; install in this order):")
            iv = norm_version(game.installed_update) if game.installed_update else None
            for pkg in game.sorted_packages():
                installed = bool(iv is not None and norm_version(pkg.version) <= iv)
                downloaded = self.manager.pkg_present(game.serial, pkg)
                fw = f"   min FW {pkg.min_fw}" if pkg.min_fw else ""
                lines.append(
                    f"  [{'x' if downloaded else ' '}] downloaded  [{'x' if installed else ' '}] installed   "
                    f"v{pkg.version}   {fmt_size(pkg.size)}{fw}"
                )
            missing = game.missing_packages()
            if missing:
                lines.append(f"Missing: {len(missing)} package(s), {fmt_size(sum(p.size for p in missing))} — latest offered is v{game.latest_version()}.")
            else:
                lines.append("All offered updates are installed — game is up to date.")
        elif game.psn_status == "not_found":
            lines.append("Sony's update server has no entry for this serial (no patch was ever published under it, or it was removed).")
        elif game.psn_status == "no_updates":
            lines.append("Sony's update server returned no updates for this serial.")
        elif game.psn_status == "error":
            lines.append("Could not fetch PSN data — press Connect / Refresh to try again.")
        else:
            lines.append("Not checked yet — press Connect / Refresh to query PSN.")
        return "\n".join(lines)

    def update_details(self) -> None:
        sel = self.tree.selection()
        if not sel:
            text = "Select a game to see its update details."
        else:
            game = self.manager.games.get(sel[0])
            text = self._detail_text(game) if game else "Select a game to see its update details."
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")

    def _any_busy(self) -> bool:
        return self.busy_check or self.busy_download or self.busy_install

    def _update_buttons(self) -> None:
        busy = self._any_busy()
        self.btn_connect.configure(state="disabled" if busy else "normal")
        self.btn_download.configure(state="disabled" if busy else "normal")
        self.btn_install.configure(state="disabled" if busy else "normal")
        self.btn_stop.configure(state="normal" if (self.busy_download or self.busy_install) else "disabled")

    def select_updates(self) -> None:
        chosen = [s for s in self.tree.get_children() if self.manager.games[s].status_info()[0] == "update_available"]
        if chosen:
            self.tree.selection_set(chosen)
            self.update_details()
        else:
            self.lbl_task.configure(text="No games with available updates in the current view.")

    def open_pkg_folder(self) -> None:
        try:
            self.manager.pkgs_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(self.manager.pkgs_dir))  # type: ignore[attr-defined]
        except Exception as exc:
            messagebox.showerror("Open PKG folder", str(exc), parent=self.root)

    def on_stop(self) -> None:
        if self.busy_download or self.busy_install:
            self.cancel_event.set()
            self.btn_stop.configure(state="disabled")
            self.lbl_task.configure(text="Stopping after the current operation…")
            self.log_line("Stop requested.")

    # ----- connect ---------------------------------------------------------
    def on_connect(self) -> None:
        if self._any_busy():
            return
        if not self.manager.games:
            self.reload_library()
        serials = list(self.manager.games)
        if not serials:
            messagebox.showwarning("No games", f"No games found in {self.manager.rpcs3_dir / 'config' / 'games.yml'}", parent=self.root)
            return
        self.busy_check = True
        self._update_buttons()
        self.lbl_conn.configure(text="● Connecting to PSN…", foreground="#b7791f")
        self.lbl_task.configure(text=f"Querying PSN for {len(serials)} game(s)…")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.log_line(f"Connecting to PSN for {len(serials)} game(s)…")

        def worker() -> None:
            maxw = max(1, int(self.cfg.get("max_parallel_checks", 8)))
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=maxw) as pool:
                    futs = {pool.submit(self.manager.check_serial, s): s for s in serials}
                    for fut in concurrent.futures.as_completed(futs):
                        s = futs[fut]
                        try:
                            data = fut.result()
                        except Exception as exc:
                            data = {"serial": s, "checked_at": dt.datetime.now().isoformat(timespec="seconds"), "status": "error", "error": f"{type(exc).__name__}: {exc}", "packages": []}
                        self.q.put(("check_result", s, data))
            except Exception as exc:
                log(f"PSN check thread failed: {exc}", "ERROR")
            self.q.put(("check_done", None))

        threading.Thread(target=worker, daemon=True, name="psn-check").start()

    def _on_check_result(self, serial: str, data: dict) -> None:
        game = self.manager.games.get(serial)
        if game is None:
            return
        self.manager.apply_psn_data(game, data)
        self.update_row(serial)

    def _on_check_done(self) -> None:
        self.busy_check = False
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        games = list(self.manager.games.values())
        avail = sum(1 for g in games if g.status_info()[0] == "update_available")
        up = sum(1 for g in games if g.status_info()[0] == "up_to_date")
        errors = [g for g in games if g.psn_status == "error"]
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if errors and len(errors) == len(games):
            self.lbl_conn.configure(text="● Offline — PSN unreachable", foreground="#c0392b")
            self.lbl_task.configure(text="Could not reach PSN. Check your internet connection and press Connect / Refresh.")
        else:
            suffix = f" ({len(games) - len(errors)}/{len(games)} checked)" if errors else ""
            self.lbl_conn.configure(text=f"● Connected to PSN{suffix}", foreground="#1e8449")
            self.lbl_task.configure(
                text=f"{avail} game(s) with updates available, {up} up to date"
                + (f", {len(errors)} PSN error(s)" if errors else "")
            )
        self.lbl_last.configure(text=f"Last checked: {now}")
        self.refresh_table()
        self._update_buttons()
        log(f"PSN check finished: {avail} with updates, {up} up to date, {len(errors)} error(s)")
        self.log_line(f"PSN check finished — {avail} with updates, {up} up to date" + (f", {len(errors)} error(s)." if errors else "."))

    # ----- download --------------------------------------------------------
    def on_download(self) -> None:
        if self._any_busy():
            return
        serials = list(self.tree.selection())
        if not serials:
            messagebox.showinfo("Download updates", "Select one or more games in the list first.\nTip: use 'Select all with updates'.", parent=self.root)
            return
        jobs: list[tuple[str, Package]] = []
        for s in serials:
            g = self.manager.games[s]
            if g.psn_status != "ok":
                continue
            for pkg in g.missing_packages():
                if not self.manager.pkg_present(s, pkg):
                    jobs.append((s, pkg))
        if not jobs:
            messagebox.showinfo(
                "Download updates",
                "Nothing to download for the selected games.\n\n"
                "(No update is available, the games were not checked yet, or the PKGs are already downloaded.)",
                parent=self.root,
            )
            return
        total = sum(p.size for _, p in jobs)
        ngames = len({s for s, _ in jobs})
        if not messagebox.askyesno(
            "Download updates",
            f"Download {len(jobs)} package(s), {fmt_size(total)} total, for {ngames} game(s) directly from Sony's PSN servers?\n\n"
            f"Files will be saved to:\n{self.manager.pkgs_dir}",
            parent=self.root,
        ):
            return
        self._start_download(jobs)

    def _start_download(self, jobs: list[tuple[str, Package]]) -> None:
        self.busy_download = True
        self.cancel_event.clear()
        self._update_buttons()
        self.progress.configure(mode="determinate", maximum=1000, value=0)
        self.log_line(f"Starting download of {len(jobs)} package(s)…")

        def worker() -> None:
            done = failed = 0
            cancelled = False
            for serial, pkg in jobs:
                if self.cancel_event.is_set():
                    cancelled = True
                    break
                game = self.manager.games[serial]
                self.q.put(("download_start", serial, pkg.version))

                def cb(done_b: int, total_b: int, s=serial, v=pkg.version) -> None:
                    self.q.put(("download_progress", s, v, done_b, total_b))

                try:
                    path, skipped = self.manager.download_package(game, pkg, cb, self.cancel_event)
                    done += 1
                    note = "already present, SHA-1 verified" if skipped else "downloaded, SHA-1 verified"
                    log(f"Downloaded {serial} v{pkg.version} -> {path.name} ({note})")
                    self.q.put(("download_pkg_done", serial, pkg.version, True, note))
                except DownloadCancelled:
                    cancelled = True
                    self.q.put(("download_pkg_done", serial, pkg.version, False, "cancelled"))
                    break
                except Exception as exc:
                    failed += 1
                    log(f"Download failed: {serial} v{pkg.version}: {exc}", "ERROR")
                    self.q.put(("download_pkg_done", serial, pkg.version, False, str(exc)))
            self.q.put(("download_done", {"done": done, "failed": failed, "cancelled": cancelled}))

        threading.Thread(target=worker, daemon=True, name="psn-download").start()

    def _on_download_done(self, summary: dict) -> None:
        self.busy_download = False
        self.cancel_event.clear()
        self._update_buttons()
        done, failed, cancelled = summary["done"], summary["failed"], summary["cancelled"]
        if cancelled:
            self.lbl_task.configure(text=f"Download stopped — {done} package(s) ready, {failed} failed.")
            self.progress.configure(value=0)
            messagebox.showinfo("Download stopped", f"Stopped. {done} package(s) are downloaded and verified; partial files are kept for resuming.", parent=self.root)
        elif failed:
            self.lbl_task.configure(text=f"Download finished with errors — {done} ready, {failed} failed.")
            self.progress.configure(value=0)
            messagebox.showwarning("Download finished with errors", f"{done} package(s) downloaded, {failed} failed.\n\nSee the log above for details. You can press 'Download selected' again to retry the failed ones.", parent=self.root)
        else:
            self.lbl_task.configure(text=f"Download complete — {done} package(s) ready to install.")
            self.progress.configure(value=1000)
            messagebox.showinfo("Download complete", f"{done} package(s) downloaded and verified.\n\nSelect the games and click 'Install downloaded' to install them into RPCS3.", parent=self.root)
        self.refresh_table()

    # ----- install ---------------------------------------------------------
    def on_install(self) -> None:
        if self._any_busy():
            return
        serials = list(self.tree.selection())
        if not serials:
            messagebox.showinfo("Install updates", "Select one or more games in the list first.\nTip: use 'Select all with updates'.", parent=self.root)
            return
        plan: list[tuple[str, list[Package]]] = []
        not_ready: list[str] = []
        for s in serials:
            g = self.manager.games[s]
            if g.psn_status != "ok":
                continue
            missing = g.missing_packages()
            if not missing:
                continue
            plan.append((s, missing))
            for pkg in missing:
                if not self.manager.pkg_present(s, pkg):
                    not_ready.append(f"{s} v{pkg.version}")
        if not plan:
            messagebox.showinfo("Install updates", "Nothing to install for the selected games.\n\n(No update is available, or all offered updates are already installed.)", parent=self.root)
            return
        if not_ready:
            messagebox.showwarning(
                "Not downloaded yet",
                "Some packages are not downloaded yet:\n\n"
                + "\n".join(not_ready[:15]) + ("\n…" if len(not_ready) > 15 else "")
                + "\n\nDownload them first (select the games and click 'Download selected').",
                parent=self.root,
            )
            return
        if self.manager.rpcs3_running():
            messagebox.showwarning("RPCS3 is running", "Close RPCS3 before installing updates into it, then click 'Install downloaded' again.", parent=self.root)
            return
        lines = []
        for s, pkgs in plan:
            g = self.manager.games[s]
            vers = ", ".join(p.version for p in pkgs)
            lines.append(f"• {g.title} ({s}): {g.installed_version} → {vers}")
        summary = "\n".join(lines[:14]) + ("\n…" if len(lines) > 14 else "")
        count = sum(len(pkgs) for _, pkgs in plan)
        if not messagebox.askyesno(
            "Install updates into RPCS3",
            f"Install {count} package(s) into RPCS3?\n\n{summary}\n\n"
            "RPCS3 runs headless (no window) for each package and must stay closed until this finishes.\n"
            "Updates are installed to dev_hdd0/game/<Serial>; game saves are not touched.",
            parent=self.root,
        ):
            return
        self._start_install(plan)

    def _start_install(self, plan: list[tuple[str, list[Package]]]) -> None:
        self.busy_install = True
        self.cancel_event.clear()
        self._update_buttons()
        self.progress.configure(mode="determinate", maximum=1000, value=0)
        self.log_line(f"Installing {sum(len(p) for _, p in plan)} package(s) into RPCS3…")

        def worker() -> None:
            installed = failed = 0
            cancelled = False
            for serial, pkgs in plan:
                game = self.manager.games[serial]
                for pkg in sorted(pkgs, key=lambda p: version_tuple(p.version)):
                    if self.cancel_event.is_set():
                        cancelled = True
                        break
                    self.q.put(("install_start", serial, pkg.version))
                    try:
                        res = self.manager.install_package(game, pkg)
                        installed += 1
                        note = f"installed, APP_VER {res['installed']} (exit {res['exit_code']})"
                        self.q.put(("install_pkg_done", serial, pkg.version, True, note))
                    except Exception as exc:
                        failed += 1
                        log(f"Install failed: {serial} v{pkg.version}: {exc}", "ERROR")
                        self.q.put(("install_pkg_done", serial, pkg.version, False, str(exc)))
                        break
                if cancelled:
                    break
            self.q.put(("install_done", {"installed": installed, "failed": failed, "cancelled": cancelled}))

        threading.Thread(target=worker, daemon=True, name="psn-install").start()

    def _on_install_done(self, summary: dict) -> None:
        self.busy_install = False
        self.cancel_event.clear()
        self._update_buttons()
        installed, failed, cancelled = summary["installed"], summary["failed"], summary["cancelled"]
        if cancelled:
            self.lbl_task.configure(text=f"Install stopped — {installed} package(s) installed, {failed} failed.")
            messagebox.showinfo("Install stopped", f"Stopped. {installed} package(s) installed, {failed} failed.", parent=self.root)
        elif failed:
            self.lbl_task.configure(text=f"Install finished with errors — {installed} installed, {failed} failed.")
            messagebox.showwarning("Install finished with errors", f"{installed} package(s) installed, {failed} failed.\n\nSee the log above for details.", parent=self.root)
        else:
            self.lbl_task.configure(text=f"Install complete — {installed} package(s) installed. Game versions updated.")
            messagebox.showinfo("Install complete", f"{installed} package(s) installed into RPCS3.\n\nThe game list now shows the updated versions.", parent=self.root)
        self.refresh_table()

    # ----- queue pump / close ---------------------------------------------
    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log_line(msg[1])
                elif kind == "check_result":
                    self._on_check_result(msg[1], msg[2])
                elif kind == "check_done":
                    self._on_check_done()
                elif kind == "download_start":
                    _, serial, ver = msg
                    self.lbl_task.configure(text=f"Downloading {serial} v{ver}…")
                elif kind == "download_progress":
                    _, serial, ver, done_b, total_b = msg
                    pct = int(done_b * 100 / total_b) if total_b else 0
                    self.progress.configure(value=int(done_b * 1000 / total_b) if total_b else 0)
                    self.lbl_task.configure(text=f"Downloading {serial} v{ver}: {fmt_size(done_b)} / {fmt_size(total_b)} ({pct}%)")
                elif kind == "download_pkg_done":
                    _, serial, ver, ok, note = msg
                    self.update_row(serial)
                    self.update_details()
                    if ok:
                        self.log_line(f"  ✓ {serial} v{ver}: {note}")
                    else:
                        self.log_line(f"  ✗ {serial} v{ver}: {note}")
                elif kind == "download_done":
                    self._on_download_done(msg[1])
                elif kind == "install_start":
                    _, serial, ver = msg
                    self.lbl_task.configure(text=f"Installing {serial} v{ver} into RPCS3 (headless)…")
                elif kind == "install_pkg_done":
                    _, serial, ver, ok, note = msg
                    if ok:
                        game = self.manager.games.get(serial)
                        if game is not None:
                            self.manager.refresh_installed(game)
                        self.update_row(serial)
                        self.update_details()
                        self.log_line(f"  ✓ {serial} v{ver}: {note}")
                    else:
                        self.log_line(f"  ✗ {serial} v{ver}: {note}")
                elif kind == "install_done":
                    self._on_install_done(msg[1])
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(100, self._poll_queue)

    def on_close(self) -> None:
        if self.busy_download or self.busy_install:
            if not messagebox.askyesno("Quit", "An operation is in progress. Stop it and quit?", parent=self.root):
                return
            self.cancel_event.set()
        self._closing = True
        set_log_listener(None)
        try:
            self.root.destroy()
        except Exception:
            pass


def run_gui() -> int:
    if tk is None:
        print("tkinter is not available in this Python installation.", file=sys.stderr)
        return 1
    cfg = load_config()
    manager = Manager(cfg)
    try:
        app = UpdateManagerApp(manager)
    except Exception as exc:
        log(f"GUI failed to start: {exc}", "ERROR")
        raise
    app.root.mainloop()
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="psn_update_manager.py",
        description="PSN Update Manager for RPCS3 — check installed vs. latest PSN game versions, download patches and install them into RPCS3.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("gui", help="Launch the desktop GUI (default)")
    sub.add_parser("status", help="Show versions/status from cache without connecting")
    sub.add_parser("check", help="Connect to PSN and refresh versions for all games")

    p_dl = sub.add_parser("download", help="Download missing update PKGs")
    p_dl.add_argument("serials", nargs="*", help="Game serials (e.g. BLES01951); omit with --all")
    p_dl.add_argument("--all", action="store_true", help="All games in the library")

    p_in = sub.add_parser("install", help="Install downloaded update PKGs into RPCS3")
    p_in.add_argument("serials", nargs="*", help="Game serials; omit with --all")
    p_in.add_argument("--all", action="store_true", help="All games in the library")
    p_in.add_argument("-y", "--yes", action="store_true", help="Do not ask for confirmation")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    argv = list(argv)
    if not argv:
        argv = ["gui"]
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, "gui"):
        return run_gui()

    cfg = load_config()
    manager = Manager(cfg)
    if args.command == "status":
        return cli_status(manager)
    if args.command == "check":
        return cli_check(manager)
    if args.command == "download":
        return cli_download(manager, args)
    if args.command == "install":
        return cli_install(manager, args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
