# -*- coding: utf-8 -*-
"""YouTube Letöltő - egyfájlos Tkinter kezelőfelület a yt-dlp köré.

A program magától letölti a yt-dlp-t, az ffmpeg-et és a Denót, lekérdezi a
videó elérhető minőségeit, és újrakódolás nélkül letölti a kiválasztottat -
vagy annak csak egy megadott szakaszát (saját Range-alapú letöltővel, mert a
YouTube a szekvenciális olvasást fojtja).
"""

import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, ttk
from ctypes import wintypes
import base64
import concurrent.futures
import ctypes
import datetime
import hashlib
import http.client
import json
import locale
import msvcrt
import os
import queue
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
import zlib

BUILD_SZAM = 19                 # a rebuild szkript növeli minden kiadásnál
PROGRAM_NEV = "YouTube Letöltő"

APP_MAPPA = os.path.join(os.getenv("LOCALAPPDATA", "."), "ZeneLetolto")
YTDLP_EXE = os.path.join(APP_MAPPA, "yt-dlp.exe")
FFMPEG_MAPPA = os.path.join(APP_MAPPA, "ffmpeg")
FFMPEG_EXE = os.path.join(FFMPEG_MAPPA, "ffmpeg.exe")
FFPROBE_EXE = os.path.join(FFMPEG_MAPPA, "ffprobe.exe")
# A YouTube 2025 vége óta JavaScript-feladványokat ad: futtatókörnyezet nélkül a
# yt-dlp nem látja az összes formátumot. A yt-dlp az alapértelmezetten
# engedélyezett Denót ajánlja, ezért ezt is magunk töltjük le.
DENO_EXE = os.path.join(APP_MAPPA, "deno.exe")
BEALLITAS_FAJL = os.path.join(APP_MAPPA, "beallitasok.json")

# ---------------------------------------------------------------- naplózás --

NAPLO_MAX_MERET = 5 * 1024 * 1024


def _naplo_alapmappa():
    """PyInstaller exe esetén az exe mappája, forrásból futtatva a szkripté."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


NAPLO_FAJL = os.path.join(_naplo_alapmappa(), "zeneletolto.log")
_naplo_zar = threading.Lock()


def _hozzafuzes(utvonal, adat):
    """Egyetlen, oszthatatlan írás a fájl végére.

    A Python "a" módja Windowson előbb a fájl végére ugrik, aztán ír: ha közben
    egy másik példány is naplóz, a két sor felülírja egymást. A csak
    FILE_APPEND_DATA joggal nyitott fájlnál ezt maga a rendszer rendezi."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    fogo = k32.CreateFileW(ctypes.c_wchar_p(utvonal), 0x0004,     # FILE_APPEND_DATA
                           0x7, None, 4, 0x80, None)   # mindenki nyithatja, OPEN_ALWAYS
    if fogo in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        irt = ctypes.c_ulong()
        if not k32.WriteFile(ctypes.c_void_p(fogo), adat, len(adat),
                             ctypes.byref(irt), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(ctypes.c_void_p(fogo))


def fajlba_naplo(szoveg, lap=""):
    """Minden naplósort kiír a fájlba. Ha az exe mellé nem lehet írni
    (pl. Program Files), átvált a LOCALAPPDATA mappára."""
    global NAPLO_FAJL
    ido = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # A PID nélkül olvashatatlan a napló, ha egyszerre több példány fut:
    # a sorok összekeverednek, és úgy tűnik, mintha egy példány töltene kettőt.
    # A lapazonosító ugyanezért kell: egy példányon belül is futhat több
    # letöltés egyszerre, külön lapokon.
    sor = f"[{ido}][{os.getpid()}]{lap} {szoveg}\n"
    with _naplo_zar:
        for _ in range(2):
            try:
                # A lecserélés hibája nem ok a mappaváltásra: elég, ha egy
                # másik példány épp nyitva tartja a fájlt.
                try:
                    if os.path.getsize(NAPLO_FAJL) > NAPLO_MAX_MERET:
                        os.replace(NAPLO_FAJL, NAPLO_FAJL + ".1")
                except OSError:
                    pass
                # Új fájlnál BOM, hogy a Jegyzettömb is helyesen mutassa az ékezeteket
                uj = not os.path.isfile(NAPLO_FAJL) or os.path.getsize(NAPLO_FAJL) == 0
                adat = sor.replace("\n", "\r\n").encode("utf-8", "replace")
                _hozzafuzes(NAPLO_FAJL, (b"\xef\xbb\xbf" if uj else b"") + adat)
                return
            except OSError:
                tartalek = os.path.join(APP_MAPPA, "zeneletolto.log")
                if NAPLO_FAJL == tartalek:
                    return
                NAPLO_FAJL = tartalek
                try:
                    os.makedirs(APP_MAPPA, exist_ok=True)
                except OSError:
                    return


def naplo_parancs(cimke, parancs, lap=""):
    """Parancssor naplózása. A googlevideo URL-ek aláírt tokent tartalmaznak és
    több ezer karakteresek, ezért azokat rövidítjük."""
    reszek = []
    for r in parancs:
        if len(r) > 160 and r.startswith("http"):
            reszek.append(r[:160] + f"...[+{len(r) - 160} karakter]")
        else:
            reszek.append(r)
    fajlba_naplo(f"{cimke}: {' '.join(reszek)}", lap)


def sor_dekodolas(nyers):
    """Alfolyamat kimenetének dekódolása.

    A yt-dlp néha a Windows kódlapján ír (ilyenkor az ékezetes cím
    olvashatatlan lenne a naplóban), ezért az utf-8 után azzal is próbálkozunk.
    """
    for kodolas in ("utf-8", locale.getpreferredencoding(False) or "cp1252"):
        try:
            return nyers.decode(kodolas)
        except (UnicodeDecodeError, LookupError):
            continue
    return nyers.decode("utf-8", "replace")


# ------------------------------------------------------------- beállítások --


def beallitasok_betoltes():
    """Elmentett felhasználói beállítások. Hiba esetén üres szótár."""
    try:
        with open(BEALLITAS_FAJL, "r", encoding="utf-8") as f:
            adat = json.load(f)
        return adat if isinstance(adat, dict) else {}
    except (OSError, ValueError):
        return {}


def beallitasok_mentes(adat):
    # Előbb ideiglenes fájlba: egy írás közbeni leállás így nem hagy csonka
    # beállításfájlt, ami a következő indításkor mindent alapra állítana.
    tmp = f"{BEALLITAS_FAJL}.{os.getpid()}.tmp"
    try:
        os.makedirs(APP_MAPPA, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(adat, f, ensure_ascii=False, indent=1)
        os.replace(tmp, BEALLITAS_FAJL)
    except (OSError, ValueError, TypeError) as e:
        fajlba_naplo(f"beállítások mentése sikertelen: {e}")
        csendes_torles(tmp)


def csendes_torles(utvonal):
    """Fájl törlése, ha létezik; a hiba nem érdekes."""
    try:
        os.remove(utvonal)
    except OSError:
        pass


# ----------------------------------------------------------- alfolyamatok --


def tiszta_kornyezet():
    """Környezet a PyInstaller saját jelölései nélkül.

    A befagyasztott program környezetében ott van a `_PYI_APPLICATION_HOME_DIR`
    (a kicsomagolt `_MEI...` mappa) és a `_PYI_PARENT_PROCESS_LEVEL`. Ezeket a
    segédszkript, és rajta keresztül az általa indított ÚJ exe is örökölné - a
    bootloader ilyenkor azt hiszi, hogy ő egy már kicsomagolt gyerekfolyamat,
    és a régi (időközben törölt) mappából próbálja betölteni a python DLL-t:
    "Failed to load Python DLL ... LoadLibrary: a megadott modul nem található".
    A yt-dlp.exe is PyInstaller-program, ezért neki is tiszta környezet jár.
    """
    return {k: v for k, v in os.environ.items()
            if not k.startswith("_PYI") and k != "_MEIPASS2"}


def _gyerek_kornyezet():
    env = tiszta_kornyezet()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


class _JobAlap(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD)]


class _JobBovitett(ctypes.Structure):
    _fields_ = [("Alap", _JobAlap),
                ("Io", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                         ctypes.POINTER(wintypes.DWORD)]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ctypes.c_void_p]


def _job_letrehozas():
    """Windows Job, ami a program megszűnésekor minden gyerekét leállítja.

    Enélkül a Feladatkezelőből kilőtt (vagy összeomlott) program után a yt-dlp
    láthatatlanul tovább töltene a háttérben."""
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    adat = _JobBovitett()
    adat.Alap.LimitFlags = 0x2000             # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(job, 9, ctypes.byref(adat),
                                             ctypes.sizeof(adat)):
        return None
    return job


_job = _job_letrehozas()


def folyamat_inditas(parancs, **kw):
    """Popen a program szokásaival: nincs konzolablak, tiszta környezet, és a
    folyamat a programmal együtt szűnik meg."""
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    kw.setdefault("env", _gyerek_kornyezet())
    proc = subprocess.Popen(parancs, **kw)
    if _job:
        _kernel32.AssignProcessToJobObject(_job, int(proc._handle))
    return proc


def folyamat_leallitas(proc):
    """A folyamat és minden gyereke kilövése.

    A yt-dlp külön ffmpeg és deno folyamatot indít; sima terminate() után az
    árván maradt gyerek tovább dolgozna a háttérben."""
    if not proc or proc.poll() is not None:
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        fajlba_naplo(f"taskkill sikertelen: {e}")
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def folyamat_el(pid):
    """Fut-e még ilyen azonosítójú folyamat?"""
    leiro = _kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not leiro:
        return ctypes.get_last_error() == 5            # él, csak nincs hozzá jogunk
    try:
        kod = wintypes.DWORD()
        _kernel32.GetExitCodeProcess(leiro, ctypes.byref(kod))
        return kod.value == 259                        # STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(leiro)


def _mappa_lista(mappa):
    """A mappa fájljai; üres lista, ha (még) nem létezik."""
    try:
        return os.listdir(mappa)
    except OSError:
        return []


def futtatas(parancs, timeout, indult=None):
    """Parancs futtatása a végéig. -> (kilépési kód, kimenet, hibakimenet).

    A subprocess.run() időtúllépéskor csak a közvetlen gyereket állítja le, és
    utána az unokák által nyitva tartott csövön ragad - itt az egész
    folyamatfát lőjük ki. Az `indult` megkapja a folyamatot, hogy a hívó
    megszakíthassa."""
    proc = folyamat_inditas(parancs, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if indult:
        indult(proc)
    try:
        ki, hiba = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        folyamat_leallitas(proc)
        raise
    return proc.returncode, sor_dekodolas(ki), sor_dekodolas(hiba)


# ------------------------------------------------------- fájlok letöltése --


def fajl_letoltes(url, cel, halad=None, min_meret=1, eleje=b"", sha256=None,
                  probalkozas=3):
    """Fájl letöltése ellenőrzéssel; a `cel` csak hibátlan fájl esetén jön létre.

    A `halad` 0-100 közötti százalékot kap. Az ideiglenes névben a PID azért
    van benne, mert két egyszerre indított példány ugyanoda írna."""
    os.makedirs(os.path.dirname(cel), exist_ok=True)
    tmp = f"{cel}.{os.getpid()}.tmp"
    utolso = None
    try:
        for kiserlet in range(probalkozas):
            if kiserlet:
                time.sleep(2 ** kiserlet)
            try:
                _fajl_letoltes_egyszer(url, tmp, halad, min_meret, eleje, sha256)
                os.replace(tmp, cel)
                return cel
            except (OSError, ValueError, http.client.HTTPException) as e:
                utolso = e
                fajlba_naplo(f"letöltés sikertelen ({kiserlet + 1}/{probalkozas}) "
                             f"{url[:120]}: {e}")
        raise RuntimeError(str(utolso))
    finally:
        csendes_torles(tmp)


def _fajl_letoltes_egyszer(url, tmp, halad, min_meret, eleje, sha256):
    keres = urllib.request.Request(url, headers={"User-Agent": "YouTubeLetolto"})
    lenyomat = hashlib.sha256()
    kesz = 0
    elso = b""
    with urllib.request.urlopen(keres, timeout=60) as valasz, open(tmp, "wb") as f:
        teljes = int(valasz.headers.get("Content-Length") or 0)
        while True:
            darab = valasz.read(256 * 1024)
            if not darab:
                break
            if not kesz:
                elso = darab[:16]
            f.write(darab)
            lenyomat.update(darab)
            kesz += len(darab)
            if halad and teljes:
                halad(kesz * 100.0 / teljes)
    if teljes and kesz != teljes:
        raise ValueError(f"csonka letöltés ({kesz}/{teljes} byte)")
    # Nem hibaoldal vagy bejelentkező lap érkezett-e a program helyett?
    if kesz < min_meret or not elso.startswith(eleje):
        raise ValueError(f"nem a várt fájl érkezett ({kesz} byte)")
    if sha256 and lenyomat.hexdigest().lower() != sha256.lower():
        raise ValueError("az ellenőrzőösszeg nem egyezik")


# ------------------------------------------------------ eszközök letöltése --


def _ytdlp_ellenorzoosszeg():
    """A kiadáshoz közzétett SHA-256. None, ha nem kérhető le."""
    try:
        with urllib.request.urlopen(
                "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
                "SHA2-256SUMS", timeout=20) as valasz:
            for sor in valasz.read().decode("utf-8", "replace").splitlines():
                reszek = sor.split()
                if len(reszek) == 2 and reszek[1].lstrip("*") == "yt-dlp.exe":
                    return reszek[0]
    except (OSError, http.client.HTTPException) as e:
        fajlba_naplo(f"yt-dlp ellenőrzőösszeg nem kérhető le: {e}")
    return None


def _zip_kicsomagolas(zip_utvonal, nevek, cel_mappa):
    """A megnevezett fájlok kicsomagolása.

    Ideiglenes névre csomagolunk, és csak a végén nevezzük át: így egy
    megszakadt kicsomagolás nem hagy csonka exét, amit a program legközelebb
    késznek hinne."""
    os.makedirs(cel_mappa, exist_ok=True)
    kesz = {}
    try:
        with zipfile.ZipFile(zip_utvonal) as z:
            for tag in z.namelist():
                nev = os.path.basename(tag)
                if nev in nevek and nev not in kesz:
                    tmp = os.path.join(cel_mappa, f"{nev}.{os.getpid()}.tmp")
                    kesz[nev] = tmp
                    with z.open(tag) as be, open(tmp, "wb") as ki:
                        shutil.copyfileobj(be, ki, 1024 * 1024)
        hianyzik = [n for n in nevek if n not in kesz]
        if hianyzik:
            raise RuntimeError(f"A letöltött csomagban nincs {', '.join(hianyzik)}")
        for nev, tmp in kesz.items():
            os.replace(tmp, os.path.join(cel_mappa, nev))
    finally:
        for tmp in kesz.values():
            csendes_torles(tmp)


DENO_FRISSITES_NAPOK = 90


def _deno_letoltese(log_callback, halad):
    """A Deno letöltése, és negyedévente frissítése (a yt-dlp időnként emeli a
    legkisebb támogatott verziót). Hiánya nem végzetes, csak kevesebb formátum
    látszik, ezért a hibája nem állítja meg az indulást."""
    van = os.path.isfile(DENO_EXE)
    if van and (time.time() - os.path.getmtime(DENO_EXE)
                < DENO_FRISSITES_NAPOK * 86400):
        return
    log_callback("Deno letöltése (ettől látszik a YouTube minden formátuma)...")
    zip_utvonal = os.path.join(APP_MAPPA, f"deno.{os.getpid()}.zip")
    try:
        fajl_letoltes("https://github.com/denoland/deno/releases/latest/download/"
                      "deno-x86_64-pc-windows-msvc.zip", zip_utvonal,
                      lambda p: halad("Deno", p), 5 * 1024 * 1024, b"PK")
        _zip_kicsomagolas(zip_utvonal, ("deno.exe",), APP_MAPPA)
        # A kicsomagolt fájl ideje a mostani legyen, ne a csomagolásé.
        os.utime(DENO_EXE, None)
        log_callback("Deno kész.")
    except Exception as e:
        fajlba_naplo(traceback.format_exc())
        if not van:
            log_callback(f"⚠️ A Deno letöltése nem sikerült ({e}). A letöltés így is "
                         f"megy, de egyes minőségek hiányozhatnak.")
    finally:
        csendes_torles(zip_utvonal)


def eszközök_letöltése(log_callback, halad=lambda nev, szazalek: None):
    os.makedirs(APP_MAPPA, exist_ok=True)

    if not os.path.isfile(YTDLP_EXE):
        log_callback("yt-dlp letöltése...")
        fajl_letoltes("https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
                      "yt-dlp.exe", YTDLP_EXE, lambda p: halad("yt-dlp", p),
                      1024 * 1024, b"MZ", _ytdlp_ellenorzoosszeg())
        log_callback("yt-dlp kész.")

    if not (os.path.isfile(FFMPEG_EXE) and os.path.isfile(FFPROBE_EXE)):
        log_callback("ffmpeg letöltése (ez eltarthat egy percig)...")
        zip_utvonal = os.path.join(APP_MAPPA, f"ffmpeg.{os.getpid()}.zip")
        try:
            fajl_letoltes("https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                          "latest/ffmpeg-master-latest-win64-gpl.zip", zip_utvonal,
                          lambda p: halad("ffmpeg", p), 10 * 1024 * 1024, b"PK")
            log_callback("ffmpeg kicsomagolása...")
            _zip_kicsomagolas(zip_utvonal, ("ffmpeg.exe", "ffprobe.exe"),
                              FFMPEG_MAPPA)
        finally:
            csendes_torles(zip_utvonal)
        log_callback("ffmpeg kész.")

    _deno_letoltese(log_callback, halad)
    return True


YTDLP_FRISSITES_NAPOK = 1
_ytdlp_frissites_zar = threading.Lock()
_ytdlp_mentofrissites_ideje = 0.0


def ytdlp_frissites(log_callback, mentoov=False):
    """Naponta frissíti a yt-dlp-t. True, ha új verzió került fel.

    A YouTube gyakran változtat, egy hetekkel régebbi yt-dlp egyszer csak nem
    tölt le semmit - ezért nem elég egyszer letölteni az exe-t. A `mentoov`
    sikertelen lekérdezés után hívja: ilyenkor a napi várakozás nem számít,
    legfeljebb félóránként egyszer viszont elég próbálkozni.
    """
    global _ytdlp_mentofrissites_ideje
    if not os.path.isfile(YTDLP_EXE):
        return False
    with _ytdlp_frissites_zar:
        if mentoov:
            most = time.monotonic()
            if _ytdlp_mentofrissites_ideje and most - _ytdlp_mentofrissites_ideje < 1800:
                return False
            _ytdlp_mentofrissites_ideje = most
        else:
            kor = time.time() - os.path.getmtime(YTDLP_EXE)
            if kor < YTDLP_FRISSITES_NAPOK * 86400:
                fajlba_naplo(f"yt-dlp kora {kor / 86400:.1f} nap, "
                             f"frissítés még nem esedékes.")
                return False
        log_callback("yt-dlp frissítés keresése...")
        try:
            kod, ki, hiba = futtatas([YTDLP_EXE, "--ignore-config", "-U"], 180)
            kimenet = (ki + hiba).strip()
            fajlba_naplo(f"yt-dlp -U (kód {kod}): {kimenet}")
            if "Updated yt-dlp" in kimenet:
                log_callback("✅ yt-dlp frissítve a legújabb verzióra.")
                return True
            if kod == 0:
                # Ne próbálkozzon minden indításkor újra
                os.utime(YTDLP_EXE, None)
            else:
                log_callback("⚠️ A yt-dlp frissítése nem sikerült (a régi verzió marad).")
        except (OSError, subprocess.SubprocessError) as e:
            log_callback(f"⚠️ A yt-dlp frissítése nem sikerült: {e}")
            fajlba_naplo(traceback.format_exc())
    return False


# ------------------------------------------------------- szakasz-letöltés ---

# ------------------------------------------------------ önfrissítés ---------

GITHUB_REPO = "egonixaimgod/Youtube_lelopas"
FRISSITES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
FRISSITES_OLDAL = f"https://github.com/{GITHUB_REPO}/releases/latest"
FRISSITES_MAPPA = os.path.join(APP_MAPPA, "frissites")


def legujabb_kiadas():
    """A GitHubon közzétett legfrissebb build.
    -> (build_szam, exe_url, sha256 vagy None).

    A kiadás címkéje `build-N` (ezt a rebuild szkript adja), az exe pedig
    mellékletként van feltöltve. Ha a címke nem ilyen alakú, inkább nem
    ajánlunk frissítést, mint hogy rosszat találjunk ki belőle.
    """
    keres = urllib.request.Request(FRISSITES_API, headers={
        "User-Agent": "YouTubeLetolto",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(keres, timeout=15) as valasz:
        adat = json.loads(valasz.read().decode("utf-8"))

    talalat = re.fullmatch(r"build-(\d+)", (adat.get("tag_name") or "").strip())
    if not talalat:
        return None, None, None
    for melleklet in adat.get("assets") or []:
        if (melleklet.get("name") or "").lower().endswith(".exe"):
            osszeg = str(melleklet.get("digest") or "")
            return (int(talalat.group(1)), melleklet.get("browser_download_url"),
                    osszeg[7:] if osszeg.startswith("sha256:") else None)
    return int(talalat.group(1)), None, None


def frissites_letoltes(url, cel, halad=None, sha256=None):
    """Az új exe letöltése. Csak akkor ad vissza sikert, ha tényleg program:
    a futó exét nem cserélhetjük le egy hibaoldalra vagy csonka fájlra."""
    return fajl_letoltes(url, cel, halad, 1024 * 1024, b"MZ", sha256)


def frissites_telepites(uj_exe, cel_exe, pid=None):
    """A futó exe lecserélése és a program újraindítása.

    Windows alatt a futó exét nem lehet felülírni, ezért egy apró segéd-
    parancsfájl végzi: megvárja, míg ez a folyamat kilép, átmozgatja az új
    fájlt a régi helyére, elindítja, majd törli önmagát.
    """
    os.makedirs(FRISSITES_MAPPA, exist_ok=True)
    bat = os.path.join(FRISSITES_MAPPA, "frissit.bat")
    # A PID-re várni NEM elég: a onefile exe két folyamat (a kicsomagoló
    # bootloader és a Python gyerek), és az os.getpid() a gyereké. A szülő még
    # fogja az exe-t, amikor a gyerek már kilépett - ha ilyenkor cseréljük le,
    # a következő indulás félbeszakadt kicsomagolással és "Failed to load
    # Python DLL" hibával jár. Ezért a valódi feltétel az, hogy a fájl
    # cserélhető-e: addig próbáljuk, amíg sikerül.
    #
    # Az útvonalak KÖRNYEZETI VÁLTOZÓBAN mennek, nem a szkript szövegében: a cmd
    # az OEM kódlapon (852) olvassa a fájlt, nem az ANSI-n (1250), ezért egy
    # ékezetes felhasználónévnél a beleírt útvonal elromlott, a csere elbukott,
    # és a program többé nem indult el.
    tartalom = (
        "@echo off\r\n"
        "setlocal disabledelayedexpansion\r\n"
        # Teljes útvonallal: a PATH-ban egy másik (pl. a Git-féle) find is
        # megelőzheti a Windowsét, és akkor a várakozás elmarad.
        'set "R=%SystemRoot%\\System32"\r\n'
        "set /a n=0\r\n"
        ":varakozas\r\n"
        '"%R%\\tasklist" /fi "pid eq %YTL_PID%" /nh 2>nul | "%R%\\find" "%YTL_PID%" >nul\r\n'
        "if errorlevel 1 goto csere_elott\r\n"
        '"%R%\\ping" -n 2 127.0.0.1 >nul\r\n'
        "set /a n+=1\r\n"
        "if %n% lss 30 goto varakozas\r\n"
        ":csere_elott\r\n"
        "set /a n=0\r\n"
        ":csere\r\n"
        'move /y "%YTL_UJ%" "%YTL_CEL%" >nul 2>&1\r\n'
        "if not errorlevel 1 goto inditas\r\n"
        '"%R%\\ping" -n 2 127.0.0.1 >nul\r\n'
        "set /a n+=1\r\n"
        "if %n% lss 30 goto csere\r\n"
        # Ha egy percig sem engedte el senki, a régi (érintetlen) program indul
        # újra: a felhasználó ne maradjon futó program nélkül.
        ":inditas\r\n"
        '"%R%\\ping" -n 3 127.0.0.1 >nul\r\n'
        'start "" /d "%YTL_MAPPA%" "%YTL_CEL%"\r\n'
        'del "%~f0"\r\n'
    )
    # A newline="" nélkülözhetetlen: a szövegmód különben a saját \r\n-jeinket
    # \r\r\n-re fordítaná, amitől a cmd nem találja meg a `goto` címkéjét, és a
    # szkript némán kilép anélkül, hogy bármit lecserélne.
    with open(bat, "w", encoding="ascii", newline="") as f:
        f.write(tartalom)

    fajlba_naplo(f"frissítés telepítése: {uj_exe} -> {cel_exe}")
    env = tiszta_kornyezet()
    env.update(YTL_PID=str(pid or os.getpid()), YTL_UJ=uj_exe, YTL_CEL=cel_exe,
               YTL_MAPPA=os.path.dirname(cel_exe))
    # Csak CREATE_NO_WINDOW: a DETACHED_PROCESS-szel együtt a szkript konzol
    # nélkül maradna, és a tasklist/find/ping hívásai megbízhatatlanná
    # válnának. A gyerekfolyamat így is túléli a kilépésünket - épp ezért nem a
    # folyamat_inditas() indítja, az a programmal együtt állítaná le.
    # A ".\\" kell: biztonsági beállítással a cmd az aktuális mappában nem keres.
    subprocess.Popen(["cmd", "/d", "/c", ".\\frissit.bat"], cwd=FRISSITES_MAPPA,
                     stdin=subprocess.DEVNULL, close_fds=True, env=env,
                     creationflags=subprocess.CREATE_NO_WINDOW)


# A YouTube a szekvenciális GET-et erősen fojtja (~250 kB/s), a Range kéréseket
# viszont teljes sebességgel szolgálja ki. Az ffmpeg nem küld Range kérést
# seekeléskor, hanem végigolvassa a fájlt ("soft-seeking to offset ... by
# draining ..."), ezért egy 3 órás pozícióig órákig tartana eljutnia. Emiatt a
# szakaszt magunk töltjük le: a stream saját indexéből (mp4 -> sidx,
# webm -> Cues) kiszámoljuk a kért időtartomány byte-tartományát, azt darabolt
# Range kérésekkel leszedjük egy sparse fájlba, és abból vág az ffmpeg.
SZAKASZ_FEJLEC_MERET = 1 * 1024 * 1024   # ennyi byte-ból már kiolvasható az index
SZAKASZ_DARAB_MERET = 4 * 1024 * 1024    # egy Range kérés mérete
SZAKASZ_PARHUZAM = 4                     # egyszerre ennyi Range kérés fut
SZAKASZ_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")


class UrlLejartHiba(Exception):
    """A googlevideo URL érvénytelenné vált (403/410) - újat kell kérni."""


class NincsTartomanyHiba(Exception):
    """A szerver figyelmen kívül hagyja a Range kérést (az egész fájlt küldené)."""


def http_tartomany_info(url, kezd=None, veg=None, timeout=60, probalkozas=3):
    """HTTP Range kérés. -> (adat, teljes_fájlméret vagy None).

    `veg` bezárólag értendő, None esetén a fájl végéig. Az aláírt googlevideo
    URL-ek több GB-os letöltés közben érvénytelenné válhatnak - ilyenkor
    UrlLejartHiba jön, hogy a hívó frissíthesse az URL-t. A többi hálózati hiba
    (a félbeszakadt válasz is) átmeneti lehet, azt itt újrapróbáljuk.
    """
    utolso = None
    for kiserlet in range(probalkozas):
        keres = urllib.request.Request(url, headers={"User-Agent": SZAKASZ_UA})
        if kezd is not None:
            keres.add_header("Range", f"bytes={kezd}-{'' if veg is None else veg}")
        try:
            with urllib.request.urlopen(keres, timeout=timeout) as valasz:
                teljes = None
                if valasz.status == 206:
                    m = re.search(r"/(\d+)\s*$",
                                  valasz.headers.get("Content-Range") or "")
                    teljes = int(m.group(1)) if m else None
                    adat = valasz.read()
                elif kezd:
                    raise NincsTartomanyHiba("a szerver nem támogatja a Range kérést")
                else:
                    hossz = valasz.headers.get("Content-Length")
                    teljes = int(hossz) if hossz else None
                    # Range nélküli válaszból is csak a kért rész kell: a teljes
                    # videó beolvasása elfogyasztaná a memóriát.
                    adat = valasz.read() if veg is None else valasz.read(veg + 1)
                return adat, teljes
        except urllib.error.HTTPError as e:
            if e.code in (403, 410):
                raise UrlLejartHiba(f"HTTP {e.code}") from e
            utolso = e
        except (OSError, http.client.HTTPException) as e:
            utolso = e
        if kiserlet < probalkozas - 1:
            time.sleep(2 ** kiserlet)
    raise utolso


def http_tartomany(url, kezd=None, veg=None, timeout=60, probalkozas=3):
    """Mint a http_tartomany_info, de csak az adatot adja vissza."""
    return http_tartomany_info(url, kezd, veg, timeout, probalkozas)[0]


def mp4_sidx_olvasas(fejlec):
    """Fragmentált mp4 `sidx` indexének kiolvasása.

    Visszaad egy egységes indexet: {"tipus", "adat_kezd", "meret",
    "pontok": [(kezdo_ido_mp, byte_offset)]} - vagy None, ha a fájlban nincs
    sidx (pl. webm, vagy nem fragmentált mp4).
    """
    o = 0
    while o + 8 <= len(fejlec):
        (meret,) = struct.unpack(">I", fejlec[o:o + 4])
        tipus = fejlec[o + 4:o + 8]
        fej = 8
        if meret == 1:
            if o + 16 > len(fejlec):
                return None
            (meret,) = struct.unpack(">Q", fejlec[o + 8:o + 16])
            fej = 16
        if meret <= 0:
            return None

        if tipus == b"sidx":
            p = o + fej
            if p + 12 > len(fejlec):
                return None
            verzio = fejlec[p]
            p += 4                                   # verzió + flagek
            _, timescale = struct.unpack(">II", fejlec[p:p + 8])
            p += 8
            if verzio == 0:
                _, elso_offset = struct.unpack(">II", fejlec[p:p + 8])
                p += 8
            else:
                _, elso_offset = struct.unpack(">QQ", fejlec[p:p + 16])
                p += 16
            p += 2                                   # fenntartott
            (darab,) = struct.unpack(">H", fejlec[p:p + 2])
            p += 2
            if not timescale or not darab or p + darab * 12 > len(fejlec):
                return None
            adat_kezd = o + meret + elso_offset
            pontok = []
            poz, ido = adat_kezd, 0
            for _ in range(darab):
                r1, tartam, _r3 = struct.unpack(">III", fejlec[p:p + 12])
                p += 12
                pontok.append((ido / timescale, poz))
                poz += r1 & 0x7FFFFFFF
                ido += tartam
            return {"tipus": "mp4", "adat_kezd": adat_kezd,
                    "meret": poz, "pontok": pontok}

        # A sidx a moov után, az első moof előtt áll: ha idáig eljutottunk, nincs
        if tipus in (b"moof", b"mdat"):
            return None
        o += meret
    return None


# --- WebM / Matroska Cues index (a YouTube 4K/8K VP9 streamjei webm-ek) ---

EBML_SEGMENT = 0x18538067
EBML_INFO = 0x1549A966
EBML_TIMESTAMPSCALE = 0x2AD7B1
EBML_CUES = 0x1C53BB6B
EBML_CUEPOINT = 0xBB
EBML_CUETIME = 0xB3
EBML_CUETRACKPOS = 0xB7
EBML_CUECLUSTERPOS = 0xF1


def _ebml_vint(adat, o, id_mod=False):
    """EBML változó hosszú egész. -> (érték, új offset, ismeretlen_hossz)."""
    if o >= len(adat):
        return None, o, False
    elso = adat[o]
    if elso == 0:
        return None, o, False
    hossz, maszk = 1, 0x80
    while not elso & maszk:
        maszk >>= 1
        hossz += 1
        if hossz > 8:
            return None, o, False
    if o + hossz > len(adat):
        return None, o, False
    if id_mod:                                   # az azonosító a markerrel együtt
        return int.from_bytes(adat[o:o + hossz], "big"), o + hossz, False
    ertek = elso & (maszk - 1)
    ismeretlen = ertek == maszk - 1
    for b in adat[o + 1:o + hossz]:
        ertek = (ertek << 8) | b
        ismeretlen = ismeretlen and b == 0xFF
    return ertek, o + hossz, ismeretlen


def _ebml_elemek(adat, kezd, veg):
    """EBML elemek felsorolása egy szinten: (azonosító, adat_kezd, adat_vég)."""
    o = kezd
    while o < veg:
        azon, o2, _ = _ebml_vint(adat, o, True)
        if azon is None:
            return
        meret, o3, ismeretlen = _ebml_vint(adat, o2)
        if meret is None:
            return
        if ismeretlen:                 # a fájl végéig tart (streamelt Segment)
            yield azon, o3, veg
            return
        vege = o3 + meret
        yield azon, o3, min(vege, veg)
        if vege <= o:                  # védelem a végtelen ciklus ellen
            return
        o = vege


def _ebml_egesz(adat, kezd, veg):
    return int.from_bytes(adat[kezd:veg], "big") if veg > kezd else 0


def webm_cues_olvasas(fejlec):
    """Matroska/WebM `Cues` index kiolvasása, ugyanolyan alakban, mint a sidx.

    A YouTube webm_dash streamjeinél a Cues a fájl elején, az első Cluster
    előtt van, tehát ugyanúgy kiolvasható az első pár tíz kB-ból.
    """
    szegmens = None
    for azon, ek, ev in _ebml_elemek(fejlec, 0, len(fejlec)):
        if azon == EBML_SEGMENT:
            szegmens = (ek, ev)
            break
    if not szegmens:
        return None
    seg_kezd, seg_veg = szegmens

    timescale = 1000000                          # alapértelmezés: 1 ms
    pontok = []
    for azon, ek, ev in _ebml_elemek(fejlec, seg_kezd, seg_veg):
        if azon == EBML_INFO:
            for a2, k2, v2 in _ebml_elemek(fejlec, ek, ev):
                if a2 == EBML_TIMESTAMPSCALE:
                    timescale = _ebml_egesz(fejlec, k2, v2) or timescale
        elif azon == EBML_CUES:
            for a2, k2, v2 in _ebml_elemek(fejlec, ek, ev):
                if a2 != EBML_CUEPOINT:
                    continue
                ido = poz = None
                for a3, k3, v3 in _ebml_elemek(fejlec, k2, v2):
                    if a3 == EBML_CUETIME:
                        ido = _ebml_egesz(fejlec, k3, v3)
                    elif a3 == EBML_CUETRACKPOS and poz is None:
                        for a4, k4, v4 in _ebml_elemek(fejlec, k3, v3):
                            if a4 == EBML_CUECLUSTERPOS:
                                poz = _ebml_egesz(fejlec, k4, v4)
                                break
                if ido is not None and poz is not None:
                    pontok.append((ido * timescale / 1e9, seg_kezd + poz))
    if not pontok:
        return None
    pontok.sort(key=lambda p: p[1])
    return {"tipus": "webm", "adat_kezd": pontok[0][1], "meret": None,
            "pontok": pontok}


def media_index_olvasas(fejlec):
    """A stream időbélyeg -> byte index-e, konténertől függetlenül."""
    return mp4_sidx_olvasas(fejlec) or webm_cues_olvasas(fejlec)


WEBM_ELOLAP_MERET = 6 * 1024 * 1024


def webm_elolap_tartomany(index, byte_kezd):
    """A webm első klaszterének byte-tartománya (vagy None).

    Az mp4 `moov` boxa mindent leír a sávról, a Matroska `Tracks` viszont nem:
    az ffmpeg a fájl elejéről olvasott csomagokból állapítja meg a
    pixelformátumot. A lyukas fájl elején csupa nullát talál
    ("0x00 ... invalid as first byte of an EBML number"), amitől duplikált,
    hiányos streamet hoz létre, és a videósáv kimarad a kimenetből. Ezért az
    első klasztert is letöltjük - pár MB, és ettől a fájl az elejétől
    értelmezhető, a Cues alapján pedig ugyanúgy a kért helyre ugrik.
    """
    adat_kezd = index["adat_kezd"]
    if byte_kezd <= adat_kezd:
        return None                      # a kért szakasz amúgy is az elején van
    veg = None
    for _, offset in index["pontok"]:
        if offset - adat_kezd >= WEBM_ELOLAP_MERET:
            veg = offset                 # egész klaszterhatárig kérünk
            break
    veg = min(veg or adat_kezd + WEBM_ELOLAP_MERET, byte_kezd)
    return (adat_kezd, veg) if veg > adat_kezd else None


def index_byte_tartomany(index, teljes_meret, kezd_mp, veg_mp):
    """Időtartomány -> (byte_kezd, byte_veg).

    A szegmenshatárok kulcsképkockán vannak, ezért a kezdetet lefelé, a véget
    felfelé kerekítjük egész szegmensre - így az ffmpeg pontosan tud vágni.
    """
    pontok = index.get("pontok") or []
    if not pontok:
        return None
    byte_kezd = pontok[0][1]
    for ido, offset in pontok:
        if ido <= kezd_mp:
            byte_kezd = offset
        else:
            break
    byte_veg = index.get("meret") or teljes_meret
    for ido, offset in pontok:
        if ido >= veg_mp:
            byte_veg = offset
            break
    if not byte_veg or byte_veg <= byte_kezd:
        return None
    return byte_kezd, byte_veg


def sparse_fajl_letrehozas(utvonal, meret):
    """Létrehoz egy `meret` méretű sparse fájlt. False, ha nem sikerült.

    Ez nem opcionális optimalizáció: egy 8K videó stream 100 GB is lehet, és
    sparse támogatás nélkül (pl. exFAT pendrive) ennyi nullát írnánk a lemezre.
    Ezért ha a lyukas fájl nem jön össze, inkább jelezzük a hívónak.

    Közvetlenül a Windowst hívjuk, nem az fsutil-t: annak a szöveges válasza a
    rendszer nyelvétől függ.
    """
    with open(utvonal, "wb") as f:
        valasz = wintypes.DWORD()
        sikerult = _kernel32.DeviceIoControl(
            msvcrt.get_osfhandle(f.fileno()), 0x900C4,       # FSCTL_SET_SPARSE
            None, 0, None, 0, ctypes.byref(valasz), None)
    # A fájlrendszer felülbírálhatja a kérést, ezért vissza is olvassuk.
    if not sikerult or not (os.stat(utvonal).st_file_attributes
                            & stat.FILE_ATTRIBUTE_SPARSE_FILE):
        fajlba_naplo(f"a fájl nem tehető lyukassá (hibakód {ctypes.get_last_error()})")
        return False
    with open(utvonal, "r+b") as f:
        f.seek(meret - 1)
        f.write(b"\0")
    return True


# ------------------------------------------------------------- segédfüggvények --


def ido_ertelmezes(szoveg):
    """'1:20:30' / '20:30' / '90' -> másodperc. None ha érvénytelen."""
    szoveg = (szoveg or "").strip().replace(".", ":").replace(",", ":")
    if not szoveg:
        return None
    reszek = szoveg.split(":")
    if len(reszek) > 3:
        return None
    try:
        szamok = [int(r) for r in reszek]
    except ValueError:
        return None
    if any(sz < 0 for sz in szamok):
        return None
    # A perc/másodperc mezők nem lehetnek 59-nél nagyobbak (kivéve a legelsőt)
    if len(szamok) > 1 and any(sz > 59 for sz in szamok[1:]):
        return None
    mp = 0
    for sz in szamok:
        mp = mp * 60 + sz
    return mp


def ido_formazas(mp):
    """Másodperc -> '1:20:30' vagy '20:30'."""
    mp = int(mp)
    perc, s = divmod(mp, 60)
    ora, perc = divmod(perc, 60)
    if ora:
        return f"{ora}:{perc:02d}:{s:02d}"
    return f"{perc}:{s:02d}"


def meret_formazas(byte_szam):
    """Byte -> '18.7 GB' / '243 MB' / '-'."""
    if not byte_szam:
        return "–"
    mb = byte_szam / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    if mb >= 10:
        return f"{mb:.0f} MB"
    return f"{mb:.1f} MB"


# Ugyanazok a hasonmások, amiket a yt-dlp is használ: a "Mi ez?" cím így
# "Mi ez？" lesz a lemezen, nem "Mi ez_".
FAJLNEV_CSERE = str.maketrans('<>:"/\\|?*', "＜＞：＂⧸⧹｜？＊")


def fajlnev_tisztitas(nev, max_hossz=120):
    """Windows-on tiltott karakterek és nevek cseréje."""
    nev = re.sub(r"[\x00-\x1f\s]+", " ", str(nev or "")).translate(FAJLNEV_CSERE)
    nev = nev.strip(" .")[:max_hossz].strip(" .") or "video"
    if re.match(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)", nev):
        nev = "_" + nev
    return nev


_foglalt_utvonalak = set()
_foglalas_zar = threading.Lock()


def utvonal_foglalas(mappa, eleje, vege):
    """Szabad fájlnév a mappában: `eleje+vege`, vagy `eleje (2)+vege`, ...

    A kész fájlt sosem írjuk felül, és egy másik minőség vagy azonos című videó
    sem marad ki "már le van töltve" indokkal. A nevet le is foglaljuk, mert két
    lap ugyanazt a videót egyszerre is töltheti. Az utvonal_felszabaditas()
    adja vissza."""
    with _foglalas_zar:
        for i in range(1, 1000):
            utvonal = os.path.join(mappa, eleje + (f" ({i})" if i > 1 else "") + vege)
            if utvonal.lower() not in _foglalt_utvonalak and not os.path.exists(utvonal):
                _foglalt_utvonalak.add(utvonal.lower())
                return utvonal
    raise OSError("nem találok szabad fájlnevet")


def utvonal_felszabaditas(utvonal):
    with _foglalas_zar:
        _foglalt_utvonalak.discard((utvonal or "").lower())


def url_rendbetetel(url):
    """Elgépelt / séma nélküli linkek megbocsátása."""
    url = (url or "").strip().strip('"').strip("'")
    if url and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        if re.match(r"^(www\.|[\w-]+\.[a-z]{2,})", url):
            url = "https://" + url
    return url


# --------------------------------------------------------- yt-dlp lekérdezés --

YTDLP_TIMEOUT = 120

# Melyik YouTube-klienstől kérjük a formátumokat. VR180-as videónál ugyanaz az
# azonosító (pl. 315) a TV-klienstől egy LAPOS, levágott 2D képet jelent, a
# visionos klienstől a valódi, két szemre szóló SBS képet. Az elsőként
# megadott kliens formátuma marad meg, ezért az elemzésnél a visionos áll elöl:
# csak így derül ki, hogy VR-videóról van szó. A "default" a yt-dlp mindenkori
# alapkészlete, így semmi nem marad ki; ha a visionos egyszer megszűnne, a
# yt-dlp figyelmeztetéssel átlépi.
KLIENS_VR = "visionos,default"
# Minden más letöltéshez az alapkészlet: a formátumok ugyanazok, a visionos
# linkjei viszont időnként az első MB után 403-as hibát adnak.
KLIENS_ALAP = "default"
KLIENS_SIK = "default,-visionos"          # VR-videó lapos (2D) változata


def ytdlp_alap(kliens=KLIENS_ALAP, gyors=False):
    """A minden yt-dlp hívásban közös kapcsolók.

    A `gyors` a teljes fájlok letöltéséhez való: a "dashy" a sima HTTP
    streamet darabokra bontja, így a -N párhuzamosan tudja kérni őket. Egyetlen
    kapcsolat ~6 MB/s-ot ad, négy egyszerre ~36-ot."""
    # Az --encoding nélkül a yt-dlp.exe a Windows kódlapján ír, és ami abban nincs
    # benne (？ ｜ ： vagy egy japán cím), azt szó nélkül kihagyja: a kész fájl
    # neve csonka lenne, és nem találnánk meg. A PYTHONIOENCODING az exére nem hat.
    parancs = [YTDLP_EXE, "--ignore-config", "--encoding", "utf-8"]
    if os.path.isfile(DENO_EXE):
        parancs += ["--js-runtimes", f"deno:{DENO_EXE}"]
    yt = f"youtube:player_client={kliens}" + (";formats=dashy" if gyors else "")
    return parancs + ["--extractor-args", yt]


def formatumok_lekerese(url, extra=None, lap="", kliens=KLIENS_ALAP, indult=None):
    """Lekéri az elérhető formátumokat yt-dlp -j segítségével. -> (info, hiba)

    `extra` további kapcsolókat fűz be - a szakaszletöltő ezzel adja át a
    -S/-f kapcsolókat, hogy visszakapja a feloldott `requested_formats`
    listát a közvetlen stream URL-ekkel. Lejátszási lista linkjénél az első
    videót kérdezi le (a listát a letöltés járja be).
    """
    parancs = (ytdlp_alap(kliens) + ["-j", "--no-playlist", "--playlist-items", "1"]
               + (extra or []) + [url])
    naplo_parancs("yt-dlp lekérdezés", parancs, lap)
    try:
        kod, ki, hiba = futtatas(parancs, YTDLP_TIMEOUT, indult)
    except subprocess.TimeoutExpired:
        return None, f"A yt-dlp nem válaszolt {YTDLP_TIMEOUT} másodpercen belül."
    except OSError as e:
        return None, f"A yt-dlp nem indítható: {e}"
    if hiba.strip():
        fajlba_naplo(f"yt-dlp üzenetei: {hiba.strip()[:3000]}", lap)
    # Egy bejegyzésben több videó is lehet: soronként egy JSON jön.
    for sor in ki.splitlines():
        if sor.startswith("{"):
            try:
                return json.loads(sor), None
            except json.JSONDecodeError as e:
                return None, f"Érvénytelen válasz a yt-dlp-től: {e}"
    if kod == 0:
        return None, "Ezen a linken nem találtam letölthető videót."
    return None, ytdlp_hiba_forditas(hiba)


# (minta, magyar üzenet, végleges-e). A véglegesnél nincs értelme újra
# próbálkozni vagy yt-dlp-t frissíteni. A sorrend számít: a bejelentkezést kérő
# üzenetek közül a pontosabb áll elöl.
YTDLP_HIBAK = (
    (r"not a bot", "A YouTube robotellenőrzést kér. Várj pár percet, és próbáld újra.",
     False),
    (r"confirm your age|age[- ]restricted|inappropriate for some users",
     "Korhatáros videó - bejelentkezés nélkül nem tölthető le.", True),
    (r"private video|video is private", "Ez egy privát videó, nem lehet letölteni.",
     True),
    (r"members[- ]only|join this channel",
     "Ez a videó csak csatornatagoknak érhető el.", True),
    (r"(available|blocked).{0,40} in your country|geo.?restrict",
     "Ez a videó a te országodban nem érhető el.", True),
    (r"\bdrm\b", "DRM-védett tartalom, nem tölthető le.", True),
    (r"premieres in|will begin in|has not (yet )?started",
     "Ez az adás még nem kezdődött el.", True),
    (r"video unavailable|no longer available|has been removed|been terminated",
     "A videó nem elérhető (törölték vagy régiózárt).", True),
    (r"getaddrinfo failed|name resolution|network is unreachable",
     "Nincs internetkapcsolat.", True),
    (r"http error 429|too many requests",
     "A YouTube átmenetileg letiltotta a gépedet (túl sok kérés). Várj pár percet.",
     False),
    (r"live stream recording is not available",
     "Ez az élő adás véget ért, és nincs róla visszanézhető felvétel.", True),
    (r"unable to download webpage.{0,20}http error (404|410)",
     "Ezen a linken nincs semmi (404) - ellenőrizd a címet.", True),
    (r"unsupported url", "Ezt az oldalt a yt-dlp nem ismeri.", True),
    (r"incomplete youtube id",
     "Hiányos a videó azonosítója - ellenőrizd a linket.", True),
    (r"is not a valid url", "Ez nem érvényes link.", True),
    (r"requested format is not available", "A kért formátum már nem elérhető.", False),
    (r"no space left|not enough space", "Elfogyott a hely a lemezen.", True),
    (r"permission denied", "Nem tudok írni a célmappába (vagy a fájl épp meg van "
     "nyitva egy másik programban).", True),
    (r"sign in|log ?in required|login required",
     "Az oldal bejelentkezést kér ehhez a videóhoz.", True),
)
VEGLEGES_HIBAK = {uzenet for _, uzenet, vegleges in YTDLP_HIBAK if vegleges}


def ytdlp_hiba_forditas(stderr):
    """A yt-dlp hibaüzenetéből érthető magyar mondat."""
    szoveg = (stderr or "").strip()
    # Csak a hibasorokban keresünk: a figyelmeztetések szövege félrevezetne.
    hibak = [s.split("ERROR:", 1)[1].strip()
             for s in szoveg.splitlines() if "ERROR:" in s]
    vizsgalt = "\n".join(hibak) or szoveg
    egyszeru = vizsgalt.replace("’", "'")
    for minta, uzenet, _ in YTDLP_HIBAK:
        if re.search(minta, egyszeru, re.I):
            return uzenet
    sorok = vizsgalt.splitlines()
    return sorok[-1] if sorok else "Ismeretlen hiba."


# ------------------------------------------------------ formátum-elemzés --

# A YouTube minőségi szintje NEM azonos a pixelmagassággal: egy 21:9-es
# ultrawide videónál a 3440x1440 az, amit a YouTube 2160p-nek (4K) hív.
# Ezért a `format_note` mezőt tekintjük mérvadónak, és csak utána a magasságot.
SZINT_NEVEK = {
    4320: "8K", 2880: "5K", 2160: "4K", 1440: "2K",
    1080: "Full HD", 720: "HD",
}


SZABVANYOS_SZINTEK = (144, 240, 360, 480, 720, 1080, 1440, 2160, 2880, 4320)


def _szintre_illesztes(becsles):
    """A becsült szintet a legközelebbi szabványos lépcsőre húzza, ha közel van.

    Egy 3440x1440-es ultrawide 16:9-re vetítve 1935 - ez valójában a 2160p
    lépcső, és a felhasználónak "4K"-ként kell látnia, nem "1935p"-ként.
    """
    if not becsles:
        return 0
    legkozelebbi = min(SZABVANYOS_SZINTEK, key=lambda sz: abs(sz - becsles))
    if abs(legkozelebbi - becsles) <= legkozelebbi * 0.15:
        return legkozelebbi
    return int(becsles)


def minoseg_szint(f):
    """A formátum YouTube szerinti minőségi szintje (pl. 2160).

    A `format_note` a mérvadó: a YouTube egy 21:9-es 3440x1440-es videót
    2160p-nek (4K) hív, hiába 1440 a pixelmagassága. A VR-változatok jelölése
    "2160s" (gömbvetület), nem "2160p"."""
    m = re.search(r"\b(\d{3,4})[ps](?:\d{2,3})?\b", str(f.get("format_note") or ""))
    if m:
        return int(m.group(1))
    magassag = f.get("height") or 0
    szelesseg = f.get("width") or 0
    if not szelesseg or not magassag:
        return magassag
    if magassag > szelesseg:                     # álló videó (pl. Shorts)
        return _szintre_illesztes(szelesseg)
    if szelesseg / magassag > 1.9:               # ultrawide
        return _szintre_illesztes(szelesseg * 9 / 16)
    return magassag


def protokoll_rangsor(f):
    """https/DASH > HLS. A YouTube HLS változata ugyanaz a stream, de a
    bitrátája hamisan magas, nincs benne byte-index, és lassabban is jön."""
    proto = str(f.get("protocol") or "")
    if proto.startswith("http") and "m3u8" not in proto:
        return 2
    if "m3u8" in proto:
        return 0
    return 1


def valodi_video_formatum(f):
    """Igazi, letölthető videósáv-e? (a storyboard képsorozatokat, a DRM-es és
    a YouTube-nál sérült változatokat ki kell szűrni)"""
    if (f.get("ext") or "") == "mhtml" or "mhtml" in str(f.get("protocol") or ""):
        return False
    note = str(f.get("format_note") or "")
    if note.lower() == "storyboard" or "DAMAGED" in note:
        return False
    if f.get("has_drm") is True or f.get("vcodec") in ("none", "images"):
        return False
    return bool(f.get("height"))


def vetulet(f):
    """A YouTube gömbvetületi jelölése: "mesh", "equi..." vagy üres (sík kép)."""
    m = re.search(r"(?:^|, )(mesh|equi\w*)(?:,|$)", str(f.get("format_note") or ""))
    return m.group(1) if m else ""


def ai_felskalazott(f):
    """A YouTube utólag, AI-val nagyított változata ("-sr"). Ez nem valódi
    részletesség, ezért sosem lehet az ajánlott legjobb minőség."""
    return (str(f.get("format_id") or "").endswith("-sr")
            or "AI-upscaled" in str(f.get("format_note") or ""))


def premium_formatum(f):
    """Az emelt bitrátájú "Premium" változat. Ez csak HLS-ként létezik, mégis
    valóban jobb, ezért rá a "HLS a másolat" szabály nem áll."""
    return "premium" in str(f.get("format_note") or "").lower()


def valodi_hang_formatum(f):
    if (f.get("ext") or "") == "mhtml" or f.get("has_drm") is True:
        return False
    return (f.get("acodec") or "none") != "none"


def kodek_nev(kod):
    """'vp09.00.51.08' -> 'VP9', 'avc1.640028' -> 'H.264'."""
    kod = (kod or "").split(".")[0].lower()
    return {"vp09": "VP9", "vp9": "VP9", "av01": "AV1", "avc1": "H.264",
            "avc3": "H.264", "hev1": "H.265", "hvc1": "H.265",
            "mp4a": "AAC", "opus": "Opus", "vorbis": "Vorbis",
            "ec-3": "E-AC3", "ac-3": "AC3"}.get(kod, kod.upper() or "?")


# Azonos bitrátán a korszerűbb kodek jobban szól: a YouTube 130 kbps-os Opusa
# 20 kHz-ig ép, a 130 kbps-os AAC 16 kHz felett vág. A szorzók ezt fejezik ki,
# így viszont egy 256 kbps-os (Premium) AAC továbbra is nyer a 130-as Opus ellen.
HANGKODEK_SULY = {"Opus": 1.5, "Vorbis": 1.1, "AAC": 1.0, "E-AC3": 0.9, "AC3": 0.7}
VESZTESEGMENTES_HANG = ("FLAC", "ALAC", "WAV", "PCM")


def _nyelvi_rang(f):
    ertek = f.get("language_preference")
    return -1 if ertek is None else ertek


def legjobb_hang(formats, mp4_baratsagos=True, nyelv=None):
    """A legjobb hangsáv kiválasztása.

    - az EREDETI nyelv az első: a YouTube gépi szinkronjai is hangsávként
      jönnek, és puszta bitráta alapján egy angol videóhoz marathi hang járt
    - a külön hangsáv jobb, mint a kombinált (Twitch/egyéb oldalak miatt kell)
    - a DRC (dinamikatömörített) változat rosszabb, csak végszükségben
    - a térhatású (ambisonic) sáv sima lejátszóban hibásan szól
    - mp4 kimenethez az AAC a biztonságos (az Opus mp4-ben döcög)

    A `nyelv` a felhasználó által kért szinkron kódja; None = eredeti.
    """
    jeloltek = [f for f in formats if valodi_hang_formatum(f)]
    if not jeloltek:
        return None

    def kulcs(f):
        note = str(f.get("format_note") or "")
        kodek = kodek_nev(f.get("acodec"))
        abr = f.get("abr") or f.get("tbr") or 0
        vesztesegmentes = kodek.startswith(VESZTESEGMENTES_HANG)
        return (bool(nyelv) and f.get("language") == nyelv,
                _nyelvi_rang(f),
                (f.get("vcodec") or "none") == "none",
                "DAMAGED" not in note,
                "ambisonic" not in note.lower(),
                protokoll_rangsor(f),
                "drc" not in str(f.get("format_id") or "").lower(),
                kodek in ("AAC", "AC3", "E-AC3") if mp4_baratsagos else True,
                vesztesegmentes,
                abr * HANGKODEK_SULY.get(kodek, 1.0))

    return max(jeloltek, key=kulcs)


def hang_nyelvek(formats):
    """A választható hangnyelvek: [(kód, név, eredeti-e)], elöl az eredeti,
    utána a magyar. Üres, ha nincs miből választani."""
    nyelvek = {}
    for f in formats:
        kod = f.get("language")
        if (not kod or not valodi_hang_formatum(f)
                or (f.get("vcodec") or "none") != "none"):
            continue
        # "English (US) original (default), medium, ..." -> "English (US)"
        nev = str(f.get("format_note") or "").split(",")[0]
        nev = re.sub(r"\s*(original|\((default|original)\))", "", nev).strip()
        if not nev or nev.lower() in ("low", "medium", "high", "ultralow", "default"):
            nev = kod
        rang = _nyelvi_rang(f)
        if kod not in nyelvek or rang > nyelvek[kod][1]:
            nyelvek[kod] = (nev, rang)
    if len(nyelvek) < 2:
        return []
    legjobb = max(rang for _, rang in nyelvek.values())
    lista = [(kod, nev, rang == legjobb and rang > 0)
             for kod, (nev, rang) in nyelvek.items()]
    lista.sort(key=lambda n: (not n[2], not n[0].startswith("hu"), n[1]))
    return lista


def _hdr_formatum(f):
    return str(f.get("dynamic_range") or "SDR").upper() not in ("SDR", "")


def _valaszthato_videok(info, csak_vr):
    """A letölthető videósávok, a felesleges másolatok nélkül."""
    videok = [f for f in info.get("formats") or [] if valodi_video_formatum(f)]
    if csak_vr is not None:
        videok = [f for f in videok if bool(vetulet(f)) == csak_vr]
    # A YouTube minden streamet kétszer sorol fel: https (DASH) és HLS
    # változatban. Az utóbbi ugyanaz a kép hamisan magas bitrátával, lassabban
    # és byte-index nélkül - ezért csak akkor marad, ha azt a szintet https-en
    # nem adják (vagy ha Premium).
    https_szintek = {minoseg_szint(f) for f in videok if protokoll_rangsor(f) == 2}
    if https_szintek:
        videok = [f for f in videok
                  if protokoll_rangsor(f) == 2 or premium_formatum(f)
                  or minoseg_szint(f) > max(https_szintek)]
    return videok


def formatum_csoportositas(info, minden=False, csak_vr=None):
    """A formátumlistából a választható minőségek, növekvő sorrendben (az
    utolsó a legjobb).

    Alapból minőségi szintenként és dinamikatartományonként (HDR / SDR) egy sor:
    a legnagyobb bitrátájú. A `minden` minden kodeket külön sorban ad. A
    `csak_vr` True esetén csak a gömbvetületű (VR), False esetén csak a sík
    sávokat veszi figyelembe.
    """
    formats = info.get("formats") or []

    # 1. lépés: változatonként egy győztes. Itt esik ki a https/HLS pár egyik
    # fele, és az azonos kodek kisebb fps-ű vagy hangot is tartalmazó változata
    # (annak rosszabb a hangja).
    valtozatok = {}
    for f in _valaszthato_videok(info, csak_vr):
        szint = minoseg_szint(f)
        if not szint:
            continue
        kulcs = (ai_felskalazott(f), szint, _hdr_formatum(f),
                 kodek_nev(f.get("vcodec")), premium_formatum(f))
        rang = (protokoll_rangsor(f), (f.get("acodec") or "none") == "none",
                (f.get("width") or 0) * (f.get("height") or 0),
                f.get("fps") or 0, f.get("tbr") or f.get("vbr") or 0)
        if kulcs not in valtozatok or rang > valtozatok[kulcs][0]:
            valtozatok[kulcs] = (rang, f)

    # 2. lépés: rendezés, és ha nem kell minden, szintenként a legjobb.
    def sorrend(tetel):
        (ai, szint, hdr, _, premium), (_, f) = tetel
        return (not ai, szint, hdr, f.get("fps") or 0, premium,
                f.get("tbr") or f.get("vbr") or 0)

    rendezett = sorted(valtozatok.items(), key=sorrend)
    if not minden:
        legjobbak = {}
        for kulcs, ertek in rendezett:           # a későbbi (jobb) felülírja
            legjobbak[kulcs[:3]] = (kulcs, ertek)
        rendezett = sorted(legjobbak.values(), key=sorrend)
    return [_formatum_sor(f, formats) for _, (_, f) in rendezett]


def _formatum_sor(f, formats):
    """Egy videósáv a táblázatnak és a letöltésnek."""
    szint = minoseg_szint(f)
    magassag = f.get("height") or szint
    szelesseg = f.get("width")
    fps = f.get("fps")
    if isinstance(fps, float):
        fps = int(fps) if fps == int(fps) else round(fps, 2)
    kodek = kodek_nev(f.get("vcodec"))
    sajat_hang = (f.get("acodec") or "none") != "none"
    hang = f if sajat_hang else legjobb_hang(formats, mp4_baratsagos=False)
    hdr = _hdr_formatum(f)
    meret = f.get("filesize") or f.get("filesize_approx")
    bitrata = f.get("tbr") or f.get("vbr") or 0

    # A fájlnévbe is ez kerül: "2160p60 HDR"
    jel = f"{szint}p" + (f"{round(fps)}" if fps and fps > 30 else "")
    if hdr:
        jel += " HDR"
    if premium_formatum(f):
        jel += " Premium"
    if ai_felskalazott(f):
        jel += " AI"
    cimke = SZINT_NEVEK.get(szint)
    nev = f"{cimke} · {jel}" if cimke else jel
    if ai_felskalazott(f):
        nev += "-felskálázott"

    return {
        "szint": szint,
        "nev": nev,
        "jel": jel,
        "felbontas": f"{szelesseg}×{magassag}" if szelesseg else f"{magassag}p",
        "fps": str(fps) if fps else "–",
        "kodek": kodek,
        "vcodec": f.get("vcodec"),
        "bitrata": bitrata,
        "bitrata_szoveg": f"{bitrata / 1000:.1f} Mbps" if bitrata else "–",
        "meret": meret,
        "meret_szoveg": meret_formazas(meret),
        "format_id": f.get("format_id"),
        "height": magassag,
        "width": szelesseg,
        "ext": f.get("ext"),              # a forrás konténere (webm / mp4)
        "https": protokoll_rangsor(f) == 2,
        "hdr": hdr,
        "ai": ai_felskalazott(f),
        "vetulet": vetulet(f),
        "sajat_hang": sajat_hang,
        "hang_leiras": hang_leiras(hang),
        "leiras": (f"{nev} · {szelesseg or '?'}×{magassag} · {kodek}"
                   + (f" · {fps} fps" if fps else "")
                   + (f" · {bitrata / 1000:.1f} Mbps" if bitrata else "")
                   + f" · {meret_formazas(meret)}"),
    }


# ----------------------------------------------------------- VR-videók --

EBML_TRACKS = 0x1654AE6B
EBML_TRACKENTRY = 0xAE
EBML_VIDEO = 0xE0
EBML_STEREOMODE = 0x53B8


def sztereo_elrendezes(fejlec):
    """A videó fejlécében jelölt 3D-elrendezés: "sbs", "tb" vagy "mono".

    Az mp4 az `st3d` dobozban, a webm a StereoMode elemben tárolja."""
    i = fejlec.find(b"st3d")
    if i > 0 and i + 9 <= len(fejlec):
        return {1: "tb", 2: "sbs"}.get(fejlec[i + 8], "mono")

    def gyerekek(tartomanyok, keresett):
        for kezd, veg in tartomanyok:
            for azon, ek, ev in _ebml_elemek(fejlec, kezd, veg):
                if azon == keresett:
                    yield ek, ev

    szint = [(0, len(fejlec))]
    for azon in (EBML_SEGMENT, EBML_TRACKS, EBML_TRACKENTRY, EBML_VIDEO,
                 EBML_STEREOMODE):
        szint = list(gyerekek(szint, azon))
    if szint:
        return {1: "sbs", 11: "sbs", 2: "tb", 3: "tb"}.get(
            _ebml_egesz(fejlec, *szint[0]), "mono")
    return "mono"


def vr_adatok(info):
    """A videó VR-jellemzői, vagy None, ha sík.

    -> {"nev": kijelzett név, "utotag": fájlnév-végződés}. A VR-lejátszók a
    fájlnévből ismerik fel a vetületet, ezért fontos a pontos végződés. A
    YouTube a két szemre szóló 180 fokos videót SBS-ben, a 360 fokosat EAC
    kockavetületben adja; az utóbbit az "_EAC360" jelöli."""
    videok = [f for f in _valaszthato_videok(info, True) if f.get("url")]
    if not videok:
        return None
    minta = min(videok, key=lambda f: (protokoll_rangsor(f) != 2, f.get("height") or 0))
    try:
        fejlec, _ = http_tartomany_info(minta["url"], 0, 128 * 1024 - 1, 20)
        elrendezes = sztereo_elrendezes(fejlec)
    except Exception as e:
        # A VR180 a leggyakoribb, a "180" pedig a legtöbb címben is ott van.
        fajlba_naplo(f"VR-fejléc nem olvasható: {e}")
        elrendezes = "sbs" if "180" in str(info.get("title") or "") else "mono"
    kocka = "EAC" if vetulet(minta) == "mesh" else ""
    if elrendezes == "sbs":
        return {"nev": "VR180 3D", "utotag": "_180_3D_SBS"}
    if elrendezes == "tb":
        return {"nev": "360° 3D", "utotag": f"_{kocka}360_TB"}
    return {"nev": "360°", "utotag": f"_{kocka}360"}


def hang_leiras(f):
    if not f:
        return "–"
    abr = f.get("abr") or 0
    if not abr and (f.get("vcodec") or "none") == "none":
        abr = f.get("tbr") or 0       # képpel közös sávnál ez a kép bitrátája volna
    csatorna = f.get("audio_channels") or 2
    return (kodek_nev(f.get("acodec")) + (f" {abr:.0f} kbps" if abr else "")
            + (" 5.1" if csatorna == 6 else ""))


# Az MP3 kimenet választható bitrátái. A 320 kbps az MP3 szabvány maximuma.
# A valódi korlát viszont a forrás (a YouTube Opusban ~130 kbps-t ad): efölött a
# nagyobb bitráta már csak a fájlt hizlalja, minőséget nem ad hozzá - ezért
# szerepel a forrás is a listában, hogy a választás tájékozott legyen.
MP3_FOKOZATOK = (
    (128, "128 kbps", "128K", "CBR"),
    (192, "192 kbps", "192K", "CBR"),
    (245, "V0 · ~245 kbps", "0", "VBR"),
    (256, "256 kbps", "256K", "CBR"),
    (320, "320 kbps · maximum", "320K", "CBR"),
)


def mp3_valasztekok(info, nyelv=None):
    """A Zene mód választéka, növekvő sorrendben (a legjobb az utolsó).

    Az MP3 forrása mindig a legjobb elérhető hangsáv - rosszabbat választani
    semmilyen célt nem szolgálna -, itt csak a kimenet bitrátája választható.
    A lista végén az eredeti sávok állnak: azokat nem kódoljuk újra, ezért
    ennél jobb hang nem létezik, viszont nem minden régi eszköz játssza le.
    """
    formats = info.get("formats") or []
    forras = legjobb_hang(formats, mp4_baratsagos=False, nyelv=nyelv)
    forras_szoveg = hang_leiras(forras)
    hossz = info.get("duration") or 0
    eredmeny = []
    for kbps, nev, minoseg, tipus in MP3_FOKOZATOK:
        meret = int(kbps * 1000 / 8 * hossz) if hossz else None
        eredmeny.append({
            "nev": f"MP3 {nev}",
            "tipus": tipus,
            "minoseg": minoseg,          # yt-dlp --audio-quality / ffmpeg érték
            "ext": "mp3",
            "hang_id": (forras or {}).get("format_id"),
            "forras": forras_szoveg,
            "meret": meret,
            "leiras": f"MP3 {nev} ({tipus}) · forrás: {forras_szoveg}",
        })
    aac = legjobb_hang(formats, mp4_baratsagos=True, nyelv=nyelv)
    for sav in (aac, forras):
        ext = {"AAC": "m4a", "Opus": "opus"}.get(kodek_nev((sav or {}).get("acodec")))
        if not ext or any(e["ext"] == ext for e in eredmeny):
            continue
        eredmeny.append({
            "nev": f"Eredeti {kodek_nev(sav.get('acodec'))} (.{ext})",
            "tipus": "érintetlen",
            "minoseg": None,             # nincs újrakódolás
            "ext": ext,
            "hang_id": sav.get("format_id"),
            "forras": hang_leiras(sav),
            "meret": sav.get("filesize") or sav.get("filesize_approx"),
            "leiras": f"Eredeti hangsáv, újrakódolás nélkül · {hang_leiras(sav)}",
        })
    return eredmeny


# ------------------------------------------------------ haladás-értelmezés --

# [download]  42.3% of ~  43.14GiB at    5.43MiB/s ETA 03:21


# A yt-dlp ezzel a sablonnal géppel olvasható sorokat ír. Az emberi formátum
# elemzése törékeny volt (becsült méret, "Unknown B/s", töredékszámok).
HALADAS_JEL = "YTL|"
KESZ_JEL = "YTLKESZ|"
HALADAS_SABLON = ("download:" + HALADAS_JEL + "%(info.format_id)s|"
                  "%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
                  "%(progress.total_bytes_estimate)s|%(progress.speed)s|"
                  "%(progress.eta)s")


def haladas_ertelmezes(sor):
    """yt-dlp haladás-sor -> (format_id, kész, teljes, sebesség, hátralévő)
    vagy None. Az ismeretlen szám 0."""
    if not sor.startswith(HALADAS_JEL):
        return None
    mezok = sor[len(HALADAS_JEL):].split("|")
    if len(mezok) != 6:
        return None

    def szam(szoveg):
        try:
            return max(float(szoveg), 0.0)
        except ValueError:
            return 0.0                            # "NA"
    kesz, teljes, becsult, sebesseg, hatra = map(szam, mezok[1:])
    return mezok[0], kesz, teljes or becsult, sebesseg, hatra


# =============================================================== FELÜLET ====

SZIN = {
    "hatter":   "#0d0d10",
    "panel":    "#17171c",
    "panel2":   "#24242b",
    "mezo":     "#1b1b21",
    "keret":    "#292931",
    "keret2":   "#3b3b46",
    "szoveg":   "#f4f4f6",
    "halvany":  "#a8a8b4",
    "halvany2": "#7c7c89",
    "kiemel":   "#3478f6",
    "kiemel2":  "#4d8bff",
    "kijelolt": "#1e3461",
    "siker":    "#34d399",
    "figyelem": "#fbbf24",
    "hiba":     "#f87171",
    "lila":     "#b794f6",
}

# Az Inter a programmal együtt jön (betutipus mappa). Ha hiányzik, a Windows
# saját betűje marad.
BETU = "Segoe UI"
BETU_VASTAG = "Segoe UI Semibold"
IKON_BETU = "Segoe MDL2 Assets"          # a Windows 10/11 saját vonalas ikonjai

IKON = {
    "zene": "\uE8D6", "video": "\uE714", "vr": "\uF119", "film": "\uE8B2",
    "letoltes": "\uE896", "mappa": "\uED25", "beillesztes": "\uE77F",
    "kereses": "\uE721", "bezar": "\uE711", "plusz": "\uE710", "pipa": "\uE73E",
    "figyelem": "\uE7BA", "hiba": "\uE783", "info": "\uE946", "olló": "\uE8C6",
    "ujra": "\uE72C", "lista": "\uE8FD", "nyil": "\uE70D", "link": "\uE71B",
    "naplo": "\uE8A5", "torles": "\uE74D", "stop": "\uE71A",
}


def betuk_betoltese():
    """A mellékelt Inter betűk betöltése, csak ennek a folyamatnak: semmi nem
    kerül a Windows betűkészletei közé. Az első ablak előtt kell hívni."""
    global BETU, BETU_VASTAG
    mappa = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(
        os.path.abspath(__file__))), "betutipus")
    fajlok = [os.path.join(mappa, f)
              for f in ("Inter-Regular.ttf", "Inter-SemiBold.ttf")]
    gdi = ctypes.windll.gdi32
    # 0x10 = FR_PRIVATE
    if all(os.path.isfile(f) and gdi.AddFontResourceExW(f, 0x10, 0) for f in fajlok):
        BETU, BETU_VASTAG = "Inter", "Inter SemiBold"
    else:
        fajlba_naplo("az Inter betűtípus nem tölthető be, marad a Segoe UI")


# ----------------------------------------------------- rajzolt képelemek --
#
# A Tk-ban nincs lekerekített sarok, árnyalt él vagy színezhető ikon. Ezeket kis,
# élsimított PNG képekként állítjuk elő; a ttk a képeket szétnyújtja a méretre
# (csak a közepüket, a sarkok épek maradnak).

_kepek = {}


def _rgb(szin):
    return tuple(int(szin[i:i + 2], 16) for i in (1, 3, 5))


def _png_kep(szeles, magas, sorok):
    """RGBA sorokból PhotoImage."""
    def darab(tipus, adat):
        return (struct.pack(">I", len(adat)) + tipus + adat
                + struct.pack(">I", zlib.crc32(tipus + adat)))
    nyers = b"".join(b"\0" + bytes(sor) for sor in sorok)
    png = (b"\x89PNG\r\n\x1a\n"
           + darab(b"IHDR", struct.pack(">IIBBBBB", szeles, magas, 8, 6, 0, 0, 0))
           + darab(b"IDAT", zlib.compress(nyers)) + darab(b"IEND", b""))
    return tk.PhotoImage(data=base64.b64encode(png))


def rajz(szeles, magas, *alakzatok, nyujt=(1, 1)):
    """Élsimított kép lekerekített téglalapokból, egymásra festve.

    Egy alakzat: (x0, y0, x1, y1, sugár, szín). A kör is ilyen. A `nyujt` a
    középső képpontoszlopot és -sort ennyiszer ismétli meg."""
    kulcs = (szeles, magas, alakzatok, nyujt)
    if kulcs in _kepek:
        return _kepek[kulcs]
    sorok = []
    for y in range(magas):
        sor = bytearray()
        for x in range(szeles):
            r = g = b = a = 0.0
            for x0, y0, x1, y1, sugar, szin in alakzatok:
                sugar = min(sugar, (x1 - x0) / 2, (y1 - y0) / 2)
                dx = abs(x + 0.5 - (x0 + x1) / 2) - (x1 - x0) / 2 + sugar
                dy = abs(y + 0.5 - (y0 + y1) / 2) - (y1 - y0) / 2 + sugar
                tav = ((max(dx, 0) ** 2 + max(dy, 0) ** 2) ** 0.5
                       + min(max(dx, dy), 0) - sugar)
                fed = max(0.0, min(1.0, 0.5 - tav))
                if fed:
                    uj = fed + a * (1 - fed)
                    r, g, b = ((c * fed + regi * a * (1 - fed)) / uj
                               for c, regi in zip(_rgb(szin), (r, g, b)))
                    a = uj
            sor += bytes((round(r), round(g), round(b), round(a * 255)))
        k = szeles // 2 * 4
        sor[k:k + 4] = sor[k:k + 4] * nyujt[0]
        sorok += [sor] * (nyujt[1] if y == magas // 2 else 1)
    _kepek[kulcs] = _png_kep(szeles + nyujt[0] - 1, magas + nyujt[1] - 1, sorok)
    return _kepek[kulcs]


def kerek(sugar, kitoltes, keret=None, nyujt=(200, 60)):
    """Nyújtható lekerekített doboz képe, 1 képpontos kerettel.

    A közepe azért nagy, mert a ttk azt csempézi végig a felületen: 1-2
    képpontos csempékkel egy ablak kirajzolása fél percig tartana."""
    r = px(sugar)
    n = 2 * r + 2
    if not keret or keret == kitoltes:
        return rajz(n, n, (0, 0, n, n, r, kitoltes), nyujt=nyujt)
    v = max(1, px(1))
    return rajz(n, n, (0, 0, n, n, r, keret), (v, v, n - v, n - v, r - v, kitoltes),
                nyujt=nyujt)


class _GlyphMetrics(ctypes.Structure):
    _fields_ = [("szeles", wintypes.UINT), ("magas", wintypes.UINT),
                ("eredet", wintypes.POINT), ("lepes_x", ctypes.c_short),
                ("lepes_y", ctypes.c_short)]


def ikon_kep(nev, meret, szin):
    """Egy Windows-ikon képként, tetszőleges színben. None, ha nincs meg a
    betűkészlet - a gomb ilyenkor ikon nélkül is érthető."""
    kulcs = (nev, meret, szin)
    if kulcs in _kepek:
        return _kepek[kulcs]
    gdi = ctypes.WinDLL("gdi32")
    for fv in (gdi.CreateCompatibleDC, gdi.CreateFontW, gdi.SelectObject):
        fv.restype = ctypes.c_void_p
    gdi.GetGlyphOutlineW.restype = wintypes.DWORD
    n = px(meret)
    dc = ctypes.c_void_p(gdi.CreateCompatibleDC(None))
    betu = ctypes.c_void_p(gdi.CreateFontW(-n, 0, 0, 0, 400, 0, 0, 0, 1, 0, 0, 4, 0,
                                           IKON_BETU))
    regi = ctypes.c_void_p(gdi.SelectObject(dc, betu))
    try:
        tenyleges = ctypes.create_unicode_buffer(64)
        gdi.GetTextFaceW(dc, 64, tenyleges)
        gm = _GlyphMetrics()
        egyseg = (ctypes.c_short * 8)(0, 1, 0, 0, 0, 0, 0, 1)    # egységmátrix (MAT2)
        kod = wintypes.UINT(ord(IKON[nev]))
        # 6 = GGO_GRAY8_BITMAP: 0-64 közötti fedettség képpontonként
        hossz = gdi.GetGlyphOutlineW(dc, kod, 6, ctypes.byref(gm), 0, None,
                                     ctypes.byref(egyseg))
        if tenyleges.value != IKON_BETU or hossz in (0, 0xFFFFFFFF):
            _kepek[kulcs] = None
            return None
        puffer = ctypes.create_string_buffer(hossz)
        gdi.GetGlyphOutlineW(dc, kod, 6, ctypes.byref(gm), hossz, puffer,
                             ctypes.byref(egyseg))
    finally:
        gdi.SelectObject(dc, regi)
        gdi.DeleteObject(betu)
        gdi.DeleteDC(dc)
    lepes = (gm.szeles + 3) // 4 * 4
    bal, fent = (n - gm.szeles) // 2, (n - gm.magas) // 2
    szinek, adat = bytes(_rgb(szin)), puffer.raw
    sorok = []
    for y in range(n):
        sor = bytearray()
        for x in range(n):
            gx, gy = x - bal, y - fent
            fed = (adat[gy * lepes + gx]
                   if 0 <= gx < gm.szeles and 0 <= gy < gm.magas else 0)
            sor += szinek + bytes((min(255, fed * 4),))
        sorok.append(sor)
    _kepek[kulcs] = _png_kep(n, n, sorok)
    return _kepek[kulcs]


def sotet_cimsor(ablak):
    """Sötét címsor a sötét ablakhoz (Windows 10 2004-től)."""
    try:
        ablak.update_idletasks()
        leiro = ctypes.windll.user32.GetParent(ablak.winfo_id())
        be = ctypes.c_int(1)
        for jellemzo in (20, 19):            # a régebbi Windows 10 a 19-est ismeri
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    leiro, jellemzo, ctypes.byref(be), 4) == 0:
                break
    except (AttributeError, OSError, tk.TclError) as e:
        fajlba_naplo(f"sötét címsor nem állítható: {e}")


def hatterszin(widget):
    """A legközelebbi sima tk-ős háttérszíne: a lekerekített elemek sarkain ez
    látszik ki."""
    while widget is not None:
        try:
            return str(widget["bg"])
        except tk.TclError:
            widget = widget.master
    return SZIN["hatter"]


def hatteres_stilus(alap, hatter):
    """A stílusnak a megadott háttéren használható változata."""
    nev = f"h{hatter[1:]}.{alap}"
    ttk.Style().configure(nev, background=hatter)
    return nev


# ------------------------------------------------- választék és konténer --


def fajl_adatok(info):
    """A kész fájlba írt adatok (cím, előadó, dátum...). Ugyanazok, amiket a
    teljes letöltésnél a yt-dlp ír, hogy a részlet és a felvétel is teljes legyen."""
    datum = str(info.get("release_date") or info.get("upload_date") or "")
    if re.fullmatch(r"\d{8}", datum):
        # Elválasztók nélkül a Windows 37009-es évet mutatna.
        datum = f"{datum[:4]}-{datum[4:6]}-{datum[6:]}"
    mufaj = info.get("genre") or next(iter(info.get("categories") or []), None)
    adatok = {
        "title": info.get("track") or info.get("title"),
        "artist": info.get("artist") or info.get("creator") or info.get("uploader"),
        "album": info.get("album"),
        "date": datum,
        "genre": mufaj,
        "comment": info.get("webpage_url"),
        "description": info.get("description"),
    }
    return {kulcs: str(ertek) for kulcs, ertek in adatok.items() if ertek}


def ffmetadata(info, kezd=0, veg=None, boritokep=None):
    """Az adatok és a [kezd, veg] közé eső fejezetek az ffmpeg saját szöveges
    formátumában. Fájlból megy, mert a leírás (és az .opus borítóképe) hosszabb
    lehet, mint egy parancssor."""
    def biztos(ertek):
        return re.sub(r"([=;#\\\n])", r"\\\1", ertek.replace("\r", "").replace("\0", ""))

    sorok = [";FFMETADATA1"]
    adatok = fajl_adatok(info)
    if boritokep:
        # Az ogg a borítót nem külön sávként, hanem szöveges mezőként tárolja,
        # a FLAC képblokkjának formájában.
        with open(boritokep, "rb") as f:
            kep = f.read()
        mime = b"image/jpeg"
        blokk = (struct.pack(">II", 3, len(mime)) + mime
                 + struct.pack(">IIIIII", 0, 0, 0, 0, 0, len(kep)) + kep)
        adatok["METADATA_BLOCK_PICTURE"] = base64.b64encode(blokk).decode("ascii")
    sorok += [f"{kulcs}={biztos(ertek)}" for kulcs, ertek in adatok.items()]
    for fejezet in info.get("chapters") or []:
        eleje = max(float(fejezet.get("start_time") or 0), kezd) - kezd
        vege = float(fejezet.get("end_time") or 0)
        vege = (min(vege, veg) if veg else vege) - kezd
        if vege - eleje >= 0.5:
            sorok += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={eleje * 1000:.0f}",
                      f"END={vege * 1000:.0f}",
                      f"title={biztos(str(fejezet.get('title') or ''))}"]
    return "\n".join(sorok) + "\n"


# Ezeket az MP4 szabványosan, érintetlenül tárolja; minden más MKV-ba kerül.
MP4_KEP = ("H.264", "H.265", "AV1", "VP9")
MP4_HANG = ("AAC", "Opus", "MP3", "AC3", "E-AC3", "FLAC")


def konteneres_es_hang(valasztott, kert="auto", nyelv=None):
    """A kimeneti konténer és a hozzá tartozó hangsáv. -> (konténer, hang)

    Az "auto" a lehető legjobb képet ÉS hangot tartja meg érintetlenül, MP4-ben:
    a Windows csak ebből olvas indexképet és tulajdonságokat (felbontás, bitráta,
    hang), és csak ezzel lehet pontos kezdetű részletet vágni. MKV akkor lesz, ha
    valamelyik kodek nem való MP4-be (régi videók VP8/Vorbis sávja).
    A kifejezetten kért "mp4" AAC hangot kap, mert az Opust a régi TV-k és
    lejátszók nem ismerik. A videósávot egyik ág sem kódolja újra.
    A hang None, ha a videósávnak saját hangja van (vagy nincs hang)."""
    kep_jo = valasztott.get("kodek") in MP4_KEP
    if valasztott.get("sajat_hang"):
        gyari = "mp4" if kep_jo or valasztott.get("ext") != "webm" else "mkv"
        return (gyari if kert == "auto" else kert), None
    hang = legjobb_hang(valasztott.get("formats") or [],
                        mp4_baratsagos=kert == "mp4", nyelv=nyelv)
    if hang and (hang.get("vcodec") or "none") != "none":
        hang = None
    if kert != "auto":
        return kert, hang
    hang_jo = not hang or kodek_nev(hang.get("acodec")) in MP4_HANG
    return ("mp4" if kep_jo and hang_jo else "mkv"), hang


def valasztekok(adat, minden=False, nyelv=None):
    """Az elemzés eredményéből a három mód választéka.

    -> {"video": [...], "vr": [...], "zene": [...]}. VR-videónál a "video" a
    lapos (2D) változat, ha van belőle értelmes minőség; egyébként ugyanaz."""
    def sorok(info, csak_vr, kliens):
        lista = formatum_csoportositas(info, minden, csak_vr)
        for sor in lista:
            sor["kliens"] = kliens
            sor["formats"] = info.get("formats") or []
        return lista

    info = adat["info"]
    if adat.get("vr"):
        vr = sorok(info, True, KLIENS_VR)
        video = sorok(adat["sik_info"], False, KLIENS_SIK) if adat.get("sik_info") else []
        if not video or video[-1]["szint"] < 720:
            video = vr
    else:
        video = vr = sorok(info, None, KLIENS_ALAP) or [
            dict(sor, kliens=KLIENS_ALAP, formats=info.get("formats") or [])
            for sor in ismeretlen_sor(info)]
    return {"video": video, "vr": vr, "zene": mp3_valasztekok(info, nyelv)}


def alap_sor(lista, mod):
    """Az eleve kijelölt sor indexe: a legjobb, Zene módban a legjobb MP3."""
    if mod == "zene":
        mp3 = [i for i, f in enumerate(lista) if f["ext"] == "mp3"]
        if mp3:
            return mp3[-1]
    return len(lista) - 1


def ismeretlen_sor(info):
    """Tartalék sor olyan oldalakhoz, amik nem mondják meg a felbontást (pl. egy
    közvetlen .mp4 link). A yt-dlp a legjobbat teszi a lista végére."""
    for f in reversed(info.get("formats") or []):
        if (f.get("vcodec") in ("none", "images") or f.get("ext") == "mhtml"
                or f.get("has_drm") is True):
            continue
        if f.get("vcodec") is None and f.get("resolution") == "audio only":
            continue
        sor = _formatum_sor(f, info.get("formats") or [])
        sor.update(nev="Legjobb elérhető", jel="", felbontas="–", ismeretlen=True,
                   sajat_hang=f.get("acodec") != "none",
                   leiras=f"Legjobb elérhető ({f.get('ext')})")
        return [sor]
    return []


def csonka_formatumlista(info):
    """A YouTube néha csak a 360p-s egybefűzött változatot adja ki. Ilyenkor
    érdemes újra kérdezni, mielőtt azt hinnénk, hogy ennyi a videó."""
    if info.get("extractor_key") != "Youtube" or info.get("live_status") == "is_live":
        return False
    return not any(valodi_video_formatum(f) and protokoll_rangsor(f) == 2
                   and (f.get("acodec") or "none") == "none"
                   for f in info.get("formats") or [])


def ido_cimke(szakasz):
    """(10800, 12000) -> '3-00-00_3-20-00', fájlnévbe."""
    return "_".join(ido_formazas(mp) for mp in szakasz).replace(":", "-")


ATMENETI_HIBA = re.compile(
    r"http error (403|5\d\d)|timed? ?out|connection|reset by|incomplete|"
    r"unable to (download|connect)|bytes read|temporar|fragment|did not get any data",
    re.I)


# =============================================================== FELÜLET ====

SKALA = 1.0            # képernyő-nagyítás (1.0 = 96 dpi), az ablak állítja be


def px(n):
    """Képpont a képernyő nagyításához igazítva. A betűk pontban vannak megadva,
    ezért maguktól nőnek - a fix képpontos méreteknek is követniük kell őket."""
    return int(round(n * SKALA))


class Gomb(ttk.Button):
    """Lekerekített gomb, választható ikonnal."""

    # (háttér, szöveg, egér alatt, letiltva)
    STILUSOK = {
        "elsodleges": (SZIN["kiemel"], "#ffffff", SZIN["kiemel2"]),
        "masodlagos": (SZIN["panel2"], SZIN["szoveg"], SZIN["keret2"]),
        "csendes":    (None, SZIN["halvany"], SZIN["panel2"]),
        "veszely":    ("#43222a", "#ff9a9a", "#5a2c36"),
        "szegmens":   (None, SZIN["halvany"], SZIN["panel2"]),
    }

    @classmethod
    def stilusok_letrehozasa(cls, st):
        ures = rajz(px(18), px(18), nyujt=(200, 60))
        for nev, (hatter, elotr, hover) in cls.STILUSOK.items():
            alap = kerek(8, hatter) if hatter else ures
            allapotok = [("disabled", "selected", kerek(8, SZIN["panel2"])),
                         ("disabled", kerek(8, SZIN["panel2"]) if hatter else ures),
                         ("selected", kerek(8, SZIN["kiemel"])),
                         ("pressed", alap), ("active", kerek(8, hover)),
                         ("focus", kerek(8, hatter or SZIN["panel"], SZIN["keret2"]
                                         if hatter is None else SZIN["szoveg"]))]
            st.element_create(f"{nev}.gombhatter", "image", alap, *allapotok,
                              border=px(8), padding=0, sticky="nsew",
                              width=px(18), height=px(18))
            st.layout(f"{nev}.TButton", [
                (f"{nev}.gombhatter", {"sticky": "nsew", "children": [
                    ("Button.padding", {"sticky": "nsew", "children": [
                        ("Button.label", {"sticky": ""})]})]})])
            st.configure(f"{nev}.TButton", foreground=elotr, borderwidth=0,
                         anchor="center")
            st.map(f"{nev}.TButton",
                   foreground=[("disabled", SZIN["halvany2"]),
                               ("selected", "#ffffff"),
                               ("active", "#ffffff" if hatter is None else elotr)],
                   background=[])

    def __init__(self, szulo, szoveg, parancs=None, stilus="masodlagos",
                 meret=10, vastag=False, ikon=None, padx=14, pady=8, **kw):
        self._meret, self._vastag, self._ikon = meret, vastag, ikon
        self._margo = (px(padx), px(pady))
        self._hatterszin = hatterszin(szulo)
        super().__init__(szulo, text=szoveg, command=parancs or "", cursor="hand2", **kw)
        self.stilus_valt(stilus)

    def stilus_valt(self, stilus, ikon=None):
        self._ikon = ikon or self._ikon
        nev = f"m{self._meret}{'v' if self._vastag else ''}p{self._margo[0]}" \
              f"x{self._margo[1]}.{stilus}.TButton"
        nev = hatteres_stilus(nev, self._hatterszin)
        ttk.Style().configure(nev, padding=self._margo, space=px(8),
                              font=(BETU_VASTAG if self._vastag else BETU, self._meret))
        self.configure(style=nev)
        if self._ikon:
            elotr = self.STILUSOK[stilus][1]
            kepek = [ikon_kep(self._ikon, self._meret * 1.5, sz)
                     for sz in (elotr, SZIN["halvany2"], "#ffffff")]
            if kepek[0]:
                self.configure(image=(kepek[0], "disabled", kepek[1],
                                      "selected", kepek[2]),
                               compound="left" if str(self["text"]) else "image")


class Kapcsolo(ttk.Checkbutton):
    """Csúszókapcsoló (a jelölőnégyzet mai megfelelője)."""

    @staticmethod
    def stilus_letrehozasa(st):
        def kep(hatter, gomb, be):
            sz, m = px(32), px(18)
            x = sz - m if be else 0
            r = px(3)
            return rajz(sz + px(8), m, (0, 0, sz, m, m / 2, hatter),
                        (x + r, r, x + m - r, m - r, m / 2, gomb))
        st.element_create(
            "Kapcsolo.jel", "image", kep(SZIN["keret2"], "#d6d6de", False),
            ("disabled", "selected", kep(SZIN["keret2"], SZIN["halvany2"], True)),
            ("disabled", kep(SZIN["panel2"], SZIN["halvany2"], False)),
            ("selected", kep(SZIN["kiemel"], "#ffffff", True)))
        st.layout("Kapcsolo.TCheckbutton", [
            ("Kapcsolo.jel", {"side": "left", "sticky": ""}),
            ("Checkbutton.label", {"side": "left", "sticky": ""})])
        st.configure("Kapcsolo.TCheckbutton", foreground=SZIN["szoveg"],
                     font=(BETU, 10))
        st.map("Kapcsolo.TCheckbutton", background=[],
               foreground=[("disabled", SZIN["halvany2"])])

    def __init__(self, szulo, szoveg, valtozo, parancs=None):
        super().__init__(szulo, text=szoveg, variable=valtozo, command=parancs or "",
                         cursor="hand2", takefocus=True,
                         style=hatteres_stilus("Kapcsolo.TCheckbutton",
                                               hatterszin(szulo)))


def helyi_menu(widget, szerkesztheto=True):
    """Jobb egérgombos menü - Windowson mindenki ezt keresi, a Tk nem ad ilyet."""
    menu = tk.Menu(widget, tearoff=False, bg=SZIN["panel2"], fg=SZIN["szoveg"],
                   activebackground=SZIN["kiemel"], activeforeground="#ffffff",
                   bd=0, font=(BETU, 9))
    elemek = [("Másolás", "<<Copy>>"), ("Mindent kijelöl", "<<SelectAll>>")]
    if szerkesztheto:
        elemek = [("Kivágás", "<<Cut>>"), elemek[0], ("Beillesztés", "<<Paste>>"),
                  elemek[1]]
    for felirat, esemeny in elemek:
        menu.add_command(label=felirat,
                         command=lambda e=esemeny: widget.event_generate(e))

    def megnyit(esemeny):
        if str(widget["state"]) == "disabled" and szerkesztheto:
            return
        widget.focus_set()
        try:
            menu.tk_popup(esemeny.x_root, esemeny.y_root)
        finally:
            menu.grab_release()
    widget.bind("<Button-3>", megnyit)


class Mezo(ttk.Frame):
    """Lekerekített beviteli mező, ami fókuszban kiemelt keretet kap."""

    def __init__(self, szulo, szoveg_valtozo=None, meret=11, mono=False, ikon=None,
                 magas=6, **kw):
        super().__init__(szulo, style=hatteres_stilus("Mezo.TFrame", hatterszin(szulo)))
        if ikon:
            kep = ikon_kep(ikon, meret * 1.4, SZIN["halvany2"])
            if kep:
                tk.Label(self, image=kep, bg=SZIN["mezo"], bd=0).pack(
                    side="left", padx=(px(12), 0))
        self.entry = tk.Entry(
            self, textvariable=szoveg_valtozo, relief="flat", bd=0,
            font=("Consolas" if mono else BETU, meret), highlightthickness=0,
            bg=SZIN["mezo"], fg=SZIN["szoveg"], insertbackground=SZIN["szoveg"],
            disabledbackground=SZIN["mezo"], disabledforeground=SZIN["halvany2"],
            selectbackground=SZIN["kiemel"], selectforeground="#ffffff", **kw)
        self.entry.pack(side="left", fill="both", expand=True, ipady=px(magas),
                        padx=px(10), pady=px(2))
        self.entry.bind("<FocusIn>", lambda e: self.state(["focus"]))
        self.entry.bind("<FocusOut>", lambda e: self.state(["!focus"]))
        helyi_menu(self.entry)

    # kényelmi átvezetések
    def get(self):
        return self.entry.get()

    def set(self, ertek):
        allapot = str(self.entry["state"])
        self.entry.config(state="normal")
        self.entry.delete(0, "end")
        self.entry.insert(0, ertek)
        self.entry.config(state=allapot)

    def allapot(self, allapot):
        self.entry.config(state=allapot)


class TartomanySav(tk.Canvas):
    """Két fogantyús csúszka: ezzel jelöli ki a felhasználó a részletet.

    A Tk-ban nincs ilyen elem, ezért vászonra rajzoljuk. A két fogantyú nem
    tudja átlépni egymást, és mindig marad köztük legalább egy másodperc.
    """

    def __init__(self, szulo, valtozas=None):
        super().__init__(szulo, bg=SZIN["panel"], height=px(62), highlightthickness=0,
                         bd=0)
        self.FOGANTYU, self.PEREM, self.SAV_Y = px(9), px(18), px(28)
        self.hossz = 0
        self.kezd = 0
        self.veg = 0
        self.aktiv = False
        self._huzott = None               # "kezd", "veg" vagy "barmelyik"
        self._utolso = "kezd"             # a billentyűzet ezt a fogantyút lépteti
        self._lenyomas_x = 0
        self._valtozas = valtozas

        self.bind("<Configure>", lambda e: self._rajzol())
        self.bind("<Button-1>", self._lenyomas)
        self.bind("<B1-Motion>", self._huzas)
        self.bind("<ButtonRelease-1>", self._elenged)
        self.bind("<Key-Left>", lambda e: self._leptet(-1))
        self.bind("<Key-Right>", lambda e: self._leptet(1))

    # -- állapot --

    def beallit(self, hossz, kezd=None, veg=None, ertesit=True):
        self.hossz = max(int(hossz or 0), 0)
        if self.hossz:
            self.kezd = max(0, min(int(kezd if kezd is not None else 0), self.hossz - 1))
            self.veg = max(self.kezd + 1,
                           min(int(veg if veg is not None else self.hossz), self.hossz))
        else:
            self.kezd = self.veg = 0
        self._rajzol()
        if ertesit and self._valtozas:
            self._valtozas(self.kezd, self.veg)

    def engedelyez(self, aktiv):
        self.aktiv = bool(aktiv) and self.hossz > 0
        self.config(cursor="hand2" if self.aktiv else "")
        self._rajzol()

    # -- koordináta-átváltás --

    def _x(self, mp):
        szel = max(self.winfo_width(), 2 * self.PEREM + 10)
        if not self.hossz:
            return self.PEREM
        return self.PEREM + (szel - 2 * self.PEREM) * mp / self.hossz

    def _mp(self, x):
        szel = max(self.winfo_width(), 2 * self.PEREM + 10)
        arany = (x - self.PEREM) / max(szel - 2 * self.PEREM, 1)
        return int(round(max(0.0, min(1.0, arany)) * self.hossz))

    # -- egérkezelés --

    def _mozgat(self, melyik, ertek):
        self._utolso = melyik
        if melyik == "kezd":
            self.kezd = max(0, min(ertek, self.veg - 1))
        else:
            self.veg = min(self.hossz, max(ertek, self.kezd + 1))
        self._rajzol()
        if self._valtozas:
            self._valtozas(self.kezd, self.veg)

    def _lenyomas(self, esemeny):
        if not self.aktiv:
            return
        self.focus_set()
        self._lenyomas_x = esemeny.x
        x1, x2 = self._x(self.kezd), self._x(self.veg)
        if x1 - self.FOGANTYU <= esemeny.x <= x2 + self.FOGANTYU \
                and x2 - x1 < 2 * self.FOGANTYU:
            # Egymásra csúszott fogantyúk: majd a húzás iránya dönti el, hogy
            # melyikre gondolt a felhasználó - különben az egyik beragadna.
            self._huzott = "barmelyik"
            return
        self._huzott = ("kezd" if abs(esemeny.x - x1) <= abs(esemeny.x - x2)
                        else "veg")
        self._mozgat(self._huzott, self._mp(esemeny.x))

    def _huzas(self, esemeny):
        if not self.aktiv or not self._huzott:
            return
        if self._huzott == "barmelyik":
            if abs(esemeny.x - self._lenyomas_x) < 3:
                return
            self._huzott = "kezd" if esemeny.x < self._lenyomas_x else "veg"
        self._mozgat(self._huzott, self._mp(esemeny.x))

    def _elenged(self, _=None):
        self._huzott = None

    def _leptet(self, irany):
        if not self.aktiv:
            return
        lepes = max(1, self.hossz // 200) * irany
        self._mozgat(self._utolso,
                     (self.kezd if self._utolso == "kezd" else self.veg) + lepes)

    # -- rajzolás --

    def _rajzol(self):
        self.delete("all")
        szel = self.winfo_width()
        if szel < 30:
            return
        y = self.SAV_Y
        bal, jobb = self.PEREM, szel - self.PEREM
        vastag = px(6)

        def sav(x1, x2, szin):
            # Az egyenes rész vonal, a két vége élsimított félkör.
            veg = rajz(vastag, vastag, (0, 0, vastag, vastag, vastag / 2, szin))
            for x in (x1, x2):
                self.create_image(x, y, image=veg)
            self.create_rectangle(x1, y - vastag // 2, x2, y - vastag // 2 + vastag,
                                  fill=szin, width=0)

        sav(bal, jobb, SZIN["panel2"])
        if not self.hossz:
            return
        x1, x2 = self._x(self.kezd), self._x(self.veg)
        kiemelt = SZIN["kiemel"] if self.aktiv else SZIN["keret2"]
        sav(x1, x2, kiemelt)

        # feliratok: középen a szakasz hossza, a fogantyúk alatt a két időpont
        self.create_text(min(max((x1 + x2) / 2, bal + px(24)), jobb - px(24)),
                         y - px(18), text=ido_formazas(self.veg - self.kezd),
                         fill=SZIN["kiemel2"] if self.aktiv else SZIN["halvany2"],
                         font=(BETU_VASTAG, 9))
        # Ha a két fogantyú közel van, a feliratok egymásra csúsznának: ilyenkor
        # kifelé húzzuk őket - de a vászon széléről így sem lóghatnak le.
        szuk = (x2 - x1) < px(110)
        szelesseg = px(52)
        if szuk:
            hely1 = max(x1 - px(8), szelesseg)
            hely2 = min(x2 + px(8), szel - szelesseg)
        else:
            hely1 = max(x1, szelesseg / 2)
            hely2 = min(x2, szel - szelesseg / 2)
        for hely, ertek, horgony in ((hely1, self.kezd, "e"), (hely2, self.veg, "w")):
            self.create_text(hely, y + px(20), text=ido_formazas(ertek),
                             fill=SZIN["halvany"], font=(BETU, 9),
                             anchor=horgony if szuk else "center")
        d, k = 2 * self.FOGANTYU, px(3)
        gomb = rajz(d, d, (0, 0, d, d, d / 2, kiemelt),
                    (k, k, d - k, d - k, d / 2, "#ffffff"))
        for x in (x1, x2):
            self.create_image(x, y, image=gomb)


class FrissitesAblak(tk.Toplevel):
    """Értesítés új buildről, letöltés és telepítés."""

    def __init__(self, alk, uj_build, exe_url, sha256=None):
        super().__init__(alk, bg=SZIN["panel"])
        self.alk = alk
        self.uj_build = uj_build
        self.exe_url = exe_url
        self.sha256 = sha256
        self.folyamatban = False
        self._utolso_szazalek = -1

        self.title("Frissítés")
        self.configure(padx=px(24), pady=px(20))
        self.resizable(False, False)
        self.transient(alk)
        sotet_cimsor(self)

        tk.Label(self, text="Új verzió érhető el", bg=SZIN["panel"],
                 fg=SZIN["szoveg"], font=(BETU_VASTAG, 14)).pack(anchor="w")
        tk.Label(self, bg=SZIN["panel"], fg=SZIN["halvany"], font=(BETU, 10),
                 justify="left",
                 text=(f"Jelenlegi: build {BUILD_SZAM}\n"
                       f"Elérhető: build {uj_build}")).pack(anchor="w", pady=(10, 0))

        self.allapot = tk.Label(self, bg=SZIN["panel"], fg=SZIN["halvany2"],
                                font=(BETU, 9), anchor="w", justify="left",
                                wraplength=px(360))
        self.allapot.pack(anchor="w", fill="x", pady=(12, 0))
        tk.Frame(self, bg=SZIN["panel"], width=px(340), height=1).pack()

        self.sav = ttk.Progressbar(self, style="Fo.Horizontal.TProgressbar",
                                   mode="determinate", maximum=100, length=px(360))

        # A jelölő a mentett beállítást tükrözi: ha egyszer bekapcsolták, akkor
        # legközelebb - például a lábléc jelzéséről előhozva - is bekapcsolva
        # nyílik. Kikapcsolva viszont visszatér az értesítés.
        self.mellozes = tk.BooleanVar(
            value=not alk.beallitas.get("frissites_ertesites", True))
        Kapcsolo(self, "Ne jelenjen meg többé", self.mellozes).pack(
            anchor="w", pady=(14, 0))

        gombok = tk.Frame(self, bg=SZIN["panel"])
        gombok.pack(anchor="e", pady=(18, 0))
        self.kesobb_gomb = Gomb(gombok, "Később", self._bezar, "masodlagos")
        self.kesobb_gomb.pack(side="right")
        self.frissit_gomb = Gomb(gombok, "Telepítés", self._inditas,
                                 "elsodleges", vastag=True)
        self.frissit_gomb.pack(side="right", padx=(0, 8))
        if not getattr(sys, "frozen", False):
            # Forrásból futtatva nincs mit lecserélni.
            self.allapot.config(
                text="Forrásból futtatva a csere nem automatikus –\n"
                     "a Telepítés a letöltési oldalt nyitja meg.")

        self.protocol("WM_DELETE_WINDOW", self._bezar)
        self.bind("<Escape>", lambda e: self._bezar())
        self.update_idletasks()
        self._kozepre()
        try:
            self.grab_set()
        except tk.TclError:
            pass                     # lekicsinyített főablaknál nem lehet

    def _kozepre(self):
        sz, m = self.winfo_width(), self.winfo_height()
        x = self.alk.winfo_rootx() + (self.alk.winfo_width() - sz) // 2
        y = self.alk.winfo_rooty() + (self.alk.winfo_height() - m) // 3
        self.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def _mellozes_mentese(self):
        """A jelölő állapotát mindkét gomb menti (Telepítés és Később).

        Nem csak bekapcsolni lehet vele: a pipa kivétele visszakapcsolja az
        értesítést."""
        ertesites = not self.mellozes.get()
        if ertesites != self.alk.beallitas.get("frissites_ertesites", True):
            self.alk.beallitasok_mentese(frissites_ertesites=ertesites)
            fajlba_naplo("frissítési értesítés: "
                         + ("bekapcsolva" if ertesites else "kikapcsolva"))

    def _bezar(self, mentes=True):
        """A `mentes=False` csak akkor kell, ha a hívó már mentett."""
        if self.folyamatban:
            return
        if mentes:
            self._mellozes_mentese()
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()

    def _inditas(self):
        # A jelölő a Telepítés gombnál is számít.
        self._mellozes_mentese()
        if not getattr(sys, "frozen", False):
            os.startfile(FRISSITES_OLDAL)
            self._bezar(mentes=False)
            return
        if not self.exe_url:
            messagebox.showwarning(
                "Frissítés",
                "A kiadáshoz nincs feltöltve program-fájl.\n"
                "Töltsd le kézzel a GitHubról.", parent=self)
            return
        futo = [l for l in self.alk.lapok if l.letolt_fut]
        if futo and not messagebox.askyesno(
                "Frissítés",
                f"{len(futo)} lapon még fut letöltés, és a frissítéshez a "
                f"program újraindul.\nMegszakítod és frissítesz?", parent=self):
            return

        self.folyamatban = True
        self.frissit_gomb.config(state="disabled")
        self.kesobb_gomb.config(state="disabled")
        self.sav.pack(fill="x", pady=(8, 0), before=self.allapot)
        self.allapot.config(text="Letöltés…", fg=SZIN["halvany"])
        threading.Thread(target=self._letoltes_worker, daemon=True).start()

    def _letoltes_worker(self):
        cel = os.path.join(FRISSITES_MAPPA, "YouTube Letolto.exe")
        try:
            frissites_letoltes(self.exe_url, cel, self._halad, self.sha256)
        except Exception as e:
            fajlba_naplo(f"frissítés letöltése sikertelen: {e}")
            self.alk._fo_szalon(self._hiba, str(e))
            return
        self.alk._fo_szalon(self._telepites, cel)

    def _halad(self, szazalek):
        # A letöltő negyed MB-onként jelez; elég az egész százalékoknál írni.
        if int(szazalek) != self._utolso_szazalek:
            self._utolso_szazalek = int(szazalek)
            self.alk._fo_szalon(self._halad_kiiras, szazalek)

    def _halad_kiiras(self, szazalek):
        try:
            self.sav["value"] = szazalek
            self.allapot.config(text=f"Letöltés… {szazalek:.0f}%")
        except tk.TclError:
            pass

    def _hiba(self, uzenet):
        self.folyamatban = False
        try:
            self.allapot.config(text=f"Nem sikerült: {uzenet}", fg=SZIN["hiba"])
            self.frissit_gomb.config(state="normal")
            self.kesobb_gomb.config(state="normal")
            self.sav.pack_forget()
        except tk.TclError:
            pass

    def _telepites(self, uj_exe):
        self.allapot.config(text="Telepítés – a program újraindul…",
                            fg=SZIN["siker"])
        self.update_idletasks()
        try:
            frissites_telepites(uj_exe, os.path.abspath(sys.executable))
        except Exception as e:
            fajlba_naplo(f"frissítés telepítése sikertelen: {e}")
            self._hiba(str(e))
            return
        self.alk.kilepes_frissiteshez()


class FeluletSegedek:
    """Az ablak és a lapok közös felületi apróságai."""

    def _cimke(self, szulo, szoveg, meret=10, szin=None, vastag=False, **kw):
        return tk.Label(szulo, text=szoveg, bg=szulo["bg"],
                        fg=szin or SZIN["halvany"], bd=0,
                        font=(BETU_VASTAG if vastag else BETU, meret), **kw)

    def _kartya(self, szulo, padx=12, pady=10):
        """Lekerekített panel; a tartalma a `.belso` keretbe kerül."""
        kulso = ttk.Frame(szulo, style=hatteres_stilus("Kartya.TFrame",
                                                       hatterszin(szulo)))
        # A belső keret szögletes: annyival beljebb kell kezdődnie, hogy a
        # sarka ne takarja el a lekerekítést.
        behuzas = px(4)
        belso = tk.Frame(kulso, bg=SZIN["panel"], padx=px(padx) - behuzas,
                         pady=px(pady) - behuzas)
        belso.pack(fill="both", expand=True, padx=behuzas, pady=behuzas)
        kulso.belso = belso
        return kulso


class Lap(tk.Frame, FeluletSegedek):
    """Egy önálló letöltési munkamenet: saját URL, formátumlista, folyamat és
    napló. Több lap futhat egyszerre, egymástól függetlenül."""

    def __init__(self, alkalmazas, szulo, azonosito):
        super().__init__(szulo, bg=SZIN["hatter"])
        self.alk = alkalmazas
        self.beallitas = alkalmazas.beallitas
        self.azonosito = azonosito
        self.naplo_cimke = f"[lap {azonosito}]"

        # --- az elemzés eredménye ---
        self.adat = None                  # {"url", "info", "vr", "sik_info"}
        self.info = None
        self.vr = None                    # VR-videónál {"nev", "utotag"}
        self.lista = {"video": [], "vr": [], "zene": []}
        self.nyelvek = []                 # választható hangsávok
        self.nyelv = None                 # None = az eredeti nyelv
        self.lekerdezett_url = None
        self.video_hossz = None
        self.elemezve = False

        # --- állapot ---
        self.utolso_mappa = None
        self.utolso_fajl = None           # az utoljára elkészült fájl
        self.lista_jelleg = None          # None, "is" vagy "csak"
        self.fut = False                  # bármilyen művelet
        self.letolt_fut = False           # kifejezetten letöltés
        self.felvetel = False             # élő adás felvétele fut
        self.process = None
        self.munkaszal = None
        self._megszakitva = False
        self._lezarva = False
        self._elemzes_idozito = None
        self._elemzes_varakozik = False   # az eszközök letöltésére vár
        self._elozo_url_szoveg = ""
        self._elemzett_url = None         # az utoljára megpróbált link
        self._haladas_utolso = 0.0
        self._boritokep = None            # PhotoImage referencia kell, hogy megmaradjon

        # --- a lapfülön látszó állapot ---
        self.lap_cim = ""
        self.lap_allapot = "ures"         # ures/elemzes/kesz_elemzes/letoltes/kesz/hiba/megszakitva
        self.lap_szazalek = 0.0

        self._ui_felepites()
        self._beallitasok_alkalmazasa()

    # -- a lapfül tartalma --

    def jelzes(self):
        """A lapfülön látható kis állapotjelző: (jel, szín)."""
        return {
            "kesz": ("✓", "siker"),
            "hiba": ("✕", "hiba"),
            "megszakitva": ("■", "figyelem"),
            "letoltes": (f"{self.lap_szazalek:.0f}%", "kiemel2"),
            "elemzes": ("…", "figyelem"),
            "kesz_elemzes": ("●", "siker"),
        }.get(self.lap_allapot, ("●", "halvany2"))

    def ful_felirat(self):
        """A fülön látszó név, a fül szélességére rövidítve.

        Cím nélkül a lap SORSZÁMÁT mutatjuk, nem a belső azonosítóját: lapok
        bezárása után a maradék átszámozódik, tehát egyetlen nyitott lap
        mindig "Új lap" marad. (A belső azonosító közben végig egyedi, mert
        arra hivatkozik a napló és az ideiglenes fájlnevek is.)"""
        cim = self.lap_cim
        if not cim:
            sorszam = self.alk.lapok.index(self) + 1 if self in self.alk.lapok else 1
            cim = "Új lap" if sorszam == 1 else f"Új lap {sorszam}"
        betu = tkfont.Font(font=self.ful_cimke["font"])
        hely = self.ful_cimke.winfo_width()
        if hely < 20 or betu.measure(cim) <= hely:
            return cim
        while cim and betu.measure(cim + "…") > hely:
            cim = cim[:-1]
        return cim.rstrip() + "…"

    def _ful_frissites(self):
        self.alk.lap_jelzes_frissites(self)

    def lezaras(self):
        """A lap bezárásakor: futó munka leállítása (nem várja meg a végét)."""
        self._lezarva = True
        self._megszakitva = True
        threading.Thread(target=folyamat_leallitas, args=(self.process,),
                         daemon=True).start()

    def fokusz(self):
        try:
            self.url_mezo.entry.focus_set()
        except tk.TclError:
            pass

    # ------------------------------------------------------------ felület --

    def _ui_felepites(self):
        # A lap három sorból áll: törzs, akciósáv, napló.
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=5, minsize=px(240))   # törzs

        self._torzs_epites()
        self._akciosav_epites()
        self._naplo_epites()
        helyi_menu(self.naplo, szerkesztheto=False)
        self._naplo_latszik = None
        self._naplo_igazitas()
        self.bind("<Configure>", lambda e: self._naplo_igazitas())

    NAPLO_MIN = 104

    def _naplo_utemezes(self):
        """Igazítás egy kicsivel később: a megváltozott törzs új magasságát a Tk
        csak a következő elrendezéskor számolja ki."""
        self.alk.after(60, lambda: None if self._leallt() else self._naplo_igazitas())

    def _naplo_igazitas(self):
        """Alacsony ablakban a napló enged helyet a beállításoknak: különben a
        mentés helye csúszna az akciósáv alá. A lényeg az állapotsorban ilyenkor
        is látszik, a naplófájl pedig a láblécből nyitható."""
        magassag = self.winfo_height()
        kell = (self.torzs.winfo_reqheight() + self.akciosav.winfo_reqheight()
                + max(self.naplo_keret.winfo_reqheight(), px(self.NAPLO_MIN))
                + px(14))
        latszik = magassag <= 1 or magassag >= kell
        if latszik == self._naplo_latszik:
            return
        self._naplo_latszik = latszik
        if latszik:
            self.naplo_keret.grid()
        else:
            self.naplo_keret.grid_remove()
        self.grid_rowconfigure(2, weight=1 if latszik else 0,
                               minsize=px(self.NAPLO_MIN) if latszik else 0)
        self.akciosav.grid_configure(pady=(0, 0 if latszik else px(8)))

    def _allapot(self, allapot):
        """A lap állapota: a lapfülön látszik, hogy épp mi történik rajta."""
        self.lap_allapot = allapot
        self._fo_szalon(self._ful_frissites)

    # -- törzs ---------------------------------------------------------------

    def _torzs_epites(self):
        self.torzs = torzs = tk.Frame(self, bg=SZIN["hatter"], padx=px(20),
                                      pady=px(12))
        torzs.grid(row=0, column=0, sticky="nsew")
        torzs.grid_columnconfigure(0, weight=1)

        self._link_sor(torzs, 0)
        self._info_kartya(torzs, 1)
        self._mod_sor(torzs, 2)
        self._minoseg_lista(torzs, 3)
        self._szakasz_sor(torzs, 4)
        self._mappa_sor(torzs, 5)

    def _link_sor(self, szulo, sor):
        keret = tk.Frame(szulo, bg=SZIN["hatter"])
        keret.grid(row=sor, column=0, sticky="ew")
        keret.grid_columnconfigure(0, weight=1)

        self.url_mezo = Mezo(keret, meret=11, ikon="link", magas=8)
        self.url_mezo.grid(row=0, column=0, sticky="nsew")
        self.url_mezo.entry.bind("<Return>", lambda e: self._elemzes_inditasa())
        self.url_mezo.entry.bind("<KeyRelease>", self._url_valtozott)
        self.url_mezo.entry.bind("<<Paste>>",
                                 lambda e: self.after(30, self._url_valtozott))

        Gomb(keret, "Beillesztés", self._vagolap_beillesztes, "masodlagos",
             ikon="beillesztes").grid(row=0, column=1, sticky="ns", padx=(8, 0))
        self.elemzes_gomb = Gomb(keret, "Elemzés", self._elemzes_gomb_nyomas,
                                 "elsodleges", vastag=True, width=9)
        self.elemzes_gomb.grid(row=0, column=2, sticky="ns", padx=(8, 0))

    KEP_MERET = (117, 66)

    def _info_kartya(self, szulo, sor):
        self.info_kartya = self._kartya(szulo)
        belso = self.info_kartya.belso

        # A képnek fix méretű helye van: így a kép megjelenése nem ugráltatja a
        # felületet, és a szöveg sem tolja el.
        kep_keret = tk.Frame(belso, bg=SZIN["panel"], width=px(self.KEP_MERET[0]),
                             height=px(self.KEP_MERET[1]))
        kep_keret.pack_propagate(False)
        kep_keret.pack(side="left", padx=(0, px(14)))
        self.kep_cimke = tk.Label(kep_keret, bg=SZIN["panel"], bd=0)
        self.kep_cimke.pack(fill="both", expand=True)
        self._kep_torles()

        szoveges = tk.Frame(belso, bg=SZIN["panel"])
        szoveges.pack(side="left", fill="both", expand=True)
        self.cim_cimke = self._cimke(szoveges, "", 11, SZIN["szoveg"], True,
                                     anchor="w", justify="left")
        self.cim_cimke.pack(fill="x")
        self.alcim_cimke = self._cimke(szoveges, "", 9, SZIN["halvany"],
                                       anchor="w", justify="left")
        self.alcim_cimke.pack(fill="x", pady=(px(2), 0))
        self.jelveny_sor = tk.Frame(szoveges, bg=SZIN["panel"])
        self.jelveny_sor.pack(fill="x", pady=(px(5), 0))

        self._info_sor = sor          # a grid csak elemzés után jelenik meg

    def _kep_torles(self):
        """Az előnézeti kép helyére semleges film-ikon kerül."""
        self._boritokep = None
        ikon = ikon_kep("film", 22, SZIN["halvany2"])
        self.kep_cimke.config(image=ikon or "", text="")

    def _jelveny(self, szoveg, szin):
        ttk.Label(self.jelveny_sor, text=szoveg, foreground=szin,
                  font=(BETU_VASTAG, 8), style="Jelveny.TLabel").pack(
                      side="left", padx=(0, px(6)))

    def _mod_sor(self, szulo, sor):
        keret = tk.Frame(szulo, bg=SZIN["hatter"])
        keret.grid(row=sor, column=0, sticky="ew", pady=(px(10), 0))

        valaszto = ttk.Frame(keret, style=hatteres_stilus("Mezo.TFrame",
                                                          SZIN["hatter"]))
        valaszto.pack(side="left")
        belso = tk.Frame(valaszto, bg=SZIN["mezo"])
        belso.pack(padx=px(4), pady=px(4))

        # A `mod` az éppen érvényes mód, a `mod_kert` az, amit a felhasználó
        # választott: egy VR-videó átmenetileg VR módra vált, de a következő
        # videónál a kért mód jön vissza.
        self.mod = self.mod_kert = "video"
        self.mod_gombok = {}
        for ertek, szoveg in (("zene", "Zene"), ("video", "Videó"),
                              ("vr", "VR / 3D SBS")):
            g = Gomb(belso, szoveg, lambda e=ertek: self._mod_gomb(e), "szegmens",
                     vastag=True, ikon=ertek, padx=16, pady=6)
            g.pack(side="left", padx=(0 if ertek == "zene" else px(2), 0))
            self.mod_gombok[ertek] = g

        # Konténerválasztó. FONTOS: egyik változat sem kódol újra semmit, a
        # videósáv bitre azonos - csak a "doboz" más. Az automatikus a legjobb
        # képet és hangot tartja meg (a YouTube-on VP9/AV1 kép + Opus hang,
        # MP4-ben). A külön kérhető MP4 abban más, hogy AAC hang jár hozzá,
        # mert az Opust a régi TV-k nem ismerik.
        self.konteneres = "auto"
        self.konteneres_nevek = {
            "auto": "Legjobb minőség",
            "mkv": "MKV",
            "mp4": "MP4 régi TV-hez (AAC)",
        }
        self.konteneres_valtozo = tk.StringVar(
            value=self.konteneres_nevek[self.konteneres])
        self.konteneres_doboz, self.konteneres_lista = self._legordulo(
            keret, "Fájltípus", self.konteneres_valtozo, 21, self._konteneres_valtas)
        self.konteneres_lista.config(values=list(self.konteneres_nevek.values()))

    def _legordulo(self, szulo, cim, valtozo, szelesseg, esemeny):
        """Feliratos legördülő lista -> (a kettőt összefogó doboz, a lista)."""
        doboz = tk.Frame(szulo, bg=SZIN["hatter"])
        self._cimke(doboz, cim, 9, SZIN["halvany2"]).pack(side="left",
                                                         padx=(0, px(8)))
        lista = ttk.Combobox(doboz, textvariable=valtozo, state="readonly",
                             width=szelesseg, font=(BETU, 9),
                             style=hatteres_stilus("Sotet.TCombobox", SZIN["hatter"]))
        lista.pack(side="left")
        lista.bind("<<ComboboxSelected>>", esemeny)
        # A görgő észrevétlenül átállítaná a választást.
        lista.bind("<MouseWheel>", lambda e: "break")
        return doboz, lista

    def _legordulok_elrendezese(self):
        """A konténer hangfájlnál, a nyelv egyetlen hangsávnál felesleges."""
        self.konteneres_doboz.pack_forget()
        self.nyelv_doboz.pack_forget()
        if self.mod != "zene":
            self.konteneres_doboz.pack(side="right")
        if self.nyelvek:
            self.nyelv_doboz.pack(side="right", padx=(0, 0 if self.mod == "zene"
                                                      else px(20)))

    def _konteneres_valtas(self, _=None):
        valasztott = self.konteneres_valtozo.get()
        for kulcs, nev in self.konteneres_nevek.items():
            if nev == valasztott:
                self.konteneres = kulcs
                break
        self.konteneres_lista.selection_clear()
        self._beallitasok_mentese()
        self._minoseg_osszefoglalo()
        self._meret_oszlop_frissites()       # MP4-hez másik hangsáv jár

    def _nyelv_valtas(self, _=None):
        i = self.nyelv_lista.current()
        if 0 <= i < len(self.nyelvek):
            kod, _nev, eredeti = self.nyelvek[i]
            self.nyelv = None if eredeti else kod
        self.nyelv_lista.selection_clear()
        self._valasztek_frissites()

    def _konteneres_felirat_frissites(self, konteneres=None):
        """A "Legjobb minőség" sorba beírjuk, hogy épp melyik konténert jelenti."""
        self.konteneres_nevek["auto"] = "Legjobb minőség" + (
            f" – {konteneres.upper()}" if konteneres else "")
        self.konteneres_lista.config(values=list(self.konteneres_nevek.values()))
        if self.konteneres == "auto":
            # A .set() nem vált ki <<ComboboxSelected>>-et, tehát nem hurkol.
            self.konteneres_valtozo.set(self.konteneres_nevek["auto"])

    def _mod_gomb(self, uj):
        """A felhasználó váltott módot (nem a program)."""
        self.mod_kert = uj
        self._mod_valtas(uj)

    def _mod_valtas(self, uj):
        self.mod = uj
        for ertek, gomb in self.mod_gombok.items():
            gomb.state(["selected" if ertek == uj else "!selected"])
        if uj == "zene":
            self.minden_kapcsolo.pack_forget()
        else:
            self.minden_kapcsolo.pack(side="right")
        self._legordulok_elrendezese()
        # A táblázat tartalma módfüggő (felbontások vagy hangformátumok), ezért
        # módváltáskor újra kell tölteni - és CSAK utána szabad az összefoglalót
        # frissíteni, különben a régi mód kijelölésével számolna.
        if self.elemezve:
            self._lista_feltoltes()
        self._minoseg_osszefoglalo()

    def _szakasz_sor(self, szulo, sor):
        """Részlet-kijelölő: kapcsoló + két időmező + csúszka (kétirányban
        szinkronban). Kikapcsolva egyetlen sor, hogy a listának több hely
        jusson."""
        kartya = self._kartya(szulo)
        kartya.grid(row=sor, column=0, sticky="ew", pady=(px(10), 0))
        belso = kartya.belso

        fej = tk.Frame(belso, bg=SZIN["panel"], height=px(32))
        fej.pack(fill="x")
        fej.pack_propagate(False)
        self.szakasz_valtozo = tk.BooleanVar(value=False)
        self.szakasz_kapcsolo = Kapcsolo(fej, "Csak egy részlet",
                                         self.szakasz_valtozo, self._szakasz_valtozott)
        self.szakasz_kapcsolo.pack(side="left")
        self.playlist_valtozo = tk.BooleanVar(value=False)
        self.playlist_kapcsolo = Kapcsolo(fej, "Teljes lejátszási lista",
                                          self.playlist_valtozo)

        self.szakasz_mezok = mezok = tk.Frame(fej, bg=SZIN["panel"])
        self.szakasz_kezd = Mezo(mezok, meret=10, width=8, justify="center", magas=3)
        self.szakasz_kezd.pack(side="left")
        self._cimke(mezok, "–", 10, SZIN["halvany2"]).pack(side="left", padx=px(8))
        self.szakasz_veg = Mezo(mezok, meret=10, width=8, justify="center", magas=3)
        self.szakasz_veg.pack(side="left")
        for mezo in (self.szakasz_kezd, self.szakasz_veg):
            mezo.entry.bind("<KeyRelease>", self._szakasz_mezo_valtozott)
            mezo.entry.bind("<FocusOut>", self._szakasz_mezo_valtozott, add="+")

        self.szakasz_sav = TartomanySav(belso, valtozas=self._szakasz_csuszka)
        self._szakasz_frissul = False

    def _mappa_sor(self, szulo, sor):
        keret = tk.Frame(szulo, bg=SZIN["hatter"])
        keret.grid(row=sor, column=0, sticky="ew", pady=(px(10), 0))
        keret.grid_columnconfigure(1, weight=1)
        self._cimke(keret, "Mentés ide", 9, SZIN["halvany2"]).grid(
            row=0, column=0, padx=(0, px(10)))
        self.mappa_valtozo = tk.StringVar(
            value=os.path.join(os.path.expanduser("~"), "Downloads", "YTLetolto"))
        self.mappa_mezo = Mezo(keret, self.mappa_valtozo, meret=9, magas=5)
        self.mappa_mezo.grid(row=0, column=1, sticky="ew")
        Gomb(keret, "Tallózás", self._mappa_valasztas, "masodlagos", meret=9).grid(
            row=0, column=2, sticky="ns", padx=(px(8), 0))

    # -- részlet: csúszka és mezők kétirányú szinkronja --

    def _szakasz_csuszka(self, kezd, veg):
        if self._szakasz_frissul:
            return
        self._szakasz_frissul = True
        try:
            self.szakasz_kezd.set(ido_formazas(kezd))
            self.szakasz_veg.set(ido_formazas(veg))
        finally:
            self._szakasz_frissul = False
        # Húzás közben élőben követi a méret a kijelölt hosszt.
        self._meret_oszlop_frissites()

    def _szakasz_mezo_valtozott(self, _=None):
        if self._szakasz_frissul or not self.szakasz_valtozo.get():
            return
        kezd = ido_ertelmezes(self.szakasz_kezd.get())
        veg = ido_ertelmezes(self.szakasz_veg.get())
        if kezd is None or veg is None or not self.video_hossz:
            return
        self._szakasz_frissul = True
        try:
            self.szakasz_sav.beallit(self.video_hossz, kezd, veg, ertesit=False)
        finally:
            self._szakasz_frissul = False
        self._meret_oszlop_frissites()

    URES_SZOVEG = ("Illeszd be a videó linkjét,\n"
                   "és itt megjelenik minden elérhető minőség.")

    def _minoseg_lista(self, szulo, sor):
        self.minoseg_keret = tk.Frame(szulo, bg=SZIN["hatter"])
        self.minoseg_keret.grid(row=sor, column=0, sticky="nsew", pady=(px(10), 0))
        self.minoseg_keret.grid_columnconfigure(0, weight=1)
        self.minoseg_keret.grid_rowconfigure(1, weight=1)
        # A minsize nem lehet túl nagy: ha a törzs nem fér ki, a grid a
        # súlyozott sort húzza össze - ha az nem enged, az ALATTA lévő sorok
        # (mentés helye) csúsznak ki az ablakból.
        szulo.grid_rowconfigure(sor, weight=1, minsize=px(112))

        fej = tk.Frame(self.minoseg_keret, bg=SZIN["hatter"])
        fej.grid(row=0, column=0, sticky="ew", pady=(0, px(6)))
        self._cimke(fej, "Minőség", 10, SZIN["szoveg"], True).pack(side="left")
        self.minoseg_info = self._cimke(fej, "", 9, SZIN["halvany2"])
        self.minoseg_info.pack(side="left", padx=(px(10), 0))
        # Alapból szintenként csak a legjobb látszik; ezzel az összes kodek
        # (H.264, AV1, VP9) külön sorban, ha pl. egy régi TV-nek H.264 kell.
        self.minden_valtozo = tk.BooleanVar(value=False)
        self.minden_kapcsolo = Kapcsolo(fej, "Minden kodek", self.minden_valtozo,
                                        self._valasztek_frissites)
        # Csak akkor látszik, ha a videónak több hangsávja (szinkronja) van.
        self.nyelv_valtozo = tk.StringVar()
        self.nyelv_doboz, self.nyelv_lista = self._legordulo(
            fej, "Hangsáv", self.nyelv_valtozo, 24, self._nyelv_valtas)
        # A kapcsoló Zene módban eltűnik - a sor magassága ne ugráljon.
        tk.Frame(fej, bg=SZIN["hatter"], height=px(20), width=1).pack(side="right")

        kartya = self._kartya(self.minoseg_keret, 5, 5)
        kartya.grid(row=1, column=0, sticky="nsew")
        doboz = kartya.belso
        doboz.grid_columnconfigure(0, weight=1)
        doboz.grid_rowconfigure(0, weight=1)

        oszlopok = ("nev", "felbontas", "fps", "kodek", "bitrata", "meret")
        # height=1: ennyi sor a minimum, a többit a grid nyújtja hozzá.
        self.fa = ttk.Treeview(doboz, columns=oszlopok, show="headings",
                               selectmode="browse", height=1)
        for azon in oszlopok:
            igazit = {"nev": "w", "bitrata": "e", "meret": "e"}.get(azon, "center")
            self.fa.heading(azon, anchor=igazit)
            self.fa.column(azon, anchor=igazit, stretch=(azon == "nev"))
        self.fa.grid(row=0, column=0, sticky="nsew")
        self.fa.tag_configure("ajanlott", foreground=SZIN["siker"])
        self.fa.tag_configure("ai", foreground=SZIN["halvany2"])
        self.fa.bind("<Double-1>", self._dupla_kattintas)
        self.fa.bind("<Configure>", lambda e: self._fa_szelesseg_igazitas())
        # Más felbontás más forráskonténert jelenthet (webm vs mp4), amitől az
        # automatikus beállítás eredménye is változik.
        self.fa.bind("<<TreeviewSelect>>", lambda e: self._minoseg_osszefoglalo())

        gorgeto = ttk.Scrollbar(doboz, orient="vertical", command=self.fa.yview)
        gorgeto.grid(row=0, column=1, sticky="ns", padx=(px(2), 0))
        self.fa.configure(yscrollcommand=gorgeto.set)

        self.minoseg_ures = tk.Label(
            doboz, bg=SZIN["panel"], fg=SZIN["halvany2"], font=(BETU, 10),
            justify="center", text=self.URES_SZOVEG, compound="top", pady=px(6),
            image=ikon_kep("letoltes", 26, SZIN["keret2"]) or "")
        self._ures_mutatasa(self.URES_SZOVEG)

    def _ures_mutatasa(self, szoveg):
        """Üres táblázat helyett magyarázat (szöveg nélkül: a táblázat látszik)."""
        if szoveg:
            self.minoseg_ures.config(text=szoveg)
            self.minoseg_ures.place(relx=0, rely=0, relwidth=1, relheight=1)
        else:
            self.minoseg_ures.place_forget()

    def _dupla_kattintas(self, esemeny):
        """Dupla kattintás egy soron: letöltés. Futó letöltésnél nem csinál
        semmit - a gomb ilyenkor a megszakítást jelentené."""
        if self.elemezve and not self.fut and self.fa.identify_row(esemeny.y):
            self._letoltes_inditasa()

    def _minoseg_osszefoglalo(self):
        """A kiválasztott sor következménye: konténer, sávok, fájlnév-jelölés."""
        fmt = self._valasztott_formatum() if self.elemezve else None
        if not fmt:
            self._konteneres_felirat_frissites()
            self._allapot_sugo("")
            return
        if self.mod == "zene":
            self._konteneres_felirat_frissites()
            self._allapot_sugo(
                f"MP3 · forrás: {fmt['forras']}, a legjobb elérhető" if fmt["minoseg"]
                else "az eredeti hangsáv, újrakódolás nélkül")
            return
        # Az automatikus sorba mindig az automatikus eredménye kerül, akkor is,
        # ha épp kézi választás van érvényben.
        self._konteneres_felirat_frissites(
            konteneres_es_hang(fmt, "auto", self.nyelv)[0])
        konteneres, hang = konteneres_es_hang(fmt, self.konteneres, self.nyelv)
        kodek = fmt["kodek"] if fmt["kodek"] not in ("", "?", "–") else "kép"
        szoveg = f"{konteneres.upper()} · érintetlen {kodek}"
        szoveg += f" + {hang_leiras(hang)}" if hang else " és hang"
        if self.mod == "vr":
            szoveg += f" · {self.vr['utotag'] if self.vr else '_3D_SBS'}"
        self._allapot_sugo(szoveg)

    def _allapot_sugo(self, szoveg):
        self.sugo_cimke.config(text=szoveg)

    # -- akciósáv ------------------------------------------------------------

    def _akciosav_epites(self):
        self.akciosav = kulso = tk.Frame(self, bg=SZIN["hatter"], padx=px(20))
        kulso.grid(row=1, column=0, sticky="ew")
        kartya = self._kartya(kulso, 14, 12)
        kartya.pack(fill="x")
        keret = kartya.belso
        keret.grid_columnconfigure(1, weight=1)

        self.letoltes_gomb = Gomb(keret, "Letöltés", self._letoltes_inditasa,
                                  "elsodleges", meret=12, vastag=True,
                                  ikon="letoltes", padx=24, pady=11, width=11)
        self.letoltes_gomb.grid(row=0, column=0, sticky="w")

        jobb = tk.Frame(keret, bg=SZIN["panel"])
        jobb.grid(row=0, column=1, sticky="ew", padx=px(18))
        jobb.grid_columnconfigure(0, weight=1)
        self.haladas_cimke = self._cimke(jobb, "Készen áll.", 10, SZIN["szoveg"],
                                         anchor="w")
        self.haladas_cimke.grid(row=0, column=0, sticky="ew")
        self.sugo_cimke = self._cimke(jobb, "", 9, SZIN["halvany2"])
        self.sugo_cimke.grid(row=0, column=1, sticky="e")
        self._sav_stilus = "Fo.Horizontal.TProgressbar"
        self.haladas = ttk.Progressbar(jobb, style="Nulla.Horizontal.TProgressbar",
                                       mode="determinate", maximum=100)
        self.haladas.grid(row=1, column=0, columnspan=2, sticky="ew",
                          pady=(px(9), 0))

        self.mappa_gomb = Gomb(keret, "Mappa", self._mappa_megnyitas, "masodlagos",
                               ikon="mappa")
        self.mappa_gomb.grid(row=0, column=2, sticky="e")

    # -- napló ---------------------------------------------------------------

    # A naplósorok elején álló jel -> (ikon, szín). A naplófájlba a jel kerül, az
    # ablakban a hozzá illő vonalas ikon látszik.
    NAPLO_JELEK = {
        "✅": ("pipa", "siker"), "🔎": ("pipa", "siker"),
        "❌": ("hiba", "hiba"), "⛔": ("bezar", "hiba"),
        "⚠️": ("figyelem", "figyelem"), "↻": ("ujra", "figyelem"),
        "↩️": ("ujra", "figyelem"), "ℹ️": ("info", "halvany2"),
        "🔍": ("kereses", "kiemel2"), "📹": ("video", "kiemel2"),
        "🎬": ("film", "kiemel2"), "🎵": ("zene", "kiemel2"),
        "🥽": ("vr", "lila"), "✂️": ("olló", "kiemel2"),
        "📃": ("lista", "kiemel2"), "⬇️": ("letoltes", "kiemel2"),
    }

    def _naplo_epites(self):
        # A tk.Frame padx/pady-ja egyetlen távolság (a pack/grid-é lehet tuple),
        # ezért az alsó margót a grid adja.
        self.naplo_keret = tk.Frame(self, bg=SZIN["hatter"], padx=px(20))
        self.naplo_keret.grid(row=2, column=0, sticky="nsew", pady=(px(10), px(4)))
        self.naplo_keret.grid_columnconfigure(0, weight=1)
        self.naplo_keret.grid_rowconfigure(0, weight=1)

        kartya = self._kartya(self.naplo_keret, 6, 6)
        kartya.grid(row=0, column=0, sticky="nsew")
        doboz = kartya.belso
        doboz.grid_columnconfigure(0, weight=1)
        doboz.grid_rowconfigure(0, weight=1)

        margo = px(26)
        self.naplo = tk.Text(doboz, font=(BETU, 9), bg=SZIN["panel"],
                             fg=SZIN["halvany"], relief="flat", bd=0,
                             padx=px(8), pady=px(4), state="disabled", wrap="word",
                             height=3, highlightthickness=0, cursor="arrow",
                             spacing1=px(2), spacing3=px(2), tabs=(margo,),
                             insertbackground=SZIN["szoveg"],
                             selectbackground=SZIN["keret2"],
                             selectforeground=SZIN["szoveg"])
        self.naplo.grid(row=0, column=0, rowspan=2, sticky="nsew")
        gorgeto = ttk.Scrollbar(doboz, orient="vertical", command=self.naplo.yview)
        gorgeto.grid(row=0, column=2, rowspan=2, sticky="ns", padx=(px(2), 0))
        self.naplo.configure(yscrollcommand=gorgeto.set)

        gombok = tk.Frame(doboz, bg=SZIN["panel"])
        gombok.grid(row=0, column=1, sticky="n")
        for felirat, ikon, parancs in (("Naplófájl", "naplo", self._naplo_megnyitas),
                                       ("Törlés", "torles", self._naplo_torles)):
            Gomb(gombok, felirat, parancs, "csendes", meret=9, ikon=ikon, padx=10,
                 pady=4).pack(fill="x")

        # Átméretezéskor is az utolsó sor maradjon látható, ne félbevágva.
        self.naplo.bind("<Configure>", lambda e: self.naplo.see("end"))
        self.naplo.tag_configure("sor", lmargin2=margo)
        self.naplo.tag_configure("ujresz", spacing1=px(10))
        for szin in ("siker", "hiba", "figyelem", "halvany2", "kiemel2", "lila",
                     "szoveg"):
            self.naplo.tag_configure(szin, foreground=SZIN[szin])
        self.naplo.tag_configure("ikon", font=(IKON_BETU, 9))

    def _beallitasok_alkalmazasa(self):
        b = self.beallitas
        if b.get("mappa"):
            self.mappa_valtozo.set(b["mappa"])
        if b.get("mod") in ("zene", "video", "vr"):
            self.mod = self.mod_kert = b["mod"]
        if b.get("konteneres") in self.konteneres_nevek:
            self.konteneres = b["konteneres"]
            self.konteneres_valtozo.set(self.konteneres_nevek[self.konteneres])
        self._felulet_allapot(False)

    def _beallitasok_mentese(self):
        # Az ablakon keresztül megy, hogy a többi beállítás (pl. a frissítési
        # értesítés kapcsolója) ne vesszen el a mentéskor.
        self.alk.beallitasok_mentese(mappa=self.mappa_valtozo.get(),
                                     mod=self.mod_kert, konteneres=self.konteneres)

    # ------------------------------------------------------- alap segédek --

    def _leallt(self):
        """A lapot bezárták, vagy az egész ablak megszűnt."""
        return self._lezarva or self.alk._destroyed

    def _fo_szalon(self, fv, *argumentumok):
        """Tkinter nem szálbiztos: minden widget-művelet a fő szálon fut."""
        if not self._leallt():
            self.alk._fo_szalon(fv, *argumentumok, lap=self)

    def _fajlnaplo(self, szoveg):
        """Csak a naplófájlba, a lap azonosítójával megjelölve."""
        fajlba_naplo(szoveg, self.naplo_cimke)

    def _log(self, szoveg, csak_fajlba=False):
        """A napló mindig fájlba is megy - a hibakereséshez ez a forrás.

        A lapazonosító azért kerül a fájlba, mert több lap egyszerre is
        tölthet, és a sorok különben összekeverednének."""
        self._fajlnaplo(szoveg.strip("\n") if szoveg.strip() else szoveg)
        if not csak_fajlba:
            self.naplo_kiiras(szoveg)

    def naplo_kiiras(self, szoveg):
        """Csak a lap napló-ablakába ír; a fájlba a hívó írt már.

        Az ablak ezen keresztül tudja minden nyitott lapra kiírni a közös
        üzeneteket (pl. az eszközök letöltését)."""
        ikon, szin, tartalom = "", "halvany2", szoveg.strip()
        for jel, (ikonnev, jelszin) in self.NAPLO_JELEK.items():
            if tartalom.startswith(jel):
                ikon, szin = IKON[ikonnev], jelszin
                tartalom = tartalom[len(jel):].strip()
                break
        # A hiba, a siker és a figyelmeztetés szövege is színes, a többi semleges.
        szovegszin = szin if szin in ("siker", "hiba", "figyelem") else (
            "szoveg" if ikon and szin != "halvany2" else "halvany2" if not ikon else "")
        reszek = ("sor", "ujresz") if szoveg.startswith("\n") else ("sor",)

        def frissit():
            # Ha a felhasználó épp visszagörgetett olvasni, ne rántsuk el.
            alul = self.naplo.yview()[1] > 0.98
            self.naplo.config(state="normal")
            # A soremelés az új sor elé kerül, így nem marad üres sor a végén.
            if self.naplo.compare("end-1c", "!=", "1.0"):
                self.naplo.insert("end", "\n")
            self.naplo.insert("end", ikon, reszek + ("ikon", szin),
                              f"\t{tartalom}", reszek + (szovegszin,))
            sorok = int(self.naplo.index("end-1c").split(".")[0])
            if sorok > 500:
                self.naplo.delete("1.0", f"{sorok - 500}.0")
            if alul:
                self.naplo.see("end")
            self.naplo.config(state="disabled")
        self._fo_szalon(frissit)

    def _naplo_torles(self):
        self.naplo.config(state="normal")
        self.naplo.delete("1.0", "end")
        self.naplo.config(state="disabled")

    def _haladas_beallit(self, szazalek=None, szoveg=None, stilus=None):
        """Haladásjelző frissítése (a hívó lehet háttérszál)."""
        def frissit():
            if stilus:
                self._sav_stilus = stilus
            if szazalek is None:
                if str(self.haladas["mode"]) != "indeterminate":
                    self.haladas.config(mode="indeterminate", value=0,
                                        style="Varo.Horizontal.TProgressbar")
                    self.haladas.start(14)
            else:
                if str(self.haladas["mode"]) == "indeterminate":
                    self.haladas.stop()
                    self.haladas.config(mode="determinate")
                ertek = max(0, min(100, szazalek))
                self.haladas.config(value=ertek, style=self._sav_stilus if ertek
                                    else "Nulla.Horizontal.TProgressbar")
            if szoveg is not None:
                self.haladas_cimke.config(text=szoveg)
            # A lapfül is mutassa a százalékot, hogy másik lapról is látszódjon.
            if szazalek is not None and self.letolt_fut:
                self.lap_szazalek = max(0.0, min(100.0, szazalek))
            self._ful_frissites()
        self._fo_szalon(frissit)

    def _haladas_fojtott(self, szazalek, szoveg):
        """Másodpercenként legfeljebb ~8 frissítés, hogy ne fulladjon a felület."""
        most = time.monotonic()
        if most - self._haladas_utolso < 0.12:
            return
        self._haladas_utolso = most
        self._haladas_beallit(szazalek, szoveg)

    # ------------------------------------------------------------ eszközök --

    def _eszkozok_keszen(self):
        """A letöltéshez mindegyik eszköz kell (egyesítés, mp3, ellenőrzés)."""
        for nev, exe in (("yt-dlp", YTDLP_EXE), ("ffmpeg", FFMPEG_EXE),
                         ("ffprobe", FFPROBE_EXE)):
            if not os.path.isfile(exe):
                self._log(f"⚠️ Az eszközök ({nev}) még letöltődnek, várj egy kicsit!")
                return False
        return True

    def eszkozok_elkeszultek(self):
        """Az ablak hívja, amikor a yt-dlp és társai használhatók."""
        if self._elemzes_varakozik:
            self._elemzes_varakozik = False
            self._elemzes_inditasa()

    # -------------------------------------------------------- felhasználói --

    def _vagolap_beillesztes(self):
        try:
            szoveg = self.clipboard_get()
        except tk.TclError:
            self._log("⚠️ A vágólapon nincs szöveg.")
            return
        # Több sornyi vágólapból (pl. egész üzenet) csak a link kell.
        link = re.search(r"https?://\S+", szoveg)
        self.url_mezo.set(link.group(0) if link else
                          url_rendbetetel(szoveg.strip().split("\n")[0]))
        self._elemzes_inditasa()

    def _idozito_torles(self):
        if self._elemzes_idozito:
            try:
                self.after_cancel(self._elemzes_idozito)
            except (ValueError, tk.TclError):
                pass
            self._elemzes_idozito = None

    def _url_valtozott(self, _=None):
        """Gépelés/beillesztés után rövid szünettel magától elemez.

        Így nem lehet elfelejteni az Elemzés gombot - ez volt a felület
        legnagyobb csapdája."""
        szoveg = self.url_mezo.get().strip()
        if szoveg == self._elozo_url_szoveg:
            return
        self._elozo_url_szoveg = szoveg
        self._idozito_torles()
        self._elemzes_utemezes()

    def _elemzes_utemezes(self):
        """Elemzés rövid várakozás után, ha a mezőben új, értelmes link áll."""
        url = url_rendbetetel(self.url_mezo.get())
        if self.fut or not url.startswith("http") or len(url) < 15:
            return
        if url not in (self.lekerdezett_url, self._elemzett_url):
            self._elemzes_idozito = self.after(900, self._elemzes_inditasa)

    def _url_utolagos_ellenorzes(self):
        """Művelet végén: ha közben új linket írtak be, azt is elemezzük."""
        self._idozito_torles()
        self._elemzes_utemezes()

    def _mappa_valasztas(self):
        mappa = filedialog.askdirectory(initialdir=self.mappa_valtozo.get())
        if mappa:
            self.mappa_valtozo.set(os.path.normpath(mappa))
            self._beallitasok_mentese()

    def _mappa_megnyitas(self):
        mappa = self.utolso_mappa or self.mappa_valtozo.get()
        try:
            if self.utolso_fajl and os.path.isfile(self.utolso_fajl):
                # A mappában rögtön az elkészült fájl legyen kijelölve. Az
                # explorer saját szabályai szerint kell idézni, lista nem jó.
                subprocess.Popen(f'explorer /select,"{self.utolso_fajl}"',
                                 env=tiszta_kornyezet())
                return
            os.makedirs(mappa, exist_ok=True)
            os.startfile(mappa)
        except OSError as e:
            messagebox.showerror("Mappa", f"Nem sikerült megnyitni:\n{mappa}\n\n{e}")

    def _naplo_megnyitas(self):
        if not os.path.isfile(NAPLO_FAJL):
            messagebox.showinfo("Napló", f"A naplófájl még nem jött létre.\n\n{NAPLO_FAJL}")
            return
        try:
            os.startfile(NAPLO_FAJL)
        except OSError as e:
            messagebox.showerror("Napló", f"Nem sikerült megnyitni:\n{NAPLO_FAJL}\n\n{e}")

    def _szakasz_valtozott(self):
        be = self.szakasz_valtozo.get() and self.elemezve
        hossz = (self.video_hossz or 0) if self.elemezve else 0
        kezd = ido_ertelmezes(self.szakasz_kezd.get())
        veg = ido_ertelmezes(self.szakasz_veg.get())
        if kezd is None or veg is None or not hossz or veg > hossz or kezd >= veg:
            # Alapból a videó egy negyedét ajánljuk fel - így rögtön látszik,
            # mit csinál a csúszka.
            kezd, veg = int(hossz * 0.25), int(hossz * 0.5)
        if be:
            self.szakasz_mezok.pack(side="right")
            if hossz:                    # ismeretlen hossznál csak a mezők élnek
                self.szakasz_sav.pack(fill="x", pady=(px(6), 0))
        else:
            self.szakasz_mezok.pack_forget()
            self.szakasz_sav.pack_forget()
        self._naplo_utemezes()
        self.szakasz_sav.beallit(hossz, kezd, veg, ertesit=bool(be and hossz))
        self.szakasz_sav.engedelyez(be)
        # Ki-/bekapcsoláskor a méret oszlop is visszavált a teljes méretre.
        self._meret_oszlop_frissites()

    def _felulet_allapot(self, elemezve):
        """Elemzés előtt minden vezérlő szürke: nincs mit beállítani rajtuk."""
        self.elemezve = elemezve
        allapot = "normal" if elemezve else "disabled"
        for gomb in self.mod_gombok.values():
            gomb.config(state=allapot)
        self._mod_valtas(self.mod)
        self.szakasz_kapcsolo.config(state=allapot)
        self.minden_kapcsolo.config(state=allapot)
        # A lista-kapcsoló csak akkor látszik, ha a link tényleg listára mutat.
        if elemezve and self.lista_jelleg:
            self.playlist_kapcsolo.pack(side="left", padx=(px(22), 0))
        else:
            self.playlist_kapcsolo.pack_forget()
        if not self.letolt_fut:
            self.letoltes_gomb.config(state=allapot)
        self.konteneres_lista.config(state="readonly" if elemezve else "disabled")
        self._szakasz_valtozott()

    # --------------------------------------------------------- elemzés -----

    def _elemzes_gomb_nyomas(self):
        """Az Elemzés gomb elemzés közben Mégse gombként működik."""
        if self.fut and not self.letolt_fut:
            self._megallitas()
        else:
            self._elemzes_inditasa()

    def _elemzes_inditasa(self):
        self._idozito_torles()
        url = url_rendbetetel(self.url_mezo.get())
        if not url:
            messagebox.showwarning("Hiányzó link", "Illeszd be a videó linkjét!")
            return
        self.url_mezo.set(url)
        self._elozo_url_szoveg = url
        if not url.startswith(("http://", "https://")):
            messagebox.showwarning("Hibás link",
                                   "Ez nem érvényes link.\n"
                                   "Példa: https://www.youtube.com/watch?v=XXXXXXXX")
            return
        if self.fut:
            # Futás közben beírt új link: a művelet végén magától sorra kerül.
            if url != self._elemzett_url:
                self._log("ℹ️ Az új linket a mostani művelet után elemzem.")
            return
        if not self.alk.eszkozok_keszen:
            self._elemzes_varakozik = True
            self._haladas_beallit(None, "Várakozás az eszközök letöltésére…")
            self._log("ℹ️ Az eszközök még letöltődnek, az elemzés utána magától indul.")
            return

        self.fut = True
        self._megszakitva = False
        self._elemzett_url = url
        self.elemzes_gomb.config(text="Mégse")
        self.elemzes_gomb.stilus_valt("veszely")
        self._allapot("elemzes")
        self._haladas_beallit(None, "Videó adatainak lekérdezése…",
                              "Fo.Horizontal.TProgressbar")
        self._formatumok_torlese()
        self.munkaszal = threading.Thread(target=self._elemzes_worker, args=(url,),
                                          daemon=True)
        self.munkaszal.start()

    def _formatumok_torlese(self):
        self.adat = self.info = self.vr = None
        self.lista = {"video": [], "vr": [], "zene": []}
        self.nyelvek, self.nyelv = [], None
        self.lista_jelleg = None
        self.video_hossz = None
        self.lekerdezett_url = None
        self.lap_cim = ""
        self.fa.delete(*self.fa.get_children())
        self.minoseg_info.config(text="")
        self._ures_mutatasa("Elemzés…")
        self.info_kartya.grid_remove()
        self._kep_torles()
        self._felulet_allapot(False)
        self._naplo_utemezes()

    def _lekerdezes(self, url):
        """Teljes elemzés. -> (adat, hiba)

        Az adat: {"url", "info", "vr", "sik_info"}; a "sik_info" VR-videónál a
        lapos (2D) változat külön lekérdezése."""
        def keres(kliens=KLIENS_VR):
            return formatumok_lekerese(url, lap=self.naplo_cimke, kliens=kliens,
                                       indult=self._folyamat_be)

        info, hiba = keres()
        if self._megszakitva:
            return None, "Megszakítva."
        if hiba and hiba not in VEGLEGES_HIBAK:
            # A leggyakoribb ok, hogy a YouTube változtatott valamit, és ehhez
            # új yt-dlp kell. Ha nem ez az, a második próba akkor is segíthet.
            self._log(f"⚠️ {hiba}")
            self._log("↻ Újrapróbálom, közben megnézem, van-e újabb yt-dlp…")
            ytdlp_frissites(self._log, mentoov=True)
            if self._megszakitva:
                return None, "Megszakítva."
            info, hiba = keres()
        elif info and csonka_formatumlista(info):
            self._log("↻ A YouTube csak gyenge minőséget adott ki, újrakérdezem…")
            uj, _ = keres()
            if uj and len(uj.get("formats") or []) > len(info.get("formats") or []):
                info = uj
        if self._megszakitva:
            return None, "Megszakítva."
        if hiba or not info:
            return None, hiba or "Ismeretlen hiba."

        adat = {"url": url, "info": info, "vr": vr_adatok(info), "sik_info": None}
        if adat["vr"]:
            self._haladas_beallit(None, "VR-videó: a lapos (2D) változat keresése…")
            adat["sik_info"], _ = keres(KLIENS_SIK)
            if self._megszakitva:
                return None, "Megszakítva."
        return adat, None

    def _elemzes_worker(self, url):
        try:
            self._log(f"\n🔍 Elemzés: {url}")
            adat, hiba = self._lekerdezes(url)
            if self._megszakitva:
                self._haladas_beallit(0, "Elemzés megszakítva.")
                return
            if not adat:
                self._log(f"❌ {hiba}")
                self._allapot("hiba")
                self._haladas_beallit(0, "Az elemzés nem sikerült – lásd a naplót.")
                return
            self._fo_szalon(self._elemzes_atvetel, adat)
            self._allapot("kesz_elemzes")
            self._haladas_beallit(0, "Készen áll a letöltésre.")
        except Exception as e:
            self._log(f"❌ Váratlan hiba az elemzés közben: {e}")
            self._fajlnaplo(traceback.format_exc())
            self._allapot("hiba")
            self._haladas_beallit(0, "Az elemzés nem sikerült – lásd a naplót.")
        finally:
            self.process = None

            def vege():
                self.fut = False
                self.elemzes_gomb.config(text="Elemzés")
                self.elemzes_gomb.stilus_valt("elsodleges")
                if not self.elemezve:
                    self._ures_mutatasa(self.URES_SZOVEG)
                self._url_utolagos_ellenorzes()
            self._fo_szalon(vege)

    @staticmethod
    def _lista_jellege(url, info):
        """"csak" = a link maga egy lista, "is" = egy videó linkje, ami listához
        is tartozik, None = nincs lista."""
        if (info.get("playlist_count") or info.get("n_entries") or 0) > 1:
            return "csak"
        return "is" if re.search(r"[?&]list=", url) else None

    def _elemzes_atvetel(self, adat):
        """Az elemzés eredményének átvétele és kiírása (fő szál)."""
        info = adat["info"]
        self.adat, self.info, self.vr = adat, info, adat["vr"]
        self.lekerdezett_url = adat["url"]
        hossz = info.get("duration")
        self.video_hossz = int(hossz) if hossz else None
        self.lista_jelleg = self._lista_jellege(adat["url"], info)
        cim = info.get("title") or "?"
        self.lap_cim = (info.get("playlist_title") if self.lista_jelleg == "csak"
                        else None) or cim
        self.nyelvek = hang_nyelvek(info.get("formats") or [])
        self.nyelv = None
        self.lista = valasztekok(adat, self.minden_valtozo.get())

        # Új videónál az előző részlet-kijelölés és lista-pipa már nem érvényes.
        self.szakasz_valtozo.set(False)
        self.playlist_valtozo.set(self.lista_jelleg == "csak")
        db = info.get("playlist_count") or info.get("n_entries")
        self.playlist_kapcsolo.config(
            text="Teljes lejátszási lista"
                 + (f" ({db} elem)" if self.lista_jelleg == "csak" and db else ""))

        self.mod = self.mod_kert
        if self.mod == "video" and self.vr:
            self.mod = "vr"
        if self.mod != "zene" and not self.lista[self.mod]:
            self.mod = "zene"

        self._elemzes_naplozasa(cim, hossz, db)
        self._elemzes_megjelenites()
        threading.Thread(target=self._boritokep_elonezet, args=(info,),
                         daemon=True).start()

    def _elemzes_naplozasa(self, cim, hossz, db):
        info = self.info
        self._log(f"📹 {cim}" + (f"  ·  {ido_formazas(hossz)}" if hossz else ""))
        if self.lista_jelleg == "csak":
            self._log(f"📃 Ez egy lejátszási lista ({db} elem), az egész letöltődik. A "
                      f"minőséget az első videó alapján választod, és mindegyikre "
                      f"érvényes.")
        elif self.lista_jelleg == "is":
            self._log("ℹ️ A link egy lejátszási listához is tartozik; ha az egész "
                      "kell, pipáld be lent.")
        videok = self.lista[self.mod] if self.mod != "zene" else self.lista["video"]
        if videok:
            self._log(f"🎬 Legjobb kép: {videok[-1]['leiras']}")
        hang = legjobb_hang(info.get("formats") or [], mp4_baratsagos=False)
        if hang:
            self._log(f"🎵 Legjobb hang: {hang_leiras(hang)}")
        if self.nyelvek:
            self._log(f"ℹ️ {len(self.nyelvek)} hangsáv választható; alapból az eredeti "
                      f"({self.nyelvek[0][1]}).")
        if self.vr:
            self._log(f"🥽 {self.vr['nev']} videó: a VR mód a valódi, szemüvegbe való "
                      f"képet tölti le. A Videó mód a lapos (2D) változatot.")
        elif self.mod == "vr":
            self._log("ℹ️ Ez nem gömbvetületű VR-videó: a fájl _3D_SBS jelölést kap, "
                      "ami akkor helyes, ha a képen a két szem egymás mellett van.")
        if not videok:
            self._log("ℹ️ Ezen a linken csak hang van.")
        # A legnagyobb felbontások nem azonnal készülnek el a YouTube-on.
        if info.get("live_status") == "is_live":
            self._log("ℹ️ Ez élő adás: a felvétel mostantól a Leállítás gombig (vagy az "
                      "adás végéig) tart, és utána lejátszható fájlként elmenti.")
        elif info.get("live_status") == "post_live":
            self._log("⚠️ Az adás most ért véget, a YouTube még feldolgozza. Néhány óra "
                      "múlva jobb minőségben is elérhető lehet.")
        elif (info.get("extractor_key") == "Youtube" and info.get("timestamp")
              and 0 < time.time() - info["timestamp"] < 12 * 3600):
            self._log("ℹ️ Friss feltöltés: a YouTube a 4K/8K változatot néha csak órák "
                      "múlva teszi közzé.")

    def _elemzes_megjelenites(self):
        info = self.info
        self.cim_cimke.config(text=self.lap_cim)

        reszek = []
        if info.get("uploader"):
            reszek.append(info["uploader"])
        if self.lista_jelleg == "csak":
            reszek.append(f"első videó: {info.get('title')}")
        if self.video_hossz:
            reszek.append(ido_formazas(self.video_hossz))
        if info.get("view_count"):
            reszek.append(f"{info['view_count']:,}".replace(",", " ") + " megtekintés")
        self.alcim_cimke.config(text="  ·  ".join(reszek))

        for w in self.jelveny_sor.winfo_children():
            w.destroy()
        if info.get("live_status") == "is_live":
            self._jelveny("ÉLŐ", SZIN["hiba"])
        if self.vr:
            self._jelveny(self.vr["nev"], SZIN["lila"])
        videok = self.lista["vr"] or self.lista["video"]
        if videok:
            legjobb = videok[-1]
            self._jelveny(legjobb["nev"].split(" · ")[0].upper(), SZIN["siker"])
            self._jelveny(legjobb["felbontas"], SZIN["halvany"])
            self._jelveny(legjobb["kodek"], SZIN["halvany"])
            if legjobb["hdr"]:
                self._jelveny("HDR", SZIN["lila"])

        self.info_kartya.grid(row=self._info_sor, column=0, sticky="ew",
                              pady=(px(10), 0))
        self._naplo_utemezes()
        if self.nyelvek:
            self.nyelv_lista.config(values=[
                f"Eredeti ({nev})" if eredeti else nev
                for _, nev, eredeti in self.nyelvek])
            self.nyelv_lista.current(0)
        self._felulet_allapot(True)

    def _valasztek_frissites(self):
        """Hangsáv vagy "minden kodek" váltása után a táblázat újraépítése."""
        if self.adat:
            self.lista = valasztekok(self.adat, self.minden_valtozo.get(), self.nyelv)
            self._lista_feltoltes()
            self._minoseg_osszefoglalo()

    # -- minőséglista (módtól függő tartalommal) --

    def _aktualis_lista(self):
        """A most érvényes választéklista: videónál a felbontások, zenénél a
        hangformátumok, VR módban VR-videónál csak a valódi VR-sávok."""
        return self.lista[self.mod]

    def _lista_feltoltes(self):
        """A táblázat feltöltése - a legjobb legfelül, eleve kijelölve."""
        self.fa.delete(*self.fa.get_children())
        lista = self._aktualis_lista()

        if self.mod == "zene":
            # Ugyanaz a táblázat, más jelentésű oszlopokkal (az FPS itt semmit
            # nem mondana, ezért elrejtjük).
            self.fa.configure(displaycolumns=("nev", "felbontas", "kodek", "meret"))
            fejlecek = (("nev", "Hangformátum", 190), ("felbontas", "Típus", 100),
                        ("kodek", "Forrás", 140), ("meret", "Méret", 125))
            sorok = [(f["nev"], f["tipus"], "", f["forras"], "", "") for f in lista]
        else:
            self.fa.configure(displaycolumns="#all")
            fejlecek = (("nev", "Minőség", 190), ("felbontas", "Felbontás", 110),
                        ("fps", "FPS", 60), ("kodek", "Kodek", 80),
                        ("bitrata", "Bitráta", 95),
                        # a "Részlet mérete" fejléc hosszabb, mint a "Méret"
                        ("meret", "Méret", 125))
            sorok = [(f["nev"], f["felbontas"], f["fps"], f["kodek"],
                      f["bitrata_szoveg"], "") for f in lista]
        for azon, cim, szelesseg in fejlecek:
            self.fa.heading(azon, text=cim)
            # A stretch-et minden feltöltésnél újra ki kell mondani: a lap
            # elrejtése/visszahozása után különben nem tölti ki a szélességet.
            self.fa.column(azon, width=px(szelesseg), stretch=(azon == "nev"))

        ajanlott = alap_sor(lista, self.mod)
        for i in reversed(range(len(sorok))):
            self.fa.insert("", "end", iid=str(i), values=sorok[i],
                           tags=("ajanlott",) if i == ajanlott
                           else ("ai",) if lista[i].get("ai") else ())
        if sorok:
            self.fa.selection_set(str(ajanlott))
            self.fa.focus(str(ajanlott))
            self.fa.see(str(len(sorok) - 1))
            self.fa.see(str(ajanlott))
            self._ures_mutatasa("")
            if self.mod == "zene":
                self.minoseg_info.config(
                    text=f"forrás: {lista[-1]['forras']} · a nagyobb MP3 bitráta "
                         f"nem ad többletet")
            else:
                self.minoseg_info.config(text=f"{len(lista)} választható")
        else:
            self.minoseg_info.config(text="")
            self._ures_mutatasa("Ehhez a linkhez nem találtam letölthető videót.\n"
                                "A Zene mód még működhet.")
        self._meret_oszlop_frissites()
        self.after_idle(self._fa_szelesseg_igazitas)

    def _fa_szelesseg_igazitas(self):
        """A névoszlop töltse ki a maradék helyet.

        A ttk.Treeview csak <Configure> eseményre osztja újra a szélességet, a
        lap elrejtése és visszahozása viszont nem vált ki ilyet - ezért a
        stretch magától nem elég, ki kell számolni."""
        try:
            teljes = self.fa.winfo_width()
            if teljes <= 10:
                return
            oszlopok = self.fa.cget("displaycolumns")
            if not oszlopok or str(oszlopok[0]) == "#all":
                oszlopok = self.fa.cget("columns")
            tobbi = sum(int(self.fa.column(o, "width"))
                        for o in oszlopok if str(o) != "nev")
            kell = max(px(150), teljes - tobbi - 4)
            # Csak érdemi eltérésnél írunk, különben a Configure önmagát hívná.
            if abs(int(self.fa.column("nev", "width")) - kell) > 2:
                self.fa.column("nev", width=kell)
        except (tk.TclError, ValueError):
            pass

    def _szakasz_arany(self):
        """A kijelölt részlet hossza a teljes videóhoz képest (0-1)."""
        if not self.szakasz_valtozo.get() or not self.elemezve:
            return 1.0
        hossz = self.video_hossz or 0
        kezd, veg = self.szakasz_sav.kezd, self.szakasz_sav.veg
        if not hossz or veg <= kezd:
            return 1.0
        return min(1.0, (veg - kezd) / hossz)

    def _meret_oszlop_frissites(self):
        """A méret oszlop mindig a TÉNYLEG letöltendő adagot mutassa: a képet a
        hozzá járó hanggal együtt, részletnél pedig csak a kijelölt szakaszt.

        Egy 24 órás videónál a 421 GB-os teljes méret semmit nem mond arról,
        hogy a kért 5 perc mekkora lesz - ezért a csúszka húzása közben élőben
        újraszámoljuk. (Becslés: a bitráta nem egyenletes a videó hosszában.)"""
        arany = self._szakasz_arany()
        reszlet = arany < 0.999
        self.fa.heading("meret", text="Részlet mérete" if reszlet else "Méret")
        for i, fmt in enumerate(self._aktualis_lista()):
            if not self.fa.exists(str(i)):
                continue
            teljes, becsult = fmt.get("meret"), reszlet
            if self.mod != "zene":
                if not teljes and fmt["bitrata"] and self.video_hossz:
                    teljes, becsult = fmt["bitrata"] * 125 * self.video_hossz, True
                hang = konteneres_es_hang(fmt, self.konteneres, self.nyelv)[1]
                if teljes and hang:
                    teljes += hang.get("filesize") or 0
            self.fa.set(str(i), "meret",
                        ("~ " if becsult else "") + meret_formazas(teljes * arany)
                        if teljes else "–")

    def _boritokep_elonezet(self, info):
        """Kis előnézeti kép az info-kártyára (ffmpeg-gel png-vé alakítva,
        mert a Tk csak png/gif-et tud). Ha nem sikerül, marad az ikon."""
        # Laponként és példányonként külön fájl: egyszerre is elemezhetnek.
        alap = os.path.join(APP_MAPPA, f"elonezet_{os.getpid()}_{self.azonosito}")
        nyers, png = alap + ".nyers", alap + ".png"
        try:
            url = info.get("thumbnail")
            for t in reversed(info.get("thumbnails") or []):
                if t.get("url") and (t.get("width") or 0) >= 320:
                    url = t["url"]
            if not url or not os.path.isfile(FFMPEG_EXE):
                return
            with open(nyers, "wb") as f:
                f.write(http_tartomany(url, timeout=20, probalkozas=2))
            meret = ":".join(str(px(n)) for n in self.KEP_MERET)
            # Lekerekített sarkok: a sarkokon kívül átlátszó.
            sarok = (f"format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*clip("
                     f"{px(7)}+0.5-hypot(max(abs(X-W/2+0.5)-W/2+{px(7)},0),"
                     f"max(abs(Y-H/2+0.5)-H/2+{px(7)},0)),0,1)'")
            kod, _, hiba = futtatas(
                [FFMPEG_EXE, "-y", "-hide_banner", "-loglevel", "error", "-i", nyers,
                 "-vf", f"scale={meret}:force_original_aspect_ratio=increase,"
                        f"crop={meret},{sarok}", "-frames:v", "1", "-update", "1", png], 30)
            if kod != 0:
                self._fajlnaplo(f"előnézeti kép sikertelen: {hiba.strip()[:200]}")
                return
            with open(png, "rb") as f:
                kep = f.read()

            def beallit():
                # Ha közben másik videót elemeztek, ez a kép már nem érvényes.
                if self.info is info:
                    self._boritokep = tk.PhotoImage(data=kep)
                    self.kep_cimke.config(image=self._boritokep, text="")
            self._fo_szalon(beallit)
        except Exception as e:
            self._fajlnaplo(f"előnézeti kép hiba: {e}")
        finally:
            csendes_torles(nyers)
            csendes_torles(png)

    # -------------------------------------------------------- letöltés -----

    def _valasztott_formatum(self):
        lista = self._aktualis_lista()
        if not lista:
            return None
        kijelolt = self.fa.selection()
        if not kijelolt:
            return lista[-1]
        try:
            return lista[int(kijelolt[0])]
        except (ValueError, IndexError):
            return lista[-1]

    def _szakasz_ellenorzes(self):
        """None = nincs szakasz, False = hibás megadás, egyébként (kezd, veg).

        A hívó `is False`-szal tesztel: a (0, 120) tuple igaz, de a 0 kezdet
        miatt könnyű elrontani."""
        if not self.szakasz_valtozo.get():
            return None
        kezd_szoveg = self.szakasz_kezd.get().strip()
        veg_szoveg = self.szakasz_veg.get().strip()
        if not kezd_szoveg and not veg_szoveg:
            messagebox.showwarning("Részlet", "Add meg a szakasz kezdetét és végét!\n"
                                              "Például: 3:00:00  →  3:20:00")
            return False

        kezd = 0 if not kezd_szoveg else ido_ertelmezes(kezd_szoveg)
        if kezd is None:
            messagebox.showwarning("Részlet", f"Érvénytelen kezdő időpont: {kezd_szoveg}\n"
                                              "Használható: 3:20:15 · 20:15 · 15")
            return False
        if not veg_szoveg:
            veg = self.video_hossz
            if not veg:
                messagebox.showwarning("Részlet", "Add meg a szakasz végét is!")
                return False
        else:
            veg = ido_ertelmezes(veg_szoveg)
            if veg is None:
                messagebox.showwarning("Részlet", f"Érvénytelen befejező időpont: {veg_szoveg}\n"
                                                  "Használható: 3:20:15 · 20:15 · 15")
                return False
        if veg <= kezd:
            messagebox.showwarning("Részlet", f"A vég ({ido_formazas(veg)}) nem lehet "
                                              f"korábban a kezdetnél ({ido_formazas(kezd)})!")
            return False
        if self.video_hossz and kezd >= self.video_hossz:
            messagebox.showwarning("Részlet", f"A kezdet ({ido_formazas(kezd)}) túl van "
                                              f"a videó végén ({ido_formazas(self.video_hossz)})!")
            return False
        if self.video_hossz and veg > self.video_hossz:
            self._log(f"⚠️ A megadott vég túllóg a videó hosszán, "
                      f"levágom {ido_formazas(self.video_hossz)}-ra.")
            veg = self.video_hossz
        return (kezd, veg)

    def _letoltes_inditasa(self):
        if self.letolt_fut:
            self._megallitas()
            return
        if self.fut:
            self._log("⚠️ Még fut az elemzés, egy pillanat…")
            return

        url = url_rendbetetel(self.url_mezo.get())
        if not url.startswith(("http://", "https://")):
            messagebox.showwarning("Hiányzó link", "Illeszd be a videó linkjét!")
            return
        self.url_mezo.set(url)
        if not self._eszkozok_keszen():
            return

        mappa = self.mappa_valtozo.get().strip().strip('"')
        if not mappa:
            messagebox.showwarning("Mentés helye", "Válaszd ki, hova mentsem a fájlt!")
            return
        mappa = os.path.abspath(os.path.expanduser(mappa))
        try:
            os.makedirs(mappa, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Mentés helye", f"Nem tudok írni ebbe a mappába:\n{mappa}\n\n{e}")
            return

        szakasz = self._szakasz_ellenorzes()
        if szakasz is False:
            return
        # A formátumazonosítók videónként egyediek: ha közben más linket írtak
        # be, a munkaszál újra lekérdezi őket - nem kell a felhasználót
        # visszaküldeni az Elemzés gombhoz.
        friss = self.lekerdezett_url == url
        info = self.info if friss else {}
        elo = info.get("live_status") == "is_live"
        if szakasz and elo:
            messagebox.showinfo(
                "Élő adás", "Élő adásból nem lehet részletet kivágni.\n\nKapcsold ki a "
                "„Csak egy részlet” kapcsolót: a felvétel a Leállítás gombig tart.")
            return
        playlist = self.playlist_valtozo.get()
        if szakasz and playlist:
            if not messagebox.askyesno(
                    "Részlet",
                    "Részlet letöltésénél a lista nem támogatott.\n"
                    "Csak egyetlen videó részlete töltődik le. Folytatod?"):
                return
            playlist = False
            self.playlist_valtozo.set(False)

        formatum = self._valasztott_formatum() if friss else None
        lista = self._aktualis_lista()
        terv = {
            "url": url,
            "mod": self.mod,
            "mappa": mappa,
            "playlist": playlist,
            "szakasz": szakasz,
            "formatum": formatum,
            "legjobb": bool(formatum) and formatum is lista[-1],
            "friss": friss,
            "konteneres": self.konteneres,
            "nyelv": self.nyelv if friss else None,
            "vr": self.vr if friss else None,
            "cim": info.get("title"),
            "azon": info.get("id"),
            "hossz": info.get("duration"),
            "elo": elo,
            "info": info,
        }
        self.utolso_mappa = mappa
        self._beallitasok_mentese()
        self._idozito_torles()

        self.fut = True
        self.letolt_fut = True
        self._megszakitva = False
        self.felvetel = elo and not playlist
        self.letoltes_gomb.config(text="Leállítás" if self.felvetel else "Megszakítás")
        self.letoltes_gomb.stilus_valt("veszely", "bezar")
        self.elemzes_gomb.config(state="disabled")
        self.lap_szazalek = 0.0
        self._haladas_beallit(None, "Indítás…", "Fo.Horizontal.TProgressbar")
        self._allapot("letoltes")
        self.munkaszal = threading.Thread(target=self._letoltes, args=(terv,),
                                          daemon=True)
        self.munkaszal.start()

    def _megallitas(self):
        """A futó letöltés vagy elemzés megszakítása."""
        if not self.fut:
            return
        # A jelzőt akkor is be kell állítani, ha épp nincs futó folyamat: a
        # saját szakasz-letöltő a Range kérések között ezt figyeli.
        self._megszakitva = True
        self._log("⛔ Felvétel leállítva." if self.felvetel
                  else "⛔ Letöltés megszakítva." if self.letolt_fut
                  else "⛔ Elemzés megszakítva.")
        self._allapot("megszakitva")
        # Külön szálon, mert a taskkill másodpercekig is várhat.
        threading.Thread(target=folyamat_leallitas, args=(self.process,),
                         daemon=True).start()

    def _folyamat_be(self, proc):
        """Az elindított folyamat bejegyzése, hogy a Megszakítás elérje.

        Ha a megszakítás épp az indítás pillanatában érkezett, a folyamatot
        utólag kell leállítani - különben végigfutna."""
        self.process = proc
        if self._megszakitva:
            folyamat_leallitas(proc)

    def _letoltes(self, terv):
        """Belépési pont: szakasz esetén a saját Range-letöltő, egyébként yt-dlp."""
        self.process = None
        siker = False
        try:
            # A listában nincs videónkénti választás, ahhoz nem kell lekérdezés.
            if not terv["playlist"] and (not terv["friss"] or not terv["formatum"]):
                if not self._formatum_biztositas(terv):
                    return

            if terv["szakasz"]:
                try:
                    if self._szakasz_letoltes(terv):
                        siker = True
                        return
                    if self._megszakitva:
                        return
                    self._log("↩️ A yt-dlp beépített szakaszolásával folytatom "
                              "(ez lassabb lehet).")
                except Exception as e:
                    if self._megszakitva:
                        return
                    self._log(f"↩️ A gyors szakaszletöltő itt nem használható ({e}), "
                              f"a yt-dlp vágja ki a részletet.")
                    self._fajlnaplo(traceback.format_exc())
            siker = self._letoltes_ytdlp(terv)
        except Exception as e:
            self._log(f"❌ Váratlan hiba: {e}")
            self._fajlnaplo(traceback.format_exc())
        finally:
            self.process = None
            self._letoltes_vege(siker)

    def _letoltes_vege(self, siker):
        if self._megszakitva:
            self._haladas_beallit(0, "Megszakítva.", "Fo.Horizontal.TProgressbar")
            self._allapot("megszakitva")
        elif siker:
            self._haladas_beallit(100, "Kész!", "Siker.Horizontal.TProgressbar")
            self._allapot("kesz")
        else:
            self._haladas_beallit(0, "Nem sikerült – nézd meg a naplót.",
                                  "Fo.Horizontal.TProgressbar")
            self._allapot("hiba")

        def vege():
            # A jelzők és a gomb együtt váltanak, a fő szálon: különben egy
            # épp ekkor érkező "Megszakítás" kattintás új letöltést indítana.
            self.fut = False
            self.letolt_fut = False
            self.letoltes_gomb.config(state="normal", text="Letöltés")
            self.letoltes_gomb.stilus_valt("elsodleges", "letoltes")
            self.elemzes_gomb.config(state="normal")
            self._url_utolagos_ellenorzes()
        self._fo_szalon(vege)

    def _formatum_biztositas(self, terv):
        """Letöltés előtti utolsó pillanatos lekérdezés, ha nincs friss lista.
        A tervet a legjobb minőséggel tölti ki. False, ha nem sikerült."""
        self._log("🔍 Formátumok lekérdezése a letöltés előtt…")
        adat, hiba = self._lekerdezes(terv["url"])
        if self._megszakitva:
            return False
        if not adat:
            self._log(f"❌ {hiba}")
            return False
        lista = valasztekok(adat, nyelv=terv["nyelv"])[terv["mod"]]
        if not lista:
            self._log("❌ Ehhez a linkhez nem találtam letölthető formátumot.")
            return False
        self._fo_szalon(self._elemzes_atvetel, adat)
        terv.update(formatum=lista[alap_sor(lista, terv["mod"])], vr=adat["vr"],
                    cim=adat["info"].get("title"), azon=adat["info"].get("id"),
                    hossz=adat["info"].get("duration"), info=adat["info"], friss=True)
        self.felvetel = (adat["info"].get("live_status") == "is_live"
                         and not terv["playlist"])
        self._log(f"🎬 A legjobb minőséget használom: {terv['formatum']['leiras']}")
        return True

    def _cel_foglalas(self, terv, ext):
        """A kész fájl útvonala, a mappában még nem létező néven."""
        eleje = vege = ""
        if terv["mod"] != "zene" and terv["formatum"]["jel"]:
            eleje = f" [{terv['formatum']['jel']}]"
        if terv["szakasz"]:
            eleje += f"_[{ido_cimke(terv['szakasz'])}]"
        if terv["mod"] == "vr":
            # Mindig a név legvégén: a VR-lejátszók onnan ismerik fel a vetületet.
            vege = terv["vr"]["utotag"] if terv["vr"] else "_3D_SBS"
        vege += f".{ext}"
        # A Windows útvonalkorlátja 260 karakter, és az ideiglenes nevek hosszabbak.
        hely = 190 - len(terv["mappa"]) - len(eleje) - len(vege)
        cim = fajlnev_tisztitas(terv["cim"], max(20, min(120, hely)))
        return utvonal_foglalas(terv["mappa"], cim + eleje, vege)

    def _fajl_ellenorzes(self, fajl, terv):
        """A kész fájl átvizsgálása: tényleg azt kapta-e a felhasználó, amit
        választott. A 0 kilépési kód ezt nem bizonyítja."""
        try:
            kod, ki, hiba = futtatas(
                [FFPROBE_EXE, "-v", "error", "-of", "json", "-show_entries",
                 "format=duration,size:stream=codec_type,codec_name,width,height,"
                 "avg_frame_rate,color_transfer,channels:"
                 "stream_disposition=attached_pic", fajl], 60)
            adat = json.loads(ki) if kod == 0 else {}
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            self._fajlnaplo(f"ellenőrzés nem futott le: {e}")
            return True
        if not adat:
            self._log(f"❌ A kész fájl hibás: {hiba.strip()[:200]}")
            return False
        savok = adat.get("streams") or []
        kep = next((s for s in savok if s.get("codec_type") == "video"
                    and not (s.get("disposition") or {}).get("attached_pic")), None)
        hang = next((s for s in savok if s.get("codec_type") == "audio"), None)
        hossz = float((adat.get("format") or {}).get("duration") or 0)
        meret = int((adat.get("format") or {}).get("size") or 0)

        video_kell = terv["mod"] != "zene"
        hang_kell = not video_kell or bool(
            terv.get("hang_id") or (terv["formatum"].get("sajat_hang")
                                    and not terv["formatum"].get("ismeretlen")))
        if (video_kell and not kep) or (hang_kell and not hang):
            self._log("❌ A kész fájlból hiányzik a " + ("kép" if video_kell and not kep
                                                         else "hang") + "sáv!")
            return False

        reszek = []
        if video_kell:
            hdr = kep.get("color_transfer") in ("smpte2084", "arib-std-b67")
            szaml, _, nevezo = str(kep.get("avg_frame_rate") or "").partition("/")
            fps = (float(szaml) / float(nevezo)
                   if nevezo.isdigit() and int(nevezo) and szaml.isdigit() else 0)
            reszek.append(f"{kep.get('width')}×{kep.get('height')} "
                          f"{str(kep.get('codec_name')).upper()}"
                          + (" HDR" if hdr else "") + (f" {fps:.0f} fps" if fps else ""))
        if hang:
            reszek.append(f"{str(hang.get('codec_name')).upper()} "
                          + {1: "mono", 2: "sztereó", 6: "5.1"}.get(
                              hang.get("channels"), f"{hang.get('channels')} csatorna"))
        if hossz:
            reszek.append(ido_formazas(hossz))
            if meret and video_kell:
                reszek.append(f"{meret * 8 / hossz / 1e6:.1f} Mbps")
        reszek.append(meret_formazas(meret))
        self._log(f"🔎 Ellenőrizve: {'  ·  '.join(reszek)}")

        vart = terv["formatum"].get("height") if video_kell else None
        if vart and (kep.get("height") or 0) < vart:
            self._log(f"⚠️ A kép {kep.get('height')} képpont magas, a kért {vart} helyett.")
        szakasz = terv["szakasz"]
        vart_hossz = szakasz[1] - szakasz[0] if szakasz else terv.get("hossz")
        if vart_hossz and hossz and hossz < vart_hossz - max(3, vart_hossz * 0.02):
            self._log(f"❌ A fájl rövidebb a vártnál: {ido_formazas(hossz)} a "
                      f"{ido_formazas(vart_hossz)} helyett. Töltsd le újra!")
            return False
        return True

    # ---- saját szakasz-letöltő (Range kérésekkel, csak a kért tartomány) ----

    def _boritokep_letoltes(self, info, cel):
        """Videó borítókép letöltése és jpg-vé alakítása. None, ha nem sikerült.

        A YouTube webp-et ad, amit az mp4 nem tud tárolni, ezért az ffmpeg-gel
        jpeg-re konvertáljuk. A kép hiánya nem hiba: a letöltés e nélkül is jó.
        """
        jeloltek = []
        if info.get("thumbnail"):
            jeloltek.append(info["thumbnail"])
        for t in reversed(info.get("thumbnails") or []):
            if t.get("url") and t["url"] not in jeloltek:
                jeloltek.append(t["url"])

        nyers = cel + ".nyers"
        for kep_url in jeloltek[:4]:
            if self._megszakitva:
                return None
            try:
                adat = http_tartomany(kep_url, timeout=30, probalkozas=2)
                if not adat:
                    continue
                with open(nyers, "wb") as f:
                    f.write(adat)
                # A -update 1 kell, hogy egyetlen képet írjon, ne képsorozatot.
                # A páratlan méretet a jpeg nem szereti, ezért lefelé kerekítünk.
                if self._ffmpeg_futtatas(["-i", nyers, "-vf",
                                          "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                                          "-frames:v", "1", "-update", "1",
                                          "-q:v", "2", cel], csendes=True):
                    self._fajlnaplo(f"borítókép kész: {kep_url[:120]}")
                    return cel
            except Exception as e:
                self._fajlnaplo(f"borítókép sikertelen ({kep_url[:80]}): {e}")
            finally:
                csendes_torles(nyers)
        self._log("   ⚠️ Borítóképet nem sikerült beágyazni (a fájl rendben van).")
        return None

    def _stream_url_frissites(self, url, stream, kliens):
        """Új aláírt URL kérése ugyanarra a formátumra (403/410 után)."""
        info, hiba = formatumok_lekerese(url, ["-f", str(stream.get("format_id"))],
                                         lap=self.naplo_cimke, kliens=kliens,
                                         indult=self._folyamat_be)
        if hiba or not info:
            self._fajlnaplo(f"URL frissítés sikertelen: {hiba}")
            return None
        for jelolt in (info.get("requested_formats") or [info]):
            if jelolt.get("url"):
                # Ugyanahhoz az azonosítóhoz más fájl is járhat (más kliens, újra
                # kódolt videó). Két fájl darabjait összekeverni tilos.
                regi, uj = stream.get("filesize"), jelolt.get("filesize")
                if regi and uj and regi != uj:
                    self._fajlnaplo(f"az új link más fájlra mutat ({regi} / {uj} byte)")
                    return None
                self._elerhetoseg_varasa([jelolt])
                return jelolt["url"]
        return None

    def _varakozas(self, mp):
        """Megszakítható várakozás."""
        hatarido = time.monotonic() + mp
        while not self._megszakitva and time.monotonic() < hatarido:
            time.sleep(0.1)

    def _elerhetoseg_varasa(self, streamek):
        """A YouTube friss linkjei néha csak pár másodperc múlva élnek, addig
        403-at adnak. A yt-dlp az időpontot az `available_at` mezőben közli."""
        varni = max((s.get("available_at") or 0 for s in streamek), default=0) \
            - time.time()
        if varni > 0:
            self._fajlnaplo(f"várakozás a linkek élesedésére: {varni:.1f} s")
            self._varakozas(min(varni + 0.3, 30))

    def _url_mentes(self, kozos, aktualis, indulas, hiba, cimke, forras_url,
                    stream, kliens):
        """Teendő 403/410 után: előbb rövid várakozás (a friss link lehet, hogy
        még nem él), utána új link. False, ha nincs több lehetőség.

        Az aláírt URL több GB letöltése közben lejárhat; az új linkkel onnan
        folytatjuk, ahol tartottunk. A hívó tartja a zárat."""
        if self._megszakitva:
            return False
        if kozos["url"] != aktualis or indulas < kozos["varva"]:
            return True               # egy másik szál közben már megoldotta
        if kozos["varasok"] < 2:
            kozos["varasok"] += 1
            self._varakozas(1.5)
        else:
            if not forras_url or kozos["frissitve"] >= 6:
                return False
            kozos["frissitve"] += 1
            self._log(f"   {cimke}: a letöltési link nem él ({hiba}), új link "
                      f"kérése… ({kozos['frissitve']}/6)")
            uj = self._stream_url_frissites(forras_url, stream, kliens)
            if not uj:
                return False
            kozos["url"], kozos["varasok"] = uj, 0
        kozos["varva"] = time.monotonic()
        return True

    def _szakasz_stream(self, stream, kezd, veg, cel, cimke, forras_url=None,
                        sulyok=(0.0, 1.0), kliens=KLIENS_ALAP):
        """Egy stream kért szakaszának letöltése sparse fájlba.

        -> a szakaszt nyitó kulcsképkocka ideje, vagy None, ha nem sikerült."""
        stream_url = stream.get("url")
        if not stream_url:
            return None
        alap_arany, arany_hossz = sulyok

        fejlec, teljes = http_tartomany_info(stream_url, 0, SZAKASZ_FEJLEC_MERET - 1)
        index = media_index_olvasas(fejlec)
        if not index:
            self._log(f"⚠️ {cimke}: nincs byte-index a streamben "
                      f"({stream.get('ext')}), így nem tudok részletet vágni.")
            return None

        # A fejlécnek (mp4: ftyp+moov+sidx, webm: EBML+Tracks+Cues) teljesen
        # meg kell lennie, hogy az ffmpeg értelmezni tudja a fájlt.
        if index["adat_kezd"] > len(fejlec):
            fejlec += http_tartomany(stream_url, len(fejlec), index["adat_kezd"] - 1)
        teljes = teljes or index.get("meret") or stream.get("filesize")
        if not teljes:
            self._log(f"⚠️ {cimke}: nem derül ki a stream mérete.")
            return None

        self._fajlnaplo(f"{cimke}: index={index['tipus']} pontok={len(index['pontok'])} "
                        f"adat_kezd={index['adat_kezd']} teljes={teljes} "
                        f"url={stream_url[:120]}...")

        # Az ffmpeg képnél 0,13 másodperccel a vágáspont elé keres; ha épp ott van
        # a szakaszhatár, az előző szakasz is kell neki, különben a lyukba olvasna.
        tartomany = index_byte_tartomany(index, teljes, max(0, kezd - 0.25), veg)
        if not tartomany:
            self._log(f"⚠️ {cimke}: a kért időtartomány kívül esik a videón.")
            return None
        byte_kezd, byte_veg = tartomany
        byte_veg = min(byte_veg, teljes)

        tartomanyok = []
        if index["tipus"] == "webm":
            elolap = webm_elolap_tartomany(index, byte_kezd)
            if elolap:
                tartomanyok.append(elolap)
        tartomanyok.append((byte_kezd, byte_veg))
        kell = sum(v - k for k, v in tartomanyok)

        self._fajlnaplo(f"{cimke}: byte tartomány {byte_kezd}-{byte_veg}, "
                        f"letöltendő szakaszok: {tartomanyok} ({kell} byte)")
        self._log(f"   {cimke}: {kell / 1024 / 1024:.0f} MB letöltése "
                  f"(a teljes {teljes / 1024 / 1024:.0f} MB helyett)")

        # A webm a letöltött rész végéig tartson, ne tovább. Az ffmpeg ugyanis a
        # vágás vége utáni csomagig olvas, és ha az már a lyukba esik, bájtonként
        # keresné a folytatást a fájl végéig: 186 GB-nál ez 20 perc állás 100%-on.
        # Az mp4-nél a teljes méret kell, mert a sidx csak azzal érvényes.
        meret = byte_veg if index["tipus"] == "webm" else teljes
        if not sparse_fajl_letrehozas(cel, meret):
            self._log(f"⚠️ {cimke}: a célmappa nem támogatja a lyukas (sparse) fájlt, "
                      f"így {meret / 1024 / 1024 / 1024:.1f} GB helyet foglalna. "
                      f"Válassz NTFS meghajtót!")
            return None

        kezdet_ido = time.monotonic()
        darabok = [(p, min(p + SZAKASZ_DARAB_MERET, szakasz_veg) - 1)
                   for szakasz_kezd, szakasz_veg in tartomanyok
                   for p in range(szakasz_kezd, szakasz_veg, SZAKASZ_DARAB_MERET)]
        # A darabokat párhuzamosan kérjük le: egy Range kérés önmagában nem
        # meríti ki a sávszélességet, több egyszerre viszont igen.
        kozos = {"url": stream_url, "frissitve": 0, "kesz": 0,
                 "varva": 0.0, "varasok": 0}
        url_zar = threading.Lock()
        iro_zar = threading.Lock()
        hibak = []

        with open(cel, "r+b") as f:
            f.write(fejlec[:min(index["adat_kezd"], len(fejlec))])

            def egy_darab(tartomany):
                darab_kezd, darab_veg = tartomany
                hossz = darab_veg - darab_kezd + 1
                csonkak = 0
                while csonkak < 5:
                    if self._megszakitva or hibak:
                        return
                    with url_zar:
                        aktualis = kozos["url"]
                    indulas = time.monotonic()
                    try:
                        adat = http_tartomany(aktualis, darab_kezd, darab_veg)
                    except UrlLejartHiba as e:
                        # A zár alatt frissítünk, hogy a többi szál se kérjen
                        # közben feleslegesen újabb linket.
                        with url_zar:
                            if not self._url_mentes(kozos, aktualis, indulas, e, cimke,
                                                    forras_url, stream, kliens):
                                hibak.append(e)
                                return
                        continue
                    except Exception as e:                # hálózati hiba
                        hibak.append(e)
                        return
                    # Egy rövidebb darab lyukat hagyna a fájlban, ami csak
                    # lejátszáskor, képhibaként derülne ki.
                    if len(adat) != hossz:
                        csonkak += 1
                        self._fajlnaplo(f"{cimke}: csonka darab {darab_kezd}: "
                                        f"{len(adat)}/{hossz} byte, újra")
                        continue
                    with iro_zar:
                        f.seek(darab_kezd)
                        f.write(adat)
                        kozos["kesz"] += len(adat)
                        kesz = kozos["kesz"]
                    eltelt = max(time.monotonic() - kezdet_ido, 0.001)
                    arany = kesz / max(kell, 1)
                    self._haladas_fojtott(
                        (alap_arany + arany * arany_hossz) * 100,
                        f"{cimke.capitalize()} · {arany * 100:.0f}%  ·  "
                        f"{kesz / 1048576:.0f}/{kell / 1048576:.0f} MB  ·  "
                        f"{kesz / eltelt / 1048576:.1f} MB/s")
                    return
                hibak.append(RuntimeError(f"{cimke}: a darab letöltése "
                                          f"többszöri próbálkozásra sem sikerült"))

            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=SZAKASZ_PARHUZAM) as pool:
                list(pool.map(egy_darab, darabok))

        if self._megszakitva:
            return None
        if hibak:
            raise hibak[0]
        eltelt = time.monotonic() - kezdet_ido
        self._fajlnaplo(f"{cimke}: kész, {kozos['kesz']} byte {eltelt:.1f} s alatt "
                        f"({kozos['kesz'] / max(eltelt, 0.001) / 1048576:.1f} MB/s)")
        return max((ido for ido, _ in index["pontok"] if ido <= kezd), default=0.0)

    def _maradek_takaritas(self, mappa):
        """Egy korábbi összeomlás után ottmaradt saját ideiglenes fájlok törlése.

        Csak a szakaszletöltő pontosan ilyen nevű fájljait érinti, és csak
        akkor, ha az a példány, amelyik létrehozta, már nem fut."""
        try:
            nevek = os.listdir(mappa)
        except OSError:
            return
        for nev in nevek:
            m = re.fullmatch(r"_felkesz_(\d+)_\d+(_\d+\.\w+|_kesz\.\w+|_adat\.txt|\.jpg|"
                             r"\.jpg\.nyers)", nev)
            if m and int(m.group(1)) != os.getpid() and not folyamat_el(int(m.group(1))):
                self._fajlnaplo(f"régi félkész fájl törlése: {nev}")
                csendes_torles(os.path.join(mappa, nev))

    def _szakasz_letoltes(self, terv):
        """True = kész. False = nem sikerült, jöhet a yt-dlp tartalék út."""
        url, mod, mappa = terv["url"], terv["mod"], terv["mappa"]
        kezd, veg = terv["szakasz"]
        fmt = terv["formatum"]
        kliens = fmt.get("kliens", KLIENS_ALAP)
        self._log(f"\n✂️ Részlet: {ido_formazas(kezd)} – {ido_formazas(veg)} "
                  f"({ido_formazas(veg - kezd)})")
        if mod != "zene" and not fmt["https"]:
            self._log("   Ez a változat csak HLS-ként érhető el, abból a yt-dlp vág.")
            return False
        self._log("   Csak a kért byte-tartomány töltődik le, nem a teljes videó.")
        self._maradek_takaritas(mappa)

        # A HLS (m3u8) változatban nincs byte-index, ezért csak https jöhet szóba.
        konteneres, hang_id = self._terv_savok(terv)
        if mod == "zene":
            fmt_spec = f"{hang_id}/ba[protocol^=http]" if hang_id else "ba[protocol^=http]"
        elif hang_id:
            fmt_spec = f"{fmt['format_id']}+{hang_id}"
        else:
            fmt_spec = str(fmt["format_id"])
        self._haladas_beallit(None, "Stream URL-ek lekérdezése…")
        info, hiba = formatumok_lekerese(url, ["-S", "lang", "-f", fmt_spec],
                                         lap=self.naplo_cimke, kliens=kliens,
                                         indult=self._folyamat_be)
        if self._megszakitva:
            return False
        if hiba or not info:
            self._log(f"⚠️ Nem sikerült lekérni a stream URL-eket: {hiba}")
            return False

        streamek = info.get("requested_formats") or [info]
        self._elerhetoseg_varasa(streamek)
        if not all(s.get("url") and protokoll_rangsor(s) == 2 for s in streamek):
            self._log("⚠️ A yt-dlp nem adott vissza közvetlen stream URL-t.")
            return False

        for s in streamek:
            if (s.get("vcodec") or "none") != "none":
                self._log(f"   Videó: {s.get('width')}×{s.get('height')} "
                          f"{kodek_nev(s.get('vcodec'))} "
                          f"{(s.get('tbr') or 0) / 1000:.1f} Mbps ({s.get('ext')})")
            elif (s.get("acodec") or "none") != "none":
                self._log(f"   Hang: {hang_leiras(s)} ({s.get('ext')})")

        # Rövid ideiglenes nevek (útvonalkorlát), a PID és a lap azonosítójával:
        # két lap vagy két példány ugyanazt a részletet is töltheti.
        alap = os.path.join(mappa, f"_felkesz_{os.getpid()}_{self.azonosito}")
        ideiglenes = []
        cel = None
        try:
            # A haladásjelzőn a streamek a méretük arányában osztoznak, a
            # végén 10% marad a vágásra/összefűzésre.
            meretek = [max(s.get("filesize") or s.get("filesize_approx") or 1, 1)
                       for s in streamek]
            osszes = sum(meretek)
            alap_arany = 0.0
            nyitokep = float(kezd)
            for i, stream in enumerate(streamek):
                van_kep = (stream.get("vcodec") or "none") != "none"
                tmp = f"{alap}_{i}.{stream.get('ext') or 'mp4'}"
                ideiglenes.append(tmp)
                arany_hossz = 0.9 * meretek[i] / osszes
                nyito = self._szakasz_stream(stream, kezd, veg, tmp,
                                             "videó" if van_kep else "hang",
                                             forras_url=url, kliens=kliens,
                                             sulyok=(alap_arany, arany_hossz))
                if nyito is None:
                    return False
                if van_kep:
                    nyitokep = nyito
                alap_arany += arany_hossz

            media_fajlok = list(ideiglenes)
            ext = fmt["ext"] if mod == "zene" else konteneres
            boritokep = None
            self._haladas_beallit(92, "Borítókép…")
            boritokep = self._boritokep_letoltes(info, alap + ".jpg")
            if boritokep:
                ideiglenes.append(boritokep)
            if self._megszakitva:
                return False

            kesz_tmp = f"{alap}_kesz.{ext}"
            ideiglenes.append(kesz_tmp)
            args = self._vago_parancs(fmt, ext, media_fajlok,
                                      None if ext == "opus" else boritokep, streamek,
                                      kezd, veg, nyitokep, mod)
            adat_tmp = f"{alap}_adat.txt"
            ideiglenes.append(adat_tmp)
            args = self._adatok_bekotese(
                args, adat_tmp, ffmetadata(
                    info, nyitokep if ext == "mkv" else kezd, veg,
                    boritokep if ext == "opus" else None)) + [kesz_tmp]

            if ext == "mkv" and mod != "zene" and kezd - nyitokep >= 1:
                self._log(f"ℹ️ A részlet {kezd - nyitokep:.0f} másodperccel korábban kezdődik "
                          f"({ido_formazas(nyitokep)}): minőségvesztés nélkül csak "
                          f"kulcsképkockánál lehet vágni. (Az MP4 pontos kezdetű.)")
            self._log("   Vágás és összefűzés…")
            self._haladas_beallit(94, "Vágás és összefűzés…")
            if not self._ffmpeg_futtatas(args, hossz=veg - kezd, alap_szazalek=94):
                return False
            cel = self._cel_foglalas(terv, ext)
            os.replace(kesz_tmp, cel)
            self.utolso_fajl = cel
            self._log(f"✅ Kész: {os.path.basename(cel)}")
            return self._fajl_ellenorzes(cel, terv)
        finally:
            utvonal_felszabaditas(cel)
            for tmp in ideiglenes:
                csendes_torles(tmp)

    @staticmethod
    def _adatok_bekotese(args, utvonal, adatok):
        """Az ffmetadata() szövege utolsó bemenetként. A kapcsolók sorrendje
        számít: a bemeneteknek a kimeneti kapcsolók (-map, -c) előtt kell állniuk."""
        with open(utvonal, "w", encoding="utf-8", newline="\n") as f:
            f.write(adatok)
        utolso = max(i for i, a in enumerate(args) if a == "-i") + 2
        n = args.count("-i")
        return (args[:utolso] + ["-f", "ffmetadata", "-i", utvonal] + args[utolso:]
                + ["-map_metadata", str(n), "-map_chapters", str(n)])

    @staticmethod
    def _hang_kapcsolok(fmt, ext):
        """Zene módban a hang kódolása: MP3, vagy érintetlen másolás."""
        if ext != "mp3":
            return ["-c:a", "copy"]
        minoseg = (["-q:a", "0"] if fmt["minoseg"] == "0"
                   else ["-b:a", fmt["minoseg"].lower()])
        return ["-c:a", "libmp3lame", *minoseg, "-id3v2_version", "3"]

    def _pontos_fps(self, fajl, ido, stream):
        """Az mp4 forrás pontos képfrissítése a képkockák hosszából, törtként
        (pl. "60000/1001"). None, ha nem állapítható meg."""
        if stream.get("ext") != "mp4" or not stream.get("fps"):
            return None
        try:
            _, ki, _ = futtatas([FFPROBE_EXE, "-v", "error", "-select_streams", "v:0",
                                 "-read_intervals", f"{ido + 0.01:.3f}%+#8",
                                 "-show_entries", "packet=duration:stream=time_base",
                                 "-of", "json", fajl], 30)
            adat = json.loads(ki)
            hossz = max(int(p.get("duration") or 0) for p in adat["packets"])
            szaml, _, nevezo = adat["streams"][0]["time_base"].partition("/")
            fps = int(nevezo) / (int(szaml) * hossz)
            if abs(fps - stream["fps"]) < 1:
                return f"{nevezo}/{int(szaml) * hossz}"
        except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError,
                subprocess.SubprocessError) as e:
            self._fajlnaplo(f"képfrissítés nem olvasható ki: {e}")
        return None

    def _vago_parancs(self, fmt, ext, media_fajlok, boritokep, streamek,
                      kezd, veg, nyitokep, mod):
        """Az ffmpeg kapcsolói a pontos vágáshoz és összefűzéshez.

        Újrakódolás csak MP3-nál van, minden más -c copy."""
        if mod == "zene":
            args = ["-ss", str(kezd), "-to", str(veg), "-i", media_fajlok[0]]
            if boritokep:
                args += ["-i", boritokep]
            args += ["-map", "0:a"]
            args += self._hang_kapcsolok(fmt, ext)
            if boritokep:
                args += ["-map", "1:v", "-c:v", "copy", "-disposition:v:0",
                         "attached_pic", "-metadata:s:v", "title=Album cover",
                         "-metadata:s:v", "comment=Cover (front)"]
            return args

        # Újrakódolás nélkül csak kulcsképkockánál lehet kezdeni. Az mp4 ezt egy
        # vágólistával elrejti, a Matroska nem ismer ilyet: ott a kép a megelőző
        # kulcsképkockától indulna, a hang viszont csak a kért időponttól, vagyis
        # néma másodpercekkel kezdődne. Ezért MKV-nál mindkettő onnan indul.
        args = []
        for tmp, stream in zip(media_fajlok, streamek):
            if ext != "mkv":
                args += ["-ss", str(kezd), "-to", str(veg), "-i", tmp]
            elif (stream.get("vcodec") or "none") != "none":
                # Az ffmpeg képnél kicsivel a megadott pont elé keres, ezért a
                # kulcsképkocka mögé kell célozni, különben az előzőre (a le nem
                # töltött részbe) ugrana. Az eltolás ezt kiegyenlíti: a nyitó
                # képkocka így is a nulladik időponthoz kerül.
                args += ["-itsoffset", "0.15", "-ss", f"{nyitokep + 0.15:.3f}",
                         "-to", f"{veg + 0.15:.3f}", "-i", tmp]
            else:
                args += ["-ss", f"{nyitokep:.3f}", "-to", str(veg), "-i", tmp]
        if boritokep and ext == "mp4":
            args += ["-i", boritokep]
        args += ["-c", "copy"]
        if ext == "mp4":
            # A -strict unofficial nélkül az mp4 elveszti a 3D/VR jelölést.
            args += ["-movflags", "+faststart", "-strict", "unofficial"]
        for i, stream in enumerate(streamek):
            if (stream.get("vcodec") or "none") != "none":
                args += ["-map", f"{i}:v:0"]
                fps = self._pontos_fps(media_fajlok[i], nyitokep, stream)
                if fps and ext == "mkv":
                    # Másolásnál ez csak a fejlécbe írt képfrissítés; a hiányos
                    # forrásfájlból az ffmpeg képtelen értéket számolna.
                    args += ["-r:v:0", fps]
            if (stream.get("acodec") or "none") != "none":
                args += ["-map", f"{i}:a:0"]
                if ext == "mkv":
                    # A hangot az index miatt másodpercekkel korábbról olvassa;
                    # a nyitókép előtti része nem kerülhet a fájlba.
                    args += ["-copypriorss:a:0", "0"]
        if boritokep and ext == "mp4":
            # Csatolt képként fűzzük be: a .mp4 thumbnail kezelője
            # ({9DBD2C50-...}) ezt olvassa ki, ettől lesz előnézet az
            # Explorerben. Az index a VIDEÓ streamek között értendő,
            # ezért a média-videók számát kell megadni, nem a bemenetét.
            video_db = sum(1 for s in streamek
                           if (s.get("vcodec") or "none") != "none")
            args += ["-map", f"{len(media_fajlok)}:0",
                     f"-disposition:v:{video_db}", "attached_pic"]
        elif boritokep:
            # A Matroska a borítót nem streamként, hanem csatolmányként
            # tárolja ("cover.jpg" néven ismerik fel a lejátszók).
            args += ["-attach", boritokep,
                     "-metadata:s:t", "mimetype=image/jpeg",
                     "-metadata:s:t", "filename=cover.jpg"]
        return args

    def _ffmpeg_futtatas(self, args, hossz=None, alap_szazalek=None, csendes=False):
        """ffmpeg futtatása. `hossz` esetén a haladást is jelzi."""
        parancs = [FFMPEG_EXE, "-y", "-hide_banner", "-loglevel", "error"]
        if hossz:
            parancs += ["-progress", "pipe:1", "-nostats"]
        parancs += args
        naplo_parancs("ffmpeg parancs", parancs, self.naplo_cimke)
        proc = folyamat_inditas(parancs, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        self._folyamat_be(proc)
        utolso = ""
        for nyers in proc.stdout:
            sor = sor_dekodolas(nyers).strip()
            if not sor:
                continue
            if hossz and sor.startswith("out_time_us="):
                try:
                    mp = int(sor.split("=", 1)[1]) / 1e6
                    arany = max(0.0, min(1.0, mp / max(hossz, 0.001)))
                    self._haladas_fojtott(
                        alap_szazalek + arany * (100 - alap_szazalek),
                        f"Vágás és összefűzés · {arany * 100:.0f}%")
                except ValueError:
                    pass
                continue
            if re.fullmatch(r"[a-z0-9_]+=\S*(\s.*)?", sor):
                continue                       # egyéb -progress kulcs=érték sor
            utolso = sor
            self._log(f"[ffmpeg] {sor}", csak_fajlba=True)
        proc.wait()
        self._fajlnaplo(f"ffmpeg kilépési kód: {proc.returncode}")
        if proc.returncode != 0:
            if not self._megszakitva and not csendes:
                self._log(f"❌ ffmpeg hiba: {utolso}")
            return False
        return True

    # ------------------------------------------------------- yt-dlp letöltés --

    def _terv_savok(self, terv):
        """A terv konténere és hangsávja. -> (konténer, hang format_id)

        A választott azonosítót a tervbe is beírja, az ellenőrzésnek kell."""
        fmt = terv["formatum"]
        if terv["mod"] == "zene":
            konteneres, hang_id = fmt["ext"], fmt["hang_id"]
        else:
            konteneres, hang = konteneres_es_hang(fmt, terv["konteneres"], terv["nyelv"])
            hang_id = (hang or {}).get("format_id")
            terv["hang_meret"] = (hang or {}).get("filesize")
        terv["hang_id"] = hang_id
        return konteneres, hang_id

    def _letoltes_ytdlp(self, terv):
        """Letöltés a yt-dlp-vel. True, ha a kész fájl ellenőrizve megvan."""
        cel = None
        felkesz = os.path.join(
            terv["mappa"], "_felkesz_" + fajlnev_tisztitas(terv.get("azon") or "lista", 40))
        if self.felvetel:
            # Élő adás nem folytatható: egy új felvétel nem írhatja felül a régit.
            felkesz += time.strftime("_%Y%m%d_%H%M%S")
        try:
            if terv["playlist"]:
                parancs = self._lista_parancs(terv)
            else:
                konteneres, hang_id = self._terv_savok(terv)
                if not self._hely_ellenorzes(terv, felkesz):
                    return False
                cel = self._cel_foglalas(terv, konteneres)
                parancs = self._video_parancs(terv, cel, konteneres, hang_id)
            # A félkész darabok külön mappában gyűlnek: a célmappában csak kész
            # fájl jelenik meg, a megszakított letöltés pedig innen folytatható.
            parancs += ["-P", f"home:{terv['mappa']}", "-P", f"temp:{felkesz}",
                        terv["url"]]

            self._log(f"\n⬇️ Letöltés indul: {terv['url']}")
            probak = 5
            for kiserlet in range(probak):
                vege = threading.Event()
                if self.felvetel:
                    threading.Thread(target=self._felvetel_szamlalo,
                                     args=(felkesz, vege), daemon=True).start()
                try:
                    allapot = self._ytdlp_futtatas(parancs, terv)
                finally:
                    vege.set()
                if self._megszakitva:
                    if self.felvetel and not self._leallt():
                        return self._felvetel_mentese(felkesz, cel, terv)
                    if os.path.isdir(felkesz) and not self.felvetel:
                        self._log(f"   A félkész rész megmaradt ({felkesz}); ha újra "
                                  f"elindítod, innen folytatódik.")
                    return False
                if not allapot["hibak"] and allapot["kod"] == 0:
                    break
                # Friss linkekkel és a már letöltött rész megtartásával érdemes
                # újrakezdeni: a googlevideo linkek menet közben is lejárhatnak.
                atmeneti = (not terv["playlist"] and allapot["hibak"]
                            and ATMENETI_HIBA.search("\n".join(allapot["hibak"])))
                if kiserlet == probak - 1 or not atmeneti:
                    break
                self._log(f"↻ Átmeneti hiba, friss linkkel folytatom "
                          f"({kiserlet + 2}/{probak})…")
                self._varakozas(2 + 3 * kiserlet)
            return self._ytdlp_eredmeny(allapot, terv)
        finally:
            utvonal_felszabaditas(cel)
            try:
                os.rmdir(felkesz)             # csak akkor sikerül, ha üres
            except OSError:
                pass

    def _felvetel_szamlalo(self, felkesz, vege):
        """Élő adásnál nincs százalék: az eltelt idő és a méret látszik."""
        indult = time.monotonic()
        while not vege.wait(1):
            meret = 0
            for nev in _mappa_lista(felkesz):
                try:
                    meret += os.stat(os.path.join(felkesz, nev)).st_size
                except OSError:
                    pass
            if meret and not self._megszakitva:
                self._haladas_beallit(
                    None, f"Felvétel  ·  {ido_formazas(int(time.monotonic() - indult))}"
                          f"  ·  {meret_formazas(meret)}")

    def _felvetel_mentese(self, felkesz, cel, terv):
        """Élő adásnál a Leállítás nem eldobás, hanem a felvétel vége: a félkész
        darabokból lejátszható fájl készül, újrakódolás nélkül."""
        folyamat_leallitas(self.process)
        self._megszakitva = False
        self._allapot("letoltes")
        self._haladas_beallit(None, "Felvétel mentése…")
        darabok = [os.path.join(felkesz, n) for n in sorted(_mappa_lista(felkesz))
                   if n.endswith(".part") and os.path.getsize(os.path.join(felkesz, n))]
        if not darabok:
            self._log("❌ A leállításig még semmi nem érkezett az adásból.")
            shutil.rmtree(felkesz, ignore_errors=True)
            return False

        ext = os.path.splitext(cel)[1][1:]
        # A borítóképet a yt-dlp már az induláskor letette a félkész mappába.
        boritokep = next((os.path.join(felkesz, n) for n in _mappa_lista(felkesz)
                          if n.endswith(".jpg")), None)
        args = []
        for darab in darabok:
            args += ["-i", darab]
        if boritokep and ext in ("mp3", "m4a", "mp4"):
            args += ["-i", boritokep]
        for i in range(len(darabok)):
            args += (["-map", f"{i}:a?"] if terv["mod"] == "zene"
                     else ["-map", f"{i}:v?", "-map", f"{i}:a?"])
        if terv["mod"] == "zene":
            args += self._hang_kapcsolok(terv["formatum"], ext)
        else:
            args += ["-c", "copy"]
            if ext == "mp4":
                args += ["-movflags", "+faststart", "-strict", "unofficial"]
        # A leállítás a legutolsó csomag közepén éri a felvételt: az a töredék ne
        # kerüljön a kész fájlba.
        try:
            _, ki, _ = futtatas([FFPROBE_EXE, "-v", "error", "-show_entries",
                                 "format=duration", "-of", "csv=p=0", darabok[0]], 60)
            hossz = float(ki.split()[0]) - 0.25
            if hossz > 0:
                args += ["-t", f"{hossz:.3f}"]
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as e:
            self._fajlnaplo(f"a felvétel hossza nem olvasható ki: {e}")
        if boritokep and ext in ("mp3", "m4a", "mp4"):
            args += ["-map", f"{len(darabok)}:0", "-c:v", "copy",
                     f"-disposition:v:{0 if terv['mod'] == 'zene' else 1}",
                     "attached_pic"]
        elif boritokep and ext == "mkv":
            args += ["-attach", boritokep, "-metadata:s:t", "mimetype=image/jpeg",
                     "-metadata:s:t", "filename=cover.jpg"]
        args = self._adatok_bekotese(
            args, os.path.join(felkesz, "adat.txt"),
            ffmetadata({**terv["info"], "chapters": None}, boritokep=boritokep
                       if ext == "opus" else None))
        kesz = os.path.join(felkesz, f"kesz.{ext}")
        jo = self._ffmpeg_futtatas(args + [kesz])
        if jo and self._fajl_ellenorzes(kesz, terv):
            os.replace(kesz, cel)
            self._log(f"✅ Felvétel elmentve: {os.path.basename(cel)}")
            shutil.rmtree(felkesz, ignore_errors=True)
            return True
        self._log(f"❌ A felvételt nem sikerült átcsomagolni, a nyers fájl itt maradt: "
                  f"{felkesz}")
        return False

    def _hely_ellenorzes(self, terv, felkesz):
        """Van-e elég hely a célmeghajtón? Egy 8K film 100 GB is lehet, és az
        összefűzésnél a két sáv és a kész fájl egyszerre van a lemezen."""
        teljes = (terv["formatum"].get("meret") or 0) + (terv.get("hang_meret") or 0)
        if not teljes or terv["szakasz"] or terv["mod"] == "zene":
            return True
        try:
            szabad = shutil.disk_usage(terv["mappa"]).free
            megvan = sum(e.stat().st_size for e in os.scandir(felkesz)
                         if e.is_file()) if os.path.isdir(felkesz) else 0
        except OSError as e:
            self._fajlnaplo(f"a szabad hely nem kérdezhető le: {e}")
            return True
        if szabad + megvan >= 2 * teljes:
            return True
        self._log(f"❌ Nincs elég hely: {meret_formazas(2 * teljes)} kell átmenetileg "
                  f"(a kész fájl {meret_formazas(teljes)}), és csak "
                  f"{meret_formazas(szabad)} szabad. Válassz másik meghajtót!")
        return False

    def _ytdlp_eredmeny(self, allapot, terv):
        keszek, hibak = allapot["keszek"], allapot["hibak"]
        if terv["playlist"]:
            if allapot["megvolt"]:
                self._log(f"   {allapot['megvolt']} elem már korábban megvolt.")
            if hibak:
                self._log(f"⚠️ {len(keszek)} elem elkészült, {len(hibak)} nem sikerült "
                          f"(lásd fent).")
            elif keszek or allapot["megvolt"]:
                self._log(f"✅ A lista kész: {len(keszek)} új fájl.")
            else:
                self._log("❌ A listából semmi nem töltődött le.")
            return bool(keszek or allapot["megvolt"])
        if hibak or allapot["kod"] != 0 or not keszek:
            if not hibak:
                self._log(f"❌ A yt-dlp hibakóddal állt le ({allapot['kod']}).")
            return False
        self._log(f"✅ Kész: {os.path.basename(keszek[-1])}")
        self.utolso_fajl = keszek[-1]
        return self._fajl_ellenorzes(keszek[-1], terv)

    @staticmethod
    def _kozos_kapcsolok(kliens, gyors=True):
        return ytdlp_alap(kliens, gyors) + [
            "--ffmpeg-location", FFMPEG_MAPPA, "--windows-filenames",
            "--newline", "--no-quiet", "--progress", "--progress-delta", "0.3",
            "--progress-template", HALADAS_SABLON,
            "--print", f"after_move:{KESZ_JEL}%(filepath)s",
            "--concurrent-fragments", "4",
            "--retries", "10", "--fragment-retries", "10",
            # Alapból a letölthetetlen darabokat szó nélkül kihagyná, és hibás,
            # hiányos fájl készülne. Inkább hiba, amit friss linkkel újrakezdünk.
            "--abort-on-unavailable-fragments",
            "--file-access-retries", "5",
            "--embed-chapters", "--embed-metadata",
            # A yt-dlp alapból 20091025 alakban írja a dátumot, amiből a Windows
            # 37009-es évet olvas ki. (A | után üres: dátum nélkül ne írjon semmit.)
            "--parse-metadata", "%(release_date>%Y-%m-%d,upload_date>%Y-%m-%d|)s"
                                ":%(meta_date)s",
            # A webp borítót a legtöbb lejátszó nem mutatja, a jpg-t igen.
            "--embed-thumbnail", "--convert-thumbnails", "jpg"]

    @staticmethod
    def _konteneres_kapcsolok(konteneres):
        """A kész konténer kapcsolói. Egyik sem kódol újra, csak átcsomagol."""
        parancs = ["--merge-output-format", konteneres, "--remux-video", konteneres]
        if konteneres == "mp4":
            # Enélkül az mp4 elveszti a 3D/VR jelölést. Minden lépés újraírja a
            # fájlt, ezért mindegyiknek külön meg kell adni.
            for lepes in ("Merger", "VideoRemuxer", "Metadata", "EmbedThumbnail"):
                parancs += ["--ppa", f"{lepes}+ffmpeg_o:-strict unofficial"]
        return parancs

    def _video_parancs(self, terv, cel, konteneres, hang_id):
        """Egyetlen videó (vagy hang) letöltésének kapcsolói."""
        fmt, szakasz = terv["formatum"], terv["szakasz"]
        # A szakaszt az ffmpeg tölti, az nem kezeli a darabokra bontott streamet.
        parancs = self._kozos_kapcsolok(fmt.get("kliens", KLIENS_ALAP), not szakasz)
        parancs += ["--no-playlist", "--playlist-items", "1", "-S", "lang"]
        if terv["mod"] == "zene":
            parancs += ["-f", (f"{hang_id}/" if hang_id else "")
                        + "ba[protocol^=http]/ba/b", "-x"]
            # A "best" nem kódol újra: az eredeti sáv kerül .opus/.m4a fájlba.
            parancs += (["--audio-format", "mp3", "--audio-quality", fmt["minoseg"]]
                        if fmt["minoseg"] else ["--audio-format", "best"])
        else:
            parancs += ["-f", self._video_formatum_kifejezes(fmt, hang_id)]
            parancs += self._konteneres_kapcsolok(konteneres)
        if szakasz:
            parancs += ["--download-sections", f"*{szakasz[0]}-{szakasz[1]}"]
        nev = os.path.splitext(os.path.basename(cel))[0].replace("%", "%%")
        return parancs + ["-o", nev + ".%(ext)s"]

    def _lista_parancs(self, terv):
        """Teljes lejátszási lista kapcsolói.

        A videók formátumazonosítói eltérnek, ezért itt nem az első videó
        azonosítóit, hanem a kiválasztott minőségi szintet kérjük mindegyikre."""
        fmt, mod = terv["formatum"], terv["mod"]
        zene = mod == "zene"
        # A lista videóinak kodekjét előre nem ismerjük, de amit a YouTube a
        # legjobbként ad (VP9/AV1/H.264 + Opus/AAC), azt az MP4 mind elbírja.
        konteneres = "mp4" if terv["konteneres"] == "auto" else terv["konteneres"]
        parancs = self._kozos_kapcsolok(KLIENS_ALAP) + ["--yes-playlist"]

        opus = (not fmt or fmt["ext"] != "m4a") if zene else terv["konteneres"] != "mp4"
        sav = "[protocol^=http][format_id!*=drc]"
        hang = ("ba[acodec^=opus]" if opus else "ba[ext=m4a]") + sav
        hangok = [hang, "ba[protocol^=http]", "ba"]
        if terv["nyelv"]:
            hangok.insert(0, f"{hang}[language={terv['nyelv']}]")

        if zene:
            minoseg = fmt["minoseg"] if fmt else "320K"
            parancs += ["-S", "lang", "-f", "/".join(hangok + ["b"]), "-x"]
            parancs += (["--audio-format", "mp3", "--audio-quality", minoseg]
                        if minoseg else ["--audio-format", "best"])
            nev = "%(title).120s.%(ext)s"
        else:
            # A legfelső sornál nincs felső határ: ha a lista egy másik videója
            # jobb minőségű, azt is a saját legjobbján kérjük.
            legjobb = not fmt or terv["legjobb"]
            sorrend = ["lang", "res" if legjobb else f"res:{fmt['szint']}", "fps",
                       "hdr:12" if legjobb or fmt["hdr"] else "hdr:SDR", "tbr"]
            kep = "bv[protocol^=http][format_id!*=-sr]"
            parancs += ["-S", ",".join(sorrend), "-f",
                        "/".join([f"{kep}+{h}" for h in hangok] + ["bv*+ba/b"])]
            parancs += self._konteneres_kapcsolok(konteneres)
            vege = ""
            if mod == "vr":
                vege = terv["vr"]["utotag"] if terv["vr"] else "_3D_SBS"
            nev = f"%(title).120s [%(height)sp]{vege}.%(ext)s"
        return parancs + ["-o", "%(playlist_title,playlist_id|Lista).100s/"
                                "%(playlist_index)03d - " + nev]

    def _ytdlp_futtatas(self, parancs, terv):
        """A yt-dlp futtatása, kimenetének követése. -> állapot-szótár."""
        fmt = terv["formatum"] or {}
        allapot = {"keszek": [], "hibak": [], "megvolt": 0, "elem": None, "kod": None,
                   "savok": {},
                   # Az előre ismert méretekből pontosabb a közös százalék.
                   "meretek": {str(fmt.get("format_id")): fmt.get("meret"),
                               str(terv.get("hang_id")): terv.get("hang_meret")}
                   if terv["mod"] != "zene" and not terv["playlist"] else {}}
        naplo_parancs("yt-dlp parancs", parancs, self.naplo_cimke)
        proc = folyamat_inditas(parancs, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        self._folyamat_be(proc)
        for nyers in proc.stdout:
            sor = sor_dekodolas(nyers).rstrip()
            if sor.strip():
                self._ytdlp_sor(sor, allapot, terv["mod"])
        proc.wait()
        allapot["kod"] = proc.returncode
        self._fajlnaplo(f"yt-dlp kilépési kód: {proc.returncode}")
        return allapot

    def _video_formatum_kifejezes(self, fmt, hang_id):
        """A kiválasztott minőséghez tartozó -f kifejezés.

        Ha a konkrét azonosító időközben megszűnt, ugyanarra a felbontásra
        esünk vissza. Alacsonyabbra sosem: inkább hiba, mint hogy a felhasználó
        szó nélkül 360p-t kapjon 4K helyett."""
        azon = fmt["format_id"]
        if fmt["sajat_hang"]:
            valtozatok = [str(azon)]
        elif hang_id:
            valtozatok = [f"{azon}+{hang_id}", f"{azon}+ba[protocol^=http]", f"{azon}+ba"]
        else:
            valtozatok = [f"{azon}+ba", str(azon)]
        if fmt.get("ismeretlen"):
            return f"{azon}/bv*+ba/b"
        if not fmt["ai"]:
            valtozatok.append(f"bv[height={fmt['height']}][protocol^=http]"
                              f"[format_id!*=-sr]+ba[protocol^=http]")
        return "/".join(valtozatok)

    def _ytdlp_sor(self, sor, allapot, mod):
        """Egy yt-dlp kimeneti sor feldolgozása: haladás vagy naplósor."""
        haladas = haladas_ertelmezes(sor)
        if haladas:
            self._ytdlp_haladas(haladas, allapot, mod)
            return
        if sor.startswith(KESZ_JEL):
            allapot["keszek"].append(sor[len(KESZ_JEL):].strip())
            self._log(sor, csak_fajlba=True)
            return
        if "ERROR:" in sor:
            allapot["hibak"].append(sor)
            self._fajlnaplo(sor)
            self._log(f"❌ {ytdlp_hiba_forditas(sor)}")
            return

        elem = re.match(r"\[download\] Downloading item (\d+) of (\d+)", sor)
        if elem:
            allapot["elem"] = (int(elem.group(1)), int(elem.group(2)))
            allapot["savok"] = {}
            self._log(f"   {elem.group(1)}. / {elem.group(2)} elem")
        elif "has already been downloaded" in sor:
            allapot["megvolt"] += 1
        elif sor.startswith("[download] Destination:"):
            self._log(f"   → {os.path.basename(sor.split('Destination:', 1)[1].strip())}")

        # Az utómunka-fázisok: érthető magyar állapot a nyers címkék helyett.
        for cimke, szazalek, uzenet in (
                ("[Merger]", 96, "Videó és hang egyesítése…"),
                ("[ExtractAudio]", 96, "Hangfájl készítése…"),
                ("[Metadata]", 98, "Adatok beágyazása…"),
                ("[EmbedThumbnail]", 99, "Borítókép beágyazása…")):
            if sor.startswith(cimke):
                self._haladas_beallit(self._lista_szazalek(szazalek, allapot), uzenet)
                self._log(f"   {uzenet}")
                break
        # A yt-dlp saját üzenetei (kliens, formátumválasztás, figyelmeztetések,
        # takarítás) csak a naplófájlba valók - a felületen csak zajt csinálnának.
        self._log(sor, csak_fajlba=True)

    @staticmethod
    def _lista_szazalek(szazalek, allapot):
        """Egy elem százaléka a teljes listára vetítve."""
        if not allapot["elem"]:
            return szazalek
        i, n = allapot["elem"]
        return ((i - 1) + szazalek / 100) * 100 / max(n, 1)

    def _ytdlp_haladas(self, haladas, allapot, mod):
        """A két sáv (videó, hang) a méretük arányában osztozik a jelzőn."""
        azon, kesz, teljes, sebesseg, hatra = haladas
        teljes = allapot["meretek"].get(azon) or teljes
        savok, meretek = allapot["savok"], allapot["meretek"]
        savok[azon] = (kesz, teljes)
        if azon in meretek and all(meretek.values()):
            osszes = sum(meretek.values())
            letoltve = sum(k for k, _ in savok.values())
        else:
            osszes, letoltve = teljes, kesz
        szazalek = min(100.0, letoltve * 100 / osszes) if osszes else 0.0

        reszek = []
        if allapot["elem"]:
            reszek.append(f"{allapot['elem'][0]}/{allapot['elem'][1]}. elem")
        reszek.append(f"{szazalek:.1f}%" if osszes else "Letöltés")
        reszek.append(f"{meret_formazas(letoltve)}"
                      + (f" / {meret_formazas(osszes)}" if osszes else ""))
        if sebesseg:
            reszek.append(f"{sebesseg / 1048576:.1f} MB/s")
            if osszes > letoltve:
                reszek.append(f"hátra {ido_formazas((osszes - letoltve) / sebesseg)}")
        elif hatra:
            reszek.append(f"hátra {ido_formazas(hatra)}")
        # A maradék 5% az összefűzésé és a beágyazásé.
        self._haladas_fojtott(self._lista_szazalek(szazalek * 0.95, allapot),
                              "  ·  ".join(reszek))


class Alkalmazas(tk.Tk, FeluletSegedek):
    """Az ablak: lapfülek, közös stílus, ikon, eszközök letöltése.

    A tényleges munkamenet a Lap osztályban van - abból több is futhat
    egyszerre, egymástól függetlenül, saját letöltőszállal."""

    LAP_MAX = 8            # ennél több egyidejű letöltés már a sávot fojtaná

    def __init__(self):
        super().__init__()
        global SKALA
        SKALA = max(1.0, self.winfo_fpixels("1i") / 96)
        self.beallitas = beallitasok_betoltes()
        self.title(PROGRAM_NEV)
        self.configure(bg=SZIN["hatter"])

        self._destroyed = False
        self._feladatok = queue.SimpleQueue()
        self.eszkozok_keszen = False
        self.lapok = []
        self.aktiv_lap = None
        self._lap_szamlalo = 0
        self._frissites_ablak_nyitva = None
        self.elerheto_frissites = None      # (build, exe_url, sha256), ha van újabb
        # A közös (nem laphoz kötött) üzenetek, hogy a később nyitott lapok
        # naplójában is ott legyenek - pl. az eszközök ellenőrzése.
        self.kozos_naplo = []

        self.withdraw()                     # kész állapotban jelenjen meg
        self._ablak_meret()
        self._ikon_beallitas()
        self._stilus_beallitas()
        self._ui_felepites()
        self.uj_lap()
        sotet_cimsor(self)
        self.deiconify()

        self.protocol("WM_DELETE_WINDOW", self._kilep)
        # A Tk beviteli mezőiben a Ctrl+T betűcserét jelentene.
        for osztaly in ("Entry", "Text"):
            self.unbind_class(osztaly, "<Control-Key-t>")
        for billentyuk, fv in (
                (("<Control-t>", "<Control-T>"), self.uj_lap),
                (("<Control-w>", "<Control-W>"),
                 lambda: self.lap_bezaras(self.aktiv_lap)),
                (("<Control-Tab>",), self.kovetkezo_lap)):
            for b in billentyuk:                 # a nagybetűs: Caps Lock mellett
                self.bind_all(b, lambda e, f=fv: self._gyorsbillentyu(f))
        self._feladatok_futtatasa()
        threading.Thread(target=self._init_eszkozok, daemon=True).start()
        # Kis késleltetéssel, hogy a főablak biztosan előbb megjelenjen.
        self.after(1500, self.frissites_kereses)

    def _gyorsbillentyu(self, fv):
        # Nyitott párbeszédablak alatt a lapokhoz ne lehessen hozzányúlni.
        if not self.grab_current():
            fv()
        return "break"

    def report_callback_exception(self, tipus, ertek, tb):
        """A Tk alapból a konzolra írja a felületi hibákat - ablakos exénél
        nincs konzol, ezért nyomtalanul elvesznének."""
        fajlba_naplo("FELÜLETI HIBA:\n"
                     + "".join(traceback.format_exception(tipus, ertek, tb)))

    # ------------------------------------------------------------ felület --

    def _ikon_beallitas(self):
        """Ablak- és tálcaikon. Exe-ből futva a PyInstaller kicsomagolt
        mappájából, forrásból a szkript mellől."""
        alap = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        utvonal = os.path.join(alap, "icon_youtube_letolto.ico")
        if os.path.isfile(utvonal):
            try:
                # A default miatt a felugró ablakok is ezt az ikont kapják.
                self.iconbitmap(utvonal)
                self.iconbitmap(default=utvonal)
            except tk.TclError as e:
                fajlba_naplo(f"ikon betöltése sikertelen: {e}")

    def _ablak_meret(self):
        kepernyo_sz = self.winfo_screenwidth() - 80
        kepernyo_m = self.winfo_screenheight() - 110
        min_sz, min_m = min(px(900), kepernyo_sz), min(px(680), kepernyo_m)
        # A minimum azért kell, hogy egyik beállítás és a haladásjelző se
        # szoruljon ki az ablakból.
        self.minsize(min_sz, min_m)
        self.geometry(f"{max(min(px(1060), kepernyo_sz), min_sz)}"
                      f"x{max(min(px(880), kepernyo_m), min_m)}")

    def _stilus_beallitas(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=SZIN["hatter"], foreground=SZIN["szoveg"],
                     font=(BETU, 10), borderwidth=0, focuscolor=SZIN["hatter"])

        Gomb.stilusok_letrehozasa(st)
        Kapcsolo.stilus_letrehozasa(st)

        def doboz(nev, *allapotok, alap, sugar, osztaly="TFrame", tartalom=None):
            st.element_create(f"{nev}.doboz", "image", alap, *allapotok,
                              border=px(sugar), padding=0, sticky="nsew",
                              width=2 * px(sugar), height=2 * px(sugar))
            st.layout(f"{nev}.{osztaly}", [(f"{nev}.doboz", {
                "sticky": "nsew", **({"children": tartalom} if tartalom else {})})])

        doboz("Kartya", alap=kerek(10, SZIN["panel"], SZIN["keret"]), sugar=10)
        doboz("Mezo", ("focus", kerek(9, SZIN["mezo"], SZIN["kiemel"])),
              alap=kerek(9, SZIN["mezo"], SZIN["keret"]), sugar=9)
        doboz("Ful", ("selected", kerek(8, SZIN["panel2"])),
              ("active", kerek(8, SZIN["panel"])),
              alap=kerek(8, SZIN["hatter"]), sugar=8)
        doboz("Jelveny", alap=kerek(6, SZIN["panel2"]), sugar=6, osztaly="TLabel",
              tartalom=[("Label.padding", {"sticky": "nsew", "children": [
                  ("Label.label", {"sticky": "nsew"})]})])
        st.configure("Jelveny.TLabel", padding=(px(8), px(3)),
                     background=SZIN["panel"])

        # Táblázat: keret és fókuszgyűrű nélkül, a kártya adja a keretét.
        st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        st.configure("Treeview",
                     background=SZIN["panel"], fieldbackground=SZIN["panel"],
                     foreground=SZIN["szoveg"], borderwidth=0, relief="flat",
                     rowheight=px(32), font=(BETU, 10))
        st.map("Treeview",
               background=[("selected", SZIN["kijelolt"])],
               foreground=[("selected", "#ffffff"), ("disabled", SZIN["halvany2"])])
        st.configure("Treeview.Cell", padding=(px(10), 0))
        st.configure("Treeview.Heading",
                     background=SZIN["panel"], foreground=SZIN["halvany2"],
                     relief="flat", borderwidth=0, padding=(px(10), px(6)),
                     font=(BETU, 9))
        st.map("Treeview.Heading", background=[("active", SZIN["panel"])],
               relief=[("active", "flat")])

        # Legördülő: a lenyíló lista egy sima Listbox, azt csak option_add-dal
        # lehet elérni.
        nyil = ikon_kep("nyil", 10, SZIN["halvany"]) or rajz(px(10), px(10))
        st.element_create("Sotet.nyil", "image", nyil, sticky="")
        st.element_create("Sotet.doboz", "image",
                          kerek(8, SZIN["mezo"], SZIN["keret"]),
                          ("active", kerek(8, SZIN["panel2"], SZIN["keret2"])),
                          border=px(8), padding=0, sticky="nsew", width=px(18),
                          height=px(18))
        st.layout("Sotet.TCombobox", [("Sotet.doboz", {"sticky": "nsew", "children": [
            ("Combobox.padding", {"sticky": "nsew", "children": [
                ("Sotet.nyil", {"side": "right", "sticky": ""}),
                ("Combobox.textarea", {"sticky": "nsew"})]})]})])
        st.configure("Sotet.TCombobox", padding=(px(10), px(8), px(10), px(8)),
                     foreground=SZIN["szoveg"], insertwidth=0)
        st.map("Sotet.TCombobox", background=[],
               foreground=[("disabled", SZIN["halvany2"])],
               selectbackground=[("!disabled", SZIN["mezo"])],
               selectforeground=[("!disabled", SZIN["szoveg"])])
        for nev, ertek in (("background", SZIN["panel2"]),
                           ("foreground", SZIN["szoveg"]),
                           ("selectBackground", SZIN["kiemel"]),
                           ("selectForeground", "#ffffff"),
                           ("borderWidth", 0), ("highlightThickness", 0),
                           ("font", (BETU, 10))):
            self.option_add(f"*TCombobox*Listbox.{nev}", ertek)

        # Haladásjelző. A ttk a mozgó részt az elemnév végéről (pbar, thumb)
        # ismeri fel - más néven a sáv nem mozdulna.
        st.element_create("Sav.trough", "image",
                          kerek(4, SZIN["panel2"], nyujt=(200, 1)),
                          border=px(4), padding=0, sticky="ew", width=px(10))
        for nev, szin in (("Fo", SZIN["kiemel"]), ("Siker", SZIN["siker"])):
            st.element_create(f"{nev}.pbar", "image", kerek(4, szin, nyujt=(200, 1)),
                              border=px(4), padding=0, sticky="ew", width=px(10))
            st.layout(f"{nev}.Horizontal.TProgressbar", [
                ("Sav.trough", {"sticky": "ew", "children": [
                    (f"{nev}.pbar", {"side": "left", "sticky": ""})]})])
            st.configure(f"{nev}.Horizontal.TProgressbar", background=SZIN["panel"])
        # Ismeretlen hosszú műveletnél ez a csík fut ide-oda.
        st.element_create("Varo.pbar", "image",
                          kerek(4, SZIN["kiemel"], nyujt=(200, 1)),
                          border=px(4), padding=0, sticky="ew", width=px(110))
        st.layout("Varo.Horizontal.TProgressbar", [
            ("Sav.trough", {"sticky": "ew", "children": [
                ("Varo.pbar", {"side": "left", "sticky": ""})]})])
        st.configure("Varo.Horizontal.TProgressbar", background=SZIN["panel"])
        # Nullánál a csík helyén ne maradjon egy pötty.
        st.layout("Nulla.Horizontal.TProgressbar", [("Sav.trough", {"sticky": "ew"})])
        st.configure("Nulla.Horizontal.TProgressbar", background=SZIN["panel"])

        # Keskeny görgetősáv nyilak nélkül; ha nincs mit görgetni, nem látszik.
        ures = rajz(px(8), px(18), nyujt=(1, 60))

        def huzoka(szin):
            sz, m = px(8), px(18)
            return rajz(sz, m, (px(1), 0, sz - px(1), m, sz, szin), nyujt=(1, 60))
        st.element_create("Gorgeto.thumb", "image", huzoka(SZIN["keret2"]),
                          ("disabled", ures), ("pressed", huzoka(SZIN["halvany"])),
                          ("active", huzoka(SZIN["halvany2"])),
                          border=(0, px(5)), padding=0, sticky="ns", height=px(18))
        st.layout("Vertical.TScrollbar",
                  [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                      ("Gorgeto.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Vertical.TScrollbar", troughcolor=SZIN["panel"],
                     background=SZIN["panel"], bordercolor=SZIN["panel"],
                     lightcolor=SZIN["panel"], darkcolor=SZIN["panel"],
                     relief="flat", borderwidth=0, width=px(8), arrowsize=px(8))

    def _ui_felepites(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)         # a lapok területe nyúlik

        self._fejlec_epites()

        self.lap_tarolo = tk.Frame(self, bg=SZIN["hatter"])
        self.lap_tarolo.grid(row=1, column=0, sticky="nsew")
        self.lap_tarolo.grid_columnconfigure(0, weight=1)
        self.lap_tarolo.grid_rowconfigure(0, weight=1)

        self._lablec_epites()

    def _fejlec_epites(self):
        """Felső sor: balra a lapfülek, jobbra a közös állapotjelző. A program
        nevét a címsor mutatja, itt csak a helyet foglalná."""
        keret = tk.Frame(self, bg=SZIN["hatter"], padx=px(16))
        keret.grid(row=0, column=0, sticky="ew", pady=(px(10), 0))
        keret.grid_columnconfigure(0, weight=1)

        # A "+" gomb a fülök közé, a jobb szélső mögé kerül (lásd
        # _lapcsik_ujraepites) - ahogy a böngészőkben megszokott.
        self.lap_csik = tk.Frame(keret, bg=SZIN["hatter"])
        self.lap_csik.grid(row=0, column=0, sticky="ew")

        jobb = tk.Frame(keret, bg=SZIN["hatter"])
        jobb.grid(row=0, column=1, padx=(px(16), px(6)))
        self.allapot_pont = self._cimke(jobb, "●", 8, SZIN["figyelem"])
        self.allapot_pont.pack(side="left", padx=(0, px(6)))
        self.allapot_cimke = self._cimke(jobb, "indulás…", 9)
        self.allapot_cimke.pack(side="left")

    def _lablec_epites(self):
        """Build szám kicsiben, bal alul - hibabejelentéskor ez az első kérdés,
        de ne foglalja az ablak címsorát."""
        keret = tk.Frame(self, bg=SZIN["hatter"], padx=px(24))
        keret.grid(row=2, column=0, sticky="ew", pady=(px(2), px(8)))
        self._cimke(keret, f"build {BUILD_SZAM}", 8,
                    SZIN["halvany2"]).pack(side="left")
        self._cimke(keret, "·", 8, SZIN["halvany2"]).pack(side="left", padx=6)
        # Kézi keresés: akkor is működik, ha az értesítést kikapcsolták.
        link = self._cimke(keret, "Frissítés keresése", 8, SZIN["halvany2"],
                           cursor="hand2")
        link.pack(side="left")
        link.bind("<Button-1>", lambda e: self.frissites_kereses(kezi=True))
        link.bind("<Enter>", lambda e: link.config(fg=SZIN["kiemel2"]))
        link.bind("<Leave>", lambda e: link.config(fg=SZIN["halvany2"]))

        self._cimke(keret, "·", 8, SZIN["halvany2"]).pack(side="left", padx=6)
        naplo = self._cimke(keret, "Naplófájl", 8, SZIN["halvany2"], cursor="hand2")
        naplo.pack(side="left")
        naplo.bind("<Button-1>", lambda e: self.lapok[0]._naplo_megnyitas())
        naplo.bind("<Enter>", lambda e: naplo.config(fg=SZIN["kiemel2"]))
        naplo.bind("<Leave>", lambda e: naplo.config(fg=SZIN["halvany2"]))

        # Ha van újabb build, itt marad egy kis jelzés akkor is, ha a felugró
        # ablakot elnyomták - erre kattintva bármikor előhozható.
        self.frissites_jelzo = self._cimke(keret, "", 8, SZIN["siker"],
                                           cursor="hand2")
        self.frissites_jelzo.bind("<Button-1>", lambda e: self._frissites_elohozas())

    # ----------------------------------------------------------- lapfülek --

    def uj_lap(self):
        """Új, üres lap - minden érték alapállapotban."""
        if len(self.lapok) >= self.LAP_MAX:
            messagebox.showinfo(
                "Lapok", f"Egyszerre legfeljebb {self.LAP_MAX} lap lehet nyitva.")
            return None
        self._lap_szamlalo += 1
        lap = Lap(self, self.lap_tarolo, self._lap_szamlalo)
        self.lapok.append(lap)
        # A közös üzenetek (eszközök ellenőrzése stb.) az új lap naplójába is
        # kerüljenek be, különben üresen indul.
        for sor in self.kozos_naplo:
            lap.naplo_kiiras(sor)
        self.lap_valtas(lap)
        return lap

    def lap_valtas(self, lap):
        if lap is None or lap not in self.lapok:
            return
        for l in self.lapok:
            if l is lap:
                l.grid(row=0, column=0, sticky="nsew")
            else:
                l.grid_remove()
        self.aktiv_lap = lap
        self._lapcsik_ujraepites()
        lap.fokusz()
        # Az újra megjelenített lapon a táblázat szélességét igazítani kell.
        lap.after_idle(lap._fa_szelesseg_igazitas)

    def kovetkezo_lap(self):
        if len(self.lapok) > 1 and self.aktiv_lap in self.lapok:
            i = self.lapok.index(self.aktiv_lap)
            self.lap_valtas(self.lapok[(i + 1) % len(self.lapok)])

    def lap_bezaras(self, lap):
        if lap is None or lap not in self.lapok:
            return
        if lap.letolt_fut and not messagebox.askyesno(
                "Lap bezárása",
                "Ezen a lapon még fut egy letöltés.\nMegszakítod és bezárod?"):
            return
        lap.lezaras()
        sorszam = self.lapok.index(lap)
        self.lapok.remove(lap)
        lap.destroy()
        if not self.lapok:
            self.uj_lap()                      # mindig maradjon egy lap
        elif self.aktiv_lap is lap:
            # A bezárt fül helyére kerülő szomszéd jön, mint a böngészőkben.
            self.lap_valtas(self.lapok[min(sorszam, len(self.lapok) - 1)])
        else:
            self._lapcsik_ujraepites()

    FUL_SZELES = 220           # ennyi hely jut egy fülnek, amíg belefér
    FUL_FER = 4                # ennyi fül fér ki normál ablakszélességben

    def _lapcsik_ujraepites(self):
        """A fülek teljes újrarajzolása (nyitás/zárás/váltás után).

        Kevés fül fix szélességű - egyetlen lap ne nyúljon végig a sávon -,
        soknál viszont egyenletesen összébb húzódnak, hogy mind kiférjen."""
        for w in self.lap_csik.winfo_children():
            w.destroy()
        # A korábbi oszlopbeállítások megmaradnának lapok bezárása után is,
        # ezért előbb mindet nullázzuk.
        for i in range(self.LAP_MAX + 2):
            self.lap_csik.grid_columnconfigure(i, weight=0, uniform="", minsize=0)
        szuk = len(self.lapok) > self.FUL_FER
        for i, lap in enumerate(self.lapok):
            if szuk:
                self.lap_csik.grid_columnconfigure(
                    i, weight=1, uniform="ful", minsize=0)
            else:
                self.lap_csik.grid_columnconfigure(
                    i, weight=0, uniform="", minsize=px(self.FUL_SZELES))
            self._ful_epites(lap, i)

        # "+" közvetlenül a jobb szélső fül mögött, mint a böngészőkben.
        n = len(self.lapok)
        self.uj_gomb = Gomb(self.lap_csik, "", self.uj_lap, "csendes", ikon="plusz",
                            padx=8, pady=8)
        self.uj_gomb.grid(row=0, column=n, sticky="w", padx=(px(2), 0))
        # A maradék helyet egy üres oszlop nyeli el, hogy a fülek ne nyúljanak.
        # Ha viszont szűkösen vagyunk, minden hely a füleké.
        self.lap_csik.grid_columnconfigure(
            n + 1, weight=0 if szuk else 1, uniform="", minsize=0)

    def _ful_epites(self, lap, oszlop):
        aktiv = lap is self.aktiv_lap
        hatter = SZIN["panel2"] if aktiv else SZIN["hatter"]
        ful = ttk.Frame(self.lap_csik, cursor="hand2",
                        style=hatteres_stilus("Ful.TFrame", SZIN["hatter"]))
        ful.state(["selected" if aktiv else "!selected"])
        ful.grid(row=0, column=oszlop, sticky="ew", padx=(0, px(4)))
        belso = tk.Frame(ful, bg=hatter)
        belso.pack(fill="both", expand=True, padx=px(8), pady=px(6))

        lap.ful_ikon = tk.Label(belso, bg=hatter, font=(BETU_VASTAG, 8), width=2)
        lap.ful_ikon.pack(side="left")
        zar = tk.Label(belso, bg=hatter, cursor="hand2", bd=0, text="✕",
                       fg=SZIN["halvany2"], font=(BETU, 8))
        zar.pack(side="right", padx=(px(6), px(2)))
        # A cím a maradék helyre kerül, így hosszú névnél sem tolja ki az X-et.
        lap.ful_cimke = tk.Label(belso, bg=hatter, anchor="w", width=1,
                                 fg=SZIN["szoveg"] if aktiv else SZIN["halvany"],
                                 font=(BETU_VASTAG if aktiv else BETU, 9))
        lap.ful_cimke.pack(side="left", fill="x", expand=True, padx=(px(4), 0))
        lap.ful_cimke.bind("<Configure>", lambda e, l=lap: self.lap_jelzes_frissites(l))

        zar.bind("<Button-1>", lambda e, l=lap: self.lap_bezaras(l))
        zar.bind("<Enter>", lambda e, w=zar: w.config(fg=SZIN["hiba"]))
        zar.bind("<Leave>", lambda e, w=zar: w.config(fg=SZIN["halvany2"]))

        # A gyerek widgetek elnyelnék a kattintást, ezért mindegyikre kell.
        for w in (ful, belso, lap.ful_ikon, lap.ful_cimke):
            w.bind("<Button-1>", lambda e, l=lap: self.lap_valtas(l))
            # Középső gomb: bezárás, mint a böngészőkben.
            w.bind("<Button-2>", lambda e, l=lap: self.lap_bezaras(l))
        self.lap_jelzes_frissites(lap)

    def lap_jelzes_frissites(self, lap):
        """Egy fül állapotjelzőjének frissítése - ezt hívja a Lap, amikor
        elemez, tölt vagy elkészül."""
        ikon = getattr(lap, "ful_ikon", None)
        if ikon is None:
            return
        try:
            if not ikon.winfo_exists():
                return
            jel, szin = lap.jelzes()
            # A százaléknak több hely kell, a pontnak és a pipának kevesebb.
            ikon.config(text=jel, fg=SZIN[szin], width=4 if len(jel) > 1 else 2)
            lap.ful_cimke.config(text=lap.ful_felirat())
        except tk.TclError:
            pass

    # ------------------------------------------------------------ közösek --

    def _fo_szalon(self, fv, *argumentumok, lap=None):
        """Feladat átadása a fő szálnak - bármelyik szálból hívható.

        A Tkinter nem szálbiztos, és egy háttérszálból hívott after() a program
        bezárásakor összeomlást is okozhat. Ezért a háttérszálak csak egy sorba
        tesznek, amit a fő szál ürít - így a sorrend is garantált."""
        if not self._destroyed:
            self._feladatok.put((lap, fv, argumentumok))

    def _feladatok_futtatasa(self):
        if self._destroyed:
            return
        # Előbb az újraütemezés: ha egy feladat párbeszédablakot nyit, a többi
        # lap haladása alatta is frissüljön.
        self.after(25, self._feladatok_futtatasa)
        for _ in range(300):
            try:
                lap, fv, argumentumok = self._feladatok.get_nowait()
            except queue.Empty:
                return
            if lap is not None and lap._lezarva:
                continue
            try:
                fv(*argumentumok)
            except Exception:
                self.report_callback_exception(*sys.exc_info())
            if self._destroyed:
                return

    def _allapot(self, szoveg, szin="halvany"):
        """A fejléc jobb oldalán látszó közös állapot (eszközök, hibák)."""
        def frissit():
            self.allapot_cimke.config(text=szoveg, fg=SZIN[szin])
            self.allapot_pont.config(fg=SZIN[szin if szin != "halvany" else "halvany2"])
        self._fo_szalon(frissit)

    def _log(self, szoveg, csak_fajlba=False):
        """Közös üzenet: a fájlba egyszer, a naplóablakba minden nyitott lapon.

        Megjegyezzük is, hogy a később nyitott lapok naplója se legyen üres."""
        fajlba_naplo(szoveg)
        if csak_fajlba:
            return
        self.kozos_naplo.append(szoveg)
        del self.kozos_naplo[:-50]
        for lap in list(self.lapok):
            lap.naplo_kiiras(szoveg)

    # ------------------------------------------------------------ eszközök --

    def _init_eszkozok(self):
        """Az eszközök letöltése és frissítése. Hiba (pl. nincs internet) esetén
        magától újrapróbálja, nem kell a programot újraindítani."""
        utolso_szazalek = [None]

        def halad(nev, szazalek):
            if int(szazalek) != utolso_szazalek[0]:
                utolso_szazalek[0] = int(szazalek)
                self._allapot(f"{nev} letöltése… {szazalek:.0f}%", "figyelem")

        self._log("Eszközök ellenőrzése…")
        varakozas, elozo_hiba = 10, None
        while not self._destroyed:
            try:
                self._allapot("eszközök ellenőrzése…", "figyelem")
                eszközök_letöltése(self._log, halad)
                break
            except Exception as e:
                fajlba_naplo(traceback.format_exc())
                if str(e) != elozo_hiba:
                    self._log(f"❌ Hiba az eszközök letöltésekor: {e}")
                    self._log("   Magától újrapróbálom, amint lehet.")
                elozo_hiba = str(e)
                self._allapot("eszközhiba – újrapróbálom", "hiba")
                time.sleep(varakozas)
                varakozas = min(varakozas * 2, 60)

        def elkeszult():
            self.eszkozok_keszen = True
            for lap in list(self.lapok):
                lap.eszkozok_elkeszultek()
        self._log("✅ Kész. Illeszd be a videó linkjét.")
        self._allapot("készen áll", "siker")
        self._fo_szalon(elkeszult)
        # A frissítés már használat közben fut: ha egy elemzés a régi verzió
        # miatt nem sikerülne, a mentőöv megvárja, és újrapróbálja.
        ytdlp_frissites(self._log)
        self._verziok_naplozasa()

    def _verziok_naplozasa(self):
        """Verziók a naplóba - hibakereséskor ez az első kérdés."""
        for cimke, parancs in (("yt-dlp", [YTDLP_EXE, "--ignore-config", "--version"]),
                               ("ffmpeg", [FFMPEG_EXE, "-version"]),
                               ("deno", [DENO_EXE, "--version"])):
            try:
                _, ki, hiba = futtatas(parancs, 30)
                elso = (ki or hiba).strip().splitlines()
                fajlba_naplo(f"{cimke} verzió: {elso[0] if elso else '?'}")
            except (OSError, subprocess.SubprocessError) as e:
                fajlba_naplo(f"{cimke} verzió lekérése sikertelen: {e}")

    def beallitasok_mentese(self, **valtozasok):
        """Beolvasztja a változásokat a közös beállításokba, majd ment.

        Azért nem felülírással, mert több forrás is ír bele (lapok, frissítési
        párbeszéd) - a teljes szótár kiírása eltüntetné a másik beállításait."""
        self.beallitas.update(valtozasok)
        beallitasok_mentes(self.beallitas)

    # --------------------------------------------------------- frissítés --

    def frissites_kereses(self, kezi=False):
        """Van-e újabb build a GitHubon. Induláskor automatikusan fut, de a
        lábléc linkjéről kézzel is indítható.

        A keresés akkor is lefut, ha a felugró ablakot kikapcsolták - a
        láblécbeli jelzés ilyenkor is megjelenik."""
        threading.Thread(target=self._frissites_worker, args=(kezi,),
                         daemon=True).start()

    def _frissites_worker(self, kezi):
        try:
            uj, exe_url, sha256 = legujabb_kiadas()
        except Exception as e:
            fajlba_naplo(f"frissítés-ellenőrzés sikertelen: {e}")
            if kezi:
                self._fo_szalon(messagebox.showwarning, "Frissítés",
                                f"Nem sikerült ellenőrizni a frissítést:\n{e}")
            return
        fajlba_naplo(f"frissítés-ellenőrzés: helyi build {BUILD_SZAM}, "
                     f"GitHubon {uj}")
        if uj and uj > BUILD_SZAM:
            self.elerheto_frissites = (uj, exe_url, sha256)
            self._fo_szalon(self._frissites_jelzo_frissites)
            if kezi or self.beallitas.get("frissites_ertesites", True):
                self._fo_szalon(self._frissites_ablak, uj, exe_url, sha256)
        elif kezi:
            self._fo_szalon(messagebox.showinfo, "Frissítés",
                            f"A legfrissebb verziót használod (build {BUILD_SZAM}).")

    def _frissites_jelzo_frissites(self):
        if not self.elerheto_frissites:
            return
        uj = self.elerheto_frissites[0]
        self.frissites_jelzo.config(text=f"●  Új verzió: build {uj}")
        self.frissites_jelzo.pack(side="left", padx=(10, 0))

    def _frissites_elohozas(self):
        if self.elerheto_frissites:
            self._frissites_ablak(*self.elerheto_frissites)

    def _frissites_ablak(self, uj, exe_url, sha256):
        if self._frissites_ablak_nyitva:
            self._frissites_ablak_nyitva.lift()
            return
        ablak = FrissitesAblak(self, uj, exe_url, sha256)
        self._frissites_ablak_nyitva = ablak
        # A <Destroy> a párbeszédablak minden gyerekére is lefut.
        ablak.bind("<Destroy>", lambda e: setattr(self, "_frissites_ablak_nyitva", None)
                   if e.widget is ablak else None)

    def _leallitas(self):
        """Minden munka leállítása, majd az ablak bezárása.

        A munkaszálaknak hagyunk pár másodpercet, hogy a félkész ideiglenes
        fájlokat eltakarítsák maguk után."""
        self.withdraw()
        for lap in self.lapok:
            lap.lezaras()
        self._destroyed = True
        hatarido = time.monotonic() + 8
        for lap in self.lapok:
            if lap.munkaszal:
                lap.munkaszal.join(max(0.0, hatarido - time.monotonic()))
        self.destroy()

    def kilepes_frissiteshez(self):
        """Kilépés kérdés nélkül: a segédszkript már vár a folyamat végére."""
        self._leallitas()

    def _kilep(self):
        futo = [l for l in self.lapok if l.letolt_fut]
        if futo and not messagebox.askyesno(
                "Kilépés",
                f"{len(futo)} lapon még fut letöltés.\nMegszakítod és kilépsz?"):
            return
        if self.aktiv_lap:
            try:
                self.aktiv_lap._beallitasok_mentese()
            except Exception:
                fajlba_naplo(traceback.format_exc())
        self._leallitas()


def _globalis_hibakezeles():
    """Minden elkapatlan kivétel a naplóba kerül - GUI alkalmazásnál nincs
    konzol, ami kiírná őket."""
    def hook(tipus, ertek, tb):
        fajlba_naplo("ELKAPATLAN KIVÉTEL:\n"
                     + "".join(traceback.format_exception(tipus, ertek, tb)))
        sys.__excepthook__(tipus, ertek, tb)

    sys.excepthook = hook
    if hasattr(threading, "excepthook"):
        def szal_hook(args):
            fajlba_naplo(f"KIVÉTEL A(Z) {args.thread.name} SZÁLBAN:\n"
                         + "".join(traceback.format_exception(
                             args.exc_type, args.exc_value, args.exc_traceback)))
        threading.excepthook = szal_hook


if __name__ == "__main__":
    _globalis_hibakezeles()
    fajlba_naplo("=" * 60)
    fajlba_naplo(f"Indulás | Python {sys.version.split()[0]} | "
                 f"{'exe' if getattr(sys, 'frozen', False) else 'forrás'} | "
                 f"napló: {NAPLO_FAJL}")
    try:
        # Enélkül a Windows 125-150%-os nagyításnál elmosódottra nyújtaná az
        # ablakot. Régi rendszeren nincs ilyen hívás, ott marad a nyújtás.
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    try:
        betuk_betoltese()
        app = Alkalmazas()
        app.mainloop()
    except Exception:
        fajlba_naplo("VÉGZETES HIBA:\n" + traceback.format_exc())
        raise
    fajlba_naplo("Kilépés.")
    # A letöltőszálak egy lassú hálózati kérésben még percekig ülhetnének, és
    # addig láthatatlanul futna a program (a frissítést is feltartva).
    os._exit(0)
