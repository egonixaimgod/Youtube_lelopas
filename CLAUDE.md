# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Single-file Windows desktop GUI (Tkinter) that wraps `yt-dlp` for downloading audio/video from YouTube and other sites. The application lives in [zeneletolto.py](zeneletolto.py) — stdlib only, no packages, no tests. Supporting files: [YouTubeLetolto.spec](YouTubeLetolto.spec) (PyInstaller), [bump_build.py](bump_build.py) (release build-number bump), [version_info.txt](version_info.txt) (Windows file-version resource), `betutipus/` (the bundled Inter font with its OFL licence — keep the licence next to the font files), `icon_youtube_letolto.ico` (a single 512 px entry — deliberately *not* a multi-size icon: Windows' own downscaling of the large bitmap looks sharper on this artwork than pre-baked 16/32 px entries did). The icon and the font are PyInstaller `datas`: a new asset must be added to the `.spec`, or it exists only when running from source.

**Language convention:** all identifiers, comments, log messages, and UI strings are in Hungarian (e.g. `letoltes_mappa`, `formatumok_lekerese`, `_megallitas`). Keep new code in Hungarian to match.

## Running / building

```powershell
python zeneletolto.py    # run (stdlib only, no pip install needed)
.\build.bat              # build dist\YouTube Letolto.exe from the .spec
.\rebuild_verzioszam_novelessel_es_github_pushal.bat   # bump BUILD_SZAM, build, git push, gh release
```

`bump_build.py` raises `BUILD_SZAM` in `zeneletolto.py` and mirrors it into `version_info.txt`. It takes `max(local, published-on-GitHub) + 1` — a release built from a stale checkout would otherwise move the published build number *backwards*.

Both build scripts move `dist\zeneletolto.log` aside before wiping `dist\` and put it back afterwards, and refuse to build while `YouTube Letolto.exe` is running (PyInstaller otherwise dies with a confusing `PermissionError` on the locked exe). **Never let a build delete that log** — it is often the only record of a user-reported failure.

No test suite, linter, or CI exists. `python -m pyflakes zeneletolto.py` catches the cheap mistakes. Verify real changes by running the GUI. For headless tests, load the module with `importlib`, then subclass **`Lap`** (the download engine lives there, not on the window) **without calling its `__init__`** — that would build widgets — and supply the handful of attributes the worker methods touch:

```python
class Teszt(z.Lap):
    def __init__(self):
        self._megszakitva = self._lezarva = False
        self.process = None
        self.azonosito = 0
        self.naplo_cimke = "[teszt]"
        self._haladas_utolso = 0.0
        self.fut = self.letolt_fut = self.felvetel = False
        self.lap_allapot, self.utolso_fajl = "", None
    def _log(self, s, csak_fajlba=False): print(s, flush=True)   # note the kwarg
    def _haladas_beallit(self, szazalek=None, szoveg=None, stilus=None): pass
    def _fo_szalon(self, fv, *a): pass
    def _leallt(self): return False
```

Set `LOCALAPPDATA` to a scratch folder *before* loading the module, so tests never touch the real tools and settings. `T._lekerdezes(url)` returns `(adat, hiba)`; `z.valasztekok(adat)[mod]` gives the rows of a mode (best last) and `z.alap_sor(lista, mod)` the default index. Then call `_szakasz_letoltes(terv)` or `_letoltes_ytdlp(terv)` with a `terv` dict (`url`, `mod`, `mappa`, `playlist`, `szakasz`, `formatum`, `legjobb`, `friss`, `konteneres`, `nyelv`, `vr`, `cim`, `azon`, `hossz`, `elo`, `info`). For UI tests, build a real `Alkalmazas()` (after `betuk_betoltese()`), pump it with `app.update()`, and drive `lap.url_mezo.set()` / `lap._url_valtozott()` / `lap._letoltes_inditasa()`. Run the interpreter with `PYTHONUTF8=1` — the Hungarian log lines and emoji raise `UnicodeEncodeError` on the default Windows console codepage (cp1250). Do not decode 8K AV1 while timing something else: software decoding takes every core and made unrelated steps look 7 s slow.

To screenshot the running GUI without stealing focus from the user, use `PrintWindow(hwnd, hdc, 2)` (PW_RENDERFULLCONTENT), not `CopyFromScreen` — the latter captures whatever window happens to be on top.

**Verifying downloaded output** (the GUI reporting success is not evidence the file is good):

```powershell
ffprobe -v error -show_entries format=duration -show_entries stream=codec_name,codec_type,width,height,r_frame_rate:stream_disposition=attached_pic -of default=noprint_wrappers=1 FILE
ffmpeg -v error -xerror -ss 600 -t 15 -i FILE -f null -    # decode a slice; non-zero exit = corruption
```

A correct **mp4** section has a duration matching the requested range to ~0.05 s; an **mkv** section starts at the preceding keyframe, so it is a few seconds longer (see below). Both must have **a real video stream** (this is the one that silently goes missing — see the webm note below), cover art, and decode cleanly at the start, middle and end. To prove A/V sync, compare `ffmpeg -c copy -f framehash` packet hashes of the section with those of the full file: every packet must exist there, with the same time offset for video and audio.

## Architecture

**Self-bootstrapping binaries.** The exe bundles no tools: on startup a daemon thread runs `eszközök_letöltése()`, which fetches `yt-dlp.exe`, `ffmpeg.exe`/`ffprobe.exe` (BtbN release zip) and `deno.exe` into `%LOCALAPPDATA%\ZeneLetolto\`. **Deno is required for full YouTube quality**: yt-dlp solves YouTube's JavaScript challenges with it, and without a JS runtime the high formats are missing. `fajl_letoltes()` writes to `.tmp`, verifies length, magic bytes and (where published) SHA-256, and only then moves the file into place. Anything invoking the tools must go through the module constants, and `_eszkozok_keszen()` must gate downloads because the bootstrap may still be running.

`ytdlp_frissites()` runs `yt-dlp -U` when the exe is older than `YTDLP_FRISSITES_NAPOK` (1), and `_lekerdezes()` also triggers it (`mentoov=True`) after a non-final analysis error. This is not optional polish: YouTube changes often enough that an old yt-dlp silently stops resolving formats.

### Format selection — traps that all bit us

`formatum_csoportositas(info)` reduces `info["formats"]` to one row per quality tier. Things it must keep doing:

1. **A quality tier is not a pixel height.** A 21:9 ultrawide video's best rendition is 3440×1440, and YouTube calls that **2160p (4K)** — its `format_note` says so. Grouping by `height` labelled it "1440p 2K" and users reported the 4K as missing. `minoseg_szint()` reads `format_note` first; only when that's absent does it fall back to geometry (portrait → width, ultrawide → `width * 9/16`), snapped to the nearest standard rung by `_szintre_illesztes()` so a 1935 estimate becomes 2160 rather than showing "1935p".

2. **Prefer `https` (DASH) over `m3u8` (HLS).** YouTube exposes the same stream twice; the HLS variant's `tbr` is inflated (itag 628 claims 30101 kbps and ~43 GiB for what itag 315 serves as 13076 kbps and 18.7 GiB — the HLS URL's own `sgovp` parameter names itag 315 as the source). Sorting by bitrate therefore always picked HLS, which is slower, has **no byte index** (so section downloads fell back to the slow path), and displayed a fake size. `protokoll_rangsor()` ranks protocol above bitrate everywhere: in the grouping, in `-S ...,proto,tbr`, and via `[protocol^=http]` in every `-f` chain.

3. **Storyboards are not video formats.** YouTube's `sb0`–`sb3` entries are mhtml image grids with a `height` (27, 45, 90, 180) and `vcodec: none`. A `has_video = vcodec != "none" or height` test let all four through, so the picker listed 12 "resolutions" for a video with 8. `valodi_video_formatum()` rejects `mhtml`, `vcodec in (none, images)`, and `format_note == storyboard`.

4. **The client decides what you get.** For a VR180 video the *same* `format_id` (e.g. 315) from the TV client is a flat, cropped 2D picture, while the `visionos` client returns the real two-eye image. The first client listed wins, so the analysis asks `KLIENS_VR` (`visionos,default`); only then is VR detectable. Everything else downloads with `KLIENS_ALAP` (`default`), because visionos links intermittently answer 403 after the first megabyte. `KLIENS_SIK` serves the flat version of a VR video in Videó mode. Each row carries its own `kliens`, and the download must use it.

5. **Two exceptions to "best number wins".** `-sr` / "AI-upscaled" formats are never the recommended best (`ai_felskalazott`). "1080p Premium" (616) exists only as HLS yet really is better, so the HLS rule above does not apply to it (`premium_formatum`).

6. **Dubbed audio.** Videos can carry dozens of audio languages; `legjobb_hang()` picks the original (`language_preference`), never whichever dub has the highest bitrate. `-S lang` must stay in every sort for the same reason.

Grouping runs in two passes: first one winner per real rendition — this collapses the https/HLS duplicate pair — then one winner per quality tier. With "Minden kodek" on, each codec keeps its own row. `legjobb_hang()` prefers audio-only over combined, non-DRC over DRC, and weighs codecs (`HANGKODEK_SULY`: 130 kbps Opus beats 130 kbps AAC, but not 256 kbps AAC).

**Two-phase flow: query then download.**
1. `formatumok_lekerese(url, extra=None)` runs `yt-dlp -j` (`YTDLP_TIMEOUT`) and returns `(info, hiba)`, where `hiba` has already been through `ytdlp_hiba_forditas()` — raw yt-dlp stderr is not shown to users. `extra` injects flags; the section downloader reuses it to pass `-S`/`-f` and get back the resolved `requested_formats` with direct stream URLs.
2. `_letoltes(terv)` is a thin dispatcher: routes to `_szakasz_letoltes()` when a time range is set (falling back to `_letoltes_ytdlp()` if that returns `False` for any reason other than cancellation), and owns the single `finally` that clears `fut`/`letolt_fut` and restores the buttons. `_letoltes_ytdlp()` deliberately does *not* reset UI state — don't reintroduce a second `finally` there.

If video mode starts with no fresh format list (`terv["friss"]` false), the worker calls `_formatum_biztositas()` and re-queries on the spot rather than sending the user back to press a button — the old code refused to start and demanded a re-query.

**Three modes** (`self.mod`; `mod_kert` remembers what the user chose while a VR video temporarily switches to VR). `zene` offers MP3 bitrates plus the *original* AAC/Opus track untouched — nothing sounds better than that one; the MP3 source is always the best track and is shown, since above ~130 kbps Opus the MP3 bitrate adds bytes, not quality. `video` downloads the picture as is. `vr` never converts anything: `vr_adatok()` detects the projection and `terv["vr"]["utotag"]` sets the name suffix players use (`_180_3D_SBS`, `_EAC360`, …); an undetected video gets `_3D_SBS`, which is right only if the source is side-by-side.

**Containers never mean re-encoding.** `--merge-output-format`, `--remux-video` and the section path's `-c copy` only change the box around a bit-identical stream; the program never re-encodes video. `konteneres_es_hang()` is the single place that decides: `auto` keeps the best picture *and* best audio (on YouTube VP9/AV1 + Opus) **in MP4**, `mp4` pairs the picture with AAC for old TVs, `mkv` forces MKV. `auto` used to mean MKV and users asked why their files had no preview: Windows reads neither the cover attachment nor resolution/bitrate/audio properties from Matroska (an AV1 mkv gets no thumbnail at all, `0x8004B200`), while the same packets in mp4 give all of it, plus frame-exact section starts. MKV remains the automatic choice only for codecs outside `MP4_KEP`/`MP4_HANG` (VP8, Vorbis). The dropdown's first entry names the resolved container live. In mp4 every ffmpeg step needs `-strict unofficial`, or the 3D/VR metadata is lost. In MKV the cover art is an **attachment**, not an `attached_pic` stream.

**Quality policy.** `_video_formatum_kifejezes()` builds a `/`-separated `-f` chain that starts with the exact ids and falls back only to the **same height** — it fails rather than silently delivering 360p. `formats=dashy` + `--concurrent-fragments 4` avoids YouTube's throttling, and `--abort-on-unavailable-fragments` turns a missing fragment into an error instead of a damaged file. `_letoltes_ytdlp()` retries transient errors (`ATMENETI_HIBA`) up to 5 times with fresh links, resuming from the partial file. `_fajl_ellenorzes()` runs ffprobe on every finished file, because exit code 0 does not prove the video stream is there.

**Files.** Partial downloads live in `<folder>\_felkesz_<video id>\`, so the target folder only ever contains finished files and a cancelled download can resume. Names carry the quality (`Cím [2160p60 HDR].mkv`); `utvonal_foglalas()` picks a free name and reserves it across tabs — finished files are never overwritten.

**Live streams** (`self.felvetel`). The button reads "Leállítás": stopping kills yt-dlp and `_felvetel_mentese()` remuxes the `.part` into a playable file, trimming the last 0.25 s because the kill cuts a packet in half. Each recording has its own timestamped partial folder, since a live stream cannot be resumed.

### Section downloads use a custom downloader — read this before touching it

`--download-sections` alone is unusable on YouTube, and the reason is non-obvious:

- YouTube throttles sequential GETs on googlevideo URLs to ~250 kB/s but serves `Range` requests at ~8 MB/s (measured 17–28 MB/s with 4 parallel requests).
- yt-dlp forces the **ffmpeg** downloader for `--download-sections`, and ffmpeg does not issue a Range request when seeking these URLs. It logs `Soft-seeking to offset N by draining M remaining byte(s)` and reads the file from byte 0 at the throttled rate. Reaching a 3-hour offset in an 8 GB file takes hours.
- Verified as *not* fixable via `-seekable 1`, `-multiple_requests`, `-noaccurate_seek`, `-http_seekable`, `--downloader native`, `--extractor-args youtube:formats=dashy`, browser cookies, or other player clients.

So `_szakasz_letoltes()` does the ranged fetch itself, for **both container families**:

- **mp4** (`mp4_sidx_olvasas`): YouTube's DASH mp4 streams are fragmented and carry a `sidx` box right after `moov` mapping subsegment durations to byte sizes.
- **webm** (`webm_cues_olvasas`): YouTube's VP9 renditions above 1080p are frequently webm-only (the 4K ultrawide case has no mp4 at 2160p at all), so mp4-only support silently degraded 4K requests to 1080p. Matroska carries the same information in `Cues`, which YouTube places in the init range before the first Cluster. `_ebml_vint`/`_ebml_elemek` are a minimal EBML reader; `CueTime` is in `TimestampScale` units (ns), hence `ido * timescale / 1e9`.

Both parsers return the same normalized index — `{"tipus", "adat_kezd", "meret", "pontok": [(time, byte_offset)]}` — which `index_byte_tartomany()` turns into a byte range, rounded outward to whole subsegments (they start on keyframes). The bytes are pulled in 4 MB `Range` chunks, **`SZAKASZ_PARHUZAM` (4) at a time**, into a **sparse** file (`FSCTL_SET_SPARSE`, so a 4-hour video costs KB of disk, not GB) sized to the full stream length (webm: up to the end of the range) — keeping the original byte offsets valid so ffmpeg can parse and seek it as an ordinary local file. ffmpeg then cuts with `-c copy` (lossless) and muxes video+audio.

**The webm sparse-file trap.** An mp4's `moov` fully describes the track, so ffmpeg needs no packets to know the codec. Matroska's `Tracks` does not carry the pixel format, so ffmpeg reads packets from the start of the file to find it — hits the sparse hole, logs `0x00 at pos N invalid as first byte of an EBML number`, and then **creates a duplicate, parameterless second stream** (`Could not find codec parameters for stream 1 ... unspecified pixel format`). The mux then exits 0 having silently dropped the video, leaving an "audio + cover art" mp4. `webm_elolap_tartomany()` therefore also fetches the first cluster (~6 MB, rounded up to a cue boundary) so the file parses from byte 0; seeking still jumps straight into the requested range via Cues. If you ever see a section download produce a file with no video stream, this is the mechanism.

The hole *after* the range bites too: ffmpeg reads until it sees a packet past the end of the cut, and if the range ends exactly there, the Matroska demuxer hunts through the zeros for the next cluster up to the end of the file (178 GB in one user's case: finished output, progress stuck at 100% for minutes). The webm temp file is therefore only as long as the end of the fetched range, so the demuxer meets EOF instead (`File ended prematurely` in the log is expected). The mp4 file must keep the full stream length: ffmpeg trusts the `sidx` only when it covers the whole file.

Consequences to keep in mind:
- If neither index is present (non-fragmented mp4, exotic site), `_szakasz_letoltes()` returns `False` and `_letoltes()` falls back to plain `--download-sections`, which is fine on sites that don't throttle.
- Playlists are not supported in section mode; `_letoltes_inditasa()` unchecks the playlist box after confirming.
- `_megallitas()` must set `_megszakitva` unconditionally — during the ranged fetch there is no subprocess to terminate, and every chunk worker polls that flag.
- **403 does not only mean "expired".** Fresh googlevideo links may refuse requests for a few seconds; yt-dlp publishes the moment as `available_at`, which `_elerhetoseg_varasa()` honours. On a 403/410 `_url_mentes()` first waits 1.5 s twice on the same link, then resolves a new one (up to 6 times) — always **under the lock**, so four threads don't each launch their own yt-dlp — and the workers resume where they were.
- **MKV cuts start at the keyframe.** Without re-encoding a cut can only begin on a keyframe. mp4 hides the lead-in with an edit list, so it is exact; Matroska has none, and cutting it like mp4 gave seconds of audio without picture. For mkv both streams therefore start at `nyitokep`, with three non-obvious details in `_vago_parancs()`: ffmpeg seeks video slightly *before* the requested time, so the target is `nyitokep + 0.15` (compensated by `-itsoffset`) — otherwise it lands in the sparse hole; audio needs `-copypriorss:a:0 0`, or it begins at the previous index point; and `-r:v:0` writes the real frame rate, because ffmpeg guessed 30000 fps from the partial source.
- `sparse_fajl_letrehozas()` returns `False` when the target filesystem won't hold a sparse file (exFAT/FAT32); the caller must bail rather than materialise a 100 GB zero-filled temp file.

Measured: 30 s taken from 2:06:00 of a 3.5-hour 4K (3440×1440 VP9) video = 64 MB fetched, 7 s wall clock, byte offset 12.4 GB. In production use it has served byte offsets past 172 GB without trouble.

**Thumbnails matter and are easy to lose.** `.mp4` has the `{9DBD2C50-62AD-11D0-B806-00C04FD706EC}` thumbnail provider registered, which extracts the *embedded cover art* rather than decoding a frame — so an mp4 without cover art gets no Explorer preview at all (`IShellItemImageFactory::GetImage` returns `0x8004B200`), and an 8K AV1 file would not be decodable for a frame grab anyway. The yt-dlp path gets this from `--embed-thumbnail`; the section path must do it itself via `_boritokep_letoltes()` (fetch `info["thumbnail"]`, transcode the WebP to JPEG with `-frames:v 1 -update 1` since mp4 can't hold WebP) plus `-disposition:v:N attached_pic`. `N` indexes **video streams, not inputs** — with video+audio inputs the cover is `v:1`, so the code counts video streams in `streamek` rather than reusing the input index. mp3 output takes the same cover via `-id3v2_version 3`. A missing cover is logged but never fails the download.

The section path bypasses `_letoltes_ytdlp()` entirely, so anything that path gets from yt-dlp flags — thumbnail, metadata, mp3 encoding — has to be reimplemented in the ffmpeg mux. That is exactly how cover art went missing for a user's first six downloads. When adding a yt-dlp flag to `_letoltes_ytdlp()`, check whether `_szakasz_letoltes()` needs the equivalent.

**Tags.** `fajl_adatok()` decides what a file carries (title, artist, album, date, genre, link, description), and `ffmetadata()` turns it, plus the chapters clipped and shifted to the cut range, into an ffmpeg metadata file that `_adatok_bekotese()` adds as the last input. Sections and live recordings both use it; it goes through a file because a description or an `.opus` cover (`METADATA_BLOCK_PICTURE`) can exceed the command-line limit. Dates must be written as `2026-12-24`: from yt-dlp's default `20261224` Windows shows the year as 10600, hence the `--parse-metadata … :%(meta_date)s` in `_kozos_kapcsolok()`.

**Time strings** are parsed by `ido_ertelmezes()` (`H:MM:SS`, `MM:SS`, or bare seconds; `.` and `,` accepted as separators) and rendered by `ido_formazas()`. `_szakasz_ellenorzes()` returns a tri-state — `None` (feature off), `False` (invalid, already reported to the user), or `(kezd_mp, veg_mp)` — so callers must test `is False` rather than falsiness, since a range starting at 0 is a valid truthy-ambiguous tuple.

Section output filenames embed the range (`Cím_[3-00-00_3-20-00].mp4`, via `fajlnev_tisztitas()`) so different excerpts of one video neither overwrite each other nor trip yt-dlp's "already downloaded" detection.

## Tabs: `Alkalmazas` owns the window, `Lap` owns a download

The window is a thin shell. **`Alkalmazas(tk.Tk)`** holds only what is shared: the ttk styles, the icon, the tool bootstrap thread, the header status line, the tab strip, and the footer build number. **`Lap(tk.Frame)`** is one complete download session — its own URL field, format list, section slider, folder, progress bar, log widget, worker thread, `process` and `_megszakitva` flag. Several `Lap`s run at once, independently; `FeluletSegedek` carries the `_cimke`/`_kartya` helpers both classes use.

Things this split makes load-bearing:

- **Every per-download value must live on the `Lap`, never on the window.** A stray `self.<something>` on `Alkalmazas` would silently be shared between concurrent downloads.
- **`_fo_szalon()` on a Lap checks `self._lezarva or self.alk._destroyed`.** A closed tab's worker thread keeps running for a moment; without the first flag it would touch destroyed widgets.
- **File-log lines carry `[lap N]` next to `[pid]`.** One process now runs several downloads, so the `[pid]` marker alone no longer separates them. `Lap._fajlnaplo()` adds the label; module-level helpers take an optional `lap=` argument (`fajlba_naplo`, `naplo_parancs`, `formatumok_lekerese`) so the yt-dlp argv lines are attributable too.
- **Temp filenames include the tab id** (`_felkesz_<pid>_<tab>_N.ext` in `_szakasz_letoltes`). Two tabs downloading the *same* video and range would otherwise write into each other's sparse temp files.
- **Shared messages are buffered in `kozos_naplo`** and replayed into every newly opened tab. `Alkalmazas._log()` only reaches the tabs that exist when it runs, so without the buffer a tab opened after startup had an empty log and no sign that the tools were ready.
- **`_letoltes_vege()` sets `lap_allapot`**, which drives the tab chip: `✓` (green) when finished, `%` while downloading, `◌` while analysing, `✕` on error. That is how a finished download is visible from another tab.
- **A tab's *displayed* name comes from its position, its *identity* from `azonosito`.** `ful_felirat()` uses `alk.lapok.index(self)` ("Új lap", "Új lap 2", …) so closing tabs renumbers the rest — otherwise a single open tab ends up labelled "Új lap 17" after some churn. `azonosito` stays monotonic because the log label and the temp filenames key off it, and reusing a number could collide with a tab that is still writing.
- The `+` button is re-created inside `_lapcsik_ujraepites()` at grid column `len(lapok)` — i.e. directly after the rightmost tab, browser-style — with the filler column after it.
- `_kilep()` (and `_leallitas()`, which joins the workers) asks before killing tabs that are still downloading, then calls `lezaras()` on each.

`LAP_MAX` is 8. Each tab's ranged fetch already opens `SZAKASZ_PARHUZAM` (4) connections, so eight tabs mean 32 parallel requests — more tabs would fight each other for bandwidth rather than go faster.

## Self-update

On startup (1.5 s after the window is up) `frissites_kereses()` asks the GitHub releases API for the latest release. The **contract with the release script** is the tag format: `legujabb_kiadas()` accepts only `re.fullmatch(r"build-(\d+)")` and reads the `.exe` asset's `browser_download_url` from it. If `rebuild_verzioszam_novelessel_es_github_pushal.bat` ever changes its tag naming, the updater silently stops finding anything — it deliberately fails *closed* (no update offered) rather than guessing a number out of an unrecognised tag.

The check always runs; only the popup is conditional. `frissites_ertesites: false` in the settings suppresses `FrissitesAblak`, but the footer still gets a green `● Új verzió: build N` label that reopens the dialog on click — so dismissing is never a dead end.

The "Ne jelenjen meg többé" checkbox is a **persisted preference, not a one-shot dismissal**: it opens reflecting the stored value (`value=not beallitas.get("frissites_ertesites", True)`), both buttons save it, and clearing it re-enables notifications. Keep those three properties together — a checkbox that saves but reopens blank looks broken the second time it is seen.

Replacing a running exe is the part with the traps:

- **Windows cannot overwrite a running exe**, so `frissites_telepites()` writes a small `.bat` that waits, then `move`s the downloaded file over `sys.executable`, `start`s it and deletes itself.
- **Launch the replacement with a cleaned environment — this is the one that actually bit us.** A frozen app's environment carries `_PYI_APPLICATION_HOME_DIR` (its `%TEMP%\_MEIxxxxxx` unpack dir), `_PYI_ARCHIVE_FILE` and `_PYI_PARENT_PROCESS_LEVEL`. The helper script inherits them, and so does the new exe it `start`s — whose bootloader then believes it is an already-unpacked *child* process and tries to load `python312.dll` from the **previous instance's** temp dir, which has just been deleted. The result is a `Failed to load Python DLL '…\_MEIxxxxxx\python312.dll' — LoadLibrary` box, the auto-restart never happening, and a suspicious multi-second gap in the log between "Kilépés" and the next "Indulás" (that gap is the user starting it by hand). `tiszta_kornyezet()` strips every `_PYI*` and `_MEIPASS2` variable before spawning the script. Verified end-to-end with a purpose-built onefile exe that replaces and relaunches itself: the restarted instance gets its own fresh `_MEI…` directory.
- The move itself is retried in a loop (up to ~60 s) — a onefile exe is two processes (bootloader parent + Python child) and `os.getpid()` is the child's, so the parent can still hold the file briefly. This is belt-and-braces, not the cause of the DLL error above.
- **Write that batch file with `newline=""`.** The script contains explicit `\r\n`, and text mode would translate those to `\r\r\n`. cmd then fails to match the `:varakozas` label, `goto` dies, and the whole script exits silently having replaced nothing — with `@echo off` and no console there is no error anywhere. This cost a debugging round; the symptom is "the update ran, nothing happened, the .bat is still there".
- **Launch it with `CREATE_NO_WINDOW` only, not `| DETACHED_PROCESS`.** Detached means no console at all, which makes the `tasklist`/`find`/`ping` pipeline unreliable. A plain child process already survives our exit.
- **Verify the download before trusting it**: `frissites_letoltes()` rejects anything that does not start with `MZ`, is under 1 MB, is shorter than announced, or does not match the SHA-256 digest GitHub publishes for the asset.
- **Paths travel in environment variables (`YTL_*`), never in the script text.** cmd reads the batch file in the OEM codepage, so a user name like "Kovács Őrs" written into it broke the swap and left the user without a program. System tools are called by full `%SystemRoot%\System32` path, because Git's Unix `find` may come first in `PATH`.
- If the file stays locked for a minute, the old exe is restarted: the user must never end up with nothing running.
- Running from source (`sys.frozen` false) there is nothing to swap: the button opens the releases page instead, and the checkbox is not saved on that path.

`Alkalmazas.beallitasok_mentese(**valtozasok)` **merges** into the shared `self.beallitas` before writing. The old per-Lap save wrote a fixed three-key dict, which would have wiped `frissites_ertesites` the next time anyone changed a folder.

## User interface

Dark theme drawn by the program itself. The font is **Inter**, loaded privately by `betuk_betoltese()` (`AddFontResourceExW` + `FR_PRIVATE`, falling back to Segoe UI) — it must run before the first `Tk()`. Rounded surfaces are ttk **image elements** generated by `rajz()`/`kerek()`; icons are glyph outlines taken from the system's Segoe MDL2 Assets by `ikon_kep()`. All sizes go through `px()`, because the process is DPI-aware. `Gomb`, `Kapcsolo` (toggle), `Mezo` and `TartomanySav` (two-handle range slider, kept in sync with the two time fields through the `_szakasz_frissul` guard) are the building blocks.

**Rules that exist because they broke.**
- ttk **tiles** the stretchable middle of an image element. With a 2 px middle the window took 34 s to appear; keep the large `nyujt` tiles.
- Image elements need `padding=0`, otherwise the image border is added to the widget's own padding.
- ttk recognises the moving part of a progress bar or scrollbar by the *end* of the element name (`pbar`, `thumb`, `trough`). Any other name renders but never moves.
- In a low window the log gives way (`_naplo_igazitas()`): otherwise the grid squeezes the body and the download folder slides under the action bar. The check compares *requested* heights, which Tk only updates on its next layout pass — hence `_naplo_utemezes()` after showing or hiding a row.
- The quality list's row `minsize` and the tree's `height=1` must stay small, so that the grid can shrink the list instead of pushing out the rows below it.
- A `ttk.Treeview` only redistributes column widths on `<Configure>`; `_fa_szelesseg_igazitas()` computes the name column explicitly.
- `tk.Frame`'s `padx`/`pady` take a **single** distance, unlike pack/grid's. `pady=(10, 14)` on a Frame raises `TclError: bad screen distance "10 14"`.
- A `ttk.Combobox`'s drop-down is a plain Tk `Listbox` reachable only through `option_add("*TCombobox*Listbox.…")`.
- `_mod_valtas()` must call `_lista_feltoltes()` **before** `_minoseg_osszefoglalo()`: the summary reads the tree's selection, which on a mode switch still points into the previous mode's list.
- The program has **no version number**, only `BUILD_SZAM` in the footer; the GitHub release is tagged `build-N`. The one numeric version is `version_info.txt`'s `filevers`/`prodvers`, because Windows requires a four-part tuple there — the build goes in the third slot.

**Gating.** `_felulet_allapot(elemezve)` greys out everything except the URL field until an analysis succeeds — before that there is nothing meaningful to configure. `_url_valtozott()` debounces 900 ms and analyses automatically, so the user never has to remember a separate query step.

**Progress.** yt-dlp prints machine-readable lines (`HALADAS_SABLON`, marked with `HALADAS_JEL`; finished files with `KESZ_JEL`), so nothing depends on its human-readable output. `_ytdlp_haladas()` merges the video and audio streams into one percentage using the sizes known in advance; postprocessor tags map to Hungarian status text. The ffmpeg mux reports through `-progress pipe:1`. `_haladas_fojtott()` caps updates at ~8/s.

## Cross-cutting invariants

**Threading contract.** Tkinter is not thread-safe, and even `after()` from a worker can crash while the interpreter shuts down. Workers therefore only put callables into a queue via `self._fo_szalon(...)`; the main thread empties it every 25 ms, which also guarantees order. A closed tab's callbacks are dropped. Worker threads receive their inputs in the `terv` dict rather than reading `self.*` widgets, so a mid-download UI change can't corrupt the running job.

**Concurrency guards.** `self.fut` blocks any second operation; `self.letolt_fut` marks a download specifically, which turns the download button into a cancel button. `_megszakitva` distinguishes user cancellation from a genuine failure when interpreting the exit code — and is also the *only* cancellation signal the ranged fetch has.

**Cancellation kills the process tree.** `folyamat_leallitas()` uses `taskkill /F /T /PID`: yt-dlp spawns ffmpeg and deno as children, and a plain `terminate()` left them running. All children also belong to a Windows **Job Object** (`KILL_ON_JOB_CLOSE`), so they die even if the program itself is killed. The update script is the one deliberate exception and must not be started through `folyamat_inditas()`.

**Subprocess conventions.** Every `yt-dlp` invocation uses `creationflags=subprocess.CREATE_NO_WINDOW` (no console flash) and an env with `PYTHONIOENCODING=utf-8` / `PYTHONUTF8=1`. Streaming output is read as **bytes** and decoded by `sor_dekodolas()` (utf-8, then the ANSI codepage). `ytdlp_alap()` must keep `--encoding utf-8`: the frozen `yt-dlp.exe` ignores the `PYTHON*` variables and writes in the ANSI codepage, silently **dropping** whatever is not in it. The full-width `？ ｜ ：` that replace forbidden characters in file names vanished from the reported path, so finished downloads were reported as failed.

**Logging.** `_log()` writes every line to `zeneletolto.log` next to the exe (`sys.executable` when frozen, else the script dir; falls back to `APP_MAPPA` if that path is read-only) *and* to the GUI widget — pass `csak_fajlba=True` for file-only lines such as raw ffmpeg output and yt-dlp internals. The file is the debugging surface: it also records yt-dlp/ffmpeg versions, every subprocess argv (`naplo_parancs()` truncates signed googlevideo URLs), index/byte-range details, and full tracebacks via `sys.excepthook` + `threading.excepthook` (a windowed PyInstaller build has no console — the `bad screen distance` crash above was diagnosed purely from this file). New files get a UTF-8 BOM so Notepad renders the accents; it rotates to `.1` past 5 MB. Lines carry `[pid]` because users run several instances at once and all of them append to the same file — through `_hozzafuzes()`, whose `FILE_APPEND_DATA` handle makes each line one atomic write. Python's `"a"` mode seeks and then writes, and lost almost half of the lines with four instances running.

**Settings** (`beallitasok.json` in `APP_MAPPA`) persist the download folder and mode; failures to read or write are non-fatal by design.
