#!/usr/bin/env python3
"""
PeteFilms for M5Stack Cardputer Zero (320x170 LCD, ES8389 3.5mm Headphone Audio).
App inside M5CardputerZero-APPLaunch:
  - Search by film name AND/OR UK BBFC age rating AND/OR Why It's Rated That -> Enter
  - Browse scrollable film list -> Enter to inspect UK reason + description -> Watch
  - Fullscreen video playback via mpv + PipeWire / 3.5mm headphone jack:
      * Enter / Space : Pause / Resume
      * Left / Right  : Seek Backward / Forward (-10s / +10s)
      * Up / Down     : Volume Up / Down
      * H             : Toggle 3.5mm Headphone mode (mute internal speaker) / Speaker
      * S             : Toggle English subtitles
      * Esc           : Close film and return straight to PeteFilms homepage
"""

from __future__ import annotations

import concurrent.futures
import evdev
from evdev import ecodes
import io
import json
import os
import re
import select
import signal
import socket
import subprocess
import textwrap
import time
import urllib.parse

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import requests

TMDB_KEY = "9c4a0f590eb9b5d3af6b1fc6966cdccc"
TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMG_W92 = "https://image.tmdb.org/t/p/w92"

FB_PATH = "/dev/fb0"
WIDTH = 320
HEIGHT = 170
MPV_SOCK = "/tmp/petefilms-mpv.sock"

RATINGS = ["ALL", "U", "PG", "12A", "12", "15"]
REASONS = [
    ("ALL", "Any Reason"),
    ("violence", "Violence & Combat"),
    ("language", "Strong Language"),
    ("horror", "Horror & Threat"),
    ("substance", "Crime & Substances"),
    ("mature_themes", "Mature Themes"),
    ("sexual", "Sex / Nudity"),
    ("scifi_peril", "Sci-Fi & Peril"),
    ("family", "Family Friendly"),
]
REASON_DISCOVER_GENRES = {
    "violence": "28|10752",
    "language": "80|35|28",
    "horror": "27|53",
    "substance": "80",
    "mature_themes": "18|36",
    "sexual": "10749",
    "scifi_peril": "878|12",
    "family": "10751|16",
}
FALLBACK_COUNTRIES = ("US", "AU", "CA", "DE")

BBFC_COLORS = {
    "ALL": ((14, 165, 233), (255, 255, 255)),
    "U": ((22, 163, 74), (255, 255, 255)),
    "PG": ((234, 179, 8), (12, 16, 26)),
    "12A": ((249, 115, 22), (255, 255, 255)),
    "12": ((234, 88, 12), (255, 255, 255)),
    "15": ((236, 72, 153), (255, 255, 255)),
    "18": ((239, 68, 68), (255, 255, 255)),
    "NR": ((51, 65, 85), (226, 232, 240)),
}

C_BG = (7, 11, 20)
C_BAR = (11, 18, 34)
C_SURFACE = (15, 24, 44)
C_ELEVATED = (24, 38, 68)
C_BORDER = (46, 70, 110)
C_ACCENT = (56, 189, 248)
C_ACCENT_DARK = (14, 116, 178)
C_TEXT = (241, 245, 249)
C_MUTED = (148, 163, 184)
C_GOLD = (250, 204, 21)


def load_font(bold: bool, size: int) -> ImageFont.ImageFont:
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


FONT_10 = load_font(False, 10)
FONT_10B = load_font(True, 10)
FONT_11 = load_font(False, 11)
FONT_11B = load_font(True, 11)
FONT_12B = load_font(True, 12)


def normalize_uk_cert(raw: str) -> str:
    c = str(raw or "").strip().upper()
    if c in ("U", "PG", "12A", "12", "15", "18"):
        return c
    if c in ("R18", "18+"):
        return "18"
    return ""


def map_foreign_cert_to_uk(country: str, raw: str) -> str | None:
    c = str(raw or "").strip().upper()
    if not c:
        return None
    if country == "US":
        if c in ("G", "TV-G", "TV-Y"):
            return "U"
        if c in ("PG", "TV-PG", "TV-Y7"):
            return "PG"
        if c == "PG-13":
            return "12A"
        if c == "TV-14":
            return "12"
        if c == "R":
            return "15"
        if c in ("NC-17", "TV-MA", "X"):
            return "18"
    elif country == "AU":
        if c in ("G", "C", "P"):
            return "U"
        if c == "PG":
            return "PG"
        if c == "M":
            return "12A"
        if c in ("MA15+", "MA 15+"):
            return "15"
        if c in ("R18+", "R 18+", "X18+"):
            return "18"
    elif country == "CA":
        if c in ("G", "C", "C8"):
            return "U"
        if c == "PG":
            return "PG"
        if c in ("14A", "14+"):
            return "12A"
        if c == "18A":
            return "15"
        if c in ("R", "A", "18+"):
            return "18"
    elif country == "DE":
        if c in ("0", "FSK 0"):
            return "U"
        if c in ("6", "FSK 6"):
            return "PG"
        if c in ("12", "FSK 12"):
            return "12A"
        if c in ("16", "FSK 16"):
            return "15"
        if c in ("18", "FSK 18"):
            return "18"
    return None


def infer_descriptor_reason_ids(text: str) -> list[str]:
    ids: list[str] = []
    if re.search(r"violen|combat|fight|weapon|gore|blood", text, re.I):
        ids.append("violence")
    if re.search(r"language|swearing|profan", text, re.I):
        ids.append("language")
    if re.search(r"horror|threat|scary|suspense|disturbing|jump scare", text, re.I):
        ids.append("horror")
    if re.search(r"drug|alcohol|smoking|substance|crime|criminal", text, re.I):
        ids.append("substance")
    if re.search(r"sex|nudity|erotic", text, re.I):
        ids.append("sexual")
    if re.search(r"theme|discrimination|self harm|suicide", text, re.I):
        ids.append("mature_themes")
    if re.search(r"peril|danger", text, re.I):
        ids.append("scifi_peril")
    return ids


def classify_reasons(cert: str, descriptors: list[str], keyword_text: str, genres: list[str]) -> tuple[list[str], list[str]]:
    gset = set(genres)
    sig = {
        "gore": bool(re.search(r"\b(gore|splatter|torture|bloodbath|dismemberment|slasher|serial killer)\b", keyword_text, re.I)),
        "violence": bool(re.search(r"\b(violence|violent|murder|homicide|assassination|massacre)\b", keyword_text, re.I)),
        "combat": bool(re.search(r"\b(war|battle|combat|terrorism|martial arts|gunfight|shootout|revenge)\b", keyword_text, re.I)) or "Action" in gset or "War" in gset,
        "crime": bool(re.search(r"\b(crime|cartel|mafia|gangster|heist|organized crime|kidnapping)\b", keyword_text, re.I)) or "Crime" in gset,
        "substances": bool(re.search(r"\b(drug|cocaine|meth|heroin|narcotics|overdose|addiction|alcoholism|smoking|cannabis)\b", keyword_text, re.I)),
        "sexual": bool(re.search(r"\b(nudity|erotic|sexuality|sexual|prostitution|infidelity|stripper|affair|seduction|lust|brothel|strip club|escort|one night stand|hookup|sex comedy|sensual|passion|adult comedy)\b", keyword_text, re.I)),
        "language": bool(re.search(r"\b(profanity|vulgar|swearing|foul language|coarse language|strong language|bad language|explicit|raunchy|stand-up|satire|dark comedy|stoner|gangster|mob|hitman)\b", keyword_text, re.I)),
        "mature_themes": bool(re.search(r"\b(suicide|self harm|depression|trauma|abuse|ptsd|grief|antisemitism|prejudice)\b", keyword_text, re.I)) or "Drama" in gset,
        "horror": bool(re.search(r"\b(horror|haunting|demon|possession|occult|zombie|monster|supernatural|jump scare)\b", keyword_text, re.I)) or "Horror" in gset or "Thriller" in gset,
        "scifi_peril": bool(re.search(r"\b(dystopia|apocalypse|post-apocalyptic|invasion|survival|alien|spaceship|space opera|disaster|atomic bomb)\b", keyword_text, re.I)) or "Science Fiction" in gset or "Adventure" in gset,
        "family": bool(re.search(r"\b(family|friendship|coming of age|childhood|computer animation)\b", keyword_text, re.I)) or "Family" in gset or "Animation" in gset,
    }

    reasons: list[str] = []
    reason_ids: set[str] = set()

    def add_reason(txt: str) -> None:
        if txt and txt not in reasons:
            reasons.append(txt)

    for desc in descriptors:
        add_reason(desc)
        reason_ids.update(infer_descriptor_reason_ids(desc))

    if cert == "U":
        reason_ids.add("family")
        if sig["scifi_peril"]:
            add_reason("Very mild fantasy peril framed for kids")
            reason_ids.add("scifi_peril")
        if sig["family"] or "Comedy" in gset or "Family" in gset:
            add_reason("Lighthearted family-suitable storytelling")
    elif cert == "PG":
        reason_ids.add("family")
        if sig["scifi_peril"] or sig["combat"]:
            add_reason("Mild threat, fantasy peril, or mild action")
            reason_ids.add("scifi_peril")
        if sig["horror"]:
            add_reason("Mild scary moments with parental guidance")
        if sig["family"] or "Comedy" in gset:
            add_reason("Mild thematic elements and family humor")
    elif cert in ("12A", "12"):
        if sig["combat"] or sig["violence"]:
            add_reason("Moderate action violence, combat, or threat")
            reason_ids.add("violence")
        if sig["scifi_peril"]:
            add_reason("Sustained sci-fi or adventure peril")
            reason_ids.add("scifi_peril")
        if sig["crime"]:
            add_reason("Moderate crime or thriller tension")
            reason_ids.add("substance")
        if sig["horror"]:
            add_reason("Moderate threat, suspense, and tense scenes")
            reason_ids.add("horror")
        if sig["substances"]:
            add_reason("Infrequent references to drugs or alcohol")
            reason_ids.add("substance")
        if sig["language"]:
            add_reason("Moderate bad language or infrequent strong language")
            reason_ids.add("language")
        if sig["mature_themes"]:
            add_reason("Mature emotional or dramatic themes")
            reason_ids.add("mature_themes")
    elif cert == "15":
        if sig["violence"] or sig["combat"] or sig["gore"]:
            add_reason("Strong violence, combat, or bloody detail")
            reason_ids.add("violence")
        if sig["horror"]:
            add_reason("Strong threat, suspense, or frightening scenes")
            reason_ids.add("horror")
        if sig["substances"]:
            add_reason("Strong drug, alcohol, or substance misuse")
            reason_ids.add("substance")
        elif sig["crime"]:
            add_reason("Gritty criminal themes and intense conflict")
            reason_ids.add("substance")
        if sig["language"] or bool(gset & {"Comedy", "Crime", "Action", "Thriller", "War"}):
            add_reason("Frequent strong language")
            reason_ids.add("language")
        if sig["sexual"] or "Romance" in gset:
            add_reason("Strong sex references or nudity")
            reason_ids.add("sexual")
        if sig["mature_themes"]:
            add_reason("Strong mature and psychological themes")
            reason_ids.add("mature_themes")
        if sig["scifi_peril"]:
            reason_ids.add("scifi_peril")
    elif cert in ("18", "R18"):
        if sig["gore"] or sig["violence"] or sig["combat"]:
            add_reason("Very strong, bloody, or graphic violence")
            reason_ids.add("violence")
        if sig["horror"]:
            add_reason("Strong horror imagery and disturbing scenes")
            reason_ids.add("horror")
        if sig["substances"] or sig["crime"]:
            add_reason("Hard drug misuse or adult crime themes")
            reason_ids.add("substance")
        if sig["language"] or bool(gset & {"Comedy", "Crime", "Action", "Thriller", "Horror"}):
            add_reason("Very strong pervasive language")
            reason_ids.add("language")
        if sig["sexual"] or "Romance" in gset:
            add_reason("Explicit sexual content or strong adult nudity")
            reason_ids.add("sexual")
        if sig["mature_themes"]:
            add_reason("Intense adult dramatic themes")
            reason_ids.add("mature_themes")
    else:
        if genres:
            add_reason(f"Genres: {', '.join(genres[:3])}")
        if sig["scifi_peril"]:
            reason_ids.add("scifi_peril")
        if sig["combat"] or sig["violence"]:
            reason_ids.add("violence")
        if sig["horror"]:
            reason_ids.add("horror")
        if sig["substances"] or sig["crime"]:
            reason_ids.add("substance")
        if sig["mature_themes"]:
            reason_ids.add("mature_themes")
        if sig["family"]:
            reason_ids.add("family")

    if not reasons:
        fallback = {
            "U": "Suitable for all audiences",
            "PG": "General viewing with mild content",
            "12A": "Moderate action, threat, or occasional strong language",
            "12": "Moderate themes, violence, and occasional strong language",
            "15": "Strong violence, frequent strong language, or mature themes",
            "18": "Adult-only themes, graphic violence, or strong content",
        }.get(cert, "No UK BBFC certificate on file")
        add_reason(fallback)

    return reasons, sorted(reason_ids)


class FramebufferDisplay:
    def __init__(self, path: str = FB_PATH, width: int = WIDTH, height: int = HEIGHT):
        self.path = path
        self.width = width
        self.height = height
        self.fd: int | None = None
        self.open()

    def open(self) -> None:
        if self.fd is None:
            self.fd = os.open(self.path, os.O_RDWR)

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def clear(self) -> None:
        self.blit(Image.new("RGB", (self.width, self.height), (0, 0, 0)))

    def blit(self, img: Image.Image) -> None:
        if self.fd is None:
            self.open()
        if img.size != (self.width, self.height):
            img = img.resize((self.width, self.height))
        arr = np.asarray(img.convert("RGB"), dtype=np.uint16)
        r = (arr[:, :, 0] & 0xF8) << 8
        g = (arr[:, :, 1] & 0xFC) << 3
        b = arr[:, :, 2] >> 3
        raw = (r | g | b).astype("<u2").tobytes()
        os.lseek(self.fd, 0, os.SEEK_SET)
        view = memoryview(raw)
        sent = 0
        while sent < len(raw):
            n = os.write(self.fd, view[sent:])
            if n <= 0:
                break
            sent += n


class AudioRouter:
    """Routes ES8389 audio cleanly to the 3.5mm headphone jack (Speaker off) or internal Speaker."""

    def __init__(self) -> None:
        os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000")
        self.initial_speaker_on = self._read_speaker_state()
        self.headphone_only = True
        self.apply(headphone_only=True)

    def _run_quiet(self, cmd: list[str]) -> str:
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
            return out.stdout or ""
        except Exception:
            return ""

    def _read_speaker_state(self) -> bool:
        out = self._run_quiet(["amixer", "-c", "1", "sget", "Speaker"])
        return "[off]" not in out

    def apply(self, headphone_only: bool) -> None:
        self.headphone_only = headphone_only
        self._run_quiet(["amixer", "-c", "1", "set", "Speaker", "off" if headphone_only else "on"])
        self._run_quiet(["amixer", "-c", "1", "set", "DACL", "82%"])
        self._run_quiet(["amixer", "-c", "1", "set", "DACR", "82%"])
        self._run_quiet(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])

    def toggle(self) -> bool:
        self.apply(not self.headphone_only)
        return self.headphone_only

    def change_volume(self, delta_pct: int) -> None:
        sign = f"{abs(delta_pct)}%+" if delta_pct >= 0 else f"{abs(delta_pct)}%-"
        self._run_quiet(["wpctl", "set-volume", "-l", "1.2", "@DEFAULT_AUDIO_SINK@", sign])

    def restore(self) -> None:
        self._run_quiet(["amixer", "-c", "1", "set", "Speaker", "on" if self.initial_speaker_on else "off"])


KEY_CHARS = {
    ecodes.KEY_A: ("a", "A"), ecodes.KEY_B: ("b", "B"), ecodes.KEY_C: ("c", "C"),
    ecodes.KEY_D: ("d", "D"), ecodes.KEY_E: ("e", "E"), ecodes.KEY_F: ("f", "F"),
    ecodes.KEY_G: ("g", "G"), ecodes.KEY_H: ("h", "H"), ecodes.KEY_I: ("i", "I"),
    ecodes.KEY_J: ("j", "J"), ecodes.KEY_K: ("k", "K"), ecodes.KEY_L: ("l", "L"),
    ecodes.KEY_M: ("m", "M"), ecodes.KEY_N: ("n", "N"), ecodes.KEY_O: ("o", "O"),
    ecodes.KEY_P: ("p", "P"), ecodes.KEY_Q: ("q", "Q"), ecodes.KEY_R: ("r", "R"),
    ecodes.KEY_S: ("s", "S"), ecodes.KEY_T: ("t", "T"), ecodes.KEY_U: ("u", "U"),
    ecodes.KEY_V: ("v", "V"), ecodes.KEY_W: ("w", "W"), ecodes.KEY_X: ("x", "X"),
    ecodes.KEY_Y: ("y", "Y"), ecodes.KEY_Z: ("z", "Z"),
    ecodes.KEY_1: ("1", "!"), ecodes.KEY_2: ("2", "@"), ecodes.KEY_3: ("3", "#"),
    ecodes.KEY_4: ("4", "$"), ecodes.KEY_5: ("5", "%"), ecodes.KEY_6: ("6", "^"),
    ecodes.KEY_7: ("7", "&"), ecodes.KEY_8: ("8", "*"), ecodes.KEY_9: ("9", "("),
    ecodes.KEY_0: ("0", ")"), ecodes.KEY_SPACE: (" ", " "),
    ecodes.KEY_MINUS: ("-", "_"), ecodes.KEY_EQUAL: ("=", "+"),
    ecodes.KEY_DOT: (".", ">"), ecodes.KEY_COMMA: (",", "<"),
    ecodes.KEY_SLASH: ("/", "?"), ecodes.KEY_APOSTROPHE: ("'", '"'),
    ecodes.KEY_SEMICOLON: (";", ":"),
}


class KeyboardInput:
    """Non-blocking grabbed evdev keyboard reader for tca8418c and external USB keyboards."""

    def __init__(self) -> None:
        self.devices: list[evdev.InputDevice] = []
        self.shift = False
        self.caps = False
        self.open_devices()

    def open_devices(self) -> None:
        chosen: list[evdev.InputDevice] = []
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
                name_low = (dev.name or "").lower()
                if "hdmi" in name_low or "headphone" in name_low or "ir_recv" in name_low:
                    dev.close()
                    continue
                caps = dev.capabilities().get(ecodes.EV_KEY, [])
                if ecodes.KEY_ENTER in caps or ecodes.KEY_A in caps or "tca8418" in name_low:
                    try:
                        dev.grab()
                    except OSError:
                        pass
                    chosen.append(dev)
                else:
                    dev.close()
            except Exception:
                pass
        self.devices = chosen

    def close(self) -> None:
        for dev in self.devices:
            try:
                dev.ungrab()
            except Exception:
                pass
            try:
                dev.close()
            except Exception:
                pass
        self.devices = []

    def poll_events(self, timeout: float = 0.05) -> list[tuple[int, str | None]]:
        if not self.devices:
            time.sleep(timeout)
            return []
        events_out: list[tuple[int, str | None]] = []
        r, _, _ = select.select(self.devices, [], [], timeout)
        for dev in r:
            try:
                for ev in dev.read():
                    if ev.type != ecodes.EV_KEY:
                        continue
                    code, val = ev.code, ev.value
                    if code in (ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT):
                        self.shift = val != 0
                        continue
                    if code == ecodes.KEY_CAPSLOCK and val == 1:
                        self.caps = not self.caps
                        continue
                    if val == 0:
                        continue
                    if val == 2 and code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.KEY_ESC):
                        continue
                    ch: str | None = None
                    if code in KEY_CHARS:
                        low, hi = KEY_CHARS[code]
                        ch = (hi if (self.shift ^ self.caps) else low) if (ecodes.KEY_A <= code <= ecodes.KEY_Z) else (hi if self.shift else low)
                    events_out.append((code, ch))
            except OSError:
                pass
        return events_out


class PeteFilmsApp:
    def __init__(self) -> None:
        self.fb = FramebufferDisplay()
        self.audio = AudioRouter()
        self.kb = KeyboardInput()
        self.http = requests.Session()
        self.http.headers.update(
            {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
        )

        self.screen = "HOME"  # HOME | RESULTS | DETAILS | PLAYING
        self.home_focus = 0  # 0=name, 1=age rating, 2=why rated, 3=search button
        self.query = ""
        self.rating_idx = 0
        self.reason_idx = 0

        self.results: list[dict] = []
        self.result_idx = 0
        self.result_scroll = 0
        self.status_msg = ""
        self.next_page = 1
        self.has_more = False
        self.seen_ids: set[int] = set()
        self.search_ctx: dict | None = None

        self.detail_film: dict | None = None
        self.detail_poster: Image.Image | None = None
        self.detail_lines: list[str] = []
        self.detail_scroll = 0

        self.info_cache: dict[int, dict] = {}
        self.running = True
        self.mpv_proc: subprocess.Popen | None = None
        self.toast_text = ""
        self.toast_until = 0.0

    def show_toast(self, msg: str, secs: float = 1.6) -> None:
        self.toast_text = msg
        self.toast_until = time.monotonic() + secs

    def get_film_classification(self, movie_id: int, overview_hint: str = "") -> dict:
        if movie_id in self.info_cache:
            return self.info_cache[movie_id]
        try:
            r = self.http.get(
                f"{TMDB_BASE}/movie/{movie_id}",
                params={"api_key": TMDB_KEY, "append_to_response": "release_dates,keywords,videos"},
                timeout=7,
            )
            data = r.json() if r.ok else {}
        except Exception:
            data = {}

        genres = [g["name"] for g in (data.get("genres") or []) if isinstance(g, dict) and g.get("name")]
        rd_results = ((data.get("release_dates") or {}).get("results") or [])
        gb = next((x for x in rd_results if str(x.get("iso_3166_1", "")).upper() == "GB"), None)
        gb_certs: list[str] = []
        descriptors: list[str] = []
        if gb:
            for rd in gb.get("release_dates") or []:
                c = normalize_uk_cert(rd.get("certification", ""))
                if c and c not in gb_certs:
                    gb_certs.append(c)
                for desc in rd.get("descriptors") or []:
                    if isinstance(desc, str) and desc.strip() and desc.strip() not in descriptors:
                        descriptors.append(desc.strip())

        cert = gb_certs[0] if gb_certs else ""
        if not cert:
            for cc in FALLBACK_COUNTRIES:
                grp = next((x for x in rd_results if str(x.get("iso_3166_1", "")).upper() == cc), None)
                if grp:
                    for rd in grp.get("release_dates") or []:
                        mapped = map_foreign_cert_to_uk(cc, rd.get("certification", ""))
                        if mapped:
                            cert = mapped
                            break
                if cert:
                    break
        cert = "18" if data.get("adult") else (cert or "NR")
        all_certs = ["18"] if data.get("adult") else (gb_certs if gb_certs else [cert])

        kw_block = data.get("keywords") or {}
        kw_list = kw_block.get("keywords") or kw_block.get("results") or []
        kw_text = " ".join(str(k.get("name", "")) for k in kw_list if isinstance(k, dict))
        ov = str(data.get("overview") or overview_hint or "")
        reasons, reason_ids = classify_reasons(cert, descriptors, f"{kw_text} {ov}", genres)

        info = {
            "cert": cert,
            "all_certs": all_certs,
            "reasons": reasons,
            "reason_ids": reason_ids,
            "genres": genres,
            "full": data,
        }
        self.info_cache[movie_id] = info
        return info

    def _fetch_and_classify_pages(self, ctx: dict, pages: list[int], max_candidates: int = 72) -> list[dict]:
        q = ctx["query"]
        selected_rating = ctx["rating"]
        selected_reason_id = ctx["reason_id"]
        items: list[dict] = []

        for pg in pages:
            if q:
                r = self.http.get(
                    f"{TMDB_BASE}/search/movie",
                    params={"api_key": TMDB_KEY, "query": q, "include_adult": "false", "page": pg},
                    timeout=8,
                )
            elif selected_reason_id != "ALL":
                base_params: dict[str, str | int] = {
                    "api_key": TMDB_KEY,
                    "sort_by": "popularity.desc",
                    "include_adult": "false",
                    "with_genres": REASON_DISCOVER_GENRES.get(selected_reason_id, ""),
                    "certification_country": "GB",
                }
                if selected_rating != "ALL":
                    base_params["certification"] = selected_rating
                elif selected_reason_id in ("language", "sexual", "substance"):
                    base_params["certification"] = "15"
                elif selected_reason_id in ("violence", "horror", "mature_themes"):
                    base_params["certification"] = "12A|12|15"
                elif selected_reason_id == "family":
                    base_params["certification"] = "U|PG"
                else:
                    base_params["certification.lte"] = "15"
                r = self.http.get(f"{TMDB_BASE}/discover/movie", params={**base_params, "page": pg}, timeout=8)
            elif selected_rating != "ALL":
                r = self.http.get(
                    f"{TMDB_BASE}/discover/movie",
                    params={
                        "api_key": TMDB_KEY,
                        "certification_country": "GB",
                        "certification": selected_rating,
                        "sort_by": "popularity.desc",
                        "include_adult": "false",
                        "page": pg,
                    },
                    timeout=8,
                )
            else:
                r = self.http.get(
                    f"{TMDB_BASE}/discover/movie",
                    params={
                        "api_key": TMDB_KEY,
                        "certification_country": "GB",
                        "certification.lte": "15",
                        "sort_by": "popularity.desc",
                        "include_adult": "false",
                        "vote_count.gte": 40,
                        "page": pg,
                    },
                    timeout=8,
                )
            batch = r.json().get("results") or []
            if not batch:
                self.has_more = False
                break
            items.extend(batch)

        unique_items: list[dict] = []
        for m in items:
            mid = m.get("id")
            if mid and not m.get("adult") and mid not in self.seen_ids:
                self.seen_ids.add(mid)
                unique_items.append(m)
        unique_items = unique_items[:max_candidates]
        if not unique_items:
            return []

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            cls_map = dict(
                pool.map(
                    lambda m: (m["id"], self.get_film_classification(m["id"], m.get("overview", ""))),
                    unique_items,
                )
            )

        filtered: list[dict] = []
        for m in unique_items:
            info = cls_map.get(m["id"], {})
            cert = info.get("cert", "NR")
            all_certs = info.get("all_certs", [cert])
            reason_ids = info.get("reason_ids", [])
            reasons = info.get("reasons", [])

            if m.get("adult") or cert in ("18", "R18") or any(c in ("18", "R18") for c in all_certs):
                continue

            if not q and selected_rating != "ALL" and cert == "NR":
                cert = selected_rating
                all_certs = [selected_rating]

            if selected_rating != "ALL" and selected_rating not in all_certs:
                continue
            if selected_reason_id != "ALL" and selected_reason_id not in reason_ids:
                continue

            m["_uk_rating"] = cert
            m["_uk_all"] = all_certs
            m["_uk_reasons"] = reasons
            m["_uk_reason_ids"] = reason_ids
            m["_full"] = info.get("full") or {}
            filtered.append(m)
        return filtered

    def _format_results_status(self) -> None:
        if not self.search_ctx:
            return
        selected_rating = self.search_ctx["rating"]
        selected_reason_id = self.search_ctx["reason_id"]
        selected_reason_label = self.search_ctx["reason_label"]
        tags = []
        if selected_rating != "ALL":
            tags.append(selected_rating)
        if selected_reason_id != "ALL":
            tags.append(selected_reason_label.split(" ")[0])
        suffix = f" [{' • '.join(tags)}]" if tags else ""
        cnt = len(self.results)
        self.status_msg = f"{cnt} film{'s' if cnt != 1 else ''}{suffix}"

    def fetch_films(self) -> None:
        selected_rating = RATINGS[self.rating_idx]
        selected_reason_id, selected_reason_label = REASONS[self.reason_idx]
        q = self.query.strip()

        self.screen = "RESULTS"
        self.results = []
        self.result_idx = 0
        self.result_scroll = 0
        self.seen_ids = set()
        self.has_more = True
        self.search_ctx = {
            "query": q,
            "rating": selected_rating,
            "reason_id": selected_reason_id,
            "reason_label": selected_reason_label,
        }
        self.status_msg = "Loading films..."
        self.render()

        try:
            init_pages = [1, 2, 3, 4] if (not q or selected_rating != "ALL" or selected_reason_id != "ALL") else [1, 2]
            self.results = self._fetch_and_classify_pages(self.search_ctx, init_pages, max_candidates=72)
            self.next_page = init_pages[-1] + 1
            self._format_results_status()
        except Exception as exc:
            self.has_more = False
            self.status_msg = f"Error: {str(exc)[:28]}"

    def load_more_films(self) -> int:
        if not self.search_ctx or not self.has_more:
            return 0
        self.show_toast("Loading more films...", 2.5)
        self.render()
        try:
            pages = [self.next_page, self.next_page + 1, self.next_page + 2]
            more = self._fetch_and_classify_pages(self.search_ctx, pages, max_candidates=60)
            self.next_page += 3
            if not more:
                self.has_more = False
                self.show_toast("No more matching films", 1.4)
                return 0
            self.results.extend(more)
            self._format_results_status()
            self.show_toast(f"+{len(more)} films (total {len(self.results)})", 1.4)
            return len(more)
        except Exception as exc:
            self.show_toast(f"Load err: {str(exc)[:20]}", 1.6)
            return 0

    def open_details(self, film: dict) -> None:
        self.screen = "DETAILS"
        full = film.get("_full") or {}
        merged = {**film, **full}
        merged["_uk_rating"] = film.get("_uk_rating", "NR")
        merged["_uk_reasons"] = film.get("_uk_reasons", [])
        self.detail_film = merged
        self.detail_poster = None
        self.detail_scroll = 0
        self.status_msg = ""
        self._build_detail_lines(merged)
        self.render()

        poster_path = merged.get("poster_path")
        if poster_path:
            try:
                pr = self.http.get(f"{TMDB_IMG_W92}{poster_path}", timeout=6)
                if pr.ok:
                    self.detail_poster = Image.open(io.BytesIO(pr.content)).convert("RGB").resize((66, 98), Image.Resampling.BILINEAR)
            except Exception:
                pass

    def _build_detail_lines(self, film: dict) -> None:
        reasons = film.get("_uk_reasons") or []
        cert = film.get("_uk_rating", "NR")
        genres = ", ".join(g["name"] for g in (film.get("genres") or [])[:3] if isinstance(g, dict))
        runtime = film.get("runtime")
        rt_str = f"{runtime // 60}h {runtime % 60}m" if runtime else ""
        meta_parts = [p for p in (rt_str, genres) if p]

        lines: list[str] = []
        if reasons:
            why_txt = f"Why {cert}: " + "; ".join(reasons[:2])
            lines.extend(textwrap.wrap(why_txt, width=36))
        if meta_parts:
            lines.append(" | ".join(meta_parts)[:36])
        overview = (film.get("overview") or "No description available.").strip()
        for raw_para in overview.splitlines():
            lines.extend(textwrap.wrap(raw_para, width=36) or [""])
        self.detail_lines = lines

    def draw_loading_overlay(self, title: str, subtitle: str) -> None:
        img = Image.new("RGB", (WIDTH, HEIGHT), C_BG)
        d = ImageDraw.Draw(img)
        self._draw_topbar(d, title)
        d.rounded_rectangle((20, 48, WIDTH - 20, 126), radius=8, fill=C_SURFACE, outline=C_ACCENT, width=1)
        d.text((34, 64), subtitle[:34], font=FONT_12B, fill=C_TEXT)
        d.text((34, 90), "ESC: Cancel to Home", font=FONT_10, fill=C_MUTED)
        self.fb.blit(img)

    def resolve_stream(self, film: dict) -> tuple[str | None, dict[str, str], str]:
        mid = film["id"]
        ua = self.http.headers["User-Agent"]
        try:
            s = requests.Session()
            hdr = {"User-Agent": ua, "Referer": f"https://vixsrc.to/movie/{mid}"}
            r = s.get(f"https://vixsrc.to/api/movie/{mid}", headers=hdr, timeout=8)
            if r.ok:
                src = r.json().get("src")
                if src:
                    emb = urllib.parse.urljoin("https://vixsrc.to", src)
                    r2 = s.get(emb, headers=hdr, timeout=8)
                    m_url = re.search(r"url:\s*['\"](https://vixsrc\.to/playlist/[^'\"]+)['\"]", r2.text)
                    m_tok = re.search(r"['\"]token['\"]\s*:\s*['\"]([^'\"]+)['\"]", r2.text)
                    m_exp = re.search(r"['\"]expires['\"]\s*:\s*['\"]([^'\"]+)['\"]", r2.text)
                    if m_url and m_tok and m_exp:
                        pl_url = f"{m_url.group(1)}?token={m_tok.group(1)}&expires={m_exp.group(1)}"
                        r3 = s.get(pl_url, headers={"User-Agent": ua, "Referer": emb}, timeout=8)
                        if r3.ok and "#EXTM3U" in r3.text:
                            return pl_url, {"User-Agent": ua, "Referer": emb}, "Full Film HLS"
        except Exception:
            pass

        try:
            import yt_dlp

            videos = ((film.get("videos") or {}).get("results") or [])
            yt = next(
                (v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"),
                next((v for v in videos if v.get("site") == "YouTube"), None),
            )
            if yt and yt.get("key"):
                with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "format": "best[height<=480][ext=mp4]/best[height<=480]/best"}) as ydl:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={yt['key']}", download=False)
                    if info and info.get("url"):
                        return info["url"], {"User-Agent": ua}, "Trailer Mode"
        except Exception:
            pass

        return None, {}, ""

    def mpv_cmd(self, *args) -> None:
        if not os.path.exists(MPV_SOCK):
            return
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                s.connect(MPV_SOCK)
                s.sendall((json.dumps({"command": list(args)}) + "\n").encode("utf-8"))
        except Exception:
            pass

    def stop_mpv(self) -> None:
        if self.mpv_proc and self.mpv_proc.poll() is None:
            self.mpv_cmd("quit")
            try:
                self.mpv_proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self.mpv_proc.terminate()
                try:
                    self.mpv_proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self.mpv_proc.kill()
        self.mpv_proc = None
        if os.path.exists(MPV_SOCK):
            try:
                os.unlink(MPV_SOCK)
            except OSError:
                pass

    def play_film(self, film: dict) -> None:
        all_certs = film.get("_uk_all") or []
        if film.get("adult") or film.get("_uk_rating") in ("18", "R18") or any(c in ("18", "R18") for c in all_certs):
            self.show_toast("18+ films removed", 2.0)
            self.screen = "RESULTS"
            return
        self.screen = "PLAYING"
        self.draw_loading_overlay("PETEFILMS • LOADING", f"Connecting: {(film.get('title') or 'Film')[:22]}")
        stream_url, hdrs, mode_label = self.resolve_stream(film)
        if not stream_url:
            self.show_toast("Stream unavailable", 2.5)
            self.screen = "DETAILS"
            return

        self.draw_loading_overlay("PETEFILMS • BUFFERING", f"{mode_label} (~10s) -> 3.5mm {'HP' if self.audio.headphone_only else 'SPK'}")
        self.audio.apply(self.audio.headphone_only)
        if os.path.exists(MPV_SOCK):
            try:
                os.unlink(MPV_SOCK)
            except OSError:
                pass

        # Keep the loading banner visible on /dev/fb0 while mpv initializes DRM
        self.fb.close()

        base_args = [
            "mpv", "--no-config", "--no-terminal", "--osc=no",
            "--hwdec=no", "--vd-lavc-threads=4",
            "--ao=pipewire,pulse,alsa",
            "--alang=eng,en,und", "--sid=no", "--slang=eng,en",
            "--hls-bitrate=1200000", "--cache=yes", "--cache-pause-initial=yes",
            "--demuxer-max-bytes=12MiB", "--demuxer-readahead-secs=6",
            "--osd-level=1", "--osd-font-size=26", "--osd-duration=1400",
            f"--user-agent={hdrs.get('User-Agent', 'Mozilla/5.0')}",
            f"--input-ipc-server={MPV_SOCK}",
        ]
        if hdrs.get("Referer"):
            base_args.append(f"--referrer={hdrs['Referer']}")

        vo_profiles = [
            ["--vo=drm", "--drm-device=/dev/dri/cardputer-zero-internal"],
            ["--vo=gpu", "--gpu-context=drm", "--drm-device=/dev/dri/cardputer-zero-internal"],
        ]

        launched_ok = False
        cancelled = False
        log_path = "/tmp/petefilms-mpv.log"
        for vo_args in vo_profiles:
            cmd = base_args + vo_args + [f"--log-file={log_path}", stream_url]
            self.mpv_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                for code, _ch in self.kb.poll_events(0.06):
                    if code == ecodes.KEY_ESC:
                        cancelled = True
                        break
                if cancelled:
                    break
                if self.mpv_proc.poll() is not None:
                    break
                if os.path.exists(MPV_SOCK):
                    launched_ok = True
                    break
            if cancelled or launched_ok:
                break
            self.stop_mpv()

        if cancelled:
            self.stop_mpv()
            self.fb.open()
            self.screen = "HOME"
            return

        if not launched_ok:
            self.fb.open()
            self.screen = "DETAILS"
            self.show_toast("Video playback error", 2.5)
            return

        try:
            self.mpv_cmd("show-text", f"{mode_label} • ESC: Home", 2200)
            while self.running and self.mpv_proc and self.mpv_proc.poll() is None:
                for code, ch in self.kb.poll_events(0.08):
                    if code == ecodes.KEY_ESC:
                        self.stop_mpv()
                        self.fb.open()
                        self.screen = "HOME"
                        return
                    elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER, ecodes.KEY_SPACE):
                        self.mpv_cmd("cycle", "pause")
                        self.mpv_cmd("show-text", "Pause / Play", 1100)
                    elif code == ecodes.KEY_LEFT:
                        self.mpv_cmd("seek", -10, "relative")
                        self.mpv_cmd("show-text", "<< -10s", 900)
                    elif code == ecodes.KEY_RIGHT:
                        self.mpv_cmd("seek", 10, "relative")
                        self.mpv_cmd("show-text", "+10s >>", 900)
                    elif code in (ecodes.KEY_UP, ecodes.KEY_VOLUMEUP):
                        self.mpv_cmd("add", "volume", 5)
                        self.audio.change_volume(5)
                        self.mpv_cmd("show-text", "Vol +5%", 900)
                    elif code in (ecodes.KEY_DOWN, ecodes.KEY_VOLUMEDOWN):
                        self.mpv_cmd("add", "volume", -5)
                        self.audio.change_volume(-5)
                        self.mpv_cmd("show-text", "Vol -5%", 900)
                    elif code == ecodes.KEY_H or (ch and ch.lower() == "h"):
                        hp = self.audio.toggle()
                        self.mpv_cmd("show-text", "Audio: 3.5mm HP" if hp else "Audio: Speaker+HP", 1200)
                    elif code == ecodes.KEY_S or (ch and ch.lower() == "s"):
                        self.mpv_cmd("cycle", "sub")
                        self.mpv_cmd("show-text", "Subtitles Toggled", 1000)
        finally:
            self.stop_mpv()
            self.fb.open()

        self.screen = "HOME"

    def _draw_badge(self, d: ImageDraw.ImageDraw, x: int, y: int, cert: str) -> int:
        bg, fg = BBFC_COLORS.get(cert, BBFC_COLORS["NR"])
        w = 24 if len(cert) <= 2 else 28
        d.rounded_rectangle((x, y, x + w, y + 14), radius=3, fill=bg)
        bbox = d.textbbox((0, 0), cert, font=FONT_10B)
        tw = bbox[2] - bbox[0]
        d.text((x + (w - tw) // 2, y + 1), cert, font=FONT_10B, fill=fg)
        return w

    def _draw_topbar(self, d: ImageDraw.ImageDraw, title: str) -> None:
        d.rectangle((0, 0, WIDTH, 20), fill=C_BAR)
        d.line((0, 20, WIDTH, 20), fill=C_BORDER, width=1)
        d.text((6, 3), title, font=FONT_11B, fill=C_ACCENT)
        audio_label = "HP" if self.audio.headphone_only else "SPK"
        audio_bg = (16, 185, 129) if self.audio.headphone_only else (245, 158, 11)
        d.rounded_rectangle((WIDTH - 34, 3, WIDTH - 5, 17), radius=3, fill=audio_bg)
        bbox = d.textbbox((0, 0), audio_label, font=FONT_10B)
        d.text((WIDTH - 34 + (29 - (bbox[2] - bbox[0])) // 2, 3), audio_label, font=FONT_10B, fill=(7, 11, 20))

    def render_home(self, d: ImageDraw.ImageDraw) -> None:
        self._draw_topbar(d, "PETEFILMS")

        # 0. Film Name input (compact inline row y=24..46)
        f0 = self.home_focus == 0
        d.rounded_rectangle((8, 24, WIDTH - 8, 46), radius=5, fill=C_SURFACE, outline=C_ACCENT if f0 else C_BORDER, width=2 if f0 else 1)
        d.text((14, 29), "Name:", font=FONT_10B, fill=C_ACCENT if f0 else C_MUTED)
        cursor = "_" if f0 and int(time.monotonic() * 2) % 2 == 0 else ""
        disp = self.query if self.query else ("Type film title..." if not f0 else "")
        d.text((54, 28), (disp + cursor)[-28:], font=FONT_11B if self.query else FONT_10, fill=C_TEXT if self.query else C_MUTED)

        # 1. UK Age Rating selector row (y=50..74)
        f1 = self.home_focus == 1
        d.rounded_rectangle((8, 50, WIDTH - 8, 74), radius=5, fill=C_SURFACE, outline=C_ACCENT if f1 else C_BORDER, width=2 if f1 else 1)
        cx = 13
        for idx, cert in enumerate(RATINGS):
            sel = idx == self.rating_idx
            bg, fg = BBFC_COLORS.get(cert, BBFC_COLORS["NR"])
            w = 39 if idx == 0 else (34 if len(cert) == 3 else 30)
            d.rounded_rectangle((cx, 54, cx + w, 70), radius=4, fill=bg if sel else C_ELEVATED, outline=C_TEXT if sel else C_BORDER, width=1)
            tb = d.textbbox((0, 0), cert, font=FONT_10B)
            d.text((cx + (w - (tb[2] - tb[0])) // 2, 56), cert, font=FONT_10B, fill=fg if sel else C_MUTED)
            cx += w + 7

        # 2. Why It's Rated That selector row (y=78..102)
        f2 = self.home_focus == 2
        d.rounded_rectangle((8, 78, WIDTH - 8, 102), radius=5, fill=C_SURFACE, outline=C_ACCENT if f2 else C_BORDER, width=2 if f2 else 1)
        d.text((14, 84), "Why Rated:", font=FONT_10B, fill=C_ACCENT if f2 else C_MUTED)
        _rid, rlabel = REASONS[self.reason_idx]
        pill_text = f"< {rlabel} >"
        pb = d.textbbox((0, 0), pill_text, font=FONT_10B)
        pw = min(215, (pb[2] - pb[0]) + 16)
        px0 = WIDTH - 14 - pw
        d.rounded_rectangle((px0, 82, WIDTH - 14, 98), radius=4, fill=C_ACCENT_DARK if (self.reason_idx > 0 or f2) else C_ELEVATED, outline=C_TEXT if f2 else C_BORDER)
        d.text((px0 + (pw - (pb[2] - pb[0])) // 2, 84), pill_text, font=FONT_10B, fill=C_TEXT)

        # 3. Search button (y=108..136)
        f3 = self.home_focus == 3
        d.rounded_rectangle((8, 108, WIDTH - 8, 136), radius=6, fill=C_ACCENT_DARK if f3 else C_ELEVATED, outline=C_ACCENT if f3 else C_BORDER, width=2 if f3 else 1)
        label = "ENTER: SEARCH FILMS"
        lb = d.textbbox((0, 0), label, font=FONT_12B)
        d.text(((WIDTH - (lb[2] - lb[0])) // 2, 115), label, font=FONT_12B, fill=C_TEXT)

        d.text((8, 149), "Up/Dn:Field  <-/->:Pick  H:HP/Spk  Esc:OS", font=FONT_10, fill=C_MUTED)

    def render_results(self, d: ImageDraw.ImageDraw) -> None:
        self._draw_topbar(d, f"RESULTS • {self.status_msg[:22]}")
        if not self.results:
            d.rounded_rectangle((14, 48, WIDTH - 14, 118), radius=6, fill=C_SURFACE, outline=C_BORDER)
            d.text((26, 68), self.status_msg or "No films matched.", font=FONT_12B, fill=C_TEXT)
            d.text((26, 90), "Press ESC to adjust filters.", font=FONT_10, fill=C_MUTED)
            return

        visible = 5
        if self.result_idx < self.result_scroll:
            self.result_scroll = self.result_idx
        elif self.result_idx >= self.result_scroll + visible:
            self.result_scroll = self.result_idx - visible + 1

        y = 25
        for idx in range(self.result_scroll, min(len(self.results), self.result_scroll + visible)):
            m = self.results[idx]
            active = idx == self.result_idx
            d.rounded_rectangle(
                (6, y, WIDTH - 6, y + 23),
                radius=4,
                fill=C_ELEVATED if active else C_SURFACE,
                outline=C_ACCENT if active else C_BORDER,
                width=1,
            )
            cert = m.get("_uk_rating", "NR")
            bw = self._draw_badge(d, 10, y + 4, cert)
            title = (m.get("title") or m.get("name") or "Untitled")[:24]
            year = (m.get("release_date") or "----")[:4]
            score = m.get("vote_average")
            sc_txt = f"{score:.1f}" if score else "-"
            d.text((14 + bw, y + 5), title, font=FONT_11B if active else FONT_11, fill=C_TEXT)
            meta = f"{year} *{sc_txt}"
            mb = d.textbbox((0, 0), meta, font=FONT_10)
            d.text((WIDTH - 12 - (mb[2] - mb[0]), y + 5), meta, font=FONT_10, fill=C_GOLD if active else C_MUTED)
            y += 26

        more_mark = "+" if self.has_more else ""
        d.text((8, 155), f"{self.result_idx + 1}/{len(self.results)}{more_mark}  M:More  Enter:Open  Esc:Home", font=FONT_10, fill=C_MUTED)

    def render_details(self, d: ImageDraw.ImageDraw, canvas: Image.Image) -> None:
        film = self.detail_film or {}
        title = film.get("title") or film.get("name") or "Film"
        self._draw_topbar(d, title[:26])

        if self.detail_poster is not None:
            canvas.paste(self.detail_poster, (6, 26))
        else:
            d.rounded_rectangle((6, 26, 72, 124), radius=4, fill=C_SURFACE, outline=C_BORDER)
            d.text((16, 68), "NO IMG", font=FONT_10, fill=C_MUTED)

        cert = film.get("_uk_rating", "NR")
        bw = self._draw_badge(d, 80, 26, cert)
        year = (film.get("release_date") or "----")[:4]
        score = film.get("vote_average")
        sc = f"*{score:.1f}" if score else ""
        d.text((86 + bw, 27), f"{year}  {sc}", font=FONT_10B, fill=C_GOLD)

        d.rounded_rectangle((78, 44, WIDTH - 6, 124), radius=4, fill=C_SURFACE, outline=C_BORDER)
        max_lines = 5
        y = 48
        for idx, line in enumerate(self.detail_lines[self.detail_scroll : self.detail_scroll + max_lines]):
            is_why = line.startswith("Why ")
            d.text((83, y), line[:37], font=FONT_10B if is_why else FONT_10, fill=C_ACCENT if is_why else C_TEXT)
            y += 14

        d.rounded_rectangle((6, 130, WIDTH - 6, 152), radius=5, fill=C_ACCENT_DARK, outline=C_ACCENT, width=2)
        wtxt = "ENTER: WATCH FULLSCREEN"
        wb = d.textbbox((0, 0), wtxt, font=FONT_11B)
        d.text(((WIDTH - (wb[2] - wb[0])) // 2, 134), wtxt, font=FONT_11B, fill=C_TEXT)
        d.text((8, 156), "Up/Dn:Scroll Why+Desc  Enter:Watch  Esc:Back", font=FONT_10, fill=C_MUTED)

    def render(self) -> None:
        img = Image.new("RGB", (WIDTH, HEIGHT), C_BG)
        d = ImageDraw.Draw(img)
        if self.screen == "HOME":
            self.render_home(d)
        elif self.screen == "RESULTS":
            self.render_results(d)
        elif self.screen == "DETAILS":
            self.render_details(d, img)

        if self.toast_text and time.monotonic() < self.toast_until:
            tb = d.textbbox((0, 0), self.toast_text, font=FONT_11B)
            tw = min(WIDTH - 24, (tb[2] - tb[0]) + 18)
            x0 = (WIDTH - tw) // 2
            d.rounded_rectangle((x0, HEIGHT - 34, x0 + tw, HEIGHT - 14), radius=5, fill=(15, 23, 42), outline=C_ACCENT)
            d.text((x0 + 9, HEIGHT - 31), self.toast_text[:34], font=FONT_11B, fill=C_TEXT)

        self.fb.blit(img)

    def handle_key(self, code: int, ch: str | None) -> None:
        if self.screen == "HOME":
            if code == ecodes.KEY_ESC:
                self.running = False
                return
            if code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER):
                self.fetch_films()
                return
            if code == ecodes.KEY_UP:
                self.home_focus = (self.home_focus - 1) % 4
                return
            if code in (ecodes.KEY_DOWN, ecodes.KEY_TAB):
                self.home_focus = (self.home_focus + 1) % 4
                return
            if code == ecodes.KEY_BACKSPACE and self.home_focus == 0:
                self.query = self.query[:-1]
                return
            if self.home_focus == 1:
                if code == ecodes.KEY_LEFT:
                    self.rating_idx = (self.rating_idx - 1) % len(RATINGS)
                    return
                if code == ecodes.KEY_RIGHT:
                    self.rating_idx = (self.rating_idx + 1) % len(RATINGS)
                    return
            if self.home_focus == 2:
                if code == ecodes.KEY_LEFT:
                    self.reason_idx = (self.reason_idx - 1) % len(REASONS)
                    return
                if code == ecodes.KEY_RIGHT:
                    self.reason_idx = (self.reason_idx + 1) % len(REASONS)
                    return
            if self.home_focus == 0 and ch is not None and len(self.query) < 42:
                self.query += ch
                return
            if self.home_focus != 0 and ch and ch.lower() == "h":
                hp = self.audio.toggle()
                self.show_toast("Audio: 3.5mm Headphones" if hp else "Audio: Speaker + HP")
                return
            if self.home_focus != 0 and ch is not None and ch.isalnum() and ch.lower() != "h":
                self.home_focus = 0
                self.query += ch
            return

        if self.screen == "RESULTS":
            if code == ecodes.KEY_ESC:
                self.screen = "HOME"
                return
            if ch and ch.lower() == "h":
                hp = self.audio.toggle()
                self.show_toast("Audio: 3.5mm Headphones" if hp else "Audio: Speaker + HP")
                return
            if ch and ch.lower() == "m":
                added = self.load_more_films()
                if added > 0 and self.result_idx + 1 < len(self.results):
                    self.result_idx += 1
                return
            if not self.results:
                return
            if code == ecodes.KEY_DOWN:
                if self.result_idx + 1 < len(self.results):
                    self.result_idx += 1
                elif self.has_more and self.load_more_films() > 0:
                    self.result_idx += 1
                else:
                    self.result_idx = 0
            elif code == ecodes.KEY_UP:
                self.result_idx = (self.result_idx - 1) % len(self.results)
            elif code == ecodes.KEY_RIGHT:
                if self.result_idx + 5 < len(self.results):
                    self.result_idx += 5
                elif self.has_more:
                    self.load_more_films()
                    self.result_idx = min(len(self.results) - 1, self.result_idx + 5)
                else:
                    self.result_idx = len(self.results) - 1
            elif code == ecodes.KEY_LEFT:
                self.result_idx = max(0, self.result_idx - 5)
            elif code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER):
                self.open_details(self.results[self.result_idx])
            return

        if self.screen == "DETAILS":
            if code == ecodes.KEY_ESC:
                self.screen = "RESULTS"
                return
            if code in (ecodes.KEY_ENTER, ecodes.KEY_KPENTER):
                if self.detail_film:
                    self.play_film(self.detail_film)
                return
            if code == ecodes.KEY_DOWN:
                if self.detail_scroll + 5 < len(self.detail_lines):
                    self.detail_scroll += 1
            elif code == ecodes.KEY_UP:
                if self.detail_scroll > 0:
                    self.detail_scroll -= 1
            elif ch and ch.lower() == "h":
                hp = self.audio.toggle()
                self.show_toast("Audio: 3.5mm Headphones" if hp else "Audio: Speaker + HP")

    def run(self) -> None:
        def _sig_handler(_signum, _frame):
            self.running = False

        signal.signal(signal.SIGTERM, _sig_handler)
        signal.signal(signal.SIGINT, _sig_handler)

        try:
            last_draw = 0.0
            while self.running:
                events = self.kb.poll_events(0.08)
                dirty = False
                for code, ch in events:
                    self.handle_key(code, ch)
                    dirty = True
                    if not self.running:
                        break
                if not self.running:
                    break
                now = time.monotonic()
                if dirty or (now - last_draw) > 0.35:
                    self.render()
                    last_draw = now
        finally:
            self.stop_mpv()
            self.kb.close()
            self.audio.restore()
            self.fb.clear()
            self.fb.close()


if __name__ == "__main__":
    PeteFilmsApp().run()
