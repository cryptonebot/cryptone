#!/usr/bin/env python3
"""
Cryptone V4.5 — Engine core (§1–§11)

Radar logic, memory, sources, agents, pipeline, BS, correlation, LLM, bootstrap.
UI / live service / CLI hidup di cryptone_v45.py (import dari modul ini).

Split audit3.5: file tunggal 13k+ baris melampaui context window AI audit.
Boundary: §1–§11 = engine · §12–§15 = app (Telegram + delivery + live + CLI).
"""

from __future__ import annotations

# =============================================================================
# §1  HEADER + CONSTANTS
# =============================================================================

import base64
import bisect
import contextvars
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import sqlite3
import statistics
import time
import uuid
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = "4.5.0"
CRYPTONE_BUILD = "2026-12-31-audit3.82"
# Market brief language: id|en (env CRYPTONE_BRIEF_LANG)
BRIEF_LANGUAGE = os.environ.get("CRYPTONE_BRIEF_LANG", "id").lower()
def _env_int(key: str, default: int, lo: int, hi: int) -> int:
    """Baca int dari env, dibatasi [lo, hi]. Nilai tidak valid → default (tidak crash saat import)."""
    raw = (os.environ.get(key) or "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        return default
    return max(lo, min(hi, val))


BRIEF_MAX_SENTENCES = _env_int("CRYPTONE_BRIEF_MAX_SENT", 4, 2, 6)
  # stamp di kartu sinyal — cek deploy sync
SCHEMA_VERSION = 4

# WIB = UTC+7 (hanya untuk tampilan; semua TIMESTAMP di DB = UTC)
WIB = timezone(timedelta(hours=7))
UTC = timezone.utc

logger = logging.getLogger("cryptone")


def now_utc() -> datetime:
    return datetime.now(tz=UTC)


def now_wib() -> datetime:
    return datetime.now(tz=WIB)


def _as_wib(t: datetime | None = None) -> datetime:
    """
    Normalisasi ke WIB untuk gate jam. Naive datetime = UTC (konvensi seluruh
    codebase & DB: semua TIMESTAMP UTC); WIB hanya untuk tampilan/lokalisasi.
    """
    if t is None:
        return now_wib()
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t.astimezone(WIB)


def session_allows(horizon: str, tier: str, now: datetime | None = None) -> tuple[bool, str]:
    """
    Gate jam likuid (WIB): 10:00–23:00 WIB ≈ 03:00–16:00 UTC = London penuh + awal sesi NY.
    - Di dalam session → semua tier OK
    - Di luar session → hanya Tier A (atau SWING)
    Fail-soft: SESSION_FILTER_ENABLED=False → always allow
    """
    if not SESSION_FILTER_ENABLED:
        return True, "session_off"
    # env override (tests / ops): CRYPTONE_SESSION_FILTER=0
    if os.environ.get("CRYPTONE_SESSION_FILTER", "1").strip() in ("0", "false", "False", "no"):
        return True, "session_env_off"
    t = _as_wib(now)
    h = t.hour
    in_session = SESSION_START_HOUR_WIB <= h < SESSION_END_HOUR_WIB
    if in_session:
        return True, f"session_ok_{h:02d}wib"
    if horizon == "SWING":
        return True, f"session_offhours_swing_{h:02d}wib"
    if tier == "A":
        return True, f"session_offhours_tierA_{h:02d}wib"
    return False, f"session_reject_{h:02d}wib"


# Quiet hours default 23:00–07:00 WIB (§XII.8). Tier A tetap push; B/C ditahan.
QUIET_HOURS_ENABLED = True
QUIET_START_HOUR_WIB = 23
QUIET_END_HOUR_WIB = 7
# Delivery mode: active | hybrid | passive (§XII.7)
# active  = push A/B/C di luar quiet; di quiet hanya Tier A (B/C hold di DB/Radar)
# hybrid  = perilaku push sama active (alias); beda historis — tidak ada batch re-push
# passive = tidak push (hanya Radar/Journal tombol)
DEFAULT_DELIVERY_MODE = "active"


def in_quiet_hours(now: datetime | None = None) -> bool:
    if not QUIET_HOURS_ENABLED:
        return False
    if os.environ.get("CRYPTONE_QUIET_HOURS", "1").strip() in ("0", "false", "False", "no"):
        return False
    t = _as_wib(now)
    h = t.hour
    if QUIET_START_HOUR_WIB > QUIET_END_HOUR_WIB:
        # wraps midnight: 23..23,0..6
        return h >= QUIET_START_HOUR_WIB or h < QUIET_END_HOUR_WIB
    return QUIET_START_HOUR_WIB <= h < QUIET_END_HOUR_WIB


def get_delivery_mode(memory: "MemoryEngine | None" = None) -> str:
    """active | passive. hybrid di-map ke active (alias historis, tidak ada batch re-push)."""
    if memory is not None:
        m = (memory.get_runtime("delivery_mode") or "").strip().lower()
        if m == "hybrid":
            return "active"
        if m in ("active", "passive"):
            return m
    env = os.environ.get("CRYPTONE_DELIVERY_MODE", DEFAULT_DELIVERY_MODE).strip().lower()
    if env == "hybrid":
        return "active"
    if env in ("active", "passive"):
        return env
    return DEFAULT_DELIVERY_MODE


def should_push_signal(
    tier: str,
    memory: "MemoryEngine | None" = None,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """
    Keputusan push Telegram — tidak memblok generate/persist.
    Tier B tetap layak (confirm≥2) sebagai konteks pasar / notifikasi arah —
    bukan alpha utama. Quiet menahan push B/C (tetap di DB/Radar),
    bukan menunda — tidak ada re-push otomatis saat quiet berakhir.
    Threshold TIER_B_MIN_* tidak diubah di jalur ini.
    Mode: active | passive (hybrid di-map ke active di get_delivery_mode).
    """
    mode = get_delivery_mode(memory)
    tier = (tier or "C").upper()
    if mode == "passive":
        return False, "mode_passive"
    # active (dan hybrid→active)
    if in_quiet_hours(now) and tier not in ("A",):
        return False, "quiet_hold_bc"
    return True, "mode_active"


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def percentile(data: list[float], p: float) -> float:
    """Percentile 0–100. Empty → 0.0 (caller wajib handle cold-start)."""
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


# =============================================================================
# §2  PARAMETER FRAMEWORK (4 kategori A/B/C/D)
# =============================================================================
# Sumber kanonik: Bagian II. Nilai di sini = default kode.
# Override: CLI > env > runtime_settings (whitelist §II.6) > default.

# --- Kategori A — Framework Default (tunable terbatas via whitelist) ---
SIGNAL_LIFETIME_HOURS = {
    "SCALPING": 2,
    "INTRADAY": 24,
    "SWING": 168,  # 7 hari
}
SIGNAL_OUTCOMES = frozenset({"PROFIT", "LOSS", "PARTIAL", "NEUTRAL"})
TIME_STOP_HOURS = {
    "INTRADAY": 6,
    "SWING": 48,
    # 1.5h < lifetime 2h → TIME_STOP tetap bisa jadi reason (bukan selalu expired)
    "SCALPING": 1.5,
}
# Max jam PENDING tanpa entry zone → NEUTRAL (bukan lifetime penuh).
# SWING lifetime 7d, tapi setup mati kalau zone tak tersentuh 48h.
PENDING_ARM_TIMEOUT_HOURS = {
    "SCALPING": 2,
    "INTRADAY": 12,
    "SWING": 48,
}
# Session filter (WIB): overlap London open → NY afternoon
# Di luar jam ini: INTRADAY/SCALPING hanya Tier A; SWING bebas
SESSION_FILTER_ENABLED = True
SESSION_START_HOUR_WIB = 10   # 10:00 WIB ≈ Asia late + London pre-open
SESSION_END_HOUR_WIB = 23     # 23:00 WIB ≈ 16:00 UTC · cover NY morning
MIN_RR = {
    "SCALPING": 1.5,
    "INTRADAY": 2.0,
    "SWING": 3.0,
}
MAX_CONCURRENT_SIGNALS = 10
MAX_LONG_ACTIVE = 6
MAX_SHORT_ACTIVE = 6
MAX_SIGNALS_PER_CYCLE = 6  # concurrent tetap cap total
MAX_SIGNALS_PER_SETUP_PER_CYCLE = 2  # default per setup
MAX_CASCADE_PER_CYCLE = 4  # cascade event-driven: longgarkan saat multi-symbol crash
# Counter-trend: sweep searah SAJA tidak cukup menembus veto trend struktur.
# Sweep tanpa pergeseran struktur = stop-hunt yang sering lanjut searah trend;
# BOS/CHoCH searah tidak bisa jadi syarat karena begitu terjadi, last_trend
# otomatis berbalik (tidak lagi "counter-trend"). Bukti pengganti = konfirmasi
# REAL independen (book + taker-flow + …), bukan echo funding.
COUNTER_TREND_MIN_REAL_CONFIRMS = 2
# Kalibrasi confidence berbasis outcome LIVE (Kategori B: lookback 30 hari).
# Shrinkage Bayesian: bobot data = n/(n+K). Sampel kecil → hampir tak berpengaruh.
CAL_LOOKBACK_DAYS = 30
CAL_SHRINK_K = 30       # = MIN_SAMPLE_DYNAMIC; n=30 → data & model berbobot sama
CAL_MAX_DOWN = 0.15     # confidence maksimal turun 0.15 dari model
CAL_MAX_UP = 0.05       # asimetris: bukti historis tidak boleh menggelembungkan conf
MAX_CORRELATED_SIGNALS = 5
CORR_CLUSTER_THRESHOLD = 0.75

# =============================================================================
# Sector taxonomy — single source of truth (prompt · CG map · RSS keywords)
# =============================================================================
@dataclass(frozen=True)
class SectorDef:
    tag: str
    parent: str
    description: str
    examples: tuple[str, ...]
    cg_categories: tuple[str, ...]
    rss_keywords: tuple[str, ...]


_SECTORS: tuple[SectorDef, ...] = (
    SectorDef("L1", "LAYER",
              "Layer-1 base blockchain (settlement layer)",
              ("ETH", "SOL", "AVAX", "BNB"),
              ("layer-1",),
              ("layer 1", "layer-1", "l1", "ethereum", "solana", "avalanche")),
    SectorDef("L2", "LAYER",
              "Layer-2 rollup or scaling solution on top of L1",
              ("ARB", "OP", "STRK"),
              ("layer-2", "optimism", "arbitrum"),
              ("layer 2", "layer-2", "l2", "rollup", "arbitrum", "optimism", "base")),
    SectorDef("MODULAR", "LAYER",
              "Modular DA / settlement / data-availability layer",
              ("TIA", "DYM"),
              ("modular-blockchain", "data-availability"),
              ("modular", "data availability", "celestia")),
    SectorDef("DEFI", "APP",
              "DeFi protocol (broad: lending, DEX, yield)",
              ("AAVE", "UNI", "CRV"),
              ("decentralized-finance-defi", "decentralized-exchange",
               "lending-borrowing", "yield-farming", "yield-aggregator"),
              ("defi", "dex", "lending", "yield", "amm", "uniswap", "aave")),
    SectorDef("LSD", "APP",
              "Liquid staking derivative / restaking",
              ("LDO", "RPL", "EIGEN"),
              ("liquid-staking-tokens", "liquid-staking"),
              ("liquid staking", "restaking", "lsd", "lst")),
    SectorDef("RWA", "APP",
              "Real-world asset tokenization",
              ("ONDO", "PENDLE", "MKR"),
              ("real-world-assets-rwa", "tokenized-real-world-assets"),
              ("rwa", "real world asset", "tokenized", "tokenization")),
    SectorDef("AI", "NARRATIVE",
              "AI / machine learning / agent protocols",
              ("TAO", "FET", "RENDER"),
              ("artificial-intelligence", "ai-agents"),
              ("ai", "artificial intelligence", "llm", "agent", "agi")),
    SectorDef("MEME", "NARRATIVE",
              "Memecoin (community-driven, minimal utility)",
              ("DOGE", "PEPE", "WIF"),
              ("meme-token", "memes"),
              ("meme", "doge", "shib", "pepe", "bonk", "wif")),
    SectorDef("DEPIN", "NARRATIVE",
              "Decentralized physical infrastructure",
              ("HNT", "RENDER", "AKT"),
              ("depin", "decentralized-physical-infrastructure"),
              ("depin", "physical infrastructure", "helium")),
    SectorDef("GAMEFI", "APP",
              "Gaming / metaverse / play-to-earn",
              ("IMX", "GALA", "AXS"),
              ("gaming", "play-to-earn", "metaverse"),
              ("gamefi", "gaming", "play-to-earn", "p2e", "metaverse")),
    SectorDef("NFT", "APP",
              "NFT marketplace / NFT-native protocols",
              ("BLUR", "APE"),
              ("non-fungible-tokens-nft", "nft"),
              ("nft", "opensea", "blur")),
    SectorDef("INFRA", "INFRA",
              "Node / RPC / indexing / developer tooling",
              ("GRT", "AR"),
              ("infrastructure", "developer-tools"),
              ("infra", "rpc", "indexing")),
    SectorDef("ORACLE", "INFRA",
              "Price / data oracle",
              ("LINK", "PYTH"),
              ("oracle",),
              ("oracle", "chainlink", "pyth")),
    SectorDef("INTEROP", "INFRA",
              "Cross-chain bridge / message passing",
              ("AXL", "W", "DOT"),
              ("interoperability", "cross-chain", "bridge"),
              ("interop", "cross-chain", "bridge", "polkadot", "cosmos")),
    SectorDef("PRIVACY", "INFRA",
              "Privacy-focused chain or protocol",
              ("XMR", "ZEC", "SCRT"),
              ("privacy-coins", "privacy"),
              ("privacy", "monero", "zcash", "anonymous")),
    SectorDef("STABLE", "META",
              "Stablecoin / stablecoin protocol",
              ("USDC", "USDT", "DAI"),
              ("stablecoins",),
              ("stablecoin", "usdc", "usdt", "dai")),
    SectorDef("CEX", "META",
              "Centralized exchange token",
              ("BNB", "OKB"),
              ("centralized-exchange", "exchange-based-tokens"),
              ("exchange token", "binance coin", "okb")),
    SectorDef("PAYMENTS", "META",
              "Payments / remittance focused",
              ("XRP", "XLM", "LTC"),
              ("payment", "payments"),
              ("payment", "remittance", "xrp", "xlm")),
    SectorDef("OTHER", "META",
              "None of the above",
              (),
              (),
              ()),
)

_ALLOWED_SECTORS: frozenset[str] = frozenset(s.tag for s in _SECTORS)
_SECTOR_BY_TAG: dict[str, SectorDef] = {s.tag: s for s in _SECTORS}

# Nama tampil sektor. Tag tetap dipakai di DB; ini hanya untuk teks ke trader.
_SECTOR_DISPLAY: dict[str, str] = {
    "L1": "L1", "L2": "L2", "DEFI": "DeFi", "AI": "AI", "MEME": "Meme",
    "DEPIN": "DePIN", "GAMEFI": "GameFi", "NFT": "NFT", "RWA": "RWA",
    "LSD": "LSD", "INFRA": "Infra", "ORACLE": "Oracle", "INTEROP": "Interop",
    "PRIVACY": "Privacy", "STABLE": "Stable", "OTHER": "Lainnya",
}


def sector_label(tag: str) -> str:
    """Nama tampil sektor (GameFi, DeFi, DePIN, …). Tag yang tidak dikenal: huruf depan kapital."""
    t = str(tag or "").upper()
    return _SECTOR_DISPLAY.get(t, t.capitalize() or "Lainnya")


def sector_examples(tag: str, n: int = 3) -> list[str]:
    """Contoh koin dari taksonomi (bukan daftar lengkap)."""
    sd = _SECTOR_BY_TAG.get(str(tag or "").upper())
    return list(sd.examples[:n]) if sd else []


VOLUME_KEEP_SEC = 3 * 86400.0  # metric_volume disimpan 3 hari (basis 24 jam + margin)
_CG_CATEGORY_MAP: dict[str, str] = {
    cg: s.tag for s in _SECTORS for cg in s.cg_categories
}
_RSS_SECTOR_KEYWORDS: dict[str, tuple[str, ...]] = {
    s.tag: s.rss_keywords for s in _SECTORS if s.rss_keywords
}


def _sector_prompt(symbol: str, hint_universe: list[str] | None = None) -> str:
    """Prompt dinamis dari _SECTORS — definisi + contoh, bukan daftar kaku."""
    lines = [
        f"Classify the Hyperliquid perpetual '{symbol}' into exactly ONE sector.",
        "",
        "Allowed sectors (choose ONE tag, uppercase, one word):",
    ]
    for s in _SECTORS:
        if s.tag == "OTHER":
            continue
        ex = f" (e.g. {', '.join(s.examples[:3])})" if s.examples else ""
        lines.append(f"  {s.tag:9} — {s.description}{ex}")
    lines.append("  OTHER     — none of the above")
    if hint_universe:
        peers = [x for x in hint_universe if x != symbol][:5]
        if peers:
            lines.append("")
            lines.append(
                f"Context — other symbols currently in this universe: "
                f"{', '.join(peers)}."
            )
    lines += [
        "",
        "Rules:",
        "  - Reply with ONLY the tag (uppercase, single word).",
        "  - No punctuation, no explanation.",
        "  - If unsure, use OTHER.",
    ]
    return "\n".join(lines)


# Macro calendar policy (prompt + validation)
MACRO_HORIZON_DAYS = 10
MACRO_MAX_EVENTS = 20
MACRO_FEED_URL = (os.environ.get("CRYPTONE_MACRO_FEED_URL") or "").strip() or "https://nfs.faireconomy.media/ff_calendar_thisweek.json"  # feed publik, TIDAK resmi
# Kill switch: CRYPTONE_MACRO_FEED=0 mematikan feed (builtin + AI tetap jalan).
MACRO_FEED_ENABLED = (os.environ.get("CRYPTONE_MACRO_FEED") or "1").strip().lower() not in ("0", "off", "false", "no")
MACRO_FEED_TTL_SEC = 3600.0       # refresh feed 1×/jam
MACRO_FEED_RETRY_SEC = 900.0      # gagal → coba lagi 15 menit
MACRO_FEED_TIMEOUT_SEC = 10.0
# Veto: USD high+medium; mata uang besar lain hanya impact high (BOJ/ECB/Tiongkok).
MACRO_VETO_CCY_HIGH_ONLY = ("JPY", "EUR", "CNY")
# Jam rilis resmi dalam waktu New York (ET). Disimpan lokal, bukan UTC: rilis AS selalu
# pukul yang sama di ET, jadi jam UTC-nya bergeser dua kali setahun (DST). Dikonversi per instan.
MACRO_RELEASE_TIMES_ET: dict[str, str] = {
    "FOMC": "14:00",
    "CPI": "08:30",
    "Core CPI": "08:30",
    "PPI": "08:30",
    "NFP": "08:30",
    "GDP": "08:30",
    "Core PCE": "08:30",
    "Jobless Claims": "08:30",
    "Retail Sales": "08:30",
    "ISM Manufacturing": "10:00",
    "ISM Services": "10:00",
    "Michigan Sentiment": "10:00",
    "Consumer Confidence": "10:00",
}
MACRO_IMPACT_HIGH = (
    "FOMC", "CPI", "Core CPI", "PPI", "NFP", "GDP", "Core PCE",
)
MACRO_IMPACT_MEDIUM = (
    "Unemployment Claims", "ISM Manufacturing", "ISM Services",
    "Retail Sales", "JOLTS", "Consumer Confidence", "Michigan Sentiment",
    "ADP Employment", "Existing Home Sales", "FOMC minutes",
)

# Operational named constants (was magic numbers)
GEMINI_PAUSE_HIGH_DEMAND_SEC = 600.0  # 10m — 503 capacity; jangan 15–60m beruntun
GEMINI_PAUSE_RATE_LIMIT_SEC = 120.0
GEMINI_PAUSE_CONSECUTIVE_SEC = 180.0
# Intensi awal: 0.03%/8h. HL menyimpan rate PER JAM (= 1/8 rate 8h), jadi /8.
FUNDING_COLD_START_ABS = 0.0003 / 8
BREAKOUT_CLEARANCE_PCT = 0.0005
BS_FUNDING_FLIP_MIN_ABS = 1e-4  # HL tipikal ±1e-4..±5e-4; 3e-4 hampir never fire
BS_NEWS_SPIKE_MEDIAN_MULT = 2.0
BS_NEWS_SPIKE_MEDIAN_ADD = 10
RSS_BIAS_NET_MIN = 2
STRUCT_BOS_LOOKAHEAD_BARS = 20
STRUCT_SWEEP_MAX_AGE_BARS = 3  # 5 → chase entry; sweep >3 bar = stale
STRUCT_FVG_MAX_AGE_BARS = 24
RECENT_CLOSED_LIMIT = 8

BS_MEGA_CASCADE_USD = 50_000_000
BS_XREF_DIV_MAX = 0.01
BS_FUNDING_FLIP_MIN_DELTA = 1e-4  # sign flip + |Δ| > 1e-4 = crowd flip nyata
BS_CORRELATION_BREAK_PCT = 0.05  # 1h; 3% terlalu rutin di crypto
BS_SIGNAL_EXTEND_H = 6.0         # sinyal aktif diperpanjang saat BLACK_SWAN ON
MACRO_BUILTIN_HORIZON_DAYS = 45
MACRO_DIGEST_WEEK_MAX = 8
FNG_STALE_SEC = 6 * 3600.0
TELEGRAM_DRAIN_MIN_INTERVAL_SEC = 0.35
SHADOW_GATE_KEY_MAX = 40


def _macro_prompt(today: str, existing_events: list | None = None) -> str:
    """Prompt makro dari konstanta §2 — bukan string literal."""
    high = ", ".join(MACRO_IMPACT_HIGH)
    medium = ", ".join(MACRO_IMPACT_MEDIUM)
    time_lines = "\n".join(
        f"  - {k}: {v} ET (waktu New York; konversi ke UTC mengikuti DST)"
        for k, v in MACRO_RELEASE_TIMES_ET.items()
    )
    existing = ""
    if existing_events:
        try:
            bits = []
            for e in existing_events[:8]:
                name = e.get("name") if isinstance(e, dict) else getattr(e, "name", None)
                at = e.get("at") if isinstance(e, dict) else getattr(e, "at", None)
                if name is None:
                    continue
                if hasattr(at, "strftime"):
                    bits.append(f"{name}@{at.strftime('%Y-%m-%d')}")
                else:
                    bits.append(str(name))
            if bits:
                existing = "\nAlready on calendar (skip these): " + ", ".join(bits)
        except Exception:
            existing = ""
    return (
        f"Today is {today} (UTC). List US macro events for the next "
        f"{MACRO_HORIZON_DAYS} days that move risk assets.\n"
        f"\n"
        f"IMPACT HIGH: {high}.\n"
        f"IMPACT MEDIUM: {medium}.\n"
        f"{existing}\n"
        f"\n"
        f"TIME RULES (UTC, with Z suffix):\n"
        f"{time_lines}\n"
        f"  - If a release time has shifted recently, use the MOST RECENT official time.\n"
        f"  - Do NOT invent dates. If exact date unknown, OMIT the event.\n"
        f"\n"
        f"OUTPUT: pure JSON array only, no markdown, no commentary. Each item:\n"
        f'  {{"name":"CPI","at":"YYYY-MM-DDTHH:MM:SSZ","impact":"high"}}\n'
        f'impact must be exactly "high" or "medium". '
        f"Max {MACRO_MAX_EVENTS} events."
    )


def _nth_sunday_utc(year: int, month: int, n: int) -> datetime:
    """Hari Minggu ke-n pada bulan tersebut, 00:00 UTC."""
    first = date(year, month, 1)
    d = first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def _us_eastern_offset_hours(at: datetime) -> int:
    """Offset UTC New York untuk instan `at`: -4 (EDT) atau -5 (EST). Aturan AS sejak 2007:
    mulai Minggu ke-2 Maret 02:00 lokal (07:00 UTC), selesai Minggu ke-1 November 02:00 lokal (06:00 UTC)."""
    utc = (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC)
    start = _nth_sunday_utc(utc.year, 3, 2) + timedelta(hours=7)
    end = _nth_sunday_utc(utc.year, 11, 1) + timedelta(hours=6)
    return -4 if start <= utc < end else -5


def _expected_release_utc_minutes(name: str, at: datetime) -> int | None:
    """Menit-dalam-hari (UTC) jam rilis resmi `name` pada tanggal `at`. None bila nama tidak dikenal."""
    expected = MACRO_RELEASE_TIMES_ET.get(name)
    if not expected:
        return None
    hh, mm = expected.split(":")
    et_min = int(hh) * 60 + int(mm)
    return (et_min - _us_eastern_offset_hours(at) * 60) % 1440


def _validate_macro_time(name: str, at) -> bool:
    """Cross-check jam event vs jam rilis resmi (ET → UTC sesuai DST), toleransi ±15 menit.
    Nama tanpa jam resmi di tabel → lolos (tidak menolak event yang tidak kita ketahui jamnya)."""
    if at is None:
        return True
    exp = _expected_release_utc_minutes(name, at)
    if exp is None:
        return True
    utc = (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC)
    delta = abs(utc.hour * 60 + utc.minute - exp)
    return min(delta, 1440 - delta) <= 15

SIGNAL_COOLDOWN_MIN = 30
POST_LOSS_COOLDOWN_MIN = 240          # 4 jam penalty box setelah LOSS (§trader)
SETUP_LOSS_TRIGGER = 3                # circuit breaker per setup
SETUP_LOSS_PAUSE_H = 2
GLOBAL_LOSS_TRIGGER = 5               # circuit breaker global
GLOBAL_LOSS_PAUSE_H = 6
EVENT_BLACKOUT_MIN = 60
EVENT_BLACKOUT_MEDIUM_MIN = 30  # medium-impact window lebih ketat/pendek
ENTRY_ZONE_ATR_WIDTH = 0.40           # max lebar zone = 0.4×ATR (bukan 1.0×)
TIER_A_MIN_RR = 2.5
TIER_A_MIN_CONFIRMS = 3
TIER_B_MIN_RR = 2.0
TIER_B_MIN_CONFIRMS = 2
BLACK_SWAN_TRIGGER_COUNT = 3  # locked — 3 dari 7
BLACK_SWAN_MIN_DURATION_H = 2
PARTIAL_WEIGHT = 0.5  # locked — bobot PARTIAL di win_rate
DEFAULT_CYCLE_INTERVAL_SEC = 300
DEFAULT_MAX_RUNTIME_SEC = 18000  # 5h · buffer 1h untuk SIGTERM+artifact upload

# --- Kategori B — Dynamic (per symbol, dari histori) ---
# Threshold dihitung runtime: Funding P95, Cascade P90, ATR P20, dll.
# Min sample = 30, lookback 30 hari. Cold-start → Kategori D.

# --- Kategori C — Semi-Dynamic (boundary + nilai tengah dinamis) ---
ENTRY_ZONE_ATR_MIN = 0.3
ENTRY_ZONE_ATR_MAX = 2.0

# --- Structure detector (SMC — §P1) ---
# Fractal swing: N bar kiri+kanan lebih rendah/tinggi dari pivot (5 = standar 2-2).
STRUCT_SWING_LOOKBACK = 2
STRUCT_MIN_CANDLES = 20            # minimal bar buat swing+BOS/CHoCH valid
STRUCT_TIMEFRAME = "15m"           # timeframe kerja structure detector
STRUCT_LOOKBACK_BARS = 96          # ~24 jam di 15m
STRUCT_SWEEP_WICK_MIN_ATR = 0.15   # wick minimal (dalam ATR) buat disebut sweep
STRUCT_SWEEP_CLOSE_BACK_MAX_ATR = 0.35  # close harus balik dalam X×ATR dari level

# --- Kategori D — Starting (cold-start) ---
HIT_TOLERANCE_ATR_DEFAULT = 0.05
CONFIDENCE_FLOOR_COLD = 0.5

# Whitelist tuning via Telegram (§II.6)
# Reserved: future Telegram/CLI tuning gate (not enforced yet).
TUNABLE_WHITELIST: dict[str, dict[str, Any]] = {
    "funding_extreme_pct": {"min": 90, "max": 99, "presets": [90, 95, 97, 99], "default": 90},
    "cascade_size_pct": {"min": 85, "max": 99, "presets": [85, 90, 95], "default": 90},
    "min_rr_intraday": {"min": 1.5, "max": 3.0, "presets": [1.5, 2, 2.5, 3], "default": 2.0},
    "min_rr_swing": {"min": 2.0, "max": 4.0, "presets": [2, 3, 4], "default": 3.0},
    "signal_cooldown_min": {"min": 15, "max": 60, "presets": [15, 30, 60], "default": 30},
    "tier_a_count_max": {"min": 3, "max": 10, "presets": [3, 5, 10], "default": 5},
    "tier_b_count_max": {"min": 10, "max": 30, "presets": [10, 20, 30], "default": 20},
    "stop_hunt_volume_z": {"min": 1.5, "max": 3.0, "presets": [1.5, 2, 2.5], "default": 2.0},
    "stop_hunt_oi_z": {"min": 1.5, "max": 3.0, "presets": [1.5, 2, 2.5], "default": 2.0},
    "stop_hunt_price_change": {"min": 0.003, "max": 0.01, "presets": [0.003, 0.005, 0.008], "default": 0.005},
    "stop_hunt_xdiv": {"min": 0.003, "max": 0.008, "presets": [0.003, 0.005, 0.008], "default": 0.005},
}


# =============================================================================
# §3  DATACLASSES + EXCEPTIONS (kontrak §XIX)
# =============================================================================

class DataUnavailable(Exception):
    """Source data tidak bisa diambil setelah retry. Fail-soft di level cycle."""


class RateLimitError(Exception):
    """Rate limit provider. retry_after diketahui → backoff eksplisit."""
    def __init__(self, message: str = "", retry_after: float = 1.0):
        super().__init__(message)
        self.retry_after = retry_after


class TelegramRateLimitError(RateLimitError):
    """Rate limit Telegram Bot API (429)."""


class LLMError(Exception):
    """Kegagalan LLM call setelah retry habis."""


@dataclass
class TelegramMessage:
    """Payload satu pesan Telegram (§XII.9, §XIX.2)."""
    chat_id: str
    text: str
    priority: str = "normal"  # critical | normal | low
    parse_mode: str | None = None  # plain by default (emoji-safe)
    chart_bytes: bytes | None = None
    reply_markup: dict | None = None  # InlineKeyboardMarkup JSON


# =============================================================================
# §4  MEMORY ENGINE (SQLite, single-writer)
# =============================================================================
# Schema kanonik: Bagian VI. Semua TIMESTAMP = UTC.

class MemoryEngine:
    """SQLite engine satu-proses. Semua akses DB berjalan di event-loop thread (worker
    to_thread tidak menyentuh koneksi). Write metrik/volume lewat queue (enqueue_write →
    flush_writes, §VI.8); transisi state sinyal & runtime memakai write sinkron per panggilan.
    Setiap method sinkron tidak melakukan await di tengah transaksi, jadi tidak ada interleave."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._write_queue: asyncio.Queue | None = None
        self._writer_task: asyncio.Task | None = None

    def start(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.row_factory = sqlite3.Row
        self._apply_schema()
        self._write_queue = asyncio.Queue()
        logger.info("MemoryEngine started: %s", self.db_path)

    def _apply_schema(self) -> None:
        assert self._conn is not None
        # --- Kelompok A: Time Series ---
        self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS metric_ohlcv (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            bar_time TIMESTAMP NOT NULL,
            is_simulated BOOLEAN DEFAULT 0,
            schema_version INTEGER DEFAULT 1,
            UNIQUE(symbol, timeframe, bar_time)
        );
        CREATE INDEX IF NOT EXISTS idx_ohlcv_symbol_tf_time
            ON metric_ohlcv(symbol, timeframe, bar_time);

        CREATE TABLE IF NOT EXISTS metric_funding (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            rate REAL NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            is_simulated BOOLEAN DEFAULT 0,
            schema_version INTEGER DEFAULT 1,
            UNIQUE(symbol, recorded_at)
        );
        CREATE INDEX IF NOT EXISTS idx_funding_symbol_time
            ON metric_funding(symbol, recorded_at);

        CREATE TABLE IF NOT EXISTS metric_oi (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            value REAL NOT NULL,
            px REAL,
            recorded_at TIMESTAMP NOT NULL,
            is_simulated BOOLEAN DEFAULT 0,
            schema_version INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_oi_symbol_time
            ON metric_oi(symbol, recorded_at);

        CREATE TABLE IF NOT EXISTS metric_volume (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            day_ntl_vlm REAL NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            is_simulated BOOLEAN DEFAULT 0,
            schema_version INTEGER DEFAULT 1,
            UNIQUE(symbol, recorded_at)
        );
        CREATE INDEX IF NOT EXISTS idx_volume_symbol_time
            ON metric_volume(symbol, recorded_at);

        CREATE TABLE IF NOT EXISTS metric_atr (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            value REAL NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            is_simulated BOOLEAN DEFAULT 0,
            schema_version INTEGER DEFAULT 1,
            UNIQUE(symbol, timeframe, recorded_at)
        );
        CREATE INDEX IF NOT EXISTS idx_atr_symbol_tf_time
            ON metric_atr(symbol, timeframe, recorded_at);

        CREATE TABLE IF NOT EXISTS metric_universe_volume (
            recorded_at TEXT PRIMARY KEY,
            total_ntl_vlm REAL NOT NULL,
            n_assets INTEGER NOT NULL
        );


        CREATE TABLE IF NOT EXISTS correlation_matrix (
            symbol_a TEXT NOT NULL,
            symbol_b TEXT NOT NULL,
            correlation REAL NOT NULL,
            lookback_hours INTEGER,
            updated_at TIMESTAMP NOT NULL,
            schema_version INTEGER DEFAULT 1,
            PRIMARY KEY (symbol_a, symbol_b, lookback_hours)
        );

        CREATE TABLE IF NOT EXISTS news_volume_5m (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bucket_start TIMESTAMP NOT NULL,
            headline_count INTEGER NOT NULL,
            recorded_at TIMESTAMP NOT NULL,
            schema_version INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_news_volume_bucket
            ON news_volume_5m(bucket_start);
        """)
        # --- Kelompok B: Event Log ---
        self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS signal_history (
            signal_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            direction TEXT NOT NULL,
            horizon TEXT NOT NULL,
            tier TEXT NOT NULL,
            entry_zone_low REAL,
            entry_zone_high REAL,
            stop_loss REAL,
            original_stop REAL,
            tp1 REAL,
            tp2 REAL,
            rr REAL,
            confidence REAL,
            trigger_type TEXT,
            reasoning TEXT,
            setup_type TEXT,
            tp1_hit BOOLEAN DEFAULT 0,
            tp1_hit_at TIMESTAMP,
            last_checked_at TIMESTAMP,
            realized_rr REAL,
            created_at TIMESTAMP NOT NULL,
            valid_until TIMESTAMP NOT NULL,
            outcome TEXT,
            state TEXT NOT NULL DEFAULT 'PENDING',
            armed_at TIMESTAMP,
            resolved_at TIMESTAMP,
            is_simulated BOOLEAN DEFAULT 0,
            is_shadow BOOLEAN DEFAULT 0,
            reject_reason TEXT,
            resolve_reason TEXT,
            sl_basis TEXT,
            entry_basis TEXT,
            schema_version INTEGER DEFAULT 4
        );
        CREATE INDEX IF NOT EXISTS idx_signal_symbol_time
            ON signal_history(symbol, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_signal_tier_time
            ON signal_history(tier, created_at DESC);

        CREATE TABLE IF NOT EXISTS signal_excursion (
            signal_id TEXT PRIMARY KEY,
            setup_type TEXT,
            is_shadow BOOLEAN DEFAULT 0,
            created_at TIMESTAMP,
            armed BOOLEAN DEFAULT 0,
            n_bars INTEGER DEFAULT 0,
            mfe_r REAL,
            mae_r REAL,
            parity_rr REAL,
            sweep_json TEXT,
            computed_at TIMESTAMP NOT NULL,
            schema_version INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS liquidation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            exchange TEXT NOT NULL,
            recorded_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_liq_symbol_time
            ON liquidation_log(symbol, recorded_at DESC);
        CREATE INDEX IF NOT EXISTS idx_liq_time
            ON liquidation_log(recorded_at);

        CREATE TABLE IF NOT EXISTS blackswan_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            triggered_indicators TEXT NOT NULL,
            trigger_count INTEGER,
            started_at TIMESTAMP NOT NULL,
            ended_at TIMESTAMP,
            was_resumed BOOLEAN
        );

        CREATE TABLE IF NOT EXISTS settings_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            changed_by TEXT,
            changed_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_settings_key_time
            ON settings_history(key, changed_at DESC);

        CREATE TABLE IF NOT EXISTS data_source_health (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_name TEXT NOT NULL,
            success BOOLEAN NOT NULL,
            latency_ms REAL,
            error_type TEXT,
            recorded_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_source_health_name_time
            ON data_source_health(source_name, recorded_at DESC);
        """)
        # --- Kelompok C: Master Data ---
        self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS symbol_metadata (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            sector TEXT,
            narrative TEXT,
            quality_flag TEXT,
            news_relevance REAL,
            updated_at TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS symbol_performance (
            symbol TEXT PRIMARY KEY,
            total_signals INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            partials INTEGER DEFAULT 0,
            neutrals INTEGER DEFAULT 0,
            avg_rr REAL DEFAULT 0,
            trust_score REAL DEFAULT 0.5,
            last_updated TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS setup_performance (
            setup_type TEXT PRIMARY KEY,
            total_signals INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            partials INTEGER DEFAULT 0,
            avg_rr REAL,
            avg_hold_hours REAL,
            last_updated TIMESTAMP
        );
        """)
        # --- Kelompok D: Mutable State ---
        self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS active_signals (
            signal_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            expires_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_active_signal_expires
            ON active_signals(expires_at);
        CREATE INDEX IF NOT EXISTS idx_active_signal_symbol
            ON active_signals(symbol);

        CREATE TABLE IF NOT EXISTS runtime_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP NOT NULL
        );

        CREATE TABLE IF NOT EXISTS wallet_watch (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            label TEXT,
            type TEXT DEFAULT 'user',
            added_by TEXT,
            added_at TIMESTAMP NOT NULL,
            UNIQUE(address)
        );

        CREATE TABLE IF NOT EXISTS wallet_txlog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            direction TEXT NOT NULL,
            amount_usd REAL NOT NULL,
            to_label TEXT,
            tx_hash TEXT,
            recorded_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wallet_tx_address_time
            ON wallet_txlog(address, recorded_at DESC);

        CREATE TABLE IF NOT EXISTS pending_delivery (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            last_error TEXT,
            created_at TIMESTAMP NOT NULL,
            schema_version INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_pending_delivery_time
            ON pending_delivery(created_at);

        -- Idempotent Telegram lifecycle alerts (multi-runner / double-cycle safe)
        CREATE TABLE IF NOT EXISTS alert_dedup (
            dedup_key TEXT PRIMARY KEY,
            signal_id TEXT,
            reason TEXT,
            created_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_alert_dedup_time
            ON alert_dedup(created_at);

        CREATE TABLE IF NOT EXISTS write_dead_letter (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            error_type TEXT,
            error_msg TEXT,
            attempts INTEGER DEFAULT 0,
            created_at TIMESTAMP NOT NULL,
            resolved_at TIMESTAMP,
            schema_version INTEGER DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_write_dl_open
            ON write_dead_letter(resolved_at, created_at);

        CREATE TABLE IF NOT EXISTS bootstrap_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            bootstrapped_at TIMESTAMP,
            bootstrap_days INTEGER
        );
        """)
        # --- Kelompok E: LLM ---
        self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS llm_cache (
            cache_key TEXT PRIMARY KEY,
            response TEXT NOT NULL,
            function_name TEXT,
            created_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_llm_cache_expires
            ON llm_cache(expires_at);

        CREATE TABLE IF NOT EXISTS llm_call_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            function_name TEXT NOT NULL,
            latency_ms REAL,
            success BOOLEAN,
            error_type TEXT,
            recorded_at TIMESTAMP NOT NULL
        );

        CREATE TABLE IF NOT EXISTS symbol_cg_id (
            symbol TEXT PRIMARY KEY,
            cg_id TEXT NOT NULL,
            source TEXT,
            confidence REAL NOT NULL DEFAULT 0.0,
            updated_at TIMESTAMP NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_symbol_cg_id_conf
            ON symbol_cg_id(confidence DESC);
        """)
        # Migrate pre-v4 databases without dropping signal history.
        cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(signal_history)").fetchall()
        }
        if "state" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history "
                "ADD COLUMN state TEXT NOT NULL DEFAULT 'PENDING'"
            )
        if "original_stop" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN original_stop REAL"
            )
        if "armed_at" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN armed_at TIMESTAMP"
            )
        if "sl_basis" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN sl_basis TEXT"
            )
        if "entry_basis" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN entry_basis TEXT"
            )
        if "is_shadow" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN is_shadow BOOLEAN DEFAULT 0"
            )
        if "reject_reason" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN reject_reason TEXT"
            )
        if "resolve_reason" not in cols:
            self._conn.execute(
                "ALTER TABLE signal_history ADD COLUMN resolve_reason TEXT"
            )
        # Repair legacy metric tables: remove historical duplicates first,
        # then enforce idempotency for future bootstrap/live writes.
        self._conn.execute(
            "DELETE FROM metric_funding WHERE id NOT IN "
            "(SELECT MIN(id) FROM metric_funding GROUP BY symbol, recorded_at)"
        )
        self._conn.execute(
            "DELETE FROM metric_atr WHERE id NOT IN "
            "(SELECT MIN(id) FROM metric_atr "
            "GROUP BY symbol, timeframe, recorded_at)"
        )
        # metric_oi lama tidak punya harga (px) → ΔOI×Δharga tak bisa di-warm dari DB.
        oi_cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(metric_oi)").fetchall()
        }
        if "px" not in oi_cols:
            self._conn.execute("ALTER TABLE metric_oi ADD COLUMN px REAL")
        self._conn.execute(
            "DELETE FROM metric_oi WHERE id NOT IN "
            "(SELECT MIN(id) FROM metric_oi GROUP BY symbol, recorded_at)"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_oi_symbol_time "
            "ON metric_oi(symbol, recorded_at)"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_funding_symbol_time "
            "ON metric_funding(symbol, recorded_at)"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_atr_symbol_tf_time "
            "ON metric_atr(symbol, timeframe, recorded_at)"
        )
        self._conn.execute(
            "UPDATE signal_history SET schema_version = ? WHERE schema_version < ?",
            (SCHEMA_VERSION, SCHEMA_VERSION),
        )
        self._conn.commit()

    async def enqueue_write(self, table: str, params: dict) -> None:
        if self._write_queue is None:
            raise RuntimeError("MemoryEngine not started")
        await self._write_queue.put((table, params))

    # Tabel histori sinyal — kehilangan write lebih mahal dari metric opsional.
    _CRITICAL_WRITE_TABLES = frozenset({"signal_history", "active_signals"})
    _CRITICAL_WRITE_RETRIES = 2

    async def flush_writes(self) -> None:
        """Batch commit pending writes. Dipanggil akhir cycle / SIGTERM."""
        if self._write_queue is None or self._conn is None:
            return
        batch: list[tuple[str, dict]] = []
        while not self._write_queue.empty():
            try:
                batch.append(self._write_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if not batch:
            return
        # Isolasi per-item: satu row buruk (constraint / tipe / param hilang)
        # tidak boleh membuang sisa batch. Metric opsional → drop sekali.
        # signal_history / active_signals → retry terbatas lalu escalate log.
        failed = 0
        critical_failed = 0
        try:
            for table, params in batch:
                attempts = (
                    1 + self._CRITICAL_WRITE_RETRIES
                    if table in self._CRITICAL_WRITE_TABLES
                    else 1
                )
                last_err: Exception | None = None
                for attempt in range(attempts):
                    try:
                        self._dispatch_write(table, params)
                        last_err = None
                        break
                    except Exception as e:  # noqa: BLE001 — fail-soft per item
                        last_err = e
                        if attempt + 1 < attempts:
                            logger.debug(
                                "flush_writes: retry %s (%d/%d) %s",
                                table, attempt + 1, attempts, type(e).__name__,
                            )
                if last_err is not None:
                    failed += 1
                    if table in self._CRITICAL_WRITE_TABLES:
                        critical_failed += 1
                        logger.error(
                            "flush_writes: CRITICAL drop %s after %d tries (%s: %s)",
                            table, attempts, type(last_err).__name__,
                            str(last_err)[:160],
                        )
                        try:
                            self._record_write_dead_letter(
                                table, params, last_err, attempts=attempts,
                            )
                        except Exception as dl_err:  # noqa: BLE001
                            logger.error(
                                "write_dead_letter failed: %s", type(dl_err).__name__,
                            )
                    else:
                        logger.warning(
                            "flush_writes: drop %s row (%s: %s)",
                            table, type(last_err).__name__, str(last_err)[:120],
                        )
        finally:
            self._conn.commit()
        if failed:
            logger.warning(
                "flush_writes: %d/%d writes dropped (critical=%d)",
                failed, len(batch), critical_failed,
            )
        logger.debug("flushed %d/%d writes", len(batch) - failed, len(batch))

    def _record_write_dead_letter(
        self,
        table: str,
        params: dict,
        err: Exception,
        *,
        attempts: int = 1,
    ) -> None:
        """Persist critical write failure for audit / manual replay. Best-effort."""
        assert self._conn is not None
        try:
            payload = json.dumps(params, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            payload = str(params)[:2000]
        self._conn.execute(
            "INSERT INTO write_dead_letter "
            "(table_name, payload_json, error_type, error_msg, attempts, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                table,
                payload,
                type(err).__name__,
                str(err)[:400],
                attempts,
                now_utc().isoformat(),
            ),
        )

    def count_write_dead_letters(self, *, open_only: bool = True) -> int:
        if not self._conn:
            return 0
        if open_only:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM write_dead_letter WHERE resolved_at IS NULL"
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM write_dead_letter"
            ).fetchone()
        return int(row["n"]) if row else 0

    def reconcile_signal_state(self) -> dict[str, int]:
        """
        Rapikan inkonsistensi active_signals ↔ signal_history setelah crash/restart.
        - Orphan active (tidak ada history / sudah resolved) → hapus dari active
        - History open tanpa baris active + masih valid → re-attach active
        Return counts untuk log.
        """
        if not self._conn:
            return {"orphan_active": 0, "reattached": 0}
        now_s = now_utc().isoformat()
        # 1) orphan / resolved masih di active
        cur = self._conn.execute(
            "DELETE FROM active_signals WHERE signal_id NOT IN ("
            "  SELECT signal_id FROM signal_history WHERE outcome IS NULL"
            ")"
        )
        orphan = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        # 2) open history yang hilang dari active tapi belum expired
        missing = self._conn.execute(
            "SELECT signal_id, symbol, valid_until FROM signal_history "
            "WHERE outcome IS NULL "
            "AND signal_id NOT IN (SELECT signal_id FROM active_signals) "
            "AND valid_until > ?",
            (now_s,),
        ).fetchall()
        reattached = 0
        for r in missing:
            self._conn.execute(
                "INSERT OR REPLACE INTO active_signals (signal_id, symbol, expires_at) "
                "VALUES (?, ?, ?)",
                (r["signal_id"], r["symbol"], r["valid_until"]),
            )
            reattached += 1
        self._conn.commit()
        if orphan or reattached:
            logger.info(
                "reconcile_signal_state · orphan_active=%d · reattached=%d",
                orphan, reattached,
            )
        return {"orphan_active": orphan, "reattached": reattached}

    def enqueue_pending_delivery(
        self,
        chat_id: str,
        payload: dict,
        *,
        attempts: int = 0,
        last_error: str | None = None,
    ) -> None:
        """Persist undelivered Telegram payload (sync, immediate commit)."""
        if not self._conn:
            return
        self._conn.execute(
            "INSERT INTO pending_delivery "
            "(chat_id, payload_json, attempts, last_error, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                chat_id,
                json.dumps(payload, default=str, ensure_ascii=False),
                attempts,
                last_error,
                now_utc().isoformat(),
            ),
        )
        self._conn.commit()

    def load_pending_deliveries(self, limit: int = 50) -> list[dict]:
        """Rows oldest-first for retry. Each dict has id, chat_id, payload, attempts."""
        if not self._conn:
            return []
        rows = self._conn.execute(
            "SELECT id, chat_id, payload_json, attempts, last_error, created_at "
            "FROM pending_delivery ORDER BY created_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except (json.JSONDecodeError, TypeError):
                payload = {"text": str(r["payload_json"])[:500]}
            out.append({
                "id": int(r["id"]),
                "chat_id": str(r["chat_id"]),
                "payload": payload,
                "attempts": int(r["attempts"] or 0),
                "last_error": r["last_error"],
                "created_at": r["created_at"],
            })
        return out

    def delete_pending_delivery(self, row_id: int) -> None:
        if not self._conn:
            return
        self._conn.execute("DELETE FROM pending_delivery WHERE id = ?", (row_id,))
        self._conn.commit()

    def bump_pending_delivery(
        self, row_id: int, attempts: int, last_error: str | None = None,
    ) -> None:
        if not self._conn:
            return
        self._conn.execute(
            "UPDATE pending_delivery SET attempts = ?, last_error = ? WHERE id = ?",
            (attempts, last_error, row_id),
        )
        self._conn.commit()

    def prune_pending_delivery(self, max_age_hours: float = 48.0, max_attempts: int = 8) -> int:
        """Buang pending yang basi atau sudah terlalu sering gagal. Return jumlah dihapus."""
        if not self._conn:
            return 0
        cutoff = (now_utc() - timedelta(hours=max_age_hours)).isoformat()
        cur = self._conn.execute(
            "DELETE FROM pending_delivery WHERE created_at < ? OR attempts >= ?",
            (cutoff, max_attempts),
        )
        n = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        self._conn.commit()
        return n

    def _dispatch_write(self, table: str, params: dict) -> None:
        """Single-writer dispatch. Tambah tabel di sini saat dipakai."""
        assert self._conn is not None
        if table == "data_source_health":
            self._conn.execute(
                "INSERT INTO data_source_health "
                "(source_name, success, latency_ms, error_type, recorded_at) "
                "VALUES (:source_name, :success, :latency_ms, :error_type, :recorded_at)",
                params,
            )
        elif table == "metric_funding":
            self._conn.execute(
                "INSERT OR IGNORE INTO metric_funding "
                "(symbol, rate, recorded_at, is_simulated, schema_version) "
                "VALUES (:symbol, :rate, :recorded_at, :is_simulated, 1)",
                {**params, "is_simulated": params.get("is_simulated", 0)},
            )
        elif table == "metric_oi":
            self._conn.execute(
                "INSERT OR IGNORE INTO metric_oi "
                "(symbol, value, px, recorded_at, is_simulated, schema_version) "
                "VALUES (:symbol, :value, :px, :recorded_at, :is_simulated, 1)",
                {**params, "is_simulated": params.get("is_simulated", 0)},
            )
        elif table == "metric_volume":
            self._conn.execute(
                "INSERT OR IGNORE INTO metric_volume "
                "(symbol, day_ntl_vlm, recorded_at, is_simulated, schema_version) "
                "VALUES (:symbol, :day_ntl_vlm, :recorded_at, 0, 1)",
                params,
            )
        elif table == "metric_atr":
            self._conn.execute(
                "INSERT OR IGNORE INTO metric_atr "
                "(symbol, timeframe, value, recorded_at, is_simulated, schema_version) "
                "VALUES (:symbol, :timeframe, :value, :recorded_at, :is_simulated, 1)",
                {**params, "is_simulated": params.get("is_simulated", 0)},
            )
        elif table == "liquidation_log":
            self._conn.execute(
                "INSERT INTO liquidation_log "
                "(symbol, side, amount_usd, exchange, recorded_at) "
                "VALUES (:symbol, :side, :amount_usd, :exchange, :recorded_at)",
                params,
            )
        elif table == "runtime_settings":
            self._conn.execute(
                "INSERT INTO runtime_settings (key, value, updated_at) "
                "VALUES (:key, :value, :updated_at) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                params,
            )
        elif table == "signal_history":
            # INSERT OR IGNORE — jangan REPLACE (wipe outcome/tp1_hit/resolved_at)
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO signal_history ("
                "signal_id, symbol, direction, horizon, tier, "
                "entry_zone_low, entry_zone_high, stop_loss, original_stop, "
                "tp1, tp2, rr, "
                "confidence, trigger_type, reasoning, setup_type, "
                "tp1_hit, last_checked_at, created_at, valid_until, "
                "state, armed_at, is_simulated, is_shadow, reject_reason, "
                "resolve_reason, sl_basis, entry_basis, schema_version"
                ") VALUES ("
                ":signal_id, :symbol, :direction, :horizon, :tier, "
                ":entry_zone_low, :entry_zone_high, :stop_loss, :original_stop, "
                ":tp1, :tp2, :rr, "
                ":confidence, :trigger_type, :reasoning, :setup_type, "
                "0, :last_checked_at, :created_at, :valid_until, "
                ":state, :armed_at, :is_simulated, :is_shadow, :reject_reason, "
                ":resolve_reason, :sl_basis, :entry_basis, :schema_version)",
                {
                    **params,
                    "original_stop": params.get("original_stop"),
                    "armed_at": params.get("armed_at"),
                    "state": params.get("state", "PENDING"),
                    "is_simulated": params.get("is_simulated", 0),
                    "is_shadow": params.get("is_shadow", 0),
                    "reject_reason": params.get("reject_reason"),
                    "resolve_reason": params.get("resolve_reason"),
                    "sl_basis": params.get("sl_basis"),
                    "entry_basis": params.get("entry_basis"),
                    "schema_version": SCHEMA_VERSION,
                },
            )
            if (cur.rowcount or 0) == 0:
                logger.debug(
                    "signal_history IGNORE · signal_id=%s (duplikat / sudah ada)",
                    params.get("signal_id"),
                )
        elif table == "active_signals":
            self._conn.execute(
                "INSERT OR REPLACE INTO active_signals (signal_id, symbol, expires_at) "
                "VALUES (:signal_id, :symbol, :expires_at)",
                params,
            )
        elif table == "wallet_txlog":
            self._conn.execute(
                "INSERT INTO wallet_txlog "
                "(address, direction, amount_usd, to_label, tx_hash, recorded_at) "
                "VALUES (:address, :direction, :amount_usd, :to_label, :tx_hash, :recorded_at)",
                params,
            )
        elif table == "news_volume_5m":

            self._conn.execute(
                "INSERT INTO news_volume_5m "
                "(bucket_start, headline_count, recorded_at, schema_version) "
                "VALUES (:bucket_start, :headline_count, :recorded_at, 1)",
                params,
            )
        elif table == "llm_call_log":
            self._conn.execute(
                "INSERT INTO llm_call_log "
                "(function_name, latency_ms, success, error_type, recorded_at) "
                "VALUES (:function_name, :latency_ms, :success, :error_type, :recorded_at)",
                params,
            )
        else:
            logger.warning("flush_writes: unknown table %s (skipped)", table)

    def get_funding_history(self, symbol: str, lookback_days: int = 30) -> list[float]:
        if not self._conn:
            return []
        cutoff = (now_utc() - timedelta(days=lookback_days)).isoformat()
        rows = self._conn.execute(
            "SELECT rate FROM metric_funding "
            "WHERE symbol = ? AND recorded_at >= ? ORDER BY recorded_at",
            (symbol, cutoff),
        ).fetchall()
        return [float(r["rate"]) for r in rows]

    def get_funding_near(
        self, symbol: str, target: datetime, tolerance_min: int = 90,
    ) -> float | None:
        """Rate closest to target time within ±tolerance (for funding_flip 1h)."""
        if not self._conn:
            return None
        lo = (target - timedelta(minutes=tolerance_min)).isoformat()
        hi = (target + timedelta(minutes=tolerance_min)).isoformat()
        rows = self._conn.execute(
            "SELECT rate, recorded_at FROM metric_funding "
            "WHERE symbol = ? AND recorded_at >= ? AND recorded_at <= ? "
            "ORDER BY recorded_at",
            (symbol, lo, hi),
        ).fetchall()
        if not rows:
            return None
        best = None
        best_dt = None
        for r in rows:
            try:
                dt = datetime.fromisoformat(str(r["recorded_at"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                continue
            if best is None or abs((dt - target).total_seconds()) < abs((best_dt - target).total_seconds()):
                best = float(r["rate"])
                best_dt = dt
        return best

    def get_atr_history(self, symbol: str, timeframe: str = "1h", lookback_days: int = 30) -> list[float]:
        if not self._conn:
            return []
        cutoff = (now_utc() - timedelta(days=lookback_days)).isoformat()
        rows = self._conn.execute(
            "SELECT value FROM metric_atr "
            "WHERE symbol = ? AND timeframe = ? AND recorded_at >= ? "
            "ORDER BY recorded_at",
            (symbol, timeframe, cutoff),
        ).fetchall()
        return [float(r["value"]) for r in rows]

    def get_atr_fresh(
        self, symbol: str, timeframe: str = "1h", max_age_hours: float = 6.0,
    ) -> float | None:
        """Latest ATR only if recorded_at within max_age_hours. Else None."""
        if not self._conn:
            return None
        cutoff = (now_utc() - timedelta(hours=max_age_hours)).isoformat()
        row = self._conn.execute(
            "SELECT value FROM metric_atr "
            "WHERE symbol = ? AND timeframe = ? AND recorded_at >= ? "
            "ORDER BY recorded_at DESC LIMIT 1",
            (symbol, timeframe, cutoff),
        ).fetchone()
        if not row:
            return None
        try:
            v = float(row["value"])
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    def get_cascade_history(self, symbol: str, lookback_days: int = 30) -> list[float]:
        """
        Agregat USD cascade per bucket 5 menit (untuk P90).
        Bukan individual liquidation — threshold cascade = total 5m (§IV.2).
        """
        if not self._conn:
            return []
        cutoff = (now_utc() - timedelta(days=lookback_days)).isoformat()
        rows = self._conn.execute(
            "SELECT amount_usd, recorded_at FROM liquidation_log "
            "WHERE symbol = ? AND recorded_at >= ? ORDER BY recorded_at",
            (symbol, cutoff),
        ).fetchall()
        buckets: dict[str, float] = {}
        for r in rows:
            try:
                dt = datetime.fromisoformat(str(r["recorded_at"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                continue
            # floor ke 5 menit
            minute = (dt.minute // 5) * 5
            key = dt.replace(minute=minute, second=0, microsecond=0).isoformat()
            buckets[key] = buckets.get(key, 0.0) + float(r["amount_usd"] or 0)
        return list(buckets.values())

    def set_runtime(self, key: str, value: str) -> None:
        if not self._conn:
            return
        self._conn.execute(
            "INSERT INTO runtime_settings (key, value, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, now_utc().isoformat()),
        )
        self._conn.commit()

    def get_runtime(self, key: str, default: str | None = None) -> str | None:
        if not self._conn:
            return default
        row = self._conn.execute(
            "SELECT value FROM runtime_settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default


    def get_cg_id(self, symbol: str) -> tuple[str, float] | None:
        """Learned CoinGecko id + confidence. None jika belum ada."""
        if not self._conn:
            return None
        ticker = _base_ticker(symbol)
        if not ticker:
            return None
        try:
            row = self._conn.execute(
                "SELECT cg_id, confidence FROM symbol_cg_id WHERE symbol = ?",
                (ticker,),
            ).fetchone()
        except Exception:
            return None
        if not row or not row["cg_id"]:
            return None
        return str(row["cg_id"]), float(row["confidence"] or 0.0)

    def learn_cg_id(
        self,
        symbol: str,
        cg_id: str,
        *,
        source: str = "heuristic",
        confidence: float = 0.8,
    ) -> None:
        """Upsert mapping ticker → CoinGecko id (self-learn)."""
        if not self._conn or not cg_id:
            return
        ticker = _base_ticker(symbol)
        if not ticker:
            return
        conf = max(0.0, min(1.0, float(confidence)))
        try:
            self._conn.execute(
                "INSERT INTO symbol_cg_id (symbol, cg_id, source, confidence, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(symbol) DO UPDATE SET "
                "cg_id=excluded.cg_id, source=excluded.source, "
                "confidence=excluded.confidence, updated_at=excluded.updated_at "
                "WHERE excluded.confidence >= symbol_cg_id.confidence",
                (ticker, cg_id, source, conf, now_utc().isoformat()),
            )
            self._conn.commit()
        except Exception as e:
            logger.debug("learn_cg_id fail-soft: %s", type(e).__name__)


    def get_liquidations(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        """Likuidasi tersimpan (Binance forceOrder via WS) untuk overlay chart.
        side = bias tersimpan: SHORT = order SELL (long dilikuidasi), LONG = order BUY
        (short dilikuidasi). Filter presisi di Python (bukan string compare)."""
        if not self._conn or not symbol or end_ms <= start_ms:
            return []
        lo_dt = datetime.fromtimestamp(start_ms / 1000.0, tz=UTC) - timedelta(minutes=1)
        hi_dt = datetime.fromtimestamp(end_ms / 1000.0, tz=UTC) + timedelta(minutes=1)
        rows = self._conn.execute(
            "SELECT side, amount_usd, recorded_at FROM liquidation_log "
            "WHERE symbol = ? AND recorded_at >= ? AND recorded_at <= ? "
            "ORDER BY recorded_at ASC",
            (symbol, lo_dt.isoformat(), hi_dt.isoformat()),
        ).fetchall()
        lo_s, hi_s = start_ms / 1000.0, end_ms / 1000.0
        out: list[dict] = []
        for r in rows:
            try:
                dt = datetime.fromisoformat(str(r["recorded_at"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                ts = dt.timestamp()
                if ts < lo_s or ts > hi_s:
                    continue
                out.append({
                    "time": dt,
                    "side": str(r["side"]).upper(),
                    "usd": float(r["amount_usd"]),
                })
            except (ValueError, TypeError):
                continue
        return out

    def get_liquidation_summary(self, since: datetime, top_n: int = 3) -> dict:
        """Ringkasan likuidasi realized (Binance forceOrder) sejak `since`, lintas simbol.
        Konvensi sisi: SHORT = order SELL = long dilikuidasi (sama dengan _liq_is_long).
        Fail-soft: tanpa koneksi / error → nilai nol, tidak melempar."""
        out: dict = {"long_usd": 0.0, "short_usd": 0.0, "long_n": 0, "short_n": 0, "top": []}
        if not self._conn:
            return out
        since_utc = since.astimezone(UTC) if since.tzinfo else since.replace(tzinfo=UTC)
        try:
            rows = self._conn.execute(
                "SELECT symbol, side, SUM(amount_usd) AS usd, COUNT(*) AS n "
                "FROM liquidation_log WHERE recorded_at >= ? GROUP BY symbol, side",
                (since_utc.isoformat(),),
            ).fetchall()
        except Exception:  # noqa: BLE001 — fail-soft
            return out
        per_sym: dict[str, dict[str, float]] = {}
        for r in rows:
            sym_name = str(r["symbol"])
            # Data lama dari COIN-M/delivery tersimpan dengan nama non-dasar (mengandung '_');
            # nama dasar HL hanya berupa huruf/angka. Yang lain dibuang dari ringkasan.
            if not re.fullmatch(r"[A-Za-z0-9]+", sym_name):
                continue
            usd = float(r["usd"] or 0.0)
            n = int(r["n"] or 0)
            is_long_liq = str(r["side"]).upper() == "SHORT"
            if is_long_liq:
                out["long_usd"] += usd
                out["long_n"] += n
            else:
                out["short_usd"] += usd
                out["short_n"] += n
            bucket = per_sym.setdefault(sym_name, {"long": 0.0, "short": 0.0})
            bucket["long" if is_long_liq else "short"] += usd
        ranked = sorted(per_sym.items(), key=lambda kv: -(kv[1]["long"] + kv[1]["short"]))
        out["top"] = [(sym, v["long"], v["short"]) for sym, v in ranked[:max(0, top_n)]]
        return out

    def liquidation_coverage_start(self, symbol: str) -> datetime | None:
        """Event likuidasi tertua tercatat untuk simbol (jujur soal coverage)."""
        if not self._conn or not symbol:
            return None
        r = self._conn.execute(
            "SELECT recorded_at FROM liquidation_log WHERE symbol = ? "
            "ORDER BY recorded_at ASC LIMIT 1",
            (symbol,),
        ).fetchone()
        if not r:
            return None
        try:
            dt = datetime.fromisoformat(str(r["recorded_at"]).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return None

    def count_active_by_state(self) -> dict:
        """Sinyal open per state: {'ARMED': n, 'PENDING': m}. Tanpa koneksi → nol."""
        out = {"ARMED": 0, "PENDING": 0}
        if not self._conn:
            return out
        rows = self._conn.execute(
            "SELECT s.state AS st, COUNT(*) AS n FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE s.outcome IS NULL GROUP BY s.state"
        ).fetchall()
        for r in rows:
            key = str(r["st"] or "").upper()
            if key in out:
                out[key] += int(r["n"])
        return out

    def count_active_signals(self) -> int:
        """Jumlah sinyal open: active ∩ history.outcome IS NULL (bukan orphan)."""
        if not self._conn:
            return 0
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE s.outcome IS NULL"
        ).fetchone()
        return int(row["n"]) if row else 0

    def count_active_by_direction(self) -> tuple[int, int]:
        """(n_long, n_short) open unresolved."""
        if not self._conn:
            return 0, 0
        rows = self._conn.execute(
            "SELECT s.direction, COUNT(*) AS n FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE s.outcome IS NULL GROUP BY s.direction"
        ).fetchall()
        n_l = n_s = 0
        for r in rows:
            d = str(r["direction"] or "").upper()
            if d == "LONG":
                n_l = int(r["n"])
            elif d == "SHORT":
                n_s = int(r["n"])
        return n_l, n_s

    def count_active_in_corr_cluster(
        self,
        corr_map: dict[str, float],
        threshold: float,
        *,
        new_symbol: str | None = None,
    ) -> int:
        """
        Count active unresolved signals in the high-corr cluster.
        Jika new_symbol diberikan dan TIDAK anggota cluster → return 0
        (alt uncorrelated tidak kena over-block cluster BTC).
        """
        if not self._conn or not corr_map:
            return 0
        cluster_symbols = {
            symbol
            for symbol, correlation in corr_map.items()
            if abs(float(correlation)) >= threshold
        }
        if not cluster_symbols:
            return 0
        if new_symbol is not None and new_symbol not in cluster_symbols:
            return 0
        placeholders = ",".join("?" for _ in cluster_symbols)
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM active_signals a "
            f"JOIN signal_history s ON s.signal_id = a.signal_id "
            f"WHERE s.outcome IS NULL AND a.symbol IN ({placeholders})",
            tuple(cluster_symbols),
        ).fetchone()
        return int(row["n"]) if row else 0

    def has_active_symbol(self, symbol: str) -> bool:
        """True kalau symbol masih punya sinyal open (active ∩ unresolved)."""
        if not self._conn:
            return False
        row = self._conn.execute(
            "SELECT 1 FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE a.symbol = ? AND s.outcome IS NULL LIMIT 1",
            (symbol,),
        ).fetchone()
        return row is not None

    def get_bootstrap_info(self) -> dict[str, Any] | None:
        """Baca bootstrap_meta — None kalau belum pernah bootstrap."""
        if not self._conn:
            return None
        n_fund = int(
            self._conn.execute("SELECT COUNT(*) AS n FROM metric_funding").fetchone()["n"]
        )
        n_atr = int(
            self._conn.execute("SELECT COUNT(*) AS n FROM metric_atr").fetchone()["n"]
        )
        row = self._conn.execute(
            "SELECT bootstrapped_at, bootstrap_days FROM bootstrap_meta WHERE id = 1"
        ).fetchone()
        # Repair: ada sample tapi meta hilang (artifact partial) → tulis meta
        if not row and (n_fund >= 500 or n_atr >= 100):
            self._conn.execute(
                "INSERT OR REPLACE INTO bootstrap_meta "
                "(id, bootstrapped_at, bootstrap_days) VALUES (1, ?, ?)",
                (now_utc().isoformat(), 30),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT bootstrapped_at, bootstrap_days FROM bootstrap_meta WHERE id = 1"
            ).fetchone()
            logger.info(
                "📥 bootstrap · repaired meta from samples fund=%d atr=%d",
                n_fund, n_atr,
            )
        if not row:
            return None
        return {
            "bootstrapped_at": row["bootstrapped_at"],
            "bootstrap_days": row["bootstrap_days"],
            "funding_samples": n_fund,
            "atr_samples": n_atr,
        }

    def symbol_on_cooldown(self, symbol: str, cooldown_min: int = SIGNAL_COOLDOWN_MIN) -> bool:
        """True kalau signal dibuat/ditutup < cooldown_min yang lalu.

        Termasuk NEUTRAL (arm_timeout / missed_entry) — sengaja: cegah spam
        re-signal setup sama di symbol yang baru saja gagal entry.
        """
        if not self._conn:
            return False
        cutoff = (now_utc() - timedelta(minutes=cooldown_min)).isoformat()
        row = self._conn.execute(
            "SELECT 1 FROM signal_history "
            "WHERE symbol = ? AND COALESCE(resolved_at, created_at) >= ? "
            "AND COALESCE(is_shadow, 0) = 0 LIMIT 1",
            (symbol, cutoff),
        ).fetchone()
        return row is not None

    def symbol_post_loss_blocked(self, symbol: str) -> bool:
        """
        True kalau symbol baru LOSS dalam POST_LOSS_COOLDOWN_MIN.
        Cegah revenge re-entry (TNSR/2Z loop di sample).
        """
        if not self._conn:
            return False
        cutoff = (now_utc() - timedelta(minutes=POST_LOSS_COOLDOWN_MIN)).isoformat()
        row = self._conn.execute(
            "SELECT 1 FROM signal_history "
            "WHERE symbol = ? AND outcome = 'LOSS' AND resolved_at >= ? "
            "AND COALESCE(is_shadow, 0) = 0 LIMIT 1",
            (symbol, cutoff),
        ).fetchone()
        return row is not None

    def consecutive_losses(
        self,
        n: int = GLOBAL_LOSS_TRIGGER,
        setup_type: str | None = None,
    ) -> float:
        """
        Bobot loss beruntun (opsional per setup).
        LOSS = 1.0, PARTIAL = 0.25 (circuit), PROFIT memutus.

        NEUTRAL difilter di SQL (bukan di Python) supaya LIMIT hanya trade
        proven — kalau tidak, 15 TIME_STOP/arm_timeout menutupi 5 LOSS nyata
        dan circuit breaker diam.
        """
        if not self._conn:
            return 0.0
        # Invarian: bobot minimum per baris non-PROFIT = 0.25 (PARTIAL), jadi LIMIT 6n baris
        # menghasilkan ≥ 1.5n bila tidak ada PROFIT → keputusan trigger n tidak pernah berubah
        # karena LIMIT. Dipertahankan minimal 30 untuk trigger kecil. Lihat test invarian.
        limit = max(n * 6, 30)
        sql = (
            "SELECT outcome FROM signal_history "
            "WHERE outcome IN ('PROFIT','LOSS','PARTIAL') "
            "AND COALESCE(is_simulated, 0) = 0 "
            "AND COALESCE(is_shadow, 0) = 0 "
        )
        params: list[Any] = []
        if setup_type:
            sql += "AND setup_type = ? "
            params.append(setup_type)
        sql += "ORDER BY resolved_at DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        score = 0.0
        for r in rows:
            oc = r["outcome"]
            if oc == "LOSS":
                score += 1.0
            elif oc == "PARTIAL":
                score += 0.25
            else:
                break  # PROFIT memutus
        return score

    def load_oi_snapshots(
        self, max_age_sec: float,
    ) -> list[tuple[str, float, float, float]]:
        """(symbol, epoch_ts, oi, px) dari metric_oi dalam max_age_sec terakhir, urut waktu."""
        if not self._conn:
            return []
        cutoff = (now_utc() - timedelta(seconds=max_age_sec)).isoformat()
        out: list[tuple[str, float, float, float]] = []
        for r in self._conn.execute(
            "SELECT symbol, value, px, recorded_at FROM metric_oi "
            "WHERE recorded_at >= ? AND px IS NOT NULL AND is_simulated = 0 "
            "ORDER BY recorded_at",
            (cutoff,),
        ).fetchall():
            t = _parse_ts(r["recorded_at"])
            if t is not None:
                out.append((str(r["symbol"]), t.timestamp(), float(r["value"]), float(r["px"])))
        return out

    def get_oi_series(self, symbol: str, start_ms: int, end_ms: int) -> list[tuple[float, float, float]]:
        """(epoch_detik, oi, px) dari metric_oi dalam [start_ms, end_ms], urut waktu."""
        if not self._conn or not symbol or end_ms <= start_ms:
            return []
        lo = datetime.fromtimestamp(start_ms / 1000.0, tz=UTC) - timedelta(minutes=10)
        hi = datetime.fromtimestamp(end_ms / 1000.0, tz=UTC) + timedelta(minutes=10)
        rows = self._conn.execute(
            "SELECT value, px, recorded_at FROM metric_oi WHERE symbol = ? "
            "AND recorded_at >= ? AND recorded_at <= ? AND px IS NOT NULL AND is_simulated = 0 "
            "ORDER BY recorded_at",
            (symbol, lo.isoformat(), hi.isoformat()),
        ).fetchall()
        lo_s, hi_s = start_ms / 1000.0, end_ms / 1000.0
        out: list[tuple[float, float, float]] = []
        for r in rows:
            t = _parse_ts(r["recorded_at"])
            if t is None:
                continue
            ts = t.timestamp()
            if lo_s <= ts <= hi_s:
                out.append((ts, float(r["value"]), float(r["px"])))
        return out

    def prune_volume_snapshots(self, max_age_sec: float) -> None:
        """Buang metric_volume lebih tua dari max_age_sec (basis volume 24 jam + margin)."""
        if not self._conn:
            return
        cutoff = (now_utc() - timedelta(seconds=max_age_sec)).isoformat()
        self._conn.execute("DELETE FROM metric_volume WHERE recorded_at < ?", (cutoff,))
        self._conn.commit()

    def prune_oi_snapshots(self, max_age_sec: float) -> None:
        """Buang metric_oi lebih tua dari max_age_sec (hanya basis ΔOI yang berguna)."""
        if not self._conn:
            return
        cutoff = (now_utc() - timedelta(seconds=max_age_sec)).isoformat()
        self._conn.execute("DELETE FROM metric_oi WHERE recorded_at < ?", (cutoff,))
        self._conn.commit()

    def prune_ephemeral(self) -> None:
        """Hapus cache/log + time-series basi — cegah DB bloat di GH artifact."""
        if not self._conn:
            return
        now_s = now_utc().isoformat()
        cutoff_30d = (now_utc() - timedelta(days=30)).isoformat()
        cutoff_45d = (now_utc() - timedelta(days=45)).isoformat()
        cutoff_90d = (now_utc() - timedelta(days=90)).isoformat()
        cutoff_180d = (now_utc() - timedelta(days=180)).isoformat()
        try:
            self._conn.execute("DELETE FROM llm_cache WHERE expires_at < ?", (now_s,))
            self._conn.execute(
                "DELETE FROM data_source_health WHERE recorded_at < ?", (cutoff_30d,),
            )
            try:
                self._conn.execute(
                    "DELETE FROM metric_funding WHERE recorded_at < ?", (cutoff_45d,),
                )
            except Exception as e:
                logger.debug("prune funding: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM metric_atr WHERE recorded_at < ?", (cutoff_45d,),
                )
            except Exception as e:
                logger.debug("prune atr: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM signal_history "
                    "WHERE outcome IS NOT NULL AND resolved_at IS NOT NULL "
                    "AND resolved_at < ?",
                    (cutoff_180d,),
                )
            except Exception as e:
                logger.debug("prune signals: %s", type(e).__name__)
            # Shadow retention shorter — regime/gate logic berubah cepat
            try:
                self._conn.execute(
                    "DELETE FROM signal_history "
                    "WHERE COALESCE(is_shadow, 0) = 1 "
                    "AND resolved_at IS NOT NULL AND resolved_at < ?",
                    (cutoff_45d,),
                )
            except Exception as e:
                logger.debug("prune shadow: %s", type(e).__name__)
            try:
                self.prune_pending_delivery(max_age_hours=48.0, max_attempts=8)
            except Exception as e:
                logger.debug("prune pending: %s", type(e).__name__)
            try:
                self.prune_alert_dedup(days=14)
            except Exception as e:
                logger.debug("prune alert_dedup: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM news_volume_5m WHERE recorded_at < ?", (cutoff_90d,),
                )
            except Exception as e:
                logger.debug("prune news_volume: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM wallet_txlog WHERE recorded_at < ?", (cutoff_30d,),
                )
            except Exception as e:
                logger.debug("prune wallet_txlog: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM liquidation_log WHERE recorded_at < ?", (cutoff_30d,),
                )
            except Exception as e:
                logger.debug("prune liquidation_log: %s", type(e).__name__)
            try:
                self._conn.execute(
                    "DELETE FROM write_dead_letter "
                    "WHERE resolved_at IS NOT NULL AND resolved_at < ?",
                    (cutoff_30d,),
                )
                # open dead-letters older than 90d also drop (never resolved)
                self._conn.execute(
                    "DELETE FROM write_dead_letter WHERE created_at < ?",
                    (cutoff_90d,),
                )
            except Exception as e:
                logger.debug("prune dead_letter: %s", type(e).__name__)
            self._conn.commit()
        except Exception as e:
            logger.debug("prune_ephemeral: %s", type(e).__name__)

    def outcome_counts(
        self,
        *,
        setup_type: str | None = None,
        symbol: str | None = None,
        lookback_days: int = CAL_LOOKBACK_DAYS,
    ) -> tuple[int, int, int]:
        """
        (wins, partials, losses) sinyal LIVE yang resolved dalam lookback.
        NEUTRAL (bukan trade terbukti, §XVI.3) dan is_simulated=1 dikeluarkan.
        Rolling window (bukan lifetime) → outcome era logika lama ikut kedaluwarsa.
        """
        if not self._conn:
            return 0, 0, 0
        cutoff = (now_utc() - timedelta(days=lookback_days)).isoformat()
        sql = (
            "SELECT outcome, COUNT(*) AS n FROM signal_history "
            "WHERE outcome IN ('PROFIT','PARTIAL','LOSS') "
            "AND is_simulated = 0 AND COALESCE(is_shadow, 0) = 0 "
            "AND resolved_at >= ?"
        )
        params: list[Any] = [cutoff]
        if setup_type:
            sql += " AND setup_type = ?"
            params.append(setup_type)
        if symbol:
            sql += " AND symbol = ?"
            params.append(symbol)
        sql += " GROUP BY outcome"
        counts = {
            str(r["outcome"]): int(r["n"])
            for r in self._conn.execute(sql, params).fetchall()
        }
        return (
            counts.get("PROFIT", 0),
            counts.get("PARTIAL", 0),
            counts.get("LOSS", 0),
        )

    def setup_signals_paused(self, setup_type: str | None) -> bool:
        """True while a setup-specific circuit-breaker pause is active."""
        if not self._conn or not setup_type:
            return False
        until = self.get_runtime(f"setup_paused_until:{setup_type}")
        if not until:
            return False
        try:
            t = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            return now_utc() < t
        except (ValueError, TypeError):
            return False

    def signals_paused(self) -> bool:
        until = self.get_runtime("signals_paused_until")
        if not until:
            return False
        try:
            t = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            return now_utc() < t
        except (ValueError, TypeError):
            return False

    def kill_switch_active(self) -> bool:
        """STOP total: env CRYPTONE_KILL_SWITCH atau runtime kill_switch=1."""
        env = (os.environ.get("CRYPTONE_KILL_SWITCH") or "").strip().lower()
        if env in ("1", "true", "yes", "on"):
            return True
        return (self.get_runtime("kill_switch") or "").strip() == "1"

    def get_setup_enabled(self) -> dict[str, bool]:
        raw = self.get_runtime("setup_enabled_json")
        default = {
            "FUNDING_SQUEEZE": True,
            "CASCADE_SCALP": True,
            "COMPRESSION": True,
            "TREND_CONTINUATION": True,
        }
        if not raw:
            return default
        try:
            data = json.loads(raw)
            return {**default, **{k: bool(v) for k, v in data.items()}}
        except (json.JSONDecodeError, TypeError):
            return default

    def mark_signal_expired(self, signal_id: str, outcome: str = "NEUTRAL") -> None:
        """Reserved — production path pakai resolve_signal/monitor. Keep for ops scripts."""
        if not self._conn:
            return
        ts = now_utc().isoformat()
        self._conn.execute(
            "UPDATE signal_history SET outcome = ?, resolved_at = ? "
            "WHERE signal_id = ? AND outcome IS NULL",
            (outcome, ts, signal_id),
        )
        self._conn.execute(
            "DELETE FROM active_signals WHERE signal_id = ?", (signal_id,)
        )
        self._conn.commit()

    def touch_signal_check(self, signal_id: str, *, tp1_hit: bool | None = None) -> None:
        """Update last_checked_at (+ optional tp1_hit) tanpa resolve."""
        if not self._conn:
            return
        ts = now_utc().isoformat()
        if tp1_hit is True:
            # Hanya set jika belum tp1 — rowcount 0 = claim gagal (dup process)
            self._conn.execute(
                "UPDATE signal_history SET last_checked_at = ?, tp1_hit = 1, "
                "tp1_hit_at = COALESCE(tp1_hit_at, ?) "
                "WHERE signal_id = ? AND outcome IS NULL "
                "AND COALESCE(tp1_hit, 0) = 0",
                (ts, ts, signal_id),
            )
        else:
            self._conn.execute(
                "UPDATE signal_history SET last_checked_at = ? "
                "WHERE signal_id = ? AND outcome IS NULL",
                (ts, signal_id),
            )
        self._conn.commit()

    def arm_signal(self, signal_id: str) -> None:
        """Mark a pending signal ARMED after its entry zone has been reached."""
        if not self._conn:
            return
        ts = now_utc().isoformat()
        self._conn.execute(
            "UPDATE signal_history SET state = 'ARMED', last_checked_at = ?, "
            "armed_at = COALESCE(armed_at, ?) "
            "WHERE signal_id = ? AND outcome IS NULL",
            (ts, ts, signal_id),
        )
        self._conn.commit()

    def move_stop_to_breakeven(self, signal_id: str) -> float | None:
        """
        Move an active signal's stop to its entry-zone midpoint after TP1.
        The stop only moves in the protective direction:
        LONG uses max(old_stop, entry_mid), SHORT uses min(old_stop, entry_mid).
        """
        if not self._conn:
            return None
        row = self._conn.execute(
            "SELECT direction, entry_zone_low, entry_zone_high, stop_loss "
            "FROM signal_history WHERE signal_id = ? AND outcome IS NULL",
            (signal_id,),
        ).fetchone()
        if row is None:
            return None
        entry_mid = (
            float(row["entry_zone_low"]) + float(row["entry_zone_high"])
        ) / 2.0
        old_stop = float(row["stop_loss"])
        direction = str(row["direction"]).upper()
        if direction == "LONG":
            new_stop = max(old_stop, entry_mid)
        elif direction == "SHORT":
            new_stop = min(old_stop, entry_mid)
        else:
            new_stop = entry_mid
        self._conn.execute(
            "UPDATE signal_history SET stop_loss = ? "
            "WHERE signal_id = ? AND outcome IS NULL",
            (new_stop, signal_id),
        )
        self._conn.commit()
        return new_stop


    def claim_alert(self, dedup_key: str, *, signal_id: str = "", reason: str = "") -> bool:
        """
        Atomic claim untuk Telegram lifecycle alert.
        True = pertama kali (boleh kirim). False = sudah pernah (skip).
        Aman multi-process bila semua runner share DB yang sama.
        """
        if not self._conn or not dedup_key:
            return True  # fail-open: jangan blok alert kalau DB down
        try:
            ts = now_utc().isoformat()
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO alert_dedup "
                "(dedup_key, signal_id, reason, created_at) VALUES (?,?,?,?)",
                (dedup_key[:160], (signal_id or "")[:80], (reason or "")[:60], ts),
            )
            self._conn.commit()
            return cur.rowcount > 0
        except Exception as e:
            logger.debug("claim_alert fail-open: %s", type(e).__name__)
            return True

    def prune_alert_dedup(self, days: int = 14) -> None:
        if not self._conn:
            return
        try:
            cutoff = (now_utc() - timedelta(days=days)).isoformat()
            self._conn.execute(
                "DELETE FROM alert_dedup WHERE created_at < ?", (cutoff,),
            )
            self._conn.commit()
        except Exception:
            pass

    def resolve_signal(
        self,
        signal_id: str,
        outcome: str,
        *,
        realized_rr: float | None = None,
        tp1_hit: bool | None = None,
        reason: str | None = None,
        update_performance: bool = True,
    ) -> bool:
        """
        Tutup sinyal: outcome + realized_rr + resolve_reason, hapus active_signals,
        update symbol_performance + setup_performance (§XVI.6).
        Shadow rows (is_shadow=1) tidak update performance / pause.
        Atomik: bila update statistik gagal, seluruh perubahan di-rollback — sinyal tetap
        terbuka (outcome NULL, active_signals utuh) dan akan dicoba lagi, tidak setengah tertutup.
        """
        if not self._conn:
            return False
        try:
            return self._resolve_signal_tx(
                signal_id, outcome, realized_rr=realized_rr, tp1_hit=tp1_hit,
                reason=reason, update_performance=update_performance,
            )
        except Exception:
            self._conn.rollback()
            raise

    def _resolve_signal_tx(
        self,
        signal_id: str,
        outcome: str,
        *,
        realized_rr: float | None = None,
        tp1_hit: bool | None = None,
        reason: str | None = None,
        update_performance: bool = True,
    ) -> bool:
        if not self._conn:
            return False
        if outcome not in SIGNAL_OUTCOMES:
            logger.warning(
                "resolve_signal · invalid outcome %r for %s", outcome, signal_id,
            )
            return False
        ts = now_utc().isoformat()
        row = self._conn.execute(
            "SELECT symbol, setup_type, outcome, is_simulated, "
            "COALESCE(is_shadow, 0) AS is_shadow FROM signal_history "
            "WHERE signal_id = ?",
            (signal_id,),
        ).fetchone()
        if row is None:
            return False
        if row["outcome"] is not None:
            # already resolved
            self._conn.execute(
                "DELETE FROM active_signals WHERE signal_id = ?", (signal_id,)
            )
            self._conn.commit()
            return False
        if tp1_hit is True:
            cur = self._conn.execute(
                "UPDATE signal_history SET outcome = ?, resolved_at = ?, "
                "realized_rr = ?, tp1_hit = 1, "
                "tp1_hit_at = COALESCE(tp1_hit_at, ?), last_checked_at = ?, "
                "resolve_reason = COALESCE(?, resolve_reason) "
                "WHERE signal_id = ? AND outcome IS NULL",
                (outcome, ts, realized_rr, ts, ts, reason, signal_id),
            )
        else:
            cur = self._conn.execute(
                "UPDATE signal_history SET outcome = ?, resolved_at = ?, "
                "realized_rr = ?, last_checked_at = ?, "
                "resolve_reason = COALESCE(?, resolve_reason) "
                "WHERE signal_id = ? AND outcome IS NULL",
                (outcome, ts, realized_rr, ts, reason, signal_id),
            )
        if (cur.rowcount or 0) == 0:
            # Race: caller lain sudah resolve — jangan double-count stats
            self._conn.execute(
                "DELETE FROM active_signals WHERE signal_id = ?", (signal_id,)
            )
            self._conn.commit()
            logger.debug("resolve_signal race · %s already resolved", signal_id)
            return False  # race: baris sudah ditutup proses lain
        self._conn.execute(
            "DELETE FROM active_signals WHERE signal_id = ?", (signal_id,)
        )
        # Stats: skip simulated + shadow (counterfactual tidak racuni trust)
        if not row["is_simulated"] and not int(row["is_shadow"] or 0) and update_performance:
            self._apply_performance_update(
                symbol=str(row["symbol"]),
                setup_type=str(row["setup_type"] or "UNKNOWN"),
                outcome=outcome,
                realized_rr=realized_rr,
                ts=ts,
            )
            # Circuit breaker dua level:
            # 1) 3 LOSS beruntun pada setup yang sama → pause setup 2 jam
            # 2) 5 LOSS beruntun lintas setup → pause semua setup 6 jam
            if outcome == "LOSS":
                setup_type = str(row["setup_type"] or "UNKNOWN")
                setup_losses = self.consecutive_losses(
                    SETUP_LOSS_TRIGGER,
                    setup_type=setup_type,
                )
                if setup_losses >= SETUP_LOSS_TRIGGER:
                    until = (
                        now_utc() + timedelta(hours=SETUP_LOSS_PAUSE_H)
                    ).isoformat()
                    self.set_runtime(
                        f"setup_paused_until:{setup_type}", until,
                    )
                    logger.warning(
                        "⏸ setup-loss pause · %s · %d LOSS · %dh until %s",
                        setup_type, setup_losses, SETUP_LOSS_PAUSE_H, until[:19],
                    )
                global_losses = self.consecutive_losses(GLOBAL_LOSS_TRIGGER)
                if global_losses >= GLOBAL_LOSS_TRIGGER:
                    until = (
                        now_utc() + timedelta(hours=GLOBAL_LOSS_PAUSE_H)
                    ).isoformat()
                    self.set_runtime("signals_paused_until", until)
                    logger.warning(
                        "⏸ global-loss pause · %d LOSS · %dh until %s",
                        global_losses, GLOBAL_LOSS_PAUSE_H, until[:19],
                    )
        self._conn.commit()
        return True

    def _apply_performance_update(
        self,
        symbol: str,
        setup_type: str,
        outcome: str,
        realized_rr: float | None,
        ts: str,
    ) -> None:
        """Increment symbol_performance + setup_performance (§XVI.6 / §IV.6)."""
        assert self._conn is not None
        # symbol
        self._conn.execute(
            "INSERT INTO symbol_performance "
            "(symbol, total_signals, wins, losses, partials, neutrals, avg_rr, "
            "trust_score, last_updated) "
            "VALUES (?, 0, 0, 0, 0, 0, 0, 0.5, ?) "
            "ON CONFLICT(symbol) DO NOTHING",
            (symbol, ts),
        )
        # setup
        self._conn.execute(
            "INSERT INTO setup_performance "
            "(setup_type, total_signals, wins, losses, partials, avg_rr, "
            "avg_hold_hours, last_updated) "
            "VALUES (?, 0, 0, 0, 0, 0, 0, ?) "
            "ON CONFLICT(setup_type) DO NOTHING",
            (setup_type, ts),
        )
        win = 1 if outcome == "PROFIT" else 0
        loss = 1 if outcome == "LOSS" else 0
        partial = 1 if outcome == "PARTIAL" else 0
        neutral = 1 if outcome == "NEUTRAL" else 0
        rr = float(realized_rr) if realized_rr is not None else 0.0
        # NEUTRAL bukan trade terbukti (§XVI.3): counter OK, avg_rr jangan ditarik ke 0.
        proven = outcome in ("PROFIT", "LOSS", "PARTIAL")

        if proven:
            self._conn.execute(
                """
                UPDATE symbol_performance SET
                    total_signals = total_signals + 1,
                    wins = wins + ?,
                    losses = losses + ?,
                    partials = partials + ?,
                    neutrals = neutrals + ?,
                    avg_rr = CASE
                        WHEN (wins + losses + partials) = 0 THEN ?
                        ELSE (avg_rr * (wins + losses + partials) + ?)
                             / (wins + losses + partials + 1)
                    END,
                    last_updated = ?
                WHERE symbol = ?
                """,
                (win, loss, partial, neutral, rr, rr, ts, symbol),
            )
        else:
            self._conn.execute(
                """
                UPDATE symbol_performance SET
                    total_signals = total_signals + 1,
                    neutrals = neutrals + 1,
                    last_updated = ?
                WHERE symbol = ?
                """,
                (ts, symbol),
            )
        # trust_score dihitung SATU tempat di sini dari counter pasca-increment.
        # Belum ada trade resolved (baru NEUTRAL) → tetap default 0.5 dari INSERT.
        sp = self._conn.execute(
            "SELECT wins, losses, partials FROM symbol_performance WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if sp:
            # Denominator = hanya trade yang benar-benar resolved win/loss.
            # NEUTRAL dikeluarkan sesuai §XVI.3.
            resolved = sp["wins"] + sp["losses"] + sp["partials"]
            if resolved > 0:
                tw = sp["wins"] + PARTIAL_WEIGHT * sp["partials"]
                trust = clamp(tw / resolved, 0.0, 1.0)
                self._conn.execute(
                    "UPDATE symbol_performance SET trust_score = ? WHERE symbol = ?",
                    (trust, symbol),
                )

        # setup_performance: hanya trade yang benar-benar resolusi arah.
        # NEUTRAL (SL/TP tidak tersentuh) bukan trade terbukti (§XVI.6),
        # jadi tidak boleh ikut menghitung total_signals di sini — kalau
        # ikut, setup legit dengan banyak NEUTRAL bisa ke-pause salah.
        if outcome != "NEUTRAL":
            self._conn.execute(
                """
                UPDATE setup_performance SET
                    total_signals = total_signals + 1,
                    wins = wins + ?,
                    losses = losses + ?,
                    partials = partials + ?,
                    avg_rr = CASE
                        WHEN total_signals = 0 THEN ?
                        ELSE (COALESCE(avg_rr, 0) * total_signals + ?) / (total_signals + 1)
                    END,
                    last_updated = ?
                WHERE setup_type = ?
                """,
                (win, loss, partial, rr, rr, ts, setup_type),
            )
            # Auto-pause setup if enough sample + low win rate (§IV.6)
            st = self._conn.execute(
                "SELECT total_signals, wins, partials FROM setup_performance "
                "WHERE setup_type = ?",
                (setup_type,),
            ).fetchone()
            if st and st["total_signals"] >= 100:
                wr = (st["wins"] + PARTIAL_WEIGHT * st["partials"]) / st["total_signals"]
                if wr < 0.40:
                    enabled = self.get_setup_enabled()
                    if enabled.get(setup_type, True):
                        enabled[setup_type] = False
                        self.set_runtime("setup_enabled_json", json.dumps(enabled))
                        logger.warning(
                            "⏸ setup auto-pause · %s · wr=%.2f · n=%d",
                            setup_type, wr, st["total_signals"],
                        )

    def extend_signal_validity(self, extra_hours: float = 6.0) -> int:
        """
        Black swan §VII.3 / §XVI.6 — extend valid_until + expires_at semua aktif.
        Return jumlah sinyal yang di-extend.
        """
        if not self._conn:
            return 0
        rows = self._conn.execute(
            "SELECT a.signal_id, a.expires_at, s.valid_until "
            "FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE s.outcome IS NULL"
        ).fetchall()
        n = 0
        delta = timedelta(hours=extra_hours)
        for r in rows:
            for col, table, key in (
                (r["expires_at"], "active_signals", "expires_at"),
                (r["valid_until"], "signal_history", "valid_until"),
            ):
                exp = None
                try:
                    if col:
                        exp = datetime.fromisoformat(str(col).replace("Z", "+00:00"))
                        if exp.tzinfo is None:
                            exp = exp.replace(tzinfo=UTC)
                except (ValueError, TypeError):
                    exp = now_utc()
                if exp is None:
                    exp = now_utc()
                new_exp = (exp + delta).isoformat()
                if table == "active_signals":
                    self._conn.execute(
                        "UPDATE active_signals SET expires_at = ? WHERE signal_id = ?",
                        (new_exp, r["signal_id"]),
                    )
                else:
                    self._conn.execute(
                        "UPDATE signal_history SET valid_until = ? "
                        "WHERE signal_id = ? AND outcome IS NULL",
                        (new_exp, r["signal_id"]),
                    )
            n += 1
        if n:
            self._conn.commit()
            logger.info("⏳ black swan · extend +%.0fh · %d active signals", extra_hours, n)
        return n

    def checkpoint_wal(self) -> None:
        if self._conn:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def get_active_signals(self) -> list[dict]:
        if not self._conn:
            return []
        rows = self._conn.execute(
            "SELECT a.signal_id, a.expires_at, s.* "
            "FROM active_signals a "
            "JOIN signal_history s ON s.signal_id = a.signal_id "
            "WHERE s.outcome IS NULL"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_last_anchor(self) -> str | None:
        # Placeholder: simpan di runtime_settings key=last_anchor
        if not self._conn:
            return None
        row = self._conn.execute(
            "SELECT value FROM runtime_settings WHERE key = ?", ("last_anchor",)
        ).fetchone()
        return row["value"] if row else None

    def close(self) -> None:
        if self._conn:
            self.checkpoint_wal()
            self._conn.close()
            self._conn = None


# =============================================================================
# §5  DATA SOURCES
# =============================================================================
# 14 source, zero-fee. Lihat Bagian V.
# Rule: WS = event-based, REST = state-based.
# Critical: hyperliquid_rest, binance_liq_ws, etherscan (§V.6).

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
BINANCE_FAPI = "https://fapi.binance.com"
BYBIT_API = "https://api.bybit.com"

# Retry policy §XVIII.3 (Kategori A)
RETRY_POLICY = {
    "max_attempts": 3,
    "base_delay_s": 1.0,
    "factor": 2.0,
    "jitter": 0.25,
}

HTTP429_ESCALATE_AFTER = 5            # 429 berturut-turut → cooldown diperpanjang
HTTP429_ESCALATE_COOLDOWN_SEC = 300.0
_circuit_429: dict[str, int] = defaultdict(int)  # 429 berturut-turut per source (reset saat sukses)

# Circuit breaker state per source name
_circuit: dict[str, dict[str, Any]] = defaultdict(
    lambda: {"failures": 0, "open_until": 0.0}
)
CIRCUIT_THRESHOLD = 5          # Kategori A
CIRCUIT_OPEN_SEC = 300.0       # default D = 5 menit


@dataclass
class AssetCtx:
    """Satu baris dari metaAndAssetCtxs (universe + ctx sejajar index)."""
    symbol: str
    funding: float
    open_interest: float
    mark_px: float
    mid_px: float
    day_ntl_vlm: float          # notional volume 24h USD
    prev_day_px: float
    oracle_px: float = 0.0


@dataclass
class Candle:
    symbol: str
    timeframe: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    bar_time: datetime          # UTC



def circuit_hydrate(memory: "MemoryEngine | None") -> None:
    """Load ALL persisted circuit windows (not only sources already touched).

    defaultdict iter would miss sources banned in a prior run but not yet
    accessed this process — scan runtime_settings keys instead.
    """
    if memory is None or getattr(memory, "_conn", None) is None:
        return
    try:
        rows = memory._conn.execute(
            "SELECT key, value FROM runtime_settings "
            "WHERE key LIKE 'circuit_open_until_epoch:%'"
        ).fetchall()
    except Exception:
        return
    hydrated: list[str] = []
    for r in rows:
        key = str(r["key"] or "")
        raw = str(r["value"] or "").strip()
        source = key.split(":", 1)[1] if ":" in key else ""
        if not source:
            continue
        try:
            until_epoch = float(raw) if raw else 0.0
        except (TypeError, ValueError):
            continue
        remain = until_epoch - time.time()
        st = _circuit[source]
        if remain > 1.0:
            st["open_until"] = time.monotonic() + remain
            st["failures"] = max(int(st.get("failures") or 0), CIRCUIT_THRESHOLD)
            hydrated.append(f"{source} {remain/3600:.1f}h")
        else:
            try:
                memory.set_runtime(key, "")
            except Exception:
                pass


def set_circuit_memory(memory: "MemoryEngine | None") -> None:
    """Inject memory for circuit persist — jangan set private attr dari app."""
    global _CIRCUIT_MEMORY
    _CIRCUIT_MEMORY = memory


def _circuit_persist_open(source: str, memory: "MemoryEngine | None" = None) -> None:
    """Persist open_until as wall-clock epoch so restart respects ban window."""
    st = _circuit.get(source)
    if not st:
        return
    until_m = float(st.get("open_until") or 0.0)
    if until_m <= time.monotonic():
        return
    remain = until_m - time.monotonic()
    epoch = time.time() + remain
    # memory optional — best-effort via module hook
    mem = memory
    if mem is None:
        mem = globals().get("_CIRCUIT_MEMORY")
    if mem is None or not hasattr(mem, "set_runtime"):
        _circuit_warn_no_persist(source)
        return
    try:
        mem.set_runtime(f"circuit_open_until_epoch:{source}", f"{epoch:.3f}")
    except Exception as e:
        logger.warning("circuit persist gagal · %s · %s", source, type(e).__name__)


_CIRCUIT_NOPERSIST_WARNED = False


def _circuit_warn_no_persist(source: str) -> None:
    """Peringatan sekali: circuit terbuka tapi tidak ada memory untuk persist (ban hilang saat restart)."""
    global _CIRCUIT_NOPERSIST_WARNED
    if not _CIRCUIT_NOPERSIST_WARNED:
        _CIRCUIT_NOPERSIST_WARNED = True
        logger.warning(
            "circuit open tanpa memory · %s · set_circuit_memory() belum dipanggil; ban tidak tersimpan",
            source,
        )

def _circuit_allow(source: str) -> bool:
    st = _circuit[source]
    if st["open_until"] and time.monotonic() < st["open_until"]:
        return False
    if st["open_until"] and time.monotonic() >= st["open_until"]:
        st["failures"] = 0
        st["open_until"] = 0.0
    return True


def _circuit_success(source: str) -> None:
    _circuit_429.pop(source, None)
    st = _circuit[source]
    was_open = float(st.get("open_until") or 0.0) > 0.0
    st["failures"] = 0
    st["open_until"] = 0.0
    # Clear persisted epoch so restart does not re-hydrate a healed circuit
    if was_open:
        mem = globals().get("_CIRCUIT_MEMORY")
        if mem is not None and hasattr(mem, "set_runtime"):
            try:
                mem.set_runtime(f"circuit_open_until_epoch:{source}", "")
            except Exception:
                pass


def _circuit_cooldown(source: str, seconds: float) -> None:
    """
    Cooldown pendek eksplisit untuk soft rate-limit (429 / "Max rate").
    Bukan kegagalan sumber → tidak menambah `failures`; tidak pernah
    memperpendek cooldown yang sudah lebih panjang.
    Persist wall-clock kalau ≥300s (survive restart).
    """
    st = _circuit[source]
    st["open_until"] = max(float(st.get("open_until") or 0.0), time.monotonic() + seconds)
    if seconds >= 300.0:
        _circuit_persist_open(source)


def _circuit_failure(source: str) -> None:
    st = _circuit[source]
    was_open = bool(st.get("open_until") and time.monotonic() < st["open_until"])
    st["failures"] += 1
    if st["failures"] >= CIRCUIT_THRESHOLD:
        st["open_until"] = time.monotonic() + CIRCUIT_OPEN_SEC
        if not was_open:
            logger.warning(
                "⚡ circuit OPEN · %s · %ss",
                source, int(CIRCUIT_OPEN_SEC),
            )
            _circuit_persist_open(source)


def _http_post_json(url: str, payload: dict, timeout: float = 15.0) -> Any:
    """Sync POST JSON. Dipanggil via to_thread."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "cryptone-v45"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_get_json(url: str, timeout: float = 15.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "cryptone-v45"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


async def http_post_json(url: str, payload: dict, timeout: float = 15.0) -> Any:
    return await asyncio.to_thread(_http_post_json, url, payload, timeout)


async def http_get_json(url: str, timeout: float = 15.0) -> Any:
    return await asyncio.to_thread(_http_get_json, url, timeout)


async def with_retry(
    source: str,
    coro_factory: Callable[[], Any],
    memory: "MemoryEngine | None" = None,
) -> Any:
    """
    Retry + circuit breaker + health log (§XVIII.3, §V.6).
    coro_factory: zero-arg async callable (supaya tiap attempt fresh).
    """
    if not _circuit_allow(source):
        raise DataUnavailable(f"circuit open: {source}")

    last_err: Exception | None = None
    attempts = RETRY_POLICY["max_attempts"]
    base = RETRY_POLICY["base_delay_s"]
    factor = RETRY_POLICY["factor"]
    jitter = RETRY_POLICY["jitter"]

    for attempt in range(attempts):
        t0 = time.monotonic()
        try:
            result = await coro_factory()
            latency = (time.monotonic() - t0) * 1000
            _circuit_success(source)
            if memory is not None:
                await memory.enqueue_write("data_source_health", {
                    "source_name": source,
                    "success": True,
                    "latency_ms": latency,
                    "error_type": None,
                    "recorded_at": now_utc().isoformat(),
                })
            return result
        except urllib.error.HTTPError as e:
            last_err = e
            latency = (time.monotonic() - t0) * 1000
            code = int(getattr(e, "code", 0) or 0)
            # 429 = rate limit → cooldown + retry
            # 4xx lain (401/403/404) = auth/ban/delisted → no retry, no circuit hit
            if code == 429:
                # Rate limit ≠ down — cooldown ≥60s, JANGAN retry cepat
                if memory is not None:
                    await memory.enqueue_write("data_source_health", {
                        "source_name": source,
                        "success": False,
                        "latency_ms": latency,
                        "error_type": "HTTP429",
                        "recorded_at": now_utc().isoformat(),
                    })
                retry_after = 60.0
                try:
                    retry_after = max(
                        60.0, float(e.headers.get("Retry-After", 60) or 60),
                    )
                except Exception:
                    pass
                _circuit_429[source] += 1
                if _circuit_429[source] >= HTTP429_ESCALATE_AFTER:
                    if _circuit_429[source] == HTTP429_ESCALATE_AFTER:
                        logger.warning(
                            "⚡ rate-limit eskalasi · %s · %d× 429 berturut · cooldown %ds",
                            source, _circuit_429[source], int(HTTP429_ESCALATE_COOLDOWN_SEC),
                        )
                    retry_after = max(retry_after, HTTP429_ESCALATE_COOLDOWN_SEC)
                _circuit_cooldown(source, retry_after)
                raise DataUnavailable(f"{source}: rate limited (429)")
            if memory is not None:
                await memory.enqueue_write("data_source_health", {
                    "source_name": source,
                    "success": False,
                    "latency_ms": latency,
                    "error_type": f"HTTP{code}",
                    "recorded_at": now_utc().isoformat(),
                })
            # 401/403/404/451 = auth/geo/ban — cooldown 2h, no retry
            if code in (401, 403, 404, 451):
                ban_sec = 7200.0
                already = (
                    _circuit[source].get("open_until")
                    and time.monotonic() < _circuit[source]["open_until"]
                )
                _circuit_cooldown(source, ban_sec)
                if not already:
                    logger.warning(
                        "▸ %s HTTP %d · ban-cooldown %dh · no-retry "
                        "(auth/geo-block/delisted) · HL-only mode",
                        source, code, int(ban_sec // 3600),
                    )
                break
            # 5xx / other → circuit failure + retry
            _circuit_failure(source)
            if attempt + 1 >= attempts:
                break
            delay = base * (factor ** attempt)
            delay *= 1.0 + random.uniform(-jitter, jitter)
            await asyncio.sleep(max(0.1, delay))
        except (urllib.error.URLError, TimeoutError,
                ConnectionError, json.JSONDecodeError, OSError) as e:
            last_err = e
            latency = (time.monotonic() - t0) * 1000
            _circuit_failure(source)
            if memory is not None:
                await memory.enqueue_write("data_source_health", {
                    "source_name": source,
                    "success": False,
                    "latency_ms": latency,
                    "error_type": type(e).__name__,
                    "recorded_at": now_utc().isoformat(),
                })
            if attempt + 1 >= attempts:
                break
            delay = base * (factor ** attempt)
            delay *= 1.0 + random.uniform(-jitter, jitter)
            await asyncio.sleep(max(0.1, delay))
        except DataUnavailable as e:
            # Sinyal "data tidak tersedia" dari pemanggil → tetap dihitung sebagai kegagalan source.
            last_err = e
            _circuit_failure(source)
            break
        except (KeyError, IndexError, TypeError, ValueError) as e:
            # Respons source tidak bisa di-parse (data rusak, field hilang, float(None), dll.) →
            # kegagalan source, tanpa retry. TypeError sengaja di sini: dari data eksternal, bukan bug.
            last_err = e
            _circuit_failure(source)
            break
        except Exception:
            # Bug kode (AttributeError, NameError, RuntimeError, …): JANGAN dihitung sebagai
            # kegagalan source (dulu bisa membuka circuit karena bug, bukan karena jaringan).
            logger.exception("with_retry %s · unexpected error · tidak dihitung sebagai kegagalan source", source)
            raise

    raise DataUnavailable(f"{source} failed after retries: {last_err}")


# ----- Hyperliquid REST (critical, L0/L1/L4) -----


_HL_CALL_LOCK = asyncio.Lock()
_HL_CALL_TS: deque[float] = deque(maxlen=200)
_HL_MAX_PER_MIN = _env_int("CRYPTONE_HL_RATE", 60, 1, 600)


async def _hl_rate_gate() -> None:
    """Self-imposed HL REST limit — GH shared IP sering 429."""
    async with _HL_CALL_LOCK:
        now = time.monotonic()
        while _HL_CALL_TS and now - _HL_CALL_TS[0] > 60.0:
            _HL_CALL_TS.popleft()
        if len(_HL_CALL_TS) >= _HL_MAX_PER_MIN:
            wait = 60.0 - (now - _HL_CALL_TS[0]) + 0.05
            if wait > 0:
                await asyncio.sleep(wait)
            now = time.monotonic()
            while _HL_CALL_TS and now - _HL_CALL_TS[0] > 60.0:
                _HL_CALL_TS.popleft()
        _HL_CALL_TS.append(time.monotonic())


async def hl_meta_and_asset_ctxs(
    memory: "MemoryEngine | None" = None,
) -> list[AssetCtx]:
    """
    Fetch universe + funding/OI/mark/volume semua symbol.
    Response: [ {universe: [...]}, [ctx, ctx, ...] ] — index sejajar.
    """
    async def _call():
        await _hl_rate_gate()
        return await http_post_json(HL_INFO_URL, {"type": "metaAndAssetCtxs"})

    raw = await with_retry("hyperliquid_rest", _call, memory)
    if not isinstance(raw, list) or len(raw) < 2:
        raise DataUnavailable("hyperliquid_rest: unexpected metaAndAssetCtxs shape")

    meta, ctxs = raw[0], raw[1]
    universe = meta.get("universe") or []
    global _HL_UNIVERSE_CANON
    _names = {
        str(u.get("name")).upper(): str(u.get("name"))
        for u in universe if isinstance(u, dict) and u.get("name")
    }
    if _names:
        _HL_UNIVERSE_CANON = _names
    out: list[AssetCtx] = []
    for i, u in enumerate(universe):
        if i >= len(ctxs):
            break
        name = u.get("name")
        if not name or u.get("isDelisted"):
            continue
        c = ctxs[i] or {}
        try:
            out.append(AssetCtx(
                symbol=str(name),
                funding=float(c.get("funding") or 0),
                open_interest=float(c.get("openInterest") or 0),
                mark_px=float(c.get("markPx") or 0),
                mid_px=float(c.get("midPx") or c.get("markPx") or 0),
                day_ntl_vlm=float(c.get("dayNtlVlm") or 0),
                prev_day_px=float(c.get("prevDayPx") or 0),
                oracle_px=float(c.get("oraclePx") or 0),
            ))
        except (TypeError, ValueError):
            continue
    return out


async def hl_all_mids(memory: "MemoryEngine | None" = None) -> dict[str, float]:
    async def _call():
        await _hl_rate_gate()
        return await http_post_json(HL_INFO_URL, {"type": "allMids"})

    raw = await with_retry("hyperliquid_rest", _call, memory)
    if not isinstance(raw, dict):
        raise DataUnavailable("hyperliquid_rest: allMids not dict")
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return out


HL_CANDLE_MAX_PER_CALL = 5000   # batas API candleSnapshot
HL_CANDLE_MAX_PAGES = 20        # pengaman: ≤100k candle per pemanggilan


# ----- HIP-3: saham & komoditas (perp builder dex Hyperliquid) -----
# Dipisah dari universe inti (metric_funding / _HL_UNIVERSE_CANON) supaya median, persentil,
# dan ambang "ramai" crypto tidak ikut berubah. Cache in-memory, di-refresh dari run_universe_scan.
# Nama dex dan bentuk respons HARUS diverifikasi live (perpDexs, metaAndAssetCtxs dengan dex).
HIP3_DEXES: tuple[str, ...] = ("xyz",)
HIP3_CTX_TTL_SEC = 300.0
HIP3_ROWS_MAX = 12                       # batas baris cache yang dipakai UI
_HIP3_CTX: dict[str, dict] = {}          # key ("xyz_XAU") -> baris ctx
_HIP3_CTX_TS: float = 0.0


def hip3_key(coin: str) -> str:
    """'xyz:XAU' -> 'xyz_XAU'. Tanpa ':' supaya aman di callback_data Telegram."""
    return str(coin or "").strip().replace(":", "_")


def hip3_coin(key: str) -> str | None:
    """Nama coin untuk candleSnapshot ('xyz:XAU'). None bila key bukan aset HIP-3 yang dikenal."""
    row = _HIP3_CTX.get(str(key or ""))
    return row["coin"] if row else None


def hip3_canon_key(raw: str) -> str | None:
    """Key HIP-3 dari input bebas (case-insensitive). None bila bukan aset HIP-3."""
    want = str(raw or "").strip().lower()
    if not want:
        return None
    for k in _HIP3_CTX:
        if k.lower() == want:
            return k
    return None


def hip3_base(symbol: str) -> str:
    """Ticker tampilan: 'xyz_XAU' -> 'XAU'. Simbol lain dikembalikan apa adanya."""
    row = _HIP3_CTX.get(str(symbol or ""))
    return row["base"] if row else str(symbol or "")


_CORE_FUNDING_SYM_RE = re.compile(r"^[A-Za-z0-9]{1,15}$")


def latest_funding_rows_6h(memory, hours: float = 6.0) -> list:
    """Funding terbaru per simbol inti dalam `hours` jam. Satu sumber untuk TIME_STOP & regime.
    Cutoff memakai isoformat (pemisah 'T') sama dengan penyimpanan; datetime('now') tidak dipakai
    karena perbandingan teks 'T' vs spasi membuat jendela melebar sampai seluruh hari."""
    conn = getattr(memory, "_conn", None)
    if not conn:
        return []
    cutoff = (now_utc() - timedelta(hours=hours)).isoformat()
    try:
        rows = conn.execute(
            """
            SELECT f.symbol, f.rate, f.recorded_at
            FROM metric_funding f
            INNER JOIN (
                SELECT symbol, MAX(recorded_at) AS m
                FROM metric_funding
                WHERE recorded_at >= ?
                GROUP BY symbol
            ) g ON f.symbol = g.symbol AND f.recorded_at = g.m
            """,
            (cutoff,),
        ).fetchall()
    except Exception:  # noqa: BLE001 — funding opsional; gagal baca = data kosong
        return []
    out = []
    for r in rows:
        try:
            sym = canon_hl_symbol(str(r["symbol"]))
        except Exception:  # noqa: BLE001
            continue
        if _CORE_FUNDING_SYM_RE.match(sym):
            out.append(r)
    return out


def hip3_rows(limit: int = HIP3_ROWS_MAX) -> list[dict]:
    """Baris HIP-3 terurut volume 24 jam (terbesar dulu)."""
    rows = sorted(_HIP3_CTX.values(), key=lambda r: (-float(r.get("vlm") or 0.0), r["base"]))
    return rows[:max(0, limit)]


def parse_hip3_meta(dex: str, raw) -> list[dict]:
    """Parse respons metaAndAssetCtxs(dex): [ {universe:[...]}, [ctx,...] ] → baris ctx.

    Fungsi murni (tanpa I/O). Baris tanpa harga atau bertanda delisted dibuang.
    Open interest dikonversi dari unit base ke USD memakai mark price.
    """
    if not isinstance(raw, list) or len(raw) < 2 or not isinstance(raw[0], dict):
        return []
    universe = raw[0].get("universe") or []
    ctxs = raw[1] if isinstance(raw[1], list) else []
    out: list[dict] = []
    for u, c in zip(universe, ctxs):
        if not isinstance(u, dict) or not isinstance(c, dict) or u.get("isDelisted"):
            continue
        name = str(u.get("name") or "").strip()
        if not name:
            continue
        coin = name if ":" in name else f"{dex}:{name}"
        base = coin.split(":", 1)[1].strip()
        try:
            mark = float(c.get("markPx") or c.get("midPx") or 0.0)
            if mark <= 0 or not base:
                continue
            out.append({
                "coin": coin,
                "base": base,
                "dex": dex,
                "funding": float(c.get("funding") or 0.0),
                "mark_px": mark,
                "mid_px": float(c.get("midPx") or mark),
                "prev_px": float(c.get("prevDayPx") or 0.0),
                "vlm": float(c.get("dayNtlVlm") or 0.0),
                "oi_usd": float(c.get("openInterest") or 0.0) * mark,
            })
        except (TypeError, ValueError):
            continue
    return out


async def hl_hip3_ctxs(dex: str, memory=None) -> list[dict]:
    """metaAndAssetCtxs untuk satu builder dex. Gagal → raise (ditangkap pemanggil)."""
    async def _call():
        await _hl_rate_gate()
        return await http_post_json(HL_INFO_URL, {"type": "metaAndAssetCtxs", "dex": dex})

    raw = await with_retry("hyperliquid_rest", _call, memory)
    return parse_hip3_meta(dex, raw)


async def refresh_hip3_cache(memory=None, force: bool = False) -> int:
    """Muat ulang cache HIP-3 bila sudah kadaluwarsa. Fail-soft: gagal → cache lama tetap dipakai."""
    global _HIP3_CTX_TS
    now_m = time.monotonic()
    if not force and _HIP3_CTX and now_m - _HIP3_CTX_TS < HIP3_CTX_TTL_SEC:
        return len(_HIP3_CTX)
    fresh: dict[str, dict] = {}
    for dex in HIP3_DEXES:
        try:
            rows = await hl_hip3_ctxs(dex, memory)
        except Exception as e:  # noqa: BLE001 — HIP-3 tidak boleh menggagalkan scan inti
            logger.debug("hip3 ctx fail · dex=%s · %s", dex, type(e).__name__)
            continue
        for r in rows:
            fresh[hip3_key(r["coin"])] = r
    if fresh:
        _HIP3_CTX.clear()
        _HIP3_CTX.update(fresh)
        _HIP3_CTX_TS = now_m
    return len(_HIP3_CTX)


async def hl_candle_snapshot(
    coin: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    memory: "MemoryEngine | None" = None,
) -> list[Candle]:
    """
    OHLCV history. interval: 1m|5m|15m|1h|4h|1d …
    Max 5000 candle per call; otomatis paginate dengan startTime = t terakhir+1
    sampai respons < batas / end_ms tercapai (dedupe by open-time, urut naik).
    """
    async def _page(page_start: int) -> list:
        async def _call():
            await _hl_rate_gate()
            return await http_post_json(HL_INFO_URL, {
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": interval,
                    "startTime": page_start,
                    "endTime": end_ms,
                },
            })

        raw = await with_retry("hyperliquid_rest", _call, memory)
        if not isinstance(raw, list):
            raise DataUnavailable("hyperliquid_rest: candleSnapshot not list")
        return raw

    rows: list = []
    cursor = start_ms
    truncated = False
    for page_no in range(HL_CANDLE_MAX_PAGES):
        try:
            page = await _page(cursor)
        except DataUnavailable:
            if page_no == 0:
                raise
            truncated = True   # halaman lanjutan gagal → kembalikan yang sudah ada
            break
        rows.extend(page)
        if len(page) < HL_CANDLE_MAX_PER_CALL:
            break
        try:
            nxt = int(page[-1]["t"]) + 1
        except (KeyError, TypeError, ValueError, IndexError):
            truncated = True
            break
        if nxt <= cursor or nxt >= end_ms:
            break
        cursor = nxt
    else:
        truncated = True
    _tw_key = f"{coin}:{interval}"
    if truncated:
        _tw_now = time.monotonic()
        _tw_last = _HL_TRUNC_WARNED.get(_tw_key)
        if _tw_last is None or _tw_now - _tw_last >= _HL_TRUNC_WARN_TTL:
            _HL_TRUNC_WARNED[_tw_key] = _tw_now
            logger.warning(
                "hl_candle_snapshot %s %s: hasil dipotong (pagination tidak tuntas)",
                coin, interval,
            )
        _HL_LAST_TRUNCATED[_tw_key] = True
    else:
        _HL_LAST_TRUNCATED.pop(_tw_key, None)

    out: list[Candle] = []
    seen: set[int] = set()
    for row in rows:
        try:
            t_ms = int(row["t"])
            if t_ms in seen:
                continue
            candle = Candle(
                symbol=coin,
                timeframe=interval,
                open=float(row["o"]),
                high=float(row["h"]),
                low=float(row["l"]),
                close=float(row["c"]),
                volume=float(row["v"]),
                bar_time=datetime.fromtimestamp(t_ms / 1000.0, tz=UTC),
            )
        except (KeyError, TypeError, ValueError):
            continue
        seen.add(t_ms)
        out.append(candle)
    return out


# ----- Binance REST (cross-check L3) -----

async def binance_premium_price(
    symbol: str,
    memory: "MemoryEngine | None" = None,
) -> float | None:
    """Harga mark futures Binance. symbol contoh BTCUSDT — caller yang mapping."""
    if not _circuit_allow("binance_rest"):
        return None
    url = f"{BINANCE_FAPI}/fapi/v1/ticker/price?symbol={symbol}"

    async def _call():
        return await http_get_json(url)

    try:
        raw = await with_retry("binance_rest", _call, memory)
        return float(raw["price"])
    except (DataUnavailable, KeyError, TypeError, ValueError):
        return None


async def bybit_ticker_price(
    symbol: str,
    memory: "MemoryEngine | None" = None,
) -> float | None:
    """Harga mark/last linear Bybit — fallback cross-check."""
    if not _circuit_allow("bybit_rest"):
        return None
    url = f"{BYBIT_API}/v5/market/tickers?category=linear&symbol={symbol}"

    async def _call():
        return await http_get_json(url)

    try:
        raw = await with_retry("bybit_rest", _call, memory)
        lst = (raw.get("result") or {}).get("list") or []
        if not lst:
            return None
        row = lst[0]
        px = row.get("markPrice") or row.get("lastPrice")
        return float(px) if px is not None else None
    except (DataUnavailable, KeyError, TypeError, ValueError, IndexError):
        return None


async def cross_exchange_price(
    hl_symbol: str,
    memory: "MemoryEngine | None" = None,
) -> tuple[float | None, str | None]:
    """Binance dulu, Bybit fallback. Skip source kalau circuit OPEN."""
    pair = _hl_sym_to_binance_pair(hl_symbol)
    if not pair:
        return None, None
    px = await binance_premium_price(pair, memory)
    if px is not None:
        return px, "binance"
    px = await bybit_ticker_price(pair, memory)
    if px is not None:
        return px, "bybit"
    # fallback raw ticker jika map salah (major coins).
    # Lewati untuk k-prefix: raw "kPEPEUSDT"/"KPEPEUSDT" tidak pernah ada di Binance/Bybit.
    if pair != f"{hl_symbol}USDT" and not (hl_symbol or "").startswith("k"):
        pair2 = f"{(hl_symbol or '').upper()}USDT"
        px = await binance_premium_price(pair2, memory)
        if px is not None:
            return px, "binance"
        px = await bybit_ticker_price(pair2, memory)
        if px is not None:
            return px, "bybit"
    return None, None


async def binance_klines(
    symbol: str,
    interval: str,
    limit: int = 100,
    memory: "MemoryEngine | None" = None,
) -> list[Candle]:
    url = (
        f"{BINANCE_FAPI}/fapi/v1/klines"
        f"?symbol={symbol}&interval={interval}&limit={limit}"
    )

    async def _call():
        return await http_get_json(url)

    raw = await with_retry("binance_rest", _call, memory)
    out: list[Candle] = []
    for row in raw:
        try:
            out.append(Candle(
                symbol=symbol,
                timeframe=interval,
                open=float(row[1]),
                high=float(row[2]),
                low=float(row[3]),
                close=float(row[4]),
                volume=float(row[5]),
                bar_time=datetime.fromtimestamp(int(row[0]) / 1000.0, tz=UTC),
            ))
        except (IndexError, TypeError, ValueError):
            continue
    return out


# ----- Universe helpers (L0, Aturan #7 — no hardcode) -----

# Volume floor by rank (§IX.2) — Kategori A thresholds
VOL_FLOOR_MAJOR = 20_000_000.0   # rank 1–10
VOL_FLOOR_MID = 3_500_000.0      # rank 11–50 · audit: sedikit longgar vs $5M (target L0 ~28–32)
VOL_FLOOR_LOW = 2_000_000.0      # rank >50


DEAD_COIN_DAY_CHG = 0.0003     # |perubahan harga 24j| < 0.03% (ambang kode yang berlaku)
DEAD_COIN_VOL_MULT = 1.05       # volume < floor × 1.05 = "hanya marginal di atas floor"


def filter_universe_candidates(
    assets: list[AssetCtx],
    pinned: list[str] | None = None,
) -> list[AssetCtx]:
    """
    Layer 0 filter (§I.2):
    - volume floor by rank
    - drop zero price
    - soft dead-coin (rank > 10): |perubahan harga 24j| < DEAD_COIN_DAY_CHG
      DAN volume < floor × DEAD_COIN_VOL_MULT → skip (OI tidak dipakai di sini;
      ATR ketat di process_trigger setelah ATR real tersedia)
    pinned tetap harus lolos filter (bukan whitelist bypass).
    """
    ranked = sorted(assets, key=lambda a: a.day_ntl_vlm, reverse=True)
    out: list[AssetCtx] = []
    pinned_set = {p.upper() for p in (pinned or [])}

    for i, a in enumerate(ranked):
        rank = i + 1
        px = a.mid_px or a.mark_px
        if px <= 0:
            continue
        if rank <= 10:
            floor = VOL_FLOOR_MAJOR
        elif rank <= 50:
            floor = VOL_FLOOR_MID
        else:
            floor = VOL_FLOOR_LOW
        if a.day_ntl_vlm < floor:
            if a.symbol.upper() in pinned_set:
                logger.warning(
                    "--pin %s ditolak: volume 24h $%.0f < floor $%.0f (rank %d)",
                    a.symbol, a.day_ntl_vlm, floor, rank,
                )
            continue
        # Soft dead: flat 24h DAN volume cuma marginally di atas floor
        if rank > 10 and a.prev_day_px > 0:
            day_chg = abs(px - a.prev_day_px) / px
            if day_chg < DEAD_COIN_DAY_CHG and a.day_ntl_vlm < floor * DEAD_COIN_VOL_MULT:
                continue
        out.append(a)
    return out


def get_market_anchor(
    memory: "MemoryEngine | None",
    universe_stats: list[AssetCtx],
) -> str | None:
    """
    Anchor = volume 24h rank #1 (§II.8).
    KONTRAK None: universe kosong + belum pernah anchor → None.
    Caller wajib cek None (skip cycle / bootstrap wait).
    """
    ranked = sorted(universe_stats, key=lambda s: s.day_ntl_vlm, reverse=True)
    if ranked:
        return ranked[0].symbol
    if memory is not None:
        return memory.get_last_anchor()
    return None


def compute_atr(candles: list[Candle], period: int = 14) -> float | None:
    """ATR klasik dari list Candle (urutan waktu naik)."""
    if len(candles) < period + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i].high, candles[i].low, candles[i - 1].close
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    window = trs[-period:]
    if not window:
        return None
    return sum(window) / len(window)



# ----- Binance Force Order WS → Cascade Buffer (§V.3 #5, CASCADE_SCALP) -----
# Stream: wss://fstream.binance.com/ws/!forceOrder@arr
# LONG liquidated → exchange SELL → cascade pressure down → bias SHORT
# SHORT liquidated → exchange BUY  → cascade pressure up   → bias LONG

# Binance (notice Okt 2026): channel !forceOrder@arr termasuk kategori /market.
# Path legacy /ws/ untuk /market TIDAK lagi mengirim data (koneksi hidup, 0 pesan).
# Kandidat kedua = stream-mode; pesannya dibungkus {"stream","data"} (ditangani parser).
BINANCE_FORCE_ORDER_WS_CANDIDATES: tuple[str, ...] = (
    "wss://fstream.binance.com/market/ws/!forceOrder@arr",
    "wss://fstream.binance.com/market/stream?streams=!forceOrder@arr",
)
BINANCE_FORCE_ORDER_WS = BINANCE_FORCE_ORDER_WS_CANDIDATES[0]
LIQ_QUEUE_CAP = 5000  # sebelumnya 400: burst crash bisa melampaui 400 dalam satu cycle
CASCADE_WINDOW_SEC = 300.0


def fmt_usd_short(x: float) -> str:
    """USD adaptif: $967 / $1.2K / $4.56M / $1.20B. Negatif → -$967.

    Ambang dibulatkan dulu (999.5 → K, 999.5K → M, dst) supaya nilai tepat di
    batas tidak pernah tampil sebagai '1000.0K' / '1000.0M'.
    """
    ax = abs(float(x))
    sign = "-" if x < 0 else ""
    if ax >= 999.5e6:
        return f"{sign}${ax / 1e9:.2f}B"
    if ax >= 999.5e3:
        return f"{sign}${ax / 1e6:.2f}M"
    if ax >= 999.5:
        return f"{sign}${ax / 1e3:.1f}K"
    return f"{sign}${ax:.0f}"


def format_cascade_top(c_map: dict[str, float], n: int = 3) -> str:
    """Ringkasan log cascade: total 5m + top-n simbol (USD adaptif, bukan /1e6)."""
    total = sum(c_map.values())
    n = max(1, int(n))
    top = sorted(c_map.items(), key=lambda x: -x[1])[:n]
    body = ", ".join(f"{s}={fmt_usd_short(u)}" for s, u in top)
    return f"total {fmt_usd_short(total)} ({len(c_map)} sym) · {body}"


# Binance 1000x / HL k-prefix (cascade + cross-exchange)
_HL_K_PREFIX_MAP: dict[str, str] = {
    "1000PEPE": "kPEPE", "1000SHIB": "kSHIB", "1000BONK": "kBONK",
    "1000LUNC": "kLUNC", "1000DOGS": "kDOGS", "1000FLOKI": "kFLOKI",
    "1000RATS": "kRATS", "1000SATS": "kSATS", "1000XEC": "kXEC",
    "1000CAT": "kCAT", "1000CHEEMS": "kCHEEMS",
}
_HL_TO_BINANCE_BASE: dict[str, str] = {v: k for k, v in _HL_K_PREFIX_MAP.items()}
_HL_KPREFIX_UPPER: frozenset[str] = frozenset(
    v.upper() for v in _HL_K_PREFIX_MAP.values()
)

def _base_ticker(symbol: str) -> str:
    """Normalisasi HL ticker → basis name untuk lookup.

    kPEPE → PEPE · 1000PEPE → PEPE · KSM → KSM (jangan potong).

    Dipakai oleh: _symbol_mentioned, _coingecko_symbol_id.
    TIDAK dipakai oleh _hl_sym_to_binance_pair — mapping Binance
    case-sensitive (kPEPE→1000PEPEUSDT); KPEPE vs kPEPE tidak setara.
    """
    t = (symbol or "").strip().upper()
    if not t:
        return ""
    if t.startswith("1000") and len(t) > 4:
        return t[4:]
    if t in _HL_KPREFIX_UPPER:
        return t[1:]
    return t




# Universe HL asli (nama kanonik, case-sensitive) — diisi tiap metaAndAssetCtxs sukses.
_HL_UNIVERSE_CANON: dict[str, str] = {}
_HL_KPREFIX_CANON: dict[str, str] = {v.upper(): v for v in _HL_K_PREFIX_MAP.values()}


def canon_hl_symbol(raw: str) -> str:
    """Nama kanonik HL dari input bebas (lookup case-insensitive).

    Hyperliquid case-sensitive untuk k-prefix: kPEPE benar, KPEPE salah.
    Urutan: universe HL (metaAndAssetCtxs) → whitelist k-prefix → UPPER.
    'kpepe' / 'KPEPE' → 'kPEPE' · 'xmr' → 'XMR' · 'KSM' → 'KSM'.
    Pakai ini SEBELUM simbol masuk callback, cache, atau UI — jangan upper() mentah.
    """
    s_raw = (raw or "").strip()
    if not s_raw:
        return ""
    u = s_raw.upper()
    return _HL_UNIVERSE_CANON.get(u) or _HL_KPREFIX_CANON.get(u) or u


# Binance USDT-M symbol set — refresh async /fapi/v1/exchangeInfo (TTL 6h).
# Digunakan _hl_sym_to_binance_pair untuk resolve k-prefix di luar whitelist
# (kMOG → MOGUSDT bila pair live di Binance).
_BINANCE_USDT_SYMBOLS: set[str] = set()
_BINANCE_USDT_TS: float = 0.0
_BINANCE_USDT_TTL_SEC = 6 * 3600.0
_BINANCE_USDT_FETCHING = False


async def refresh_binance_usdt_symbols(
    memory: "MemoryEngine | None" = None,
    *,
    force: bool = False,
) -> set[str]:
    """Fetch /fapi/v1/exchangeInfo → set pair USDT-M. Fail-soft keep last."""
    global _BINANCE_USDT_SYMBOLS, _BINANCE_USDT_TS, _BINANCE_USDT_FETCHING
    now_m = time.monotonic()
    if (
        not force
        and _BINANCE_USDT_SYMBOLS
        and (now_m - _BINANCE_USDT_TS) < _BINANCE_USDT_TTL_SEC
    ):
        return _BINANCE_USDT_SYMBOLS
    if _BINANCE_USDT_FETCHING:
        return _BINANCE_USDT_SYMBOLS
    if not _circuit_allow("binance_rest"):
        return _BINANCE_USDT_SYMBOLS
    _BINANCE_USDT_FETCHING = True
    try:
        async def _call():
            return await http_get_json(
                f"{BINANCE_FAPI}/fapi/v1/exchangeInfo",
                timeout=20.0,
            )

        raw = await with_retry("binance_rest", _call, memory)
        symbols: set[str] = set()
        for row in (raw or {}).get("symbols") or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "").upper() != "TRADING":
                continue
            if str(row.get("quoteAsset") or "").upper() != "USDT":
                continue
            if str(row.get("contractType") or "").upper() not in ("PERPETUAL", ""):
                # some payloads omit contractType; accept if quote USDT + TRADING
                if row.get("contractType") is not None:
                    ct = str(row.get("contractType") or "").upper()
                    if ct and ct != "PERPETUAL":
                        continue
            sym = str(row.get("symbol") or "").upper().strip()
            if sym.endswith("USDT"):
                symbols.add(sym)
        if symbols:
            _BINANCE_USDT_SYMBOLS = symbols
            _BINANCE_USDT_TS = now_m
            logger.info(
                "▸ binance USDT-M symbols · %d pairs · cache 6h",
                len(symbols),
            )
        else:
            logger.warning("▸ binance exchangeInfo · empty symbols · keep last")
    except Exception as e:
        logger.debug(
            "▸ binance exchangeInfo fail-soft: %s", type(e).__name__,
        )
    finally:
        _BINANCE_USDT_FETCHING = False
    return _BINANCE_USDT_SYMBOLS


def _binance_sym_to_hl(sym: str) -> str:
    """BTCUSDT → BTC, 1000PEPEUSDT → kPEPE (HL universe naming).

    Direct map dulu. Alpha murni (KSM/KAVA) → return as-is.
    Heuristik 1000XXX → kXXX hanya untuk sisa non-map.
    """
    s = (sym or "").upper().strip()
    if s.endswith("USDT"):
        s = s[:-4]
    elif s.endswith("USD"):
        s = s[:-3]
    if s in _HL_K_PREFIX_MAP:
        return _HL_K_PREFIX_MAP[s]
    if s.isalpha():
        return s
    if s.startswith("1000") and len(s) > 4:
        return "k" + s[4:]
    return s


def _hl_sym_to_binance_pair(hl_symbol: str) -> str | None:
    """HL ticker → Binance USDT-M pair.

    Urutan:
      1. Whitelist _HL_TO_BINANCE_BASE (kPEPE→1000PEPEUSDT)
      2. Cache exchangeInfo: coba 1000{BASE}USDT lalu {BASE}USDT
      3. Non-k ticker → {SYMBOL}USDT (cache validate jika warm)
      4. Unknown k-prefix + cache miss/cold → None (fail-closed)
    """
    s = (hl_symbol or "").strip()
    if not s:
        return None
    # Direct map dulu (exact + upper key variants)
    mapped = _HL_TO_BINANCE_BASE.get(s) or _HL_TO_BINANCE_BASE.get(s.upper())
    if mapped:
        return f"{mapped}USDT"
    avail = _BINANCE_USDT_SYMBOLS
    # k-prefix hanya 'k' lowercase + alpha tail (kPEPE / kpepe)
    if len(s) > 1 and s[0] == "k" and s[1:].isalpha():
        canonical = "k" + s[1:].upper()
        mapped = _HL_TO_BINANCE_BASE.get(canonical)
        if mapped:
            return f"{mapped}USDT"
        base = canonical[1:]  # PEPE / MOG
        for cand in (f"1000{base}USDT", f"{base}USDT"):
            if cand in avail:
                return cand
        # Cache cold: jangan tebak; warm + miss: pair tidak ada
        return None
    pair = f"{s.upper()}USDT"
    # Jika cache warm dan pair tidak ada → fail-closed (hindari 404 spam)
    if avail and pair not in avail:
        # coba 1000x variant for rare HL naming without k-
        alt = f"1000{s.upper()}USDT"
        if alt in avail:
            return alt
        return None
    return pair


CASCADE_MAX_EVENTS = 50_000  # guard banjir dalam satu jendela


class CascadeBuffer:
    """
    Rolling 5m liquidation aggregator.
    Single asyncio loop safe (WS task writer + cycle reader).
    """

    def __init__(self, window_sec: float = CASCADE_WINDOW_SEC):
        self.window_sec = window_sec
        # (monotonic_ts, symbol_hl, side_bias LONG|SHORT, usd)
        self._events: deque[tuple[float, str, str, float]] = deque(maxlen=CASCADE_MAX_EVENTS)
        self._task: asyncio.Task | None = None
        self.connected = False
        self.last_msg_mono: float = 0.0
        self.total_events = 0
        self.last_error: str = ""
        self._memory: "MemoryEngine | None" = None
        self.first_msg_seen = False
        self.active_url = ""
        self.dropped_overflow = 0
        self._last_overflow_warn = 0.0
        # Tracking per-simbol sejak start: bedakan 'BTC memang sepi' vs 'tidak pernah terlihat'
        self.sym_counts: dict[str, int] = {}
        self.sym_usd: dict[str, float] = {}
        self.feed_started_at: float | None = None  # epoch detik, pesan WS pertama

    def bind_memory(self, memory: "MemoryEngine | None") -> None:
        self._memory = memory

    def _prune(self, now_m: float | None = None) -> None:
        now_m = now_m if now_m is not None else time.monotonic()
        cut = now_m - self.window_sec
        ev = self._events
        # timestamp monotonic & append-only → urut naik: pangkas dari kepala,
        # O(1) amortized per event (bukan rebuild list O(N) tiap add_event).
        while ev and ev[0][0] < cut:
            ev.popleft()

    RECV_TIMEOUT_SEC = 60.0      # timeout recv per pesan
    SILENCE_ROTATE_SEC = 900.0   # tanpa pesan sama sekali selama ini → ganti endpoint

    def add_event(self, symbol_hl: str, side_bias: str, usd: float) -> None:
        if not symbol_hl or usd <= 0:
            return
        if side_bias not in ("LONG", "SHORT"):
            return
        first = self.total_events == 0
        now_m = time.monotonic()
        self._events.append((now_m, symbol_hl, side_bias, float(usd)))
        self.total_events += 1
        self.sym_counts[symbol_hl] = self.sym_counts.get(symbol_hl, 0) + 1
        self.sym_usd[symbol_hl] = self.sym_usd.get(symbol_hl, 0.0) + float(usd)
        self.last_msg_mono = now_m
        self._prune(now_m)
        if first:
            logger.info(
                "🌊 cascade WS · FIRST LIQUIDATION · %s %s $%.0f",
                symbol_hl, side_bias, usd,
            )
        mem = self._memory
        if mem is not None and mem._write_queue is not None:
            try:
                qs = mem._write_queue.qsize()
                if qs >= LIQ_QUEUE_CAP:
                    self.dropped_overflow += 1
                    if now_m - self._last_overflow_warn >= 60.0:
                        self._last_overflow_warn = now_m
                        logger.warning(
                            "⚠️ cascade WS · write queue penuh (%d) · %d event di-drop sejak start",
                            qs, self.dropped_overflow,
                        )
                    return
                mem._write_queue.put_nowait((
                    "liquidation_log",
                    {
                        "symbol": symbol_hl,
                        "side": side_bias,
                        "amount_usd": float(usd),
                        "exchange": "binance",
                        "recorded_at": now_utc().isoformat(),
                    },
                ))
            except Exception:  # noqa: BLE001
                pass

    def symbol_stats(self, symbol_hl: str) -> tuple[int, float]:
        """(jumlah event, total USD) sejak start untuk satu simbol HL."""
        return self.sym_counts.get(symbol_hl, 0), self.sym_usd.get(symbol_hl, 0.0)

    def snapshot_usd(self) -> dict[str, float]:
        """symbol → total USD liquidated in window."""
        self._prune()
        out: dict[str, float] = defaultdict(float)
        for _, sym, _, usd in self._events:
            out[sym] += usd
        return dict(out)

    def snapshot_side(self) -> dict[str, str]:
        """symbol → dominant cascade bias by USD weight."""
        self._prune()
        long_usd: dict[str, float] = defaultdict(float)
        short_usd: dict[str, float] = defaultdict(float)
        for _, sym, side, usd in self._events:
            if side == "LONG":
                long_usd[sym] += usd
            else:
                short_usd[sym] += usd
        out: dict[str, str] = {}
        for sym in set(long_usd) | set(short_usd):
            out[sym] = "SHORT" if short_usd[sym] >= long_usd[sym] else "LONG"
        return out

    def status_note(self) -> str:
        self._prune()
        age = (f"{int(time.monotonic() - self.last_msg_mono)}s ago"
               if self.last_msg_mono else "no msg")
        if self.connected:
            if self.total_events == 0:
                tag = self.active_url.split(".com/", 1)[-1][:32] if self.active_url else "?"
                return f"connected · 0 events since start · {tag}"
            n_sym = len({e[1] for e in self._events})
            total = sum(e[3] for e in self._events)
            return f"live · {len(self._events)} evt · {n_sym} sym · {fmt_usd_short(total)}/5m · {age}"
        if self.last_error:
            return f"down · {self.last_error[:40]}"
        return "starting"

    def ingest_force_order(self, msg: dict | list) -> None:
        """Parse one Binance forceOrder payload (or list)."""
        if isinstance(msg, dict) and isinstance(msg.get("data"), dict) and "stream" in msg:
            msg = msg["data"]  # stream-mode: {"stream": "...", "data": {...}}
        if isinstance(msg, list):
            for item in msg:
                if isinstance(item, dict):
                    self.ingest_force_order(item)
            return
        if not isinstance(msg, dict):
            return
        o = msg.get("o")
        if not isinstance(o, dict):
            return
        raw_sym = str(o.get("s") or "")
        # Hanya kontrak USDT-M (…USDT). Kontrak COIN-M (BTCUSD_PERP) dan delivery
        # (BTCUSD_270326) qty-nya dalam jumlah kontrak, bukan base coin: qty × px
        # membesar ratusan kali lipat (1 kontrak BTC COIN-M ≈ $100 notional) dan
        # mengisi cascade_total → memicu mega-cascade / black swan palsu (ambang $50M).
        # Ditolak di sumber, bukan difilter di tampilan.
        if not raw_sym.upper().endswith("USDT"):
            return
        side = str(o.get("S") or "").upper()
        try:
            # z = akumulasi qty yang benar-benar terisi; q = qty order awal (bisa lebih besar).
            # Fallback ke q hanya bila z tidak ada di payload.
            z_raw = o.get("z")
            qty = float(z_raw) if z_raw not in (None, "") else float(o.get("q") or 0)
            px = float(o.get("ap") or o.get("p") or 0)
        except (TypeError, ValueError):
            return
        usd = qty * px
        if usd <= 0:
            return
        if side == "SELL":
            bias = "SHORT"
        elif side == "BUY":
            bias = "LONG"
        else:
            return
        self.add_event(_binance_sym_to_hl(raw_sym), bias, usd)

    async def _ws_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            self.last_error = "websockets not installed"
            logger.error("cascade WS · %s", self.last_error)
            return

        urls = BINANCE_FORCE_ORDER_WS_CANDIDATES
        idx = 0
        backoff = 1.0
        while True:
            url = urls[idx % len(urls)]
            try:
                async with websockets.connect(
                    url,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=2_000_000,
                ) as ws:
                    self.connected = True
                    self.last_error = ""
                    self.active_url = url
                    backoff = 1.0
                    logger.info("🌊 cascade WS · connected %s", url)
                    last_raw = time.monotonic()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.RECV_TIMEOUT_SEC)
                        except asyncio.TimeoutError:
                            silent = time.monotonic() - last_raw
                            if silent >= self.SILENCE_ROTATE_SEC:
                                logger.warning(
                                    "🌊 cascade WS · tanpa pesan %.0fs di %s · ganti endpoint",
                                    silent, url,
                                )
                                self.connected = False
                                idx += 1
                                break
                            continue
                        last_raw = time.monotonic()
                        if not self.first_msg_seen:
                            self.first_msg_seen = True
                            self.feed_started_at = time.time()
                            logger.info("🌊 cascade WS · first message received · feed live")
                        try:
                            if isinstance(raw, (bytes, bytearray)):
                                raw = raw.decode("utf-8", errors="ignore")
                            msg = json.loads(raw)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        self.ingest_force_order(msg)
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as e:  # noqa: BLE001 — fail-soft, retry dengan backoff
                self.connected = False
                self.last_error = f"{type(e).__name__}: {e}"[:80]
                logger.warning(
                    "🌊 cascade WS · disconnect · %s · retry %.0fs",
                    self.last_error, backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._ws_loop(), name="cascade_ws")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None
        self.connected = False


_cascade_buffer = CascadeBuffer()


def get_cascade_buffer() -> CascadeBuffer:
    return _cascade_buffer


# -----------------------------------------------------------------------------
# HL L2 order book buffer — wires real `microstructure_confirm` (Tier A/B path)
# -----------------------------------------------------------------------------
# Stream: wss://api.hyperliquid.xyz/ws  · subscription {"type": "l2Book", "coin": SYM}
# Tanpa ini, microstructure selalu fallback ke funding_proxy (is_fallback=True)
# → real_count tidak pernah naik dari agent ini → Tier A/B mustahil tercapai
# semata dari microstructure (§ catatan "Tier C itu benar, bukan bug").

HL_WS_URL = "wss://api.hyperliquid.xyz/ws"
HL_BOOK_DEPTH_LEVELS = 10       # jumlah level teratas yang dihitung notional-nya
HL_BOOK_MAX_AGE_SEC = 30.0      # snapshot lebih tua dari ini dianggap stale → None
HL_BOOK_SUB_BATCH = 25          # subscribe/unsubscribe per reconcile tick (hindari burst)
HL_BOOK_RECONCILE_SEC = 3.0     # interval cek desired vs subscribed


class HLBookBuffer:
    """
    Subscribe l2Book Hyperliquid untuk symbol yang sedang jadi kandidat aktif
    (bukan seluruh universe — 178 subscription sekaligus tidak perlu dan boros).
    Expose imbalance top-N level: (bid_usd - ask_usd) / (bid_usd + ask_usd).
    Single asyncio loop safe (WS task writer + cycle reader), fail-soft penuh:
    kalau WS mati / belum connect, get_imbalance() balik None → caller fallback
    ke funding_proxy seperti sebelum ini di-wire.
    """

    def __init__(self, depth: int = HL_BOOK_DEPTH_LEVELS, max_age_sec: float = HL_BOOK_MAX_AGE_SEC):
        self.depth = depth
        self.max_age_sec = max_age_sec
        # symbol_hl → (bid_usd, ask_usd, monotonic_ts)
        self._book: dict[str, tuple[float, float, float]] = {}
        self._desired: set[str] = set()
        self._subscribed: set[str] = set()
        self._task: asyncio.Task | None = None
        self.connected = False
        self.last_msg_mono: float = 0.0
        self.total_msgs = 0
        self.last_error: str = ""

    def set_symbols(self, symbols: list[str]) -> None:
        """Dipanggil tiap cycle dari run_pipeline_cycle dengan kandidat lolos L0.
        Sinkron, non-blocking — hanya update set; kirim subscribe/unsubscribe
        aktual dilakukan oleh _ws_loop lewat _reconcile_subscriptions()."""
        self._desired = {s for s in symbols if s}

    def get_imbalance(self, symbol_hl: str) -> float | None:
        entry = self._book.get(symbol_hl)
        if entry is None:
            return None
        bid_usd, ask_usd, ts = entry
        if time.monotonic() - ts > self.max_age_sec:
            return None
        total = bid_usd + ask_usd
        if total <= 0:
            return None
        return clamp((bid_usd - ask_usd) / total, -1.0, 1.0)

    def status_note(self) -> str:
        age = (
            f"{int(time.monotonic() - self.last_msg_mono)}s ago"
            if self.last_msg_mono else "no msg"
        )
        if self.connected:
            return f"live · sub={len(self._subscribed)} · {self.total_msgs} msg · {age}"
        if self.last_error:
            return f"down · {self.last_error[:40]}"
        return "starting"

    def ingest(self, msg: dict) -> None:
        """Parse satu l2Book WS payload dari Hyperliquid."""
        if not isinstance(msg, dict) or msg.get("channel") != "l2Book":
            return
        data = msg.get("data")
        if not isinstance(data, dict):
            return
        coin = str(data.get("coin") or "")
        levels = data.get("levels")
        if not coin or not isinstance(levels, list) or len(levels) < 2:
            return
        try:
            bids, asks = levels[0], levels[1]
            bid_usd = sum(
                float(lv["px"]) * float(lv["sz"])
                for lv in (bids or [])[: self.depth]
                if isinstance(lv, dict)
            )
            ask_usd = sum(
                float(lv["px"]) * float(lv["sz"])
                for lv in (asks or [])[: self.depth]
                if isinstance(lv, dict)
            )
        except (TypeError, ValueError, KeyError):
            return
        now_m = time.monotonic()
        self._book[coin] = (bid_usd, ask_usd, now_m)
        self.total_msgs += 1
        self.last_msg_mono = now_m

    async def _reconcile_subscriptions(self, ws) -> None:
        """Samakan subscription aktif dengan kandidat cycle terakhir.
        Dibatasi per-batch supaya tidak flood WS saat universe berganti besar."""
        to_add = list(self._desired - self._subscribed)[:HL_BOOK_SUB_BATCH]
        to_remove = list(self._subscribed - self._desired)[:HL_BOOK_SUB_BATCH]
        for sym in to_add:
            await ws.send(json.dumps({
                "method": "subscribe",
                "subscription": {"type": "l2Book", "coin": sym},
            }))
            self._subscribed.add(sym)
        for sym in to_remove:
            await ws.send(json.dumps({
                "method": "unsubscribe",
                "subscription": {"type": "l2Book", "coin": sym},
            }))
            self._subscribed.discard(sym)
            self._book.pop(sym, None)

    async def _ws_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            self.last_error = "websockets not installed"
            logger.error("HL book WS · %s", self.last_error)
            return

        backoff = 1.0
        while True:
            try:
                async with websockets.connect(
                    HL_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=5_000_000,
                ) as ws:
                    self.connected = True
                    self.last_error = ""
                    backoff = 1.0
                    self._subscribed = set()  # fresh connect → re-subscribe semua desired
                    self._book.clear()  # buang snapshot sesi lama (age-guard sudah cover, ini extra bersih)
                    logger.info("📖 HL book WS · connected")
                    await self._reconcile_subscriptions(ws)
                    last_reconcile = time.monotonic()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            raw = None
                        # Reconcile pada wall-clock cadence, independen dari
                        # traffic recv() — kalau tidak, begitu 25 symbol
                        # pertama mulai kirim l2Book terus-menerus, recv()
                        # tidak pernah timeout lagi dan sisa _desired tidak
                        # pernah ke-subscribe (bug #2).
                        now_m = time.monotonic()
                        if now_m - last_reconcile >= HL_BOOK_RECONCILE_SEC:
                            await self._reconcile_subscriptions(ws)
                            last_reconcile = now_m
                        if raw is None:
                            continue
                        try:
                            if isinstance(raw, (bytes, bytearray)):
                                raw = raw.decode("utf-8", errors="ignore")
                            msg = json.loads(raw)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        self.ingest(msg)
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as e:
                self.connected = False
                self.last_error = f"{type(e).__name__}: {e}"[:80]
                logger.warning(
                    "📖 HL book WS · disconnect · %s · retry %.0fs",
                    self.last_error, backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._ws_loop(), name="hl_book_ws")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None
        self.connected = False


_hl_book_buffer = HLBookBuffer()


def get_hl_book_buffer() -> HLBookBuffer:
    return _hl_book_buffer


# -----------------------------------------------------------------------------
# HL public trades buffer — independent real confirm for Tier A/B
# -----------------------------------------------------------------------------
# Stream: wss://api.hyperliquid.xyz/ws
# subscription {"type": "trades", "coin": SYM}
#
# L2 book dan trade flow adalah dua observasi berbeda: book mengukur resting
# liquidity, sedangkan trades mengukur aggressive taker flow. Saat Binance/
# Bybit/Etherscan tidak tersedia, keduanya tetap bisa membentuk real_count=2
# tanpa mengubah fallback proxy menjadi seolah-olah data independen.

# Buffer simpan 15 menit agar bisa baca micro (2m) + konteks TF (15m).
HL_TRADE_FLOW_WINDOW_SEC = 900.0       # retensi buffer
HL_TRADE_FLOW_MICRO_SEC = 120.0        # tape singkat (caption Flow)
HL_TRADE_FLOW_CONTEXT_SEC = 900.0      # banding struktur 1H/4H
HL_TRADE_FLOW_MIN_SAMPLES = 3
HL_TRADE_FLOW_MIN_IMBALANCE = 0.15


class HLTradeFlowBuffer:
    """Rolling aggressive buy/sell notional imbalance dari HL trades WS.

    get_imbalance(symbol, window_sec=…) → multi-horizon dari buffer yang sama.
    """

    def __init__(
        self,
        window_sec: float = HL_TRADE_FLOW_WINDOW_SEC,
        min_samples: int = HL_TRADE_FLOW_MIN_SAMPLES,
    ):
        self.window_sec = window_sec
        self.min_samples = min_samples
        # symbol_hl → [(monotonic_ts, signed_notional)]
        self._trades: dict[str, list[tuple[float, float]]] = {}
        self._desired: set[str] = set()
        self._subscribed: set[str] = set()
        self._task: asyncio.Task | None = None
        self.connected = False
        self.last_msg_mono: float = 0.0
        self.total_msgs = 0
        self.last_error: str = ""

    def set_symbols(self, symbols: list[str]) -> None:
        self._desired = {s for s in symbols if s}

    def _prune(self, symbol: str, now_m: float | None = None) -> list[tuple[float, float]]:
        now_m = now_m if now_m is not None else time.monotonic()
        cutoff = now_m - self.window_sec
        rows = [
            row for row in self._trades.get(symbol, [])
            if row[0] >= cutoff
        ]
        if rows:
            self._trades[symbol] = rows
        else:
            self._trades.pop(symbol, None)
        return rows

    def get_imbalance(self, symbol: str, window_sec: float | None = None) -> float | None:
        """Imbalance taker buy/sell. window_sec=None → full buffer; else slice terakhir."""
        rows = self._prune(symbol)
        if not rows:
            return None
        if window_sec is not None and window_sec < self.window_sec:
            cut = time.monotonic() - float(window_sec)
            rows = [r for r in rows if r[0] >= cut]
        if len(rows) < self.min_samples:
            return None
        gross = sum(abs(notional) for _, notional in rows)
        if gross <= 0:
            return None
        return clamp(sum(notional for _, notional in rows) / gross, -1.0, 1.0)

    def status_note(self) -> str:
        age = (
            f"{int(time.monotonic() - self.last_msg_mono)}s ago"
            if self.last_msg_mono else "no msg"
        )
        if self.connected:
            return f"live · sub={len(self._subscribed)} · {self.total_msgs} msg · {age}"
        if self.last_error:
            return f"down · {self.last_error[:40]}"
        return "starting"

    def ingest(self, msg: dict) -> None:
        """Parse HL trades payload; malformed or unknown sides fail soft."""
        if not isinstance(msg, dict) or msg.get("channel") != "trades":
            return
        data = msg.get("data")
        rows = data if isinstance(data, list) else [data]
        now_m = time.monotonic()
        accepted = 0
        for trade in rows:
            if not isinstance(trade, dict):
                continue
            coin = str(trade.get("coin") or "")
            side = str(trade.get("side") or "").upper()
            try:
                notional = float(trade.get("px")) * float(trade.get("sz"))
            except (TypeError, ValueError):
                continue
            if not coin or notional <= 0:
                continue
            if side in {"B", "BUY"}:
                signed = notional
            elif side in {"A", "SELL"}:
                signed = -notional
            else:
                continue
            bucket = self._trades.setdefault(coin, [])
            bucket.append((now_m, signed))
            accepted += 1
        if accepted:
            for coin in {str(t.get("coin") or "") for t in rows if isinstance(t, dict)}:
                if coin:
                    self._prune(coin, now_m)
            self.total_msgs += accepted
            self.last_msg_mono = now_m

    async def _reconcile_subscriptions(self, ws) -> None:
        to_add = list(self._desired - self._subscribed)[:HL_BOOK_SUB_BATCH]
        to_remove = list(self._subscribed - self._desired)[:HL_BOOK_SUB_BATCH]
        for sym in to_add:
            await ws.send(json.dumps({
                "method": "subscribe",
                "subscription": {"type": "trades", "coin": sym},
            }))
            self._subscribed.add(sym)
        for sym in to_remove:
            await ws.send(json.dumps({
                "method": "unsubscribe",
                "subscription": {"type": "trades", "coin": sym},
            }))
            self._subscribed.discard(sym)
            self._trades.pop(sym, None)

    async def _ws_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            self.last_error = "websockets not installed"
            logger.error("HL trade flow WS · %s", self.last_error)
            return

        backoff = 1.0
        while True:
            try:
                async with websockets.connect(
                    HL_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=5_000_000,
                ) as ws:
                    self.connected = True
                    self.last_error = ""
                    backoff = 1.0
                    self._subscribed = set()
                    self._trades.clear()
                    logger.info("📈 HL trade flow WS · connected")
                    await self._reconcile_subscriptions(ws)
                    last_reconcile = time.monotonic()
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            raw = None
                        now_m = time.monotonic()
                        if now_m - last_reconcile >= HL_BOOK_RECONCILE_SEC:
                            await self._reconcile_subscriptions(ws)
                            last_reconcile = now_m
                        if raw is None:
                            continue
                        try:
                            if isinstance(raw, (bytes, bytearray)):
                                raw = raw.decode("utf-8", errors="ignore")
                            self.ingest(json.loads(raw))
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as e:
                self.connected = False
                self.last_error = f"{type(e).__name__}: {e}"[:80]
                logger.warning(
                    "HL trade flow WS · disconnect · %s · retry %.0fs",
                    self.last_error, backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._ws_loop(), name="hl_trade_flow_ws")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):
            pass
        self._task = None
        self.connected = False


_hl_trade_flow_buffer = HLTradeFlowBuffer()


def get_hl_trade_flow_buffer() -> HLTradeFlowBuffer:
    return _hl_trade_flow_buffer


# -----------------------------------------------------------------------------
# HL open-interest delta — sumber real ke-3 (Tier A tanpa cross-exchange)
# -----------------------------------------------------------------------------
# Book (resting liquidity), trades (taker flow), dan ΔOI×Δharga (posisi baru vs
# tutup posisi) adalah tiga observasi berbeda dari HL. Berbeda dari
# oi_structure_confirm (echo funding+OI level, is_fallback=True), ini memakai
# perubahan OI antar snapshot cycle — bukan turunan funding.
# Semantik (price/OI matrix): LONG = OI naik + harga naik (posisi baru masuk
# searah); SHORT = OI naik + harga turun. Cascade TIDAK memakai ini: likuidasi
# justru menurunkan OI, jadi jalur cascade tetap pakai oi_structure fallback.
# Threshold = default Kategori D (cold-start); belum ada histori untuk percentile.
OI_DELTA_MIN_AGE_SEC = 600.0
_COLD_START_UNTIL = 0.0  # mono; di-set via mark_engine_started()


def mark_engine_started(now_m: float | None = None) -> None:
    """Set cold-start window di engine module (bukan copy di app)."""
    global _COLD_START_UNTIL
    base = now_m if now_m is not None else time.monotonic()
    _COLD_START_UNTIL = base + OI_DELTA_MIN_AGE_SEC + 60.0

OI_DELTA_MAX_AGE_SEC = 3600.0    # …dan maksimal 1 jam (lebih tua = bukan "kini")
OI_DELTA_MIN_OI_PCT = 0.003      # OI ≥ 0.3% (HL-only; 0.5% terlalu jarang)
OI_DELTA_MIN_PX_PCT = 0.002      # harga harus bergerak ≥ 0.2%
OI_SNAPSHOT_KEEP_SEC = OI_DELTA_MAX_AGE_SEC + 600.0   # retensi buffer & metric_oi
# Peta likuidasi estimasi butuh riwayat OI berhari-hari; retensi DB dinaikkan khusus itu.
OI_HEATMAP_RETENTION_SEC = 48 * 3600.0


class OISnapshotBuffer:
    """
    Snapshot (OI, harga) per simbol per cycle. Waktu internal = monotonic.
    Dipersist ke metric_oi (persist_oi_snapshots) dan di-seed ulang saat startup
    (seed) → restart tidak mengulang warm-up 10 menit selama jeda < OI_DELTA_MAX_AGE_SEC.
    """

    def __init__(self, maxlen: int = 40):
        self.maxlen = maxlen
        self._snaps: dict[str, list[tuple[float, float, float]]] = {}

    def record(
        self, assets: list["AssetCtx"], now_m: float | None = None,
    ) -> list[tuple[str, float, float]]:
        """Catat snapshot; return [(symbol, oi, px)] yang benar-benar tercatat (untuk persist)."""
        now_m = now_m if now_m is not None else time.monotonic()
        keep_after = now_m - OI_SNAPSHOT_KEEP_SEC
        recorded: list[tuple[str, float, float]] = []
        for a in assets:
            px = a.mid_px or a.mark_px
            if a.open_interest <= 0 or px <= 0:
                continue
            rows = self._snaps.setdefault(a.symbol, [])
            rows.append((now_m, float(a.open_interest), float(px)))
            rows[:] = [r for r in rows if r[0] >= keep_after][-self.maxlen:]
            recorded.append((a.symbol, float(a.open_interest), float(px)))
        return recorded

    def seed(
        self,
        rows: list[tuple[str, float, float, float]],
        now_m: float | None = None,
        now_epoch: float | None = None,
    ) -> int:
        """
        Warm dari (symbol, epoch_ts, oi, px) hasil metric_oi. Epoch → monotonic lewat
        umur (jeda restart ikut terhitung). Panggil sekali saat startup, sebelum record().
        Return jumlah snapshot yang masuk.
        """
        now_m = now_m if now_m is not None else time.monotonic()
        now_e = now_epoch if now_epoch is not None else time.time()
        keep_after = now_m - OI_SNAPSHOT_KEEP_SEC
        n = 0
        for sym, ts_e, oi, px in rows:
            if oi <= 0 or px <= 0:
                continue
            ts_m = now_m - (now_e - ts_e)
            if ts_m < keep_after or ts_m > now_m:
                continue
            self._snaps.setdefault(sym, []).append((ts_m, float(oi), float(px)))
            n += 1
        for rs in self._snaps.values():
            rs.sort(key=lambda r: r[0])
            rs[:] = rs[-self.maxlen:]
        return n

    def get_delta(
        self,
        symbol: str,
        oi_now: float,
        px_now: float,
        now_m: float | None = None,
    ) -> tuple[float, float] | None:
        """(oi_pct, px_pct) vs snapshot terbaru yang umurnya dalam [MIN_AGE, MAX_AGE]; None = belum warm."""
        if oi_now <= 0 or px_now <= 0:
            return None
        now_m = now_m if now_m is not None else time.monotonic()
        base = None
        for ts, oi, px in reversed(self._snaps.get(symbol, [])):
            age = now_m - ts
            if age < OI_DELTA_MIN_AGE_SEC:
                continue
            if age > OI_DELTA_MAX_AGE_SEC:
                break
            base = (oi, px)
            break
        if base is None or base[0] <= 0 or base[1] <= 0:
            return None
        return (oi_now - base[0]) / base[0], (px_now - base[1]) / base[1]


_oi_snapshot_buffer = OISnapshotBuffer()


def get_oi_snapshot_buffer() -> OISnapshotBuffer:
    return _oi_snapshot_buffer


async def persist_oi_snapshots(
    memory: "MemoryEngine", recorded: list[tuple[str, float, float]],
) -> None:
    """Tulis snapshot cycle ini ke metric_oi (1 baris/simbol/cycle) + pangkas yang basi."""
    if recorded:
        ts = now_utc().isoformat()
        for sym, oi, px in recorded:
            await memory.enqueue_write("metric_oi", {
                "symbol": sym, "value": oi, "px": px, "recorded_at": ts,
            })
        await memory.flush_writes()
    memory.prune_oi_snapshots(max(OI_SNAPSHOT_KEEP_SEC, OI_HEATMAP_RETENTION_SEC))


def warm_oi_snapshot_buffer(memory: "MemoryEngine") -> int:
    """Startup: seed OISnapshotBuffer dari metric_oi. Fail-soft → 0 (warm-up biasa)."""
    try:
        n = get_oi_snapshot_buffer().seed(
            memory.load_oi_snapshots(OI_SNAPSHOT_KEEP_SEC)
        )
    except Exception as e:  # noqa: BLE001 — warm-up tidak boleh menjatuhkan startup
        logger.warning("OI warm-up dari DB gagal: %s", type(e).__name__)
        return 0
    logger.info("📈 OI warm-up · %d snapshot dari DB", n)
    return n


# =============================================================================
# §6  AGENTS
# =============================================================================
# L1 Trigger: Funding / Liquidation / Volatility
# L2 Horizon classifier
# L3 Confirm: Microstructure / Flow / Cross-Exchange (min_confirm relatif N)
# L4 Analyst (Timing) — entry/SL/TP + base_confidence
# L5 Context modifiers — di §7 pipeline (Structure/Macro/…)

# --- Kategori B defaults (cold-start, sample < MIN_SAMPLE) ---
MIN_SAMPLE_DYNAMIC = 30          # §II.3
FUNDING_P_DEFAULT = 95           # whitelist default
CASCADE_P_DEFAULT = 90
ATR_COMPRESSION_P_DEFAULT = 20
CASCADE_ABS_FLOOR_USD = 5_000_000  # §IV.2 cascade size > $5M / 5m
# continuation = ikut arah pressure cascade (default, legacy)
# exhaustion = fade cascade (mean-revert) — set CRYPTONE_CASCADE_MODE=exhaustion
ATR_PCT_MIN_FILTER = 0.005       # Layer 0: ATR > 0.5%
ATR_PCT_MAX_SANE = 0.50          # ATR > 50% harga = data sampah, fail-closed
FUNDING_ABSURD_ABS = 0.05        # |funding| > 5%/period tidak realistis di HL
BASE_CONF_W1, BASE_CONF_W2, BASE_CONF_W3 = 0.35, 0.30, 0.20  # max raw 0.85; hindari conf 100% palsu


# Skip reason per-task (asyncio-safe for future gather of process_trigger).
_PROCESS_SKIP_REASON: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cryptone_process_skip_reason", default=None,
)

# Dry-run per-task (diset run_pipeline_cycle). Dry-run = NO DB write (§XIII.3):
# shadow rows & metric_atr di-gate lewat flag ini.
_DRY_RUN: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "cryptone_dry_run", default=False,
)


def market_data_ok(
    asset: "AssetCtx",
    atr: float | None,
    *,
    require_atr: bool = True,
) -> tuple[bool, str]:
    """
    Data-quality gate sebelum sinyal di-emit.
    Wajib (fail-closed): harga valid, funding finite, ATR sane (kecuali cascade).
    OI negatif/non-finite ditolak. Tidak menggantikan agent-off / fallback L3.
    """
    px = float(asset.mid_px or asset.mark_px or 0.0)
    if not math.isfinite(px) or px <= 0:
        return False, "invalid_price"
    if not math.isfinite(float(asset.funding)):
        return False, "invalid_funding"
    if abs(float(asset.funding)) > FUNDING_ABSURD_ABS:
        return False, "funding_absurd"
    oi = float(asset.open_interest)
    if not math.isfinite(oi) or oi < 0:
        return False, "invalid_oi"
    if require_atr:
        if atr is None or not math.isfinite(float(atr)) or float(atr) <= 0:
            return False, "invalid_atr"
        if float(atr) / px > ATR_PCT_MAX_SANE:
            return False, "atr_absurd"
    return True, "ok"


@dataclass
class TriggerHit:
    """Output satu agent L1 yang fire."""
    symbol: str
    trigger_type: str          # funding_extreme | cascade | volatility_compression
    strength: float            # 0–1 seberapa jauh di atas threshold
    direction_bias: str        # LONG | SHORT | NEUTRAL
    raw_value: float
    threshold: float
    setup_type: str            # FUNDING_SQUEEZE | CASCADE_SCALP | COMPRESSION


@dataclass
class ConfirmResult:
    agent: str
    confirmed: bool
    detail: str = ""
    is_fallback: bool = False   # True = echo/proxy, bukan source independen
    is_active: bool = True      # False = agent off / no data

    def __post_init__(self) -> None:
        # Satu jalur: detail legacy "off/no data" → is_active=False (tests + callers)
        if self.detail in {
            "agent off", "no data", "no binance data", "no xref data",
            "no oi", "no oi delta",
        }:
            self.is_active = False


@dataclass
class TimingResult:
    entry_low: float
    entry_high: float
    stop_loss: float
    tp1: float
    tp2: float
    rr: float
    base_confidence: float
    atr: float
    sl_basis: str = "atr"       # "atr" | "structure" | "structure_widened_min_risk"
    entry_basis: str = "atr"    # "atr" | "structure"
    # R-jarak ke swing struktur berikutnya di arah trade (0 = tidak ada / jalur ATR).
    # Hanya dipakai gate Tier A; TP/RR yang dieksekusi TIDAK berubah karenanya.
    tp2_market_r: float = 0.0


def _p_threshold(history: list[float], p: float, cold_default_abs: float | None = None) -> float:
    """Percentile threshold; cold-start blend → warm (hindari lonjakan di N=MIN)."""
    n = len(history)
    if n == 0:
        return float(cold_default_abs) if cold_default_abs is not None else 0.0
    p_thr = percentile(history, p)
    if cold_default_abs is None:
        return p_thr
    # Blend sampai 2×MIN — hindari lonjakan di N=30
    blend_until = MIN_SAMPLE_DYNAMIC * 2
    if n >= blend_until:
        return p_thr
    w = n / float(blend_until)
    return cold_default_abs * (1.0 - w) + p_thr * w


def funding_direction_bias(funding_rate: float) -> str:
    """Funding positif = crowded long → bias SHORT (long squeeze). Negatif = crowded short → bias LONG (short squeeze)."""
    if funding_rate > 0:
        return "SHORT"
    if funding_rate < 0:
        return "LONG"
    return "NEUTRAL"


# ----- Observability: magnitude funding & regime volume universe -----
# Breadth (berapa simbol positif) dan magnitude (seberapa besar rate) adalah
# dua metrik berbeda. Helper ini memberi label magnitude yang deterministik
# supaya brief/LLM tidak perlu menebak arti "tinggi".
# Hyperliquid membayar funding per JAM; band di bawah didefinisikan per 8 jam
# (konvensi umum) lalu dikonversi.

FUNDING_PERIODS_PER_8H = 8            # 1 periode HL = 1 jam → 8 periode = 8h
FUNDING_BAND_EXTREME_8H = 0.0005      # |rate| > 0.05% / 8h → EKSTRIM
FUNDING_BAND_HIGH_8H = 0.0001         # |rate| > 0.01% / 8h → TINGGI, selain itu FLAT
FUNDING_CROWD_8H = 0.0003             # |rate| ≥ 0.03% / 8h = RAMAI (satu ambang: Breadth & Explorer)
UNIVERSE_VOL_BASELINE_DAYS = 7
UNIVERSE_VOL_MIN_SAMPLES = 48         # ~4 jam snapshot 5-menit sebagai baseline minimum
UNIVERSE_VOL_TIPIS_RATIO = 0.5        # < 50% baseline → TIPIS
UNIVERSE_VOL_MENURUN_RATIO = 0.8      # < 80% baseline → MENURUN
UNIVERSE_VOL_TINGGI_RATIO = 1.5        # ≥ 150% baseline → TINGGI (lonjakan, bukan rutin)


def funding_magnitude_label(avg_rate_hourly: float) -> tuple[str, str]:
    """Label magnitude dari rata-rata funding per jam.

    Return (mag, side): mag ∈ {EKSTRIM, TINGGI, FLAT}, side ∈ {LONG, SHORT, NETRAL}.
    FLAT simetris (positif/negatif kecil = netral); arah breadth dibaca terpisah.
    """
    per_8h = abs(avg_rate_hourly) * FUNDING_PERIODS_PER_8H
    if per_8h > FUNDING_BAND_EXTREME_8H:
        mag = "EKSTRIM"
    elif per_8h > FUNDING_BAND_HIGH_8H:
        mag = "TINGGI"
    else:
        return "FLAT", "NETRAL"
    side = "LONG" if avg_rate_hourly > 0 else "SHORT"
    return mag, side


def funding_snapshot_summary(rates: list[float]) -> dict:
    """Ringkas satu snapshot funding universe: avg, median, avg per 8h (%), label magnitude.

    mag/side dari MEDIAN (tahan outlier). avg_8h_pct tetap ada untuk deteksi outlier.
    """
    n = len(rates)
    if n == 0:
        return {
            "n": 0, "avg_hourly": 0.0, "median_hourly": 0.0,
            "avg_8h_pct": 0.0, "median_8h_pct": 0.0,
            "mag": "FLAT", "side": "NETRAL",
        }
    avg = sum(rates) / n
    ordered = sorted(float(x) for x in rates)
    mid = n // 2
    med = ordered[mid] if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    # Label dari median — jangan biarkan 1 outlier menarik "magnitude tinggi"
    mag, side = funding_magnitude_label(med)
    return {
        "n": n,
        "avg_hourly": avg,
        "median_hourly": med,
        "avg_8h_pct": avg * FUNDING_PERIODS_PER_8H * 100.0,
        "median_8h_pct": med * FUNDING_PERIODS_PER_8H * 100.0,
        "mag": mag,
        "side": side,
    }


SQUEEZE_MIN_RAMAI = 3  # di bawah jumlah ini, breadth ramai dianggap belum cukup untuk skor breadth
SQUEEZE_MICRO_MIN_SCORE = 3  # blueprint: sapuan+OI-reset+funding+flow ≥3/4 untuk FS


def squeeze_confidence_score(
    breadth_long_pct: float,
    mag: str,
    volume_label: str,
    *,
    n_symbols: int = 0,
) -> dict:
    """Skor konteks squeeze 0–3 (bukan sinyal entry).

    +1 breadth ≥70% long ATAU ≤30% long (sisi padat). breadth_long_pct = persen long
       DI ANTARA koin ramai (≥ FUNDING_CROWD_8H), bukan dari semua koin — baseline +0.01% tidak dihitung
    +1 magnitude TINGGI/EKSTRIM (bukan FLAT)
    +1 volume bukan TIPIS dan ada data

    Sample tipis (n < 10) → skor tetap dihitung tapi flag thin_sample=True.
    """
    mag_u = (mag or "FLAT").upper()
    vol_u = (volume_label or "").upper()
    pts = 0
    reasons: list[str] = []
    long_pct = float(breadth_long_pct or 0.0)
    if long_pct >= 70.0:
        pts += 1
        reasons.append("breadth long padat")
    elif long_pct <= 30.0 and n_symbols > 0:
        pts += 1
        reasons.append("breadth short padat")
    if mag_u in ("TINGGI", "EKSTRIM"):
        pts += 1
        reasons.append(f"magnitude {mag_u.lower()}")
    if vol_u and vol_u not in ("TIPIS",) and "BELUM" not in vol_u and vol_u != "DATA BASI":
        if vol_u in ("NORMAL", "MENURUN", "TINGGI") or (
            vol_u and not vol_u.startswith("BELUM")
        ):
            # hanya +1 jika label volume valid & bukan TIPIS
            if vol_u != "TIPIS" and "belum" not in vol_u.lower():
                if vol_u in ("NORMAL", "MENURUN", "TINGGI"):
                    pts += 1
                    reasons.append(f"volume {vol_u.lower()}")
    thin = int(n_symbols or 0) > 0 and int(n_symbols) < 10
    label = {0: "LEMAH", 1: "LEMAH", 2: "SEDANG", 3: "KUAT"}.get(pts, "LEMAH")
    if pts <= 1:
        label = "LEMAH"
    elif pts == 2:
        label = "SEDANG"
    else:
        label = "KUAT"
    return {
        "score": pts,
        "max": 3,
        "label": label,
        "reasons": reasons,
        "thin_sample": thin,
    }



SQUEEZE_WATCH_MIN_SCORE = 2          # skor konteks ≥2 (SEDANG/KUAT) baru pantas alert
SQUEEZE_WATCH_BUCKET_SEC = 4 * 3600  # 1 alert / sisi / 4 jam
SQUEEZE_WATCH_PRESSURE_MIN = 4       # top pressure ikut disebut di body


def evaluate_squeeze_watch(memory: "MemoryEngine | None") -> dict | None:
    """Pantau konteks squeeze/covering → payload alert (bukan sinyal entry).

    Syarat (semua data real dari DB/runtime):
      • skor squeeze ≥ SQUEEZE_WATCH_MIN_SCORE (breadth padat + mag/vol)
      • sisi crowd jelas LONG atau SHORT
    Bonus konteks: OI anchor turun (covering) / pressure top skor tinggi.

    Return dict siap JSON, atau None. Caller boleh set runtime pending.
    Fail-soft total.
    """
    if memory is None or not getattr(memory, "_conn", None):
        return None
    try:
        end = now_utc()
        start = end - timedelta(hours=6.0)
        rows = memory._conn.execute(
            "SELECT symbol, rate FROM metric_funding "
            "WHERE recorded_at >= ? ORDER BY recorded_at DESC",
            (start.isoformat(),),
        ).fetchall()
    except Exception:
        return None
    # unique latest rate per symbol
    seen: dict[str, float] = {}
    for r in rows or []:
        try:
            sym = str(r["symbol"] or "")
            rate = float(r["rate"])
        except (KeyError, TypeError, ValueError):
            continue
        if sym and sym not in seen:
            seen[sym] = rate
    if len(seen) < 8:
        return None
    rates = list(seen.values())
    rates8 = [x * FUNDING_PERIODS_PER_8H * 100.0 for x in rates]
    # Crowd di antara koin ramai (sama definisi Breadth)
    thr = FUNDING_CROWD_8H * 100.0  # 0.03%/8h default as pct
    try:
        # adaptive thr mirror: floor FUNDING_CROWD_8H
        abs_r = sorted(abs(x) for x in rates8)
        if abs_r:
            thr = max(FUNDING_CROWD_8H * 100.0, abs_r[max(0, int(len(abs_r) * 0.7) - 1)] * 0.5)
            thr = max(FUNDING_CROWD_8H * 100.0, min(thr, 0.15))
    except Exception:
        thr = FUNDING_CROWD_8H * 100.0
    ramai_l = sum(1 for x in rates8 if x >= thr)
    ramai_s = sum(1 for x in rates8 if x <= -thr)
    ramai_n = ramai_l + ramai_s
    if ramai_n < 3:
        return None
    long_pct = 100.0 * ramai_l / ramai_n
    if ramai_l >= ramai_s * 2 and ramai_l >= 3:
        crowd = "LONG"
    elif ramai_s >= ramai_l * 2 and ramai_s >= 3:
        crowd = "SHORT"
    else:
        return None  # belum padat jelas — jangan alert

    mag, _side = funding_magnitude_label(sum(rates) / len(rates))
    # volume label
    try:
        uvol = universe_volume_regime(memory) or {}
        vol_lab = str(uvol.get("label") or "")
    except Exception:
        vol_lab = ""
    sq = squeeze_confidence_score(long_pct, mag, vol_lab, n_symbols=len(seen))
    if int(sq.get("score") or 0) < SQUEEZE_WATCH_MIN_SCORE:
        return None

    # OI covering
    oi_note = None
    oi_pct = None
    try:
        anc = memory.get_last_anchor() if hasattr(memory, "get_last_anchor") else None
        if not anc:
            anc = "BTC"
        oi = anchor_oi_delta_pct(memory, str(anc), lookback_hours=24.0)
        if oi and oi.get("oi_delta_pct") is not None:
            oi_pct = float(oi["oi_delta_pct"])
            if crowd == "SHORT" and oi_pct < -0.5:
                oi_note = f"{anc} OI {oi_pct:+.1f}% · short covering"
            elif crowd == "LONG" and oi_pct < -0.5:
                oi_note = f"{anc} OI {oi_pct:+.1f}% · long flush"
            elif crowd == "SHORT" and oi_pct > 0.5:
                oi_note = f"{anc} OI {oi_pct:+.1f}% · short masih nambah"
            elif crowd == "LONG" and oi_pct > 0.5:
                oi_note = f"{anc} OI {oi_pct:+.1f}% · long masih nambah"
    except Exception:
        pass

    # Pressure tops (arah lawan crowd = squeeze candidate)
    tops: list[dict] = []
    try:
        for r in rank_perp_screener(memory, top_n=8):
            sc = int(r.get("score") or 0)
            if sc < SQUEEZE_WATCH_PRESSURE_MIN:
                continue
            d = str(r.get("direction") or "")
            # short padat → kandidat short-squeeze = pressure LONG
            if crowd == "SHORT" and d == "LONG":
                tops.append(r)
            elif crowd == "LONG" and d == "SHORT":
                tops.append(r)
    except Exception:
        tops = []

    side = "short_squeeze" if crowd == "SHORT" else "long_squeeze"
    # Fase OI — jangan samakan "covering" dengan "leverage nambah"
    covering = bool(oi_note and ("covering" in (oi_note or "") or "flush" in (oi_note or "")))
    building = bool(oi_note and ("masih nambah" in (oi_note or "")))
    if covering:
        phase = "covering"
    elif building:
        phase = "building"
    else:
        phase = "crowded"

    sc = int(sq["score"])
    # Alarm pas:
    #  • covering (OI turun) → skor ≥2
    #  • building (OI naik) → skor ≥3 ATAU pressure top ≥4
    #  • crowded tanpa OI jelas → skor ≥3 saja
    if phase == "covering":
        if sc < SQUEEZE_WATCH_MIN_SCORE:
            return None
    elif phase == "building":
        if sc < 3 and not tops:
            return None
    else:
        if sc < 3 and not tops:
            return None
        if sc < SQUEEZE_WATCH_MIN_SCORE:
            return None

    return {
        "side": side,
        "phase": phase,
        "crowd": crowd,
        "score": sc,
        "max": int(sq["max"]),
        "label": str(sq.get("label") or ""),
        "reasons": list(sq.get("reasons") or [])[:4],
        "ramai_long": ramai_l,
        "ramai_short": ramai_s,
        "oi_note": oi_note,
        "oi_pct": oi_pct,
        "tops": [
            {
                "symbol": str(t.get("symbol")),
                "score": int(t.get("score") or 0),
                "direction": str(t.get("direction") or ""),
            }
            for t in tops[:4]
        ],
        "ts": time.time(),
    }


def maybe_queue_squeeze_watch(memory: "MemoryEngine | None") -> bool:
    """Evaluasi + antre alert (runtime) dengan dedup 4 jam / sisi. True bila di-queue."""
    if memory is None:
        return False
    try:
        payload = evaluate_squeeze_watch(memory)
    except Exception as e:
        logger.debug("evaluate_squeeze_watch fail-soft: %s", type(e).__name__)
        return False
    if not payload:
        return False
    side = str(payload.get("side") or "na")
    bucket = int(time.time() // SQUEEZE_WATCH_BUCKET_SEC)
    phase = str(payload.get("phase") or "crowded")
    dedup = f"squeeze_watch:{side}:{phase}:{bucket}"
    try:
        if not memory.claim_alert(dedup, reason="squeeze_watch"):
            return False
    except Exception:
        pass
    try:
        memory.set_runtime("squeeze_watch_pending", json.dumps(payload, ensure_ascii=False))
        logger.info(
            "⚡ squeeze watch queued · %s · score %s/%s · ramai L%s/S%s",
            side, payload.get("score"), payload.get("max"),
            payload.get("ramai_long"), payload.get("ramai_short"),
        )
        return True
    except Exception as e:
        logger.debug("queue squeeze_watch fail-soft: %s", type(e).__name__)
        return False


def anchor_oi_delta_pct(
    memory: "MemoryEngine | None",
    symbol: str,
    *,
    lookback_hours: float = 24.0,
) -> dict | None:
    """ΔOI % anchor dari metric_oi (snapshot tertua vs terbaru dalam lookback).

    Fail-soft → None jika data kurang dari 2 titik. Tidak memakai buffer
    monotonic supaya bisa dipanggil dari UI tanpa warm state.
    """
    if memory is None or not getattr(memory, "_conn", None) or not symbol:
        return None
    try:
        end = now_utc()
        start = end - timedelta(hours=lookback_hours)
        rows = memory._conn.execute(
            "SELECT value, recorded_at FROM metric_oi "
            "WHERE symbol = ? AND recorded_at >= ? AND recorded_at <= ? "
            "ORDER BY recorded_at ASC",
            (symbol, start.isoformat(), end.isoformat()),
        ).fetchall()
    except Exception:
        return None
    if len(rows) < 2:
        return None
    try:
        oi0 = float(rows[0]["value"] or 0.0)
        oi1 = float(rows[-1]["value"] or 0.0)
    except (TypeError, ValueError, KeyError):
        return None
    if oi0 <= 0 or oi1 <= 0:
        return None
    pct = (oi1 - oi0) / oi0 * 100.0
    return {
        "symbol": symbol,
        "oi_delta_pct": pct,
        "n": len(rows),
        "label": "naik" if pct > 0.5 else ("turun" if pct < -0.5 else "datar"),
    }




def batch_oi_delta_pct(
    memory: "MemoryEngine | None",
    *,
    lookback_hours: float = 24.0,
    symbols: list[str] | None = None,
) -> dict[str, dict]:
    """ΔOI % 24 jam untuk banyak simbol — 1 query, bukan N× round-trip.

    Return {SYM: {oi_delta_pct, label, n}}. Manusia tidak bisa menghitung
    ini real-time untuk 100+ perp; bot yang merangkum tekanan leverage.
    """
    out: dict[str, dict] = {}
    if memory is None or not getattr(memory, "_conn", None):
        return out
    try:
        end = now_utc()
        start = end - timedelta(hours=float(lookback_hours))
        rows = memory._conn.execute(
            "SELECT symbol, value, recorded_at FROM metric_oi "
            "WHERE recorded_at >= ? AND recorded_at <= ? "
            "ORDER BY symbol ASC, recorded_at ASC",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    except Exception:
        return out
    first: dict[str, float] = {}
    last: dict[str, float] = {}
    counts: dict[str, int] = {}
    for r in rows:
        try:
            sym = str(r["symbol"] or "").upper()
            val = float(r["value"] or 0.0)
        except (TypeError, ValueError, KeyError):
            continue
        if not sym or val <= 0:
            continue
        if symbols is not None and sym not in symbols and sym.lower() not in {
            s.lower() for s in symbols
        }:
            continue
        counts[sym] = counts.get(sym, 0) + 1
        if sym not in first:
            first[sym] = val
        last[sym] = val
    for sym, oi0 in first.items():
        oi1 = last.get(sym, oi0)
        n = counts.get(sym, 0)
        if n < 2 or oi0 <= 0:
            continue
        pct = (oi1 - oi0) / oi0 * 100.0
        out[sym] = {
            "symbol": sym,
            "oi_delta_pct": pct,
            "n": n,
            "label": "naik" if pct > 0.5 else ("turun" if pct < -0.5 else "datar"),
        }
    return out


# Ambang skoring pressure (bukan indikator TA — pure derivatives microstructure)
PRESSURE_MIN_SCORE = 2          # di bawah ini tidak masuk watchlist
PRESSURE_OI_MOVE_PCT = 1.0      # |ΔOI| ≥1% 24 jam baru dihitung
PRESSURE_LIQ_MIN_USD = 50_000.0  # total liq 24h minimum per koin
PRESSURE_LIQ_DOM = 1.5          # satu sisi ≥1.5× sisi lain


def perp_pressure_score(
    *,
    symbol: str,
    rate_hourly: float,
    oi_delta_pct: float | None = None,
    liq_long_usd: float = 0.0,
    liq_short_usd: float = 0.0,
    flow_imbalance: float | None = None,
    crowd_thr_pct8: float | None = None,
) -> dict:
    """Skor tekanan perpetual 0–5 — data yang susah dihitung manual.

    Komponen (masing-masing max +1):
      1) Funding band TINGGI/EKSTRIM
      2) Funding di atas ambang ramai (crowd)
      3) OI 24j searah skenario leverage (build / flush)
      4) Likuidasi realized dominan (satu sisi)
      5) CVD/taker flow searah skenario squeeze

    direction = sisi yang *rawan disapu* (LONG padat → bias SHORT / long-squeeze).
    """
    sym = str(symbol or "").upper()
    rate = float(rate_hourly or 0.0)
    mag, side = funding_magnitude_label(rate)
    per8 = abs(rate) * FUNDING_PERIODS_PER_8H * 100.0
    thr = float(crowd_thr_pct8) if crowd_thr_pct8 is not None else float(FUNDING_CROWD_8H) * 100.0

    score = 0
    bits: list[str] = []
    # Arah squeeze: crowded long → long squeeze (harga turun / bias SHORT)
    if rate > 0:
        squeeze_side = "SHORT"  # long padat
        crowd_label = "long padat"
    elif rate < 0:
        squeeze_side = "LONG"
        crowd_label = "short padat"
    else:
        squeeze_side = "NEUTRAL"
        crowd_label = "netral"

    if mag in ("TINGGI", "EKSTRIM"):
        score += 1
        bits.append(f"funding_{mag.lower()}")

    if per8 >= thr and rate != 0:
        score += 1
        bits.append("crowd")

    # OI: leverage build vs flush
    if oi_delta_pct is not None and abs(float(oi_delta_pct)) >= PRESSURE_OI_MOVE_PCT:
        oi = float(oi_delta_pct)
        if rate > 0 and oi > 0:
            score += 1
            bits.append("oi_build_long")  # long tambah leverage
        elif rate > 0 and oi < 0:
            score += 1
            bits.append("oi_flush_long")  # long sedang keluar
        elif rate < 0 and oi > 0:
            score += 1
            bits.append("oi_build_short")
        elif rate < 0 and oi < 0:
            score += 1
            bits.append("oi_flush_short")

    lu, su = float(liq_long_usd or 0.0), float(liq_short_usd or 0.0)
    tot = lu + su
    if tot >= PRESSURE_LIQ_MIN_USD:
        if lu >= su * PRESSURE_LIQ_DOM:
            score += 1
            bits.append("liq_long_dom")
        elif su >= lu * PRESSURE_LIQ_DOM:
            score += 1
            bits.append("liq_short_dom")

    if flow_imbalance is not None:
        try:
            fi = float(flow_imbalance)
        except (TypeError, ValueError):
            fi = 0.0
        # CVD searah squeeze: long padat → harap jual agresif (fi < 0) untuk konfirmasi dump
        if squeeze_side == "SHORT" and fi <= -HL_TRADE_FLOW_MIN_IMBALANCE:
            score += 1
            bits.append("cvd_sell")
        elif squeeze_side == "LONG" and fi >= HL_TRADE_FLOW_MIN_IMBALANCE:
            score += 1
            bits.append("cvd_buy")

    # Makna manusiawi (bukan sinyal entry) — selaras arah squeeze (warna UI)
    # 🔴 direction=SHORT = long padat / rawan long-squeeze (harga turun)
    # 🟢 direction=LONG  = short padat / rawan short-squeeze (harga naik)
    meaning_parts: list[str] = []
    if "oi_build_long" in bits:
        meaning_parts.append("leverage long menambah · rawan long squeeze")
    elif "oi_flush_long" in bits:
        meaning_parts.append("long sedang flush · tekanan bisa berlanjut atau habis")
    elif "oi_build_short" in bits:
        meaning_parts.append("leverage short menambah · rawan short squeeze")
    elif "oi_flush_short" in bits:
        meaning_parts.append("short sedang menutup · squeeze short mungkin jalan")
    if "liq_long_dom" in bits:
        if squeeze_side == "SHORT":
            meaning_parts.append("long sudah banyak dilikuidasi · flush jalan")
        elif squeeze_side == "LONG":
            meaning_parts.append("long ke-liq · short padat masih bisa squeeze naik")
        else:
            meaning_parts.append("long sudah banyak dilikuidasi")
    elif "liq_short_dom" in bits:
        if squeeze_side == "LONG":
            meaning_parts.append("short sudah banyak dilikuidasi · squeeze jalan/lanjut")
        elif squeeze_side == "SHORT":
            meaning_parts.append("short ke-liq · long padat — pantau apakah long ikut flush")
        else:
            meaning_parts.append("short sudah banyak dilikuidasi")
    if "cvd_sell" in bits:
        meaning_parts.append("taker jual dominan")
    elif "cvd_buy" in bits:
        meaning_parts.append("taker beli dominan")
    if not meaning_parts and score > 0:
        meaning_parts.append(f"{crowd_label} · pantau struktur harga")
    meaning = " · ".join(meaning_parts) if meaning_parts else "tekanan lemah"

    return {
        "symbol": sym,
        "score": min(int(score), 5),
        "direction": squeeze_side,
        "bits": bits,
        "meaning": meaning,
        "funding_pct8": per8 if rate >= 0 else -per8,
        "mag": mag,
        "crowd_label": crowd_label,
    }


def rank_perp_screener(
    memory: "MemoryEngine | None",
    *,
    top_n: int = 8,
    lookback_hours: float = 24.0,
) -> list[dict]:
    """Watchlist tekanan perp — ranking skor 0–5 dari funding+OI+liq (+flow bila live).

    Hanya menampilkan score ≥ PRESSURE_MIN_SCORE. Fail-soft → [].
    """
    if memory is None:
        return []
    # Funding universe
    try:
        rows = memory._conn.execute(
            "SELECT symbol, rate FROM ("
            "  SELECT symbol, rate, recorded_at,"
            "    ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY recorded_at DESC) AS rn"
            "  FROM metric_funding WHERE recorded_at >= ?"
            ") t WHERE rn = 1",
            ((now_utc() - timedelta(hours=6)).isoformat(),),
        ).fetchall() if getattr(memory, "_conn", None) else []
    except Exception:
        # fallback: no window function — simple latest via Python
        rows = []
        try:
            from collections import defaultdict
            raw = memory._conn.execute(
                "SELECT symbol, rate, recorded_at FROM metric_funding "
                "WHERE recorded_at >= ? ORDER BY recorded_at DESC",
                ((now_utc() - timedelta(hours=6)).isoformat(),),
            ).fetchall()
            seen = set()
            for r in raw:
                s = str(r["symbol"] or "").upper()
                if s in seen:
                    continue
                seen.add(s)
                rows.append(r)
        except Exception:
            return []

    rates: dict[str, float] = {}
    for r in rows:
        try:
            sym = str(r["symbol"] or "").upper()
            rates[sym] = float(r["rate"] or 0.0)
        except (TypeError, ValueError, KeyError):
            continue
    if not rates:
        return []

    # Ambang crowd dari distribusi rate
    rates8 = [abs(v) * FUNDING_PERIODS_PER_8H * 100.0 for v in rates.values()]
    try:
        thr = float(FUNDING_CROWD_8H) * 100.0
        # adaptive floor: max(floor, p70 of abs) light — keep simple floor
        if rates8:
            sorted_r = sorted(rates8)
            p70 = sorted_r[int(0.7 * (len(sorted_r) - 1))]
            thr = max(thr, min(p70, thr * 3))
    except Exception:
        thr = float(FUNDING_CROWD_8H) * 100.0

    oi_map = batch_oi_delta_pct(memory, lookback_hours=lookback_hours)

    # Liq per symbol 24h
    liq_map: dict[str, tuple[float, float]] = {}
    try:
        if hasattr(memory, "get_liquidation_summary"):
            s24 = memory.get_liquidation_summary(
                now_utc() - timedelta(hours=24), top_n=200,
            )
            for item in (s24.get("top") or []):
                # top items: (sym, long_usd, short_usd) or dict
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    liq_map[str(item[0]).upper()] = (float(item[1]), float(item[2]))
                elif isinstance(item, dict):
                    liq_map[str(item.get("symbol") or "").upper()] = (
                        float(item.get("long_usd") or 0),
                        float(item.get("short_usd") or 0),
                    )
    except Exception:
        liq_map = {}

    # Optional live flow (may be empty offline)
    flow_fn = None
    try:
        buf = get_hl_trade_flow_buffer()
        flow_fn = buf.get_imbalance
    except Exception:
        flow_fn = None

    ranked: list[dict] = []
    for sym, rate in rates.items():
        oi = oi_map.get(sym) or oi_map.get(sym.upper())
        oi_pct = float(oi["oi_delta_pct"]) if oi else None
        lu, su = liq_map.get(sym, (0.0, 0.0))
        fi = None
        if flow_fn is not None:
            try:
                fi = flow_fn(sym)
            except Exception:
                fi = None
        row = perp_pressure_score(
            symbol=sym,
            rate_hourly=rate,
            oi_delta_pct=oi_pct,
            liq_long_usd=lu,
            liq_short_usd=su,
            flow_imbalance=fi,
            crowd_thr_pct8=thr,
        )
        if row["score"] >= PRESSURE_MIN_SCORE:
            if oi_pct is not None:
                row["oi_delta_pct"] = oi_pct
            ranked.append(row)

    ranked.sort(key=lambda x: (-x["score"], -abs(float(x.get("funding_pct8") or 0))))
    return ranked[: max(1, int(top_n))]



def universe_volume_regime(memory: "MemoryEngine | None") -> dict:
    """Bandingkan total volume 24h universe snapshot terbaru vs median N hari.

    Baseline mengecualikan 2 jam terakhir supaya penurunan terbaru tidak
    ikut menggeser baseline. Kurang sampel → label jujur 'belum cukup data'.
    """
    empty = {"label": "belum ada data", "ratio": None, "n": 0, "latest": None, "baseline": None}
    conn = getattr(memory, "_conn", None) if memory is not None else None
    if conn is None:
        return empty
    try:
        now = now_utc()
        latest = conn.execute(
            "SELECT recorded_at, total_ntl_vlm FROM metric_universe_volume "
            "ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
        if latest is None:
            return empty
        if str(latest["recorded_at"]) < (now - timedelta(minutes=30)).isoformat():
            return {**empty, "label": "data basi"}
        base_rows = conn.execute(
            "SELECT total_ntl_vlm FROM metric_universe_volume "
            "WHERE recorded_at >= ? AND recorded_at < ?",
            (
                (now - timedelta(days=UNIVERSE_VOL_BASELINE_DAYS)).isoformat(),
                (now - timedelta(hours=2)).isoformat(),
            ),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return empty
    vals = [float(r["total_ntl_vlm"] or 0.0) for r in base_rows]
    latest_v = float(latest["total_ntl_vlm"] or 0.0)
    if len(vals) < UNIVERSE_VOL_MIN_SAMPLES:
        return {**empty, "label": f"belum cukup data ({len(vals)}/{UNIVERSE_VOL_MIN_SAMPLES})",
                "n": len(vals), "latest": latest_v}
    baseline = statistics.median(vals)
    if baseline <= 0:
        return {**empty, "n": len(vals), "latest": latest_v}
    ratio = latest_v / baseline
    if ratio < UNIVERSE_VOL_TIPIS_RATIO:
        label = "TIPIS"
    elif ratio < UNIVERSE_VOL_MENURUN_RATIO:
        label = "MENURUN"
    elif ratio >= UNIVERSE_VOL_TINGGI_RATIO:
        label = "TINGGI"
    else:
        label = "NORMAL"
    return {"label": label, "ratio": ratio, "n": len(vals),
            "latest": latest_v, "baseline": baseline}


UNIVERSE_FLOW_LAG_H = 1.0          # jendela perbandingan: 1 jam terakhir
UNIVERSE_FLOW_MATCH_MIN = 15.0     # toleransi pencocokan snapshot (menit)
UNIVERSE_FLOW_WIN_MIN = 30.0       # sampel historis: ±30 menit di sekitar jam yang sama tiap hari
UNIVERSE_FLOW_STEP_MIN = 5.0
UNIVERSE_FLOW_MIN_SAMPLES = 24
# Ambang = PERSENTIL terhadap riwayat jam yang sama, bukan angka tetap. Skala ikut data.
UNIVERSE_FLOW_RANK_RAMAI = 80.0
UNIVERSE_FLOW_RANK_SEPI = 20.0


def universe_flow_regime(memory: "MemoryEngine | None", now: datetime | None = None) -> dict:
    """Volume 1 jam terakhir universe vs jam yang sama 7 hari terakhir — live dan adaptif.

    R(t) = volume 24 jam universe (metric_universe_volume).
    Δ(t) = R(t) − R(t−1 jam) = volume 1 jam terakhir − volume jam yang sama kemarin.
    Δ sekarang dibandingkan dengan Δ pada jam yang sama (±30 menit) di 7 hari sebelumnya:
    persentil ≥80 → RAMAI, ≤20 → SEPI, selain itu NORMAL. Kurang sampel → label jujur.
    Return dict: label ('RAMAI'|'NORMAL'|'SEPI'|'data basi'|'belum cukup data (..)'|'belum ada data'),
    rank (0–100), n (jumlah sampel historis), delta (Δ sekarang).
    """
    empty = {"label": "belum ada data", "rank": None, "n": 0, "delta": None}
    conn = getattr(memory, "_conn", None) if memory is not None else None
    if conn is None:
        return empty
    now = now or now_utc()
    try:
        rows = conn.execute(
            "SELECT recorded_at, total_ntl_vlm FROM metric_universe_volume "
            "WHERE recorded_at >= ? ORDER BY recorded_at",
            ((now - timedelta(days=UNIVERSE_VOL_BASELINE_DAYS + 1)).isoformat(),),
        ).fetchall()
    except Exception:  # noqa: BLE001 — fail-soft
        return empty
    series: list[tuple[datetime, float]] = []
    for r in rows:
        try:
            series.append((datetime.fromisoformat(str(r["recorded_at"])), float(r["total_ntl_vlm"] or 0.0)))
        except (ValueError, TypeError):
            continue
    if not series:
        return empty
    if series[-1][0] < now - timedelta(minutes=30):
        return {**empty, "label": "data basi"}
    times = [t for t, _ in series]

    def _r_at(t: datetime) -> float | None:
        i = bisect.bisect_left(times, t)
        cands = [j for j in (i - 1, i) if 0 <= j < len(times)]
        if not cands:
            return None
        j = min(cands, key=lambda k: abs((times[k] - t).total_seconds()))
        if abs((times[j] - t).total_seconds()) > UNIVERSE_FLOW_MATCH_MIN * 60.0:
            return None
        return series[j][1]

    def _delta_at(t: datetime) -> float | None:
        r_now = _r_at(t)
        r_prev = _r_at(t - timedelta(hours=UNIVERSE_FLOW_LAG_H))
        if r_now is None or r_prev is None:
            return None
        return r_now - r_prev

    cur = _delta_at(now)
    if cur is None:
        return {**empty, "label": "data belum cukup"}
    hist: list[float] = []
    offsets = [UNIVERSE_FLOW_STEP_MIN * k
               for k in range(-int(UNIVERSE_FLOW_WIN_MIN // UNIVERSE_FLOW_STEP_MIN),
                              int(UNIVERSE_FLOW_WIN_MIN // UNIVERSE_FLOW_STEP_MIN) + 1)]
    for d in range(1, UNIVERSE_VOL_BASELINE_DAYS + 1):
        base = now - timedelta(days=d)
        for off in offsets:
            v = _delta_at(base + timedelta(minutes=off))
            if v is not None:
                hist.append(v)
    n = len(hist)
    if n < UNIVERSE_FLOW_MIN_SAMPLES:
        return {**empty, "label": f"belum cukup data ({n}/{UNIVERSE_FLOW_MIN_SAMPLES})",
                "n": n, "delta": cur}
    rank = 100.0 * sum(1 for h in hist if h < cur) / n
    if rank >= UNIVERSE_FLOW_RANK_RAMAI:
        label = "RAMAI"
    elif rank <= UNIVERSE_FLOW_RANK_SEPI:
        label = "SEPI"
    else:
        label = "NORMAL"
    return {"label": label, "rank": rank, "n": n, "delta": cur}


# ----- L1: Funding Agent -----

def funding_agent(
    asset: AssetCtx,
    memory: "MemoryEngine | None",
    p_value: float = FUNDING_P_DEFAULT,
) -> TriggerHit | None:
    """
    Fire kalau abs(funding) > P{p} historis per symbol (§II.3 Kategori B)
    DAN magnitude absolut bukan FLAT (hindari ekstrem relatif koin sepi).
    Cold-start: threshold abs 0.03% per 8h (≈0.0003) sebagai jembatan D.
    """
    hist = memory.get_funding_history(asset.symbol) if memory else []
    # funding HL sudah dalam bentuk rate (mis. 0.0001 = 0.01%)
    cold = FUNDING_COLD_START_ABS
    thr = _p_threshold([abs(x) for x in hist], p_value, cold_default_abs=cold)
    val = abs(asset.funding)
    if val <= thr:
        return None
    # Absolut magnitude: ekstrem relatif (P95 koin sepi) tanpa rate mahal
    # sering noise. FLAT /8h = jangan fire FUNDING_SQUEEZE.
    mag, _side = funding_magnitude_label(float(asset.funding))
    if mag == "FLAT":
        # Ekstrem relatif (P-hist) tanpa rate absolut mahal = noise printer
        logger.debug(
            "%s funding_flat_abs · rate=%.6g thr=%.6g — skip FS",
            asset.symbol, float(asset.funding), thr,
        )
        return None
    # strength: seberapa jauh di atas threshold, cap 1.0
    strength = clamp((val - thr) / thr if thr > 0 else 1.0, 0.0, 1.0)
    # Fresh flip ke ekstrem = alpha (crowding baru), BUKAN diskoun.
    # Konsistensi 3 sample searah → sedikit boost (crowding mature).
    if memory:
        consistency = memory.get_funding_history(asset.symbol, lookback_days=1)
        if len(consistency) >= 3:
            last3 = consistency[-3:]
            same_sign = (
                all(x > 0 for x in last3)
                if asset.funding > 0
                else all(x < 0 for x in last3)
            )
            if same_sign:
                strength = clamp(strength * 1.1, 0.0, 1.0)
            # else: keep full strength — flip ke ekstrem tetap valid
    return TriggerHit(
        symbol=asset.symbol,
        trigger_type="funding_extreme",
        strength=strength,
        direction_bias=funding_direction_bias(asset.funding),
        raw_value=asset.funding,
        threshold=thr if asset.funding >= 0 else -thr,
        setup_type="FUNDING_SQUEEZE",
    )


# ----- L1: Liquidation / Cascade Agent -----

def cascade_agent(
    symbol: str,
    cascade_usd_5m: float,
    memory: "MemoryEngine | None",
    p_value: float = CASCADE_P_DEFAULT,
    day_ntl_vlm: float = 0.0,
) -> TriggerHit | None:
    """
    Fire kalau cascade 5m > max(P90 histori, floor).
    Floor = max($5M, 0.1% day volume) — altcoin kecil tidak noise, BTC tidak noise.
    """
    hist = memory.get_cascade_history(symbol) if memory else []
    # 0.02% day volume — BTC ~$10M, altcoin tetap di floor $5M
    vol_ratio = float(os.environ.get("CRYPTONE_CASCADE_VOL_RATIO") or "0.0002")
    vol_floor = max(CASCADE_ABS_FLOOR_USD, float(day_ntl_vlm or 0) * vol_ratio)
    thr_p = _p_threshold(hist, p_value, cold_default_abs=vol_floor)
    thr = max(thr_p, vol_floor)
    if cascade_usd_5m <= thr:
        return None
    strength = clamp(
        (cascade_usd_5m - thr) / thr if thr > 0 else 1.0, 0.0, 1.0
    )
    return TriggerHit(
        symbol=symbol,
        trigger_type="cascade",
        strength=strength,
        direction_bias="NEUTRAL",  # arah dari side cascade di pipeline
        raw_value=cascade_usd_5m,
        threshold=thr,
        setup_type="CASCADE_SCALP",
    )


def cascade_mode_raw(memory: "MemoryEngine | None" = None) -> str:
    """Explicit mode stored in runtime/env. Does NOT resolve auto.
    Values: continuation | exhaustion | auto.
    """
    m = ""
    if memory is not None:
        try:
            m = (memory.get_runtime("cascade_mode") or "").strip().lower()
        except Exception:
            m = ""
    if not m:
        m = (os.environ.get("CRYPTONE_CASCADE_MODE") or "continuation").strip().lower()
    if m in ("exhaustion", "fade", "mean_revert", "mean-revert"):
        return "exhaustion"
    if m == "auto":
        return "auto"
    return "continuation"


def cascade_mode(memory: "MemoryEngine | None" = None) -> str:
    """Resolved mode for engine decisions.
    auto is expanded via _auto_cascade_mode. UI should use cascade_mode_raw().
    """
    m = cascade_mode_raw(memory)
    if m == "auto":
        return _auto_cascade_mode(memory)
    return m


def _auto_cascade_mode(memory: "MemoryEngine | None") -> str:
    """Pilih continuation/exhaustion dari regime + skew funding + RSS.

    Bukan longgarkan/ketatin threshold setup — hanya pilih *cara baca* cascade
    (ikut aliran vs mean-revert). Fail-soft → continuation.
    """
    try:
        anchor = None
        if memory is not None:
            try:
                anchor = memory.get_last_anchor()
            except Exception:
                anchor = None
        if not anchor or anchor == "—":
            anchor = os.environ.get("CRYPTONE_ANCHOR") or "BTC"
        anchor = canon_hl_symbol(str(anchor))
        fund_pos = fund_total = 0
        if memory is not None:
            try:
                rows = latest_funding_rows_6h(memory, 6.0)
                fund_total = len(rows)
                fund_pos = sum(1 for r in rows if float(r["rate"] or 0) > 0)
            except Exception:
                pass
        regime = detect_market_regime(
            memory, anchor, fund_pos=fund_pos, fund_total=fund_total,
        )
        # Vote: +1 continuation, -1 exhaustion
        votes = 0
        # Regime
        if regime in ("trending_up_crowded", "trending_down_crowded", "ranging"):
            votes -= 1
        elif regime in ("trending_up_healthy", "trending_down_healthy", "volatile"):
            votes += 1
        # Funding skew ekstrem di universe → crowd mature → exhaustion lebih cocok
        if fund_total >= 20:
            pct = fund_pos / fund_total
            if pct >= 0.70 or pct <= 0.30:
                votes -= 1
            elif 0.42 <= pct <= 0.58:
                votes += 0  # netral skew
        # RSS bias: berita searah trend → continuation; lawan → exhaustion
        try:
            bias = (rss_news_bias() or "").upper()
            if regime.startswith("trending_up") and bias == "BEARISH":
                votes -= 1
            elif regime.startswith("trending_down") and bias == "BULLISH":
                votes -= 1
            elif regime.startswith("trending_up") and bias == "BULLISH":
                votes += 1
            elif regime.startswith("trending_down") and bias == "BEARISH":
                votes += 1
        except Exception:
            pass
        return "exhaustion" if votes < 0 else "continuation"
    except Exception:
        return "continuation"


def resolve_cascade_direction(
    side: str | None, memory: "MemoryEngine | None" = None,
) -> str | None:
    """
    Map cascade *pressure bias* → trade direction.

    `side` = arah tekanan order-flow cascade (bukan sisi yang dilikuidasi mentah).
    Contoh: cascade force-sell / long-liq dump → side="SHORT" (tekanan jual).

    continuation (default): ikut tekanan → trade searah `side`
      SHORT pressure → SHORT trade
    exhaustion / fade: lawan tekanan → mean-revert
      SHORT pressure → LONG trade
    """
    if side not in ("LONG", "SHORT"):
        return None
    if cascade_mode(memory) == "exhaustion":
        return "LONG" if side == "SHORT" else "SHORT"
    return side


# ----- L1: Volatility / Compression Agent -----

def volatility_agent(
    symbol: str,
    atr_now: float,
    price: float,
    memory: "MemoryEngine | None",
    p_value: float = ATR_COMPRESSION_P_DEFAULT,
) -> TriggerHit | None:
    """
    Fire kalau ATR sekarang < P20 historis DAN ATR% > 0.5% filter L0 (§IV.4).
    """
    if price <= 0 or atr_now <= 0:
        return None
    atr_pct = atr_now / price
    if atr_pct < ATR_PCT_MIN_FILTER:
        return None  # terlalu mati, bukan kandidat
    hist = memory.get_atr_history(symbol) if memory else []
    # cold-start: anggap compression kalau atr_pct < 1% (jembatan D)
    thr = _p_threshold(hist, p_value, cold_default_abs=price * 0.01)
    if atr_now >= thr:
        return None
    # strength: semakin kecil ATR vs thr, semakin kuat compression
    strength = clamp((thr - atr_now) / thr if thr > 0 else 0.0, 0.0, 1.0)
    return TriggerHit(
        symbol=symbol,
        trigger_type="volatility_compression",
        strength=strength,
        direction_bias="NEUTRAL",  # diisi breakout detect di process_trigger
        raw_value=atr_now,
        threshold=thr,
        setup_type="COMPRESSION",
    )


def compression_breakout_direction(
    candles: list,
    lookback: int = 20,
) -> str | None:
    """
    Arah breakout dari compression: close tembus high/low lookback (ex-last bar).
    LONG jika close > max(high[:-1]), SHORT jika close < min(low[:-1]).
    None = belum breakout → compression tetap pending (jangan force sinyal).
    """
    if not candles or len(candles) < max(5, lookback // 2):
        return None
    window = candles[-(lookback + 1):]
    if len(window) < 3:
        return None
    prior = window[:-1]
    last = window[-1]
    try:
        hi = max(float(c.high) for c in prior)
        lo = min(float(c.low) for c in prior)
        cl = float(last.close)
    except (TypeError, ValueError, AttributeError):
        return None
    # Butuh clear break, bukan touch tipis
    if hi > 0 and cl > hi * (1.0 + BREAKOUT_CLEARANCE_PCT):
        return "LONG"
    if lo > 0 and cl < lo * (1.0 - BREAKOUT_CLEARANCE_PCT):
        return "SHORT"
    return None


# ----- L2: Horizon classifier -----

def classify_horizon(trigger: TriggerHit) -> str | None:
    """§IV.5 / §I.2 Layer 2."""
    if trigger.trigger_type == "cascade":
        return "SCALPING"
    if trigger.trigger_type == "funding_extreme":
        return "INTRADAY"
    if trigger.trigger_type == "volatility_compression":
        return "SWING"
    if trigger.trigger_type == "momentum_trend":
        return "INTRADAY"
    return None


# ----- L3: Confirm agents -----

def min_confirm_required(n_active: int) -> int | None:
    """
    min_confirm = ceil(2 * N / 3). N=1 atau 0 → L3 gagal (§I.2).
    """
    if n_active <= 1:
        return None  # fail
    return math.ceil(2 * n_active / 3)


def microstructure_confirm(
    direction: str,
    imbalance: float | None,
    absorption: bool | None = None,
) -> ConfirmResult:
    """
    Confirm kalau orderbook imbalance searah signal atau ada absorption.
    imbalance: +1 bid-heavy (bullish), -1 ask-heavy. None = agent off.
    """
    if imbalance is None and absorption is None:
        return ConfirmResult("microstructure", False, "no data", is_active=False)
    ok = False
    detail = []
    if absorption:
        ok = True
        detail.append("absorption")
    if imbalance is not None:
        # 0.12: HL-only mode (xref OFF di GH) — micro lebih sensitif
        if direction == "LONG" and imbalance > 0.12:
            ok = True
            detail.append(f"imbalance={imbalance:.2f}")
        elif direction == "SHORT" and imbalance < -0.12:
            ok = True
            detail.append(f"imbalance={imbalance:.2f}")
    return ConfirmResult("microstructure", ok, ",".join(detail) or "no confirm")


def trade_flow_confirm(
    direction: str,
    imbalance: float | None,
) -> ConfirmResult:
    """
    HL taker-flow confirm: +imbalance = aggressive buying, - = selling.
    None berarti stream belum warm/stale dan tidak dihitung sebagai agent aktif.
    """
    if imbalance is None:
        return ConfirmResult("trade_flow", False, "agent off", is_active=False)
    if direction == "LONG" and imbalance >= HL_TRADE_FLOW_MIN_IMBALANCE:
        return ConfirmResult("trade_flow", True, f"buy_imbalance={imbalance:.2f}")
    if direction == "SHORT" and imbalance <= -HL_TRADE_FLOW_MIN_IMBALANCE:
        return ConfirmResult("trade_flow", True, f"sell_imbalance={imbalance:.2f}")
    return ConfirmResult("trade_flow", False, f"imbalance={imbalance:.2f}")


def oi_delta_confirm(
    direction: str,
    delta: tuple[float, float] | None,
) -> ConfirmResult:
    """
    ΔOI × Δharga dari snapshot HL antar cycle (REAL, bukan echo funding).
    None = belum warm → agent off ("no oi delta", tidak dihitung aktif).
    """
    if delta is None:
        return ConfirmResult("oi_delta", False, "no oi delta", is_active=False)
    oi_pct, px_pct = delta
    detail = f"oi{oi_pct:+.2%}_px{px_pct:+.2%}"
    if oi_pct >= OI_DELTA_MIN_OI_PCT:
        if direction == "LONG" and px_pct >= OI_DELTA_MIN_PX_PCT:
            return ConfirmResult("oi_delta", True, detail)
        if direction == "SHORT" and px_pct <= -OI_DELTA_MIN_PX_PCT:
            return ConfirmResult("oi_delta", True, detail)
    return ConfirmResult("oi_delta", False, detail)


def squeeze_micro_score(
    *,
    direction: str,
    funding_rate: float,
    structure: "StructureContext | None",
    oi_delta: tuple[float, float] | None,
    trade_imbalance: float | None,
) -> tuple[int, list[str]]:
    """Skor mikro 0–4 untuk FUNDING_SQUEEZE / liquidation reversal (blueprint).

    +1 Funding ekstrem (TINGGI/EKSTRIM) — crowding ritel nyata
    +1 Sapuan struktur searah — wick sweep di sisi setup
    +1 OI-reset — OI turun saat harga bergerak searah squeeze (leverage flush)
    +1 Flow/CVD-proxy — taker imbalance HL searah

    Lolos blueprint: score ≥ SQUEEZE_MICRO_MIN_SCORE (default 3).
    """
    score = 0
    bits: list[str] = []
    d = (direction or "").upper()

    mag, _side = funding_magnitude_label(float(funding_rate or 0.0))
    if mag in ("TINGGI", "EKSTRIM"):
        score += 1
        bits.append(f"funding_{mag.lower()}")

    if structure is not None and getattr(structure, "sweep", None) is not None:
        if structure.sweep.direction == d:
            score += 1
            bits.append("sweep_aligned")

    if oi_delta is not None:
        try:
            oi_pct, px_pct = float(oi_delta[0]), float(oi_delta[1])
        except (TypeError, ValueError, IndexError):
            oi_pct, px_pct = 0.0, 0.0
        # OI turun = flush posisi lemah; LONG squeeze: harga naik + OI turun
        if oi_pct <= -OI_DELTA_MIN_OI_PCT:
            if d == "LONG" and px_pct >= 0.0:
                score += 1
                bits.append("oi_reset")
            elif d == "SHORT" and px_pct <= 0.0:
                score += 1
                bits.append("oi_reset")

    if trade_imbalance is not None:
        try:
            imb = float(trade_imbalance)
        except (TypeError, ValueError):
            imb = 0.0
        if d == "LONG" and imb >= HL_TRADE_FLOW_MIN_IMBALANCE:
            score += 1
            bits.append("flow_buy")
        elif d == "SHORT" and imb <= -HL_TRADE_FLOW_MIN_IMBALANCE:
            score += 1
            bits.append("flow_sell")

    return score, bits



# ----- Etherscan + Exchange Wallet Flow (§V.6 / §X) -----
ETHERSCAN_API = "https://api.etherscan.io/v2/api"  # V1 deprecated 2026
_ETHERSCAN_RATE_COOLDOWN_SEC = 5.0   # soft rate-limit; beda dari circuit 5-gagal/300s
_ETHERSCAN_CACHE: dict[str, tuple[float, list[dict]]] = {}  # address → (mono_ts, txs)
_ETHERSCAN_CACHE_TTL = 300.0  # 5 menit (§X)
_NETFLOW_CACHE: tuple[float, float | None] = (0.0, None)  # mono, usd
_NETFLOW_CACHE_TTL = 120.0
_ETH_USD_CACHE: tuple[float, float] = (0.0, 0.0)


def parse_exchange_wallets() -> list[tuple[str, str]]:
    """
    CRYPTONE_EXCHANGE_WALLETS: JSON object {label: address} atau array
    [{"label":"...","address":"0x..."}] atau comma-separated addresses.
    """
    raw = (os.environ.get("CRYPTONE_EXCHANGE_WALLETS") or "").strip()
    if not raw:
        return []
    out: list[tuple[str, str]] = []
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for label, addr in data.items():
                a = str(addr).strip()
                if a.startswith("0x") and len(a) >= 42:
                    out.append((str(label), a))
        elif isinstance(data, list):
            for i, item in enumerate(data):
                if isinstance(item, str) and item.startswith("0x"):
                    out.append((f"w{i}", item.strip()))
                elif isinstance(item, dict):
                    a = str(item.get("address") or "").strip()
                    lab = str(item.get("label") or f"w{i}")
                    if a.startswith("0x"):
                        out.append((lab, a))
    except json.JSONDecodeError:
        for i, part in enumerate(raw.split(",")):
            a = part.strip()
            if a.startswith("0x") and len(a) >= 42:
                out.append((f"w{i}", a))
    return out


async def _eth_usd_price(memory: "MemoryEngine | None" = None) -> float:
    """Rough ETHUSD for netflow USD — HL mid, fallback 3000."""
    global _ETH_USD_CACHE
    now_m = time.monotonic()
    if now_m - _ETH_USD_CACHE[0] < 60 and _ETH_USD_CACHE[1] > 0:
        return _ETH_USD_CACHE[1]
    px = 3000.0
    try:
        mids = await hl_all_mids(memory)
        for k in ("ETH", "WETH"):
            if k in mids and mids[k] > 0:
                px = float(mids[k])
                break
    except Exception:
        pass
    _ETH_USD_CACHE = (now_m, px)
    return px


async def etherscan_account_txs(
    address: str,
    memory: "MemoryEngine | None" = None,
    *,
    offset: int = 50,
) -> list[dict]:
    """Native ETH txs (desc). Cache 5m. Fail-soft []."""
    return await _etherscan_list(address, "txlist", memory, offset=offset)


async def etherscan_token_txs(
    address: str,
    memory: "MemoryEngine | None" = None,
    *,
    offset: int = 80,
) -> list[dict]:
    """ERC-20 token txs (desc). Cache 5m. Fail-soft []."""
    return await _etherscan_list(address, "tokentx", memory, offset=offset)


async def _etherscan_list(
    address: str,
    action: str,
    memory: "MemoryEngine | None",
    *,
    offset: int,
) -> list[dict]:
    key = (os.environ.get("ETHERSCAN_API_KEY") or "").strip()
    if not key or not address:
        return []
    cache_key = f"{action}:{address.lower()}"
    now_m = time.monotonic()
    hit = _ETHERSCAN_CACHE.get(cache_key)
    if hit and now_m - hit[0] < _ETHERSCAN_CACHE_TTL:
        return hit[1]

    if not _circuit_allow("etherscan_rest"):
        return hit[1] if hit else []

    async def _call() -> Any:
        # Etherscan API V2 — wajib chainid=1 (ETH mainnet); V1 deprecated
        qs = (
            f"{ETHERSCAN_API}?chainid=1&module=account&action={action}"
            f"&address={address}&startblock=0&endblock=99999999"
            f"&page=1&offset={offset}&sort=desc&apikey={key}"
        )
        return await http_get_json(qs, timeout=20.0)

    try:
        raw = await with_retry("etherscan_rest", _call, memory)
    except Exception as e:
        logger.debug(
            "etherscan %s fail-soft %s: %s",
            action, address[:10], type(e).__name__,
        )
        return hit[1] if hit else []

    rows: list[dict] = []
    if isinstance(raw, dict) and str(raw.get("status")) == "1":
        result = raw.get("result") or []
        if isinstance(result, list):
            rows = [r for r in result if isinstance(r, dict)]
    elif isinstance(raw, dict):
        msg = str(raw.get("result") or raw.get("message") or "")
        if "rate limit" in msg.lower() or "Max rate" in msg:
            _circuit_cooldown("etherscan_rest", _ETHERSCAN_RATE_COOLDOWN_SEC)
            # Rate-limit ≠ "tidak ada tx": jangan cache [] (menimpa data segar
            # 5 menit) — pakai cache lama bila ada, tanpa memperbarui timestamp.
            return hit[1] if hit else []
        elif msg and "deprecated" in msg.lower():
            logger.warning("etherscan V1 deprecated — use v2/api · %s", msg[:80])
        elif msg and action == "tokentx":
            # log once-level debug; probe will surface sample_txs
            logger.debug("etherscan %s notok · %s", action, msg[:80])

    _ETHERSCAN_CACHE[cache_key] = (now_m, rows)
    return rows


# USDT / USDC mainnet — mayoritas flow exchange = stable, bukan native ETH
_STABLE_CONTRACTS = {
    "0xdac17f958d2ee523a2206206994597c13d831ec7": ("USDT", 6),
    "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": ("USDC", 6),
}


def _tx_usd_native(tx: dict, eth_px: float) -> float:
    try:
        val_wei = int(tx.get("value") or 0)
    except (TypeError, ValueError):
        return 0.0
    if val_wei <= 0:
        return 0.0
    return (val_wei / 1e18) * eth_px


def _tx_usd_token(tx: dict) -> float:
    """USD value for known stables only (1:1)."""
    contract = str(tx.get("contractAddress") or "").lower()
    meta = _STABLE_CONTRACTS.get(contract)
    if not meta:
        return 0.0
    _, decimals = meta
    try:
        raw = int(tx.get("value") or 0)
    except (TypeError, ValueError):
        return 0.0
    if raw <= 0:
        return 0.0
    return raw / (10 ** decimals)


async def compute_exchange_netflow_usd(
    memory: "MemoryEngine | None" = None,
    lookback_hours: float = 6.0,
) -> float | None:
    """
    Netflow exchange wallets (native ETH + USDT/USDC).
    Inflow ke address = deposit (bearish bias untuk crowded long).
    Outflow = withdraw (bullish bias).
    netflow = inflow_usd − outflow_usd.
    """
    global _NETFLOW_CACHE
    now_m = time.monotonic()
    if _NETFLOW_CACHE[0] > 0.0 and now_m - _NETFLOW_CACHE[0] < _NETFLOW_CACHE_TTL:
        return _NETFLOW_CACHE[1]

    wallets = parse_exchange_wallets()
    if not wallets or not _env_ok("ETHERSCAN_API_KEY"):
        _NETFLOW_CACHE = (now_m, None)
        return None

    eth_px = await _eth_usd_price(memory)
    cutoff = time.time() - lookback_hours * 3600.0
    inflow = 0.0
    outflow = 0.0
    n_tx = 0

    for label, addr in wallets[:8]:
        addr_l = addr.lower()
        native = await etherscan_account_txs(addr, memory)
        await asyncio.sleep(0.21)
        tokens = await etherscan_token_txs(addr, memory)
        await asyncio.sleep(0.21)

        for tx, kind in [(t, "eth") for t in native] + [(t, "tok") for t in tokens]:
            try:
                ts = int(tx.get("timeStamp") or 0)
            except (TypeError, ValueError):
                continue
            if ts < cutoff:
                continue
            usd = _tx_usd_native(tx, eth_px) if kind == "eth" else _tx_usd_token(tx)
            if usd < 100:  # noise floor $100
                continue
            frm = str(tx.get("from") or "").lower()
            to = str(tx.get("to") or "").lower()
            if to == addr_l:
                inflow += usd
                direction = "IN"
            elif frm == addr_l:
                outflow += usd
                direction = "OUT"
            else:
                continue
            n_tx += 1
            if memory is not None and getattr(memory, "_write_queue", None) is not None:
                try:
                    memory._write_queue.put_nowait((
                        "wallet_txlog",
                        {
                            "address": addr,
                            "direction": direction,
                            "amount_usd": float(usd),
                            "to_label": label,
                            "tx_hash": str(tx.get("hash") or ""),
                            "recorded_at": datetime.fromtimestamp(
                                ts, tz=UTC
                            ).isoformat(),
                        },
                    ))
                except Exception:
                    pass

    net = inflow - outflow
    _NETFLOW_CACHE = (now_m, net)
    if memory is not None:
        try:
            await memory.flush_writes()
        except Exception:
            pass
    logger.info(
        "🔗 etherscan flow · wallets=%d · txs=%d · in=$%.0f out=$%.0f net=$%.0f",
        len(wallets), n_tx, inflow, outflow, net,
    )
    return net


def netflow_history_from_db(
    memory: "MemoryEngine | None",
    lookback_days: int = 30,
) -> list[float]:
    """Bucket netflow samples from wallet_txlog for percentile thresholds."""
    if memory is None or memory._conn is None:
        return []
    cutoff = (now_utc() - timedelta(days=lookback_days)).isoformat()
    try:
        rows = memory._conn.execute(
            "SELECT direction, amount_usd, recorded_at FROM wallet_txlog "
            "WHERE recorded_at >= ? ORDER BY recorded_at",
            (cutoff,),
        ).fetchall()
    except Exception:
        return []
    buckets: dict[str, float] = {}
    for r in rows:
        try:
            dt = datetime.fromisoformat(str(r["recorded_at"]).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        h = (dt.hour // 6) * 6
        key = dt.replace(hour=h, minute=0, second=0, microsecond=0).isoformat()
        signed = float(r["amount_usd"] or 0)
        if str(r["direction"]).upper() in ("OUT", "OUTFLOW"):
            signed = -signed
        buckets[key] = buckets.get(key, 0.0) + signed
    return list(buckets.values())


async def probe_etherscan() -> tuple[bool, str]:
    """Live probe — Etherscan V2 txlist+tokentx sample dari wallet env."""
    if not _env_ok("ETHERSCAN_API_KEY"):
        return False, "no ETHERSCAN_API_KEY"
    wallets = parse_exchange_wallets()
    addr = wallets[0][1] if wallets else "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
    key = (os.environ.get("ETHERSCAN_API_KEY") or "").strip()
    try:
        # Direct V2 call so probe surfaces key/migration errors clearly
        qs = (
            f"{ETHERSCAN_API}?chainid=1&module=account&action=tokentx"
            f"&address={addr}&page=1&offset=5&sort=desc&apikey={key}"
        )
        raw = await http_get_json(qs, timeout=20.0)
        if not isinstance(raw, dict):
            return False, "bad response"
        if str(raw.get("status")) != "1":
            msg = str(raw.get("result") or raw.get("message") or "NOTOK")[:60]
            return False, f"api: {msg}"
        tokens = raw.get("result") or []
        n_tok = len(tokens) if isinstance(tokens, list) else 0
        native = await etherscan_account_txs(addr, None, offset=5)
        n = n_tok + len(native)
        return True, f"ok · wallets={len(wallets)} · sample_txs={n}"
    except Exception as e:
        return False, str(e)[:40]



def flow_confirm(
    direction: str,
    netflow: float | None,
    netflow_p80: float | None = None,
    netflow_p20: float | None = None,
) -> ConfirmResult:
    """
    §X.5: SHORT + inflow tinggi (p80) = bearish confirm;
    LONG + outflow (p20) = bullish confirm.
    netflow None → agent off (wallet env kosong / no key).
    """
    if netflow is None:
        return ConfirmResult("flow", False, "agent off", is_active=False)
    p80 = netflow_p80 if netflow_p80 is not None else 0.0
    p20 = netflow_p20 if netflow_p20 is not None else 0.0
    if direction == "SHORT" and netflow > p80:
        return ConfirmResult("flow", True, f"inflow={netflow:.0f}>p80")
    if direction == "LONG" and netflow < p20:
        return ConfirmResult("flow", True, f"outflow={netflow:.0f}<p20")
    return ConfirmResult("flow", False, "no confirm")


def cross_exchange_confirm(
    hl_price: float,
    ref_price: float | None,
    max_div: float = 0.01,
    source: str | None = None,
) -> ConfirmResult:
    """Sync HL vs Binance/Bybit: |div| < max_div → sync OK (confirm)."""
    if ref_price is None or ref_price <= 0 or hl_price <= 0:
        return ConfirmResult("cross_exchange", False, "no xref data", is_active=False)
    div = abs(hl_price - ref_price) / ref_price
    tag = source or "xref"
    if div <= max_div:
        return ConfirmResult("cross_exchange", True, f"{tag}_div={div:.4f}")
    return ConfirmResult("cross_exchange", False, f"{tag}_div={div:.4f}>max")


def oi_structure_confirm(
    direction: str,
    funding: float,
    open_interest: float,
) -> ConfirmResult:
    """
    Confirm sekunder saat cross-exchange mati (GH Actions IP block dsb).
    Proxy: OI > 0 + funding searah bias = struktur crowded masih hidup.
    Tetap ACTIVE (bukan 'no data') supaya N tidak jatuh ke 1.
    """
    if open_interest <= 0:
        return ConfirmResult("oi_structure", False, "no oi", is_active=False)
    ok = (
        (direction == "SHORT" and funding > 0)
        or (direction == "LONG" and funding < 0)
    )
    return ConfirmResult(
        "oi_structure",
        ok,
        f"oi={open_interest:.2f}_fund={funding:.6g}",
        is_fallback=True,  # funding+OI echo, bukan source independen
    )


def evaluate_confirms(
    results: list[ConfirmResult],
) -> tuple[bool, int, int, int]:
    """
    Returns (passed, total_confirm_count, real_confirm_count, n_active).
    - Agent off / no data → tidak dihitung
    - Fallback (funding_proxy, oi echo) → boleh isi N, tapi
      minimal 1 confirm harus dari source NON-fallback (independen).
    """
    # Satu jalur: is_active (diisi caller / ConfirmResult.__post_init__)
    active = [r for r in results if r.is_active]
    n = len(active)
    need = min_confirm_required(n)
    if need is None:
        return False, 0, 0, n
    count = sum(1 for r in active if r.confirmed)
    real_count = sum(1 for r in active if r.confirmed and not r.is_fallback)
    if count < need:
        return False, count, real_count, n
    # Wajib ≥1 confirm REAL — pure-fallback (semua echo) = funding printer, reject.
    if real_count < 1:
        return False, count, real_count, n
    return True, count, real_count, n


# ----- L4: Analyst / Timing -----

def analyst_timing(
    direction: str,
    price: float,
    atr: float,
    horizon: str,
    trigger_strength: float,
    confirm_count: int,
) -> TimingResult | None:
    """
    Entry zone + SL/TP dari ATR & parameter setup (§IV).
    base_confidence formula §I.2 Layer 4.
    """
    if price <= 0 or atr <= 0:
        return None

    # Multiplier match TF: SCALPING pakai ATR 15m, SWING pakai ATR 4h.
    # Lebar SL dijaga setara exposure lama (bukan 4× lebih sempit/lebar).
    if horizon == "SCALPING":
        # ATR 15m ≈ 0.5× ATR 1h. sl 1.6×15m ≈ 0.8×1h. RR 3.0/1.6 = 1.875
        sl_mult, tp1_mult, tp2_mult = 1.6, 2.0, 3.0
        min_rr = MIN_RR["SCALPING"]
    elif horizon == "SWING":
        # ATR 4h ≈ 2× ATR 1h. sl 1.0×4h ≈ 2.0×1h. RR 3.0/1.0 = 3.0
        sl_mult, tp1_mult, tp2_mult = 1.0, 1.5, 3.0
        min_rr = MIN_RR["SWING"]
    else:  # INTRADAY — ATR 1h, tidak berubah
        sl_mult, tp1_mult, tp2_mult = 1.5, 1.5, 3.75
        min_rr = MIN_RR["INTRADAY"]

    # Zone sempit (0.4×ATR) — DIRECTIONAL, bukan center di mid market.
    # LONG: zone di bawah harga (tunggu pullback). SHORT: zone di atas (tunggu bounce).
    # Kalau zone center di price → candle pertama selalu overlap → ARMED instan (bug).
    zone_w = clamp(ENTRY_ZONE_ATR_WIDTH, ENTRY_ZONE_ATR_MIN, ENTRY_ZONE_ATR_MAX) * atr
    # Offset: tepi zone terdekat ≈ 0.15×ATR dari harga sekarang (luar overlap instan)
    gap = max(0.15 * atr, zone_w * 0.25)
    if direction == "LONG":
        entry_high = price - gap
        entry_low = entry_high - zone_w
        if entry_low <= 0:
            # Jangan biarkan floor > entry_high (harga mikro) → zone terbalik
            floor_lo = max(price * 0.995, entry_high * 0.99)
            entry_low = min(floor_lo, entry_high * 0.999)
            if entry_low <= 0 or entry_low >= entry_high:
                return None
        entry_mid = (entry_low + entry_high) / 2.0
        stop = entry_mid - sl_mult * atr
        tp1 = entry_mid + tp1_mult * atr
        tp2 = entry_mid + tp2_mult * atr
        risk = entry_mid - stop
        reward = tp2 - entry_mid
    elif direction == "SHORT":
        entry_low = price + gap
        entry_high = entry_low + zone_w
        if entry_high <= entry_low:
            return None
        entry_mid = (entry_low + entry_high) / 2.0
        stop = entry_mid + sl_mult * atr
        tp1 = entry_mid - tp1_mult * atr
        tp2 = entry_mid - tp2_mult * atr
        risk = stop - entry_mid
        reward = entry_mid - tp2
    else:
        return None

    if risk <= 0:
        return None
    # ATR path: risk = sl_mult×ATR (≤2.0 by design). Sanity log only.
    if risk > MAX_STRUCT_RISK_ATR * atr:
        logger.warning(
            "analyst_timing ATR unexpected risk %.4g > %.4g×ATR — reject",
            risk, MAX_STRUCT_RISK_ATR,
        )
        return None
    rr = reward / risk
    if rr < min_rr - 1e-9:
        return None

    norm = normalize_timing_levels(
        direction, price, atr,
        entry_low, entry_high, stop, tp1, tp2, horizon,
    )
    if norm is None:
        return None
    entry_low, entry_high, stop, tp1, tp2, rr = norm

    rr_quality = min(rr / 4.0, 1.0)  # RR 4 = full quality point
    base_conf = clamp(
        BASE_CONF_W1 * trigger_strength
        + BASE_CONF_W2 * (confirm_count / 3.0)
        + BASE_CONF_W3 * rr_quality,
        0.0,
        1.0,
    )
    return TimingResult(
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=stop,
        tp1=tp1,
        tp2=tp2,
        rr=rr,
        base_confidence=base_conf,
        atr=atr,
        sl_basis="atr",
        entry_basis="atr",
    )


# --- Structural SL/TP + entry-zone buffer (§P1) ---
STRUCT_SL_BUFFER_ATR = 0.15         # buffer di luar swing/sweep level, cegah wick-hunt persis
STRUCT_ENTRY_ZONE_ATR_WIDTH = 0.30  # zona entry di sekitar sweep, lebih sempit dari ATR default
FVG_CHASE_MAX_ATR = 0.25           # max FVG di sisi chase (di atas price utk LONG)
FVG_PULLBACK_MAX_ATR = 1.0         # max FVG di sisi pullback (di bawah price utk LONG)
# Cap risk struktural: SL terlalu jauh → TP2 tidak realistis → fallback ATR
MAX_STRUCT_RISK_ATR = 4.0           # max risk = 4×ATR
MAX_STRUCT_RISK_PRICE_FRAC = 0.05   # atau 5% harga (mana yang lebih ketat)
# Risk floor — cegah SL mepet entry (R:R 900+ / instant stop di noise)
MIN_RISK_ATR_FRAC = 0.35            # risk ≥ 0.35×ATR
MIN_RISK_PRICE_FRAC = 0.0015        # risk ≥ 0.15% harga (lindungi alt noisy)
# Structural RR sengaja TIDAK di-cap: menggeser SL demi RR cantik merusak basis
# stop & analisis outcome. Tidak ada konstanta cap RR.



def _min_risk(price: float, atr: float) -> float:
    return max(atr * MIN_RISK_ATR_FRAC, price * MIN_RISK_PRICE_FRAC, 1e-8)


def normalize_timing_levels(
    direction: str,
    price: float,
    atr: float,
    entry_low: float,
    entry_high: float,
    stop: float,
    tp1: float,
    tp2: float,
    horizon: str,
) -> tuple[float, float, float, float, float, float] | None:
    """
    Enforce SL side + minimum risk.
    Structural RR is intentionally not capped: moving SL to manufacture a
    prettier RR corrupts the stop basis and the later outcome analysis.
    Return (entry_low, entry_high, stop, tp1, tp2, rr) or None if irreparable.
    """
    if price <= 0 or atr <= 0:
        return None
    if entry_high < entry_low:
        entry_low, entry_high = entry_high, entry_low
    entry_mid = (entry_low + entry_high) / 2.0
    min_r = _min_risk(price, atr)

    # Floor TP memakai min_rr × risk (BUKAN ATR multiplier). Multiplier ATR
    # tidak dipakai di fungsi ini; ATR path di analyst_timing sudah menghitung
    # tp1/tp2 sendiri dengan tp1_mult/tp2_mult masing-masing horizon.
    if horizon == "SCALPING":
        min_rr = MIN_RR["SCALPING"]
    elif horizon == "SWING":
        min_rr = MIN_RR["SWING"]
    else:
        min_rr = MIN_RR["INTRADAY"]

    if direction == "LONG":
        # SL must be strictly below entry zone
        if stop >= entry_low:
            stop = entry_low - min_r
        risk = entry_mid - stop
        if risk < min_r:
            stop = entry_mid - min_r
            risk = min_r
        if stop >= entry_low:
            stop = entry_low - max(min_r * 0.5, price * 1e-6)
            risk = entry_mid - stop
        if risk <= 0:
            return None
        # TP: pastikan di atas entry + RR ≥ min (recompute jika risk floor / TP mepet)
        # TP2 dan TP1 diperbaiki TERPISAH: target yang sudah valid tidak boleh
        # diturunkan/dinaikkan hanya karena TP di sisi lain bermasalah.
        need_tp2 = entry_mid + min_rr * risk
        if tp2 < need_tp2 - 1e-12 or tp2 <= entry_high:
            tp2 = need_tp2
        if tp1 <= entry_high:
            tp1 = entry_mid + max(min_rr * 0.5, 0.5) * risk
        if tp1 <= entry_high:
            tp1 = entry_mid + max((tp2 - entry_mid) * 0.5, atr * 0.5)
        if tp2 <= tp1:
            tp2 = entry_mid + min_rr * risk
        reward = tp2 - entry_mid
    elif direction == "SHORT":
        # SL must be strictly above entry zone
        if stop <= entry_high:
            stop = entry_high + min_r
        risk = stop - entry_mid
        if risk < min_r:
            stop = entry_mid + min_r
            risk = min_r
        if stop <= entry_high:
            stop = entry_high + max(min_r * 0.5, price * 1e-6)
            risk = stop - entry_mid
        if risk <= 0:
            return None
        # TP2 dan TP1 diperbaiki TERPISAH (simetris dengan LONG).
        need_tp2 = entry_mid - min_rr * risk
        if tp2 > need_tp2 + 1e-12 or tp2 >= entry_low:
            tp2 = need_tp2
        if tp1 >= entry_low:
            tp1 = entry_mid - max(min_rr * 0.5, 0.5) * risk
        if tp1 >= entry_low:
            tp1 = entry_mid - max((entry_mid - tp2) * 0.5, atr * 0.5)
        if tp2 >= tp1:
            tp2 = entry_mid - min_rr * risk
        reward = entry_mid - tp2
    else:
        return None

    if risk <= 0:
        return None
    rr = reward / risk
    if rr < min_rr - 1e-9:
        return None
    # Final side check
    if direction == "LONG" and not (stop < entry_low and tp2 > entry_high and tp1 < tp2):
        return None
    if direction == "SHORT" and not (stop > entry_high and tp2 < entry_low and tp1 > tp2):
        return None
    return entry_low, entry_high, stop, tp1, tp2, rr


def analyst_timing_structural(
    direction: str,
    price: float,
    atr: float,
    horizon: str,
    trigger_strength: float,
    confirm_count: int,
    structure: "StructureContext",
) -> TimingResult | None:
    """
    Versi struktural §P1: SL di luar swing/sweep terdekat (bukan ATR mult),
    entry zone di sekitar level sweep kalau ada sweep searah & masih relevan.
    TP tetap R-multiple dari risk struktural (RR tetap terjaga, min_rr sama).
    Fail-soft KETAT: kalau tidak ada swing relevan searah → return None,
    caller WAJIB fallback ke analyst_timing (ATR) — tidak ada silent guess.
    """
    if price <= 0 or atr <= 0:
        return None
    # R-multiples of *structural risk* (bukan ATR mentah) → RR selalu ≥ min_rr
    # SCALPING 1.5R | INTRADAY 2.5R (=Tier A) | SWING 3.0R di TP2
    if horizon == "SCALPING":
        r_tp1, r_tp2 = 0.75, 1.5
        min_rr = MIN_RR["SCALPING"]
    elif horizon == "SWING":
        r_tp1, r_tp2 = 1.5, 3.0
        min_rr = MIN_RR["SWING"]
    else:
        r_tp1, r_tp2 = 1.0, 2.5  # = TIER_A_MIN_RR; sebelumnya 2.0 → cap Tier B
        min_rr = MIN_RR["INTRADAY"]

    buf = atr * STRUCT_SL_BUFFER_ATR
    sweep = structure.sweep
    entry_basis = "structure"

    if direction == "LONG":
        # SL: di bawah wick sweep (kalau ada sweep bullish relevan) atau
        # di bawah swing LOW terdekat yang masih dalam MAX_STRUCT_RISK.
        candidate_lows = [s.price for s in structure.swings if s.kind == "LOW"]
        max_risk = min(atr * MAX_STRUCT_RISK_ATR, price * MAX_STRUCT_RISK_PRICE_FRAC)
        # Sweep terlalu dalam → drop sweep, coba swing biasa
        if (
            sweep is not None
            and sweep.direction == "LONG"
            and (sweep.close_price - sweep.wick_price) > max_risk
        ):
            sweep = None
        if sweep is not None and sweep.direction == "LONG":
            # Sweep terlalu jauh dari harga sekarang → chase, drop
            if abs(sweep.close_price - price) > 1.5 * atr:
                sweep = None
        if sweep is not None and sweep.direction == "LONG":
            struct_low = sweep.wick_price
            entry_mid = sweep.close_price
        elif candidate_lows:
            entry_mid = price
            struct_low = None
            for low in reversed(candidate_lows):
                if low < entry_mid and (entry_mid - low) <= max_risk:
                    struct_low = low
                    break
            if struct_low is None:
                return None  # semua swing terlalu jauh → caller fallback ATR
        else:
            return None
        # Simetris: terlalu jauh di bawah ATAU di atas harga = chase
        if entry_mid < price - 0.5 * atr or entry_mid > price + 0.5 * atr:
            return None
        stop = struct_low - buf
        if stop >= entry_mid:
            return None
        entry_basis = "structure"
        # Prefer FVG bullish dekat harga — pullback only (jangan chase di atas market)
        fvg = nearest_aligned_fvg(
            structure.fvg_zones or [], "LONG", price, atr,
            max_dist_atr=FVG_PULLBACK_MAX_ATR,
        )
        if fvg is not None and fvg.high > stop:
            fvg_mid = (fvg.low + fvg.high) / 2.0
            if (
                fvg_mid <= price + FVG_CHASE_MAX_ATR * atr
                and fvg.high <= price + FVG_CHASE_MAX_ATR * atr
                and fvg_mid >= price - FVG_PULLBACK_MAX_ATR * atr
            ):
                entry_mid = fvg_mid
                entry_low = fvg.low
                entry_high = fvg.high
                entry_basis = "fvg"
        if entry_basis != "fvg":
            risk = entry_mid - stop
            half = clamp(STRUCT_ENTRY_ZONE_ATR_WIDTH, ENTRY_ZONE_ATR_MIN, ENTRY_ZONE_ATR_MAX) * atr / 2.0
            entry_low = entry_mid - half
            entry_high = entry_mid + half
        else:
            risk = entry_mid - stop
            if risk <= 0:
                return None
        if risk <= 0:
            return None
        tp1 = entry_mid + r_tp1 * risk
        tp2 = entry_mid + r_tp2 * risk
        reward = tp2 - entry_mid
    elif direction == "SHORT":
        candidate_highs = [s.price for s in structure.swings if s.kind == "HIGH"]
        max_risk = min(atr * MAX_STRUCT_RISK_ATR, price * MAX_STRUCT_RISK_PRICE_FRAC)
        if (
            sweep is not None
            and sweep.direction == "SHORT"
            and (sweep.wick_price - sweep.close_price) > max_risk
        ):
            sweep = None
        if sweep is not None and sweep.direction == "SHORT":
            if abs(sweep.close_price - price) > 1.5 * atr:
                sweep = None
        if sweep is not None and sweep.direction == "SHORT":
            struct_high = sweep.wick_price
            entry_mid = sweep.close_price
        elif candidate_highs:
            entry_mid = price
            struct_high = None
            for high in reversed(candidate_highs):
                if high > entry_mid and (high - entry_mid) <= max_risk:
                    struct_high = high
                    break
            if struct_high is None:
                return None  # swing terlalu jauh → fallback ATR
        else:
            return None
        if entry_mid > price + 0.5 * atr or entry_mid < price - 0.5 * atr:
            return None
        stop = struct_high + buf
        if stop <= entry_mid:
            return None
        entry_basis = "structure"
        fvg = nearest_aligned_fvg(
            structure.fvg_zones or [], "SHORT", price, atr,
            max_dist_atr=FVG_PULLBACK_MAX_ATR,
        )
        if fvg is not None and fvg.low < stop:
            fvg_mid = (fvg.low + fvg.high) / 2.0
            if (
                fvg_mid >= price - FVG_CHASE_MAX_ATR * atr
                and fvg.low >= price - FVG_CHASE_MAX_ATR * atr
                and fvg_mid <= price + FVG_PULLBACK_MAX_ATR * atr
            ):
                entry_mid = fvg_mid
                entry_low = fvg.low
                entry_high = fvg.high
                entry_basis = "fvg"
        if entry_basis != "fvg":
            risk = stop - entry_mid
            half = clamp(STRUCT_ENTRY_ZONE_ATR_WIDTH, ENTRY_ZONE_ATR_MIN, ENTRY_ZONE_ATR_MAX) * atr / 2.0
            entry_low = entry_mid - half
            entry_high = entry_mid + half
        else:
            risk = stop - entry_mid
            if risk <= 0:
                return None
        if risk <= 0:
            return None
        tp1 = entry_mid - r_tp1 * risk
        tp2 = entry_mid - r_tp2 * risk
        reward = entry_mid - tp2
    else:
        return None

    if risk <= 0:
        return None
    # +buf: stop di luar swing (STRUCT_SL_BUFFER) boleh melebihi max_risk sedikit
    max_risk_final = (
        min(atr * MAX_STRUCT_RISK_ATR, price * MAX_STRUCT_RISK_PRICE_FRAC)
        + atr * STRUCT_SL_BUFFER_ATR
    )
    if risk > max_risk_final:
        return None
    rr = reward / risk
    if rr < min_rr - 1e-9:
        return None

    # Normalize: SL side + min-risk floor saja. RR TIDAK di-cap (cap lama menggeser SL
    # demi RR cantik → merusak basis stop & analisis outcome). Kalau floor melebarkan
    # SL, sl_basis diberi label 'structure_widened_min_risk'.
    structural_stop = stop
    norm = normalize_timing_levels(
        direction, price, atr,
        entry_low, entry_high, stop, tp1, tp2, horizon,
    )
    if norm is None:
        return None
    entry_low, entry_high, stop, tp1, tp2, rr = norm
    # min_risk floor bisa melebarkan SL sedikit di atas max_risk pre-normalize.
    # Toleransi 2%: boundary setup tetap lolos; pelebaran ekstrem tetap ditolak.
    entry_mid_n = (entry_low + entry_high) / 2.0
    risk_n = abs(entry_mid_n - stop)
    if risk_n > max_risk_final * 1.02:
        return None
    stop_widened = not math.isclose(
        stop, structural_stop,
        rel_tol=1e-12,
        abs_tol=max(1e-12, atr * 1e-9),
    )

    rr_quality = min(rr / 4.0, 1.0)  # RR 4 = full quality point
    base_conf = clamp(
        BASE_CONF_W1 * trigger_strength
        + BASE_CONF_W2 * (confirm_count / 3.0)
        + BASE_CONF_W3 * rr_quality,
        0.0,
        1.0,
    )
    return TimingResult(
        entry_low=entry_low,
        entry_high=entry_high,
        stop_loss=stop,
        tp1=tp1,
        tp2=tp2,
        rr=rr,
        base_confidence=base_conf,
        atr=atr,
        sl_basis="structure_widened_min_risk" if stop_widened else "structure",
        entry_basis=entry_basis,
        tp2_market_r=_market_target_r(structure, direction, entry_mid_n, risk_n),
    )


TIER_A_MIN_MARKET_R = 2.5          # target struktur nyata minimal 2.5R dari entry
TIER_A_MAX_BOS_AGE_H = 2.0         # Trend: BOS lebih tua dari ini bukan Tier A (sebelumnya 6 jam)
TIER_A_MAX_EXTENSION_ATR = 1.0     # Trend: entry tidak boleh >1 ATR menjauh dari level BOS
TIER_A_BLOCKED_SETUPS = frozenset()  # FS tidak diblokir total; quality = squeeze_micro_score ≥ 3


def _market_target_r(structure, direction: str, entry_mid: float, risk: float) -> float:
    """R-jarak ke swing struktur terdekat di arah trade (0 bila tidak ada)."""
    if structure is None or risk <= 0:
        return 0.0
    swings = getattr(structure, "swings", None) or []
    if direction == "LONG":
        cands = [s.price for s in swings if s.kind == "HIGH" and s.price > entry_mid]
        if not cands:
            return 0.0
        return (min(cands) - entry_mid) / risk
    if direction == "SHORT":
        cands = [s.price for s in swings if s.kind == "LOW" and s.price < entry_mid]
        if not cands:
            return 0.0
        return (entry_mid - max(cands)) / risk
    return 0.0


def _tier_a_reject_reason(
    trigger, direction: str, timing, structure, atr: float,
    *, squeeze_score: int | None = None,
) -> str | None:
    """Gate khusus Tier A (dipanggil setelah assign_tier). None = lolos.
    Tier B/C tidak pernah lewat sini, jadi perilaku mereka tidak berubah.

    FUNDING_SQUEEZE: wajib squeeze_micro_score ≥ SQUEEZE_MICRO_MIN_SCORE
    (bukan blok total seperti dulu — signal bagus tidak dibunuh diam-diam).
    """
    if trigger.setup_type in TIER_A_BLOCKED_SETUPS:
        return "setup_excluded"
    if trigger.setup_type == "FUNDING_SQUEEZE":
        if squeeze_score is None or int(squeeze_score) < SQUEEZE_MICRO_MIN_SCORE:
            return "squeeze_score_low"
    if timing.tp2_market_r + 1e-9 < TIER_A_MIN_MARKET_R:
        return "no_market_target"
    if trigger.setup_type == "TREND_CONTINUATION" and structure is not None and structure.events:
        ev = structure.events[-1]
        try:
            age_h = (now_utc() - ev.at).total_seconds() / 3600.0
        except Exception:  # noqa: BLE001 — waktu event tak terbaca: anggap basi
            return "bos_stale"
        if age_h > TIER_A_MAX_BOS_AGE_H:
            return "bos_stale"
        if atr > 0:
            entry_mid = (timing.entry_low + timing.entry_high) / 2.0
            if direction == "LONG":
                ext = (entry_mid - ev.level) / atr
            else:
                ext = (ev.level - entry_mid) / atr
            if ext > TIER_A_MAX_EXTENSION_ATR:
                return "extended"
    return None


def assign_tier(rr: float, real_confirms: int) -> str:
    """
    §I.2 Layer 6 tier — gate memakai REAL confirms saja (bukan fallback/proxy).

    A: RR≥2.5 + real_confirms≥3 | B: RR≥2.0 + real_confirms≥2 | C: sisanya.
    Epsilon 1e-9: hindari float miss (RR desain 3.0/1.5 = 2.0 tepat).
    Catatan: confidence ≠ tier. Conf tinggi + tier C = trigger kuat tapi
    confirm/RR belum tembus gerbang B (harusnya jarang untuk INTRADAY).

    CATATAN: di env dengan cross-exchange terblok (mis. GH Actions), source
    real yang tersedia semuanya dari HL: microstructure book, taker trade-flow
    (HLTradeFlowBuffer), dan ΔOI×Δharga (OISnapshotBuffer, hanya non-cascade &
    setelah ada baseline ≥10 menit — di-seed dari metric_oi saat startup, jadi
    hanya DB kosong / jeda restart >1 jam yang mengulang warm-up). Maka
    real_count max = 3 → Tier A reachable tanpa Binance/Bybit/Etherscan; tanpa
    ΔOI (cascade / belum ada baseline) max = 2 → Tier B. Ambang
    TIER_*_MIN_CONFIRMS tidak dilonggarkan. Proxy/fallback tidak dihitung di sini.
    """
    if rr + 1e-9 >= TIER_A_MIN_RR and real_confirms >= TIER_A_MIN_CONFIRMS:
        return "A"
    if rr + 1e-9 >= TIER_B_MIN_RR and real_confirms >= TIER_B_MIN_CONFIRMS:
        return "B"
    return "C"


# ----- L1 scan helper (semua trigger per asset) -----


def compute_confluence(
    *,
    real_count: int,
    has_structure: bool,
    structure_aligned: bool,
    htf_ok: bool,
    micro_real: bool,
    cascade_boost: bool = False,
) -> int:
    """
    §IV.7 soft confluence 0–5 (display + mild conf boost, bukan pengganti confirm).
    1) real confirm ≥1  2) real confirm ≥2  3) structure aligned
    4) HTF ok  5) micro book real / cascade boost
    """
    score = 0
    if real_count >= 1:
        score += 1
    if real_count >= 2:
        score += 1
    if has_structure and structure_aligned:
        score += 1
    if htf_ok:
        score += 1
    if micro_real or cascade_boost:
        score += 1
    return min(score, 5)




# TREND_CONTINUATION — konstanta (bukan magic number)
MOMENTUM_MAX_BOS_AGE_H = 6.0        # event BOS/CHoCH lebih tua dari ini = chase telat
MOMENTUM_RETEST_MAX_ATR = 1.5       # jarak maksimum retest di sisi "lanjut" arah trend
MOMENTUM_FAILED_BREAK_ATR = 0.5     # harga > 0.5 ATR di sisi salah level = failed breakout
# Intensi awal: 8 bps/8h. Dibandingkan dengan rate per jam HL → /8.
MOMENTUM_MAX_FUNDING_ABS = 0.0008 / 8  # sanity, bukan trigger


async def momentum_trend_agent(
    asset: AssetCtx,
    atr: float | None,
    memory: "MemoryEngine | None",
) -> TriggerHit | None:
    """
    TREND_CONTINUATION — BOS/CHoCH segar, retest asimetris, HTF searah.

    Urutan cek: murah dulu, panggilan HTF (bisa fetch REST) paling akhir.
    HTF dipanggil lewat htf_bias_gate() sendiri — tidak membaca cache mentah,
    jadi tidak bergantung pada simbol yang kebetulan sudah pernah trigger.
    """
    if atr is None or atr <= 0:
        return None
    px = asset.mid_px or asset.mark_px
    if not px or px <= 0:
        return None
    try:
        ctx = await get_structure_context(asset.symbol, atr, memory)
    except Exception:
        return None
    if ctx is None or not ctx.events:
        return None
    ev = ctx.events[-1]
    if ev.kind not in ("BOS", "CHoCH"):
        return None

    # 1) Usia event — break lama = entry telat
    try:
        age_h = (now_utc() - ev.at).total_seconds() / 3600.0
    except Exception:
        return None
    if age_h < 0 or age_h > MOMENTUM_MAX_BOS_AGE_H:
        return None

    direction = "LONG" if ev.direction == "UP" else "SHORT"

    # 2) Retest asimetris — searah breakout saja; harga jauh di sisi salah = failed
    if direction == "LONG":
        lo = ev.level - MOMENTUM_FAILED_BREAK_ATR * atr
        hi = ev.level + MOMENTUM_RETEST_MAX_ATR * atr
    else:
        lo = ev.level - MOMENTUM_RETEST_MAX_ATR * atr
        hi = ev.level + MOMENTUM_FAILED_BREAK_ATR * atr
    if not (lo <= px <= hi):
        return None

    # 3) Funding tidak berlawanan ekstrem (sanity)
    fund = float(getattr(asset, "funding", 0) or 0)
    if direction == "LONG" and fund > MOMENTUM_MAX_FUNDING_ABS:
        return None
    if direction == "SHORT" and fund < -MOMENTUM_MAX_FUNDING_ABS:
        return None

    # 4) Sweep berlawanan → skip
    if ctx.sweep is not None:
        if direction == "LONG" and ctx.sweep.direction == "SHORT":
            return None
        if direction == "SHORT" and ctx.sweep.direction == "LONG":
            return None

    # 5) HTF — paling mahal, terakhir. Strict: harus UP untuk LONG / DOWN untuk SHORT.
    #    NA / RANGE / INSUFFICIENT ditolak: trend-continuation butuh trend terkonfirmasi.
    try:
        htf_ok, htf_note = await htf_bias_gate(asset.symbol, direction, memory)
    except Exception:
        return None
    expected = "htf_up" if direction == "LONG" else "htf_down"
    if not htf_ok or htf_note != expected:
        return None

    dist = abs(px - ev.level)
    strength = max(0.3, min(1.0, 1.0 - (dist / (MOMENTUM_RETEST_MAX_ATR * atr))))
    return TriggerHit(
        symbol=asset.symbol,
        trigger_type="momentum_trend",
        strength=strength,
        direction_bias=direction,
        raw_value=dist,
        threshold=MOMENTUM_RETEST_MAX_ATR * atr,
        setup_type="TREND_CONTINUATION",
    )


def scan_triggers_for_asset(
    asset: AssetCtx,
    atr_now: float | None,
    cascade_usd_5m: float,
    memory: "MemoryEngine | None",
    setup_enabled: dict[str, bool] | None = None,
) -> list[TriggerHit]:
    """
    Jalankan agent L1 berbasis percentile: FUNDING_SQUEEZE, CASCADE_SCALP, COMPRESSION.
    TREND_CONTINUATION TIDAK di sini — dijalankan terpisah di run_pipeline_cycle
    (momentum_trend_agent, butuh HTF gate async). setup_enabled gate (§IV.6).
    """
    enabled = setup_enabled or {
        "FUNDING_SQUEEZE": True,
        "CASCADE_SCALP": True,
        "COMPRESSION": True,
    }
    hits: list[TriggerHit] = []

    if enabled.get("FUNDING_SQUEEZE", True):
        h = funding_agent(asset, memory)
        if h:
            hits.append(h)

    if enabled.get("CASCADE_SCALP", True) and cascade_usd_5m > 0:
        h = cascade_agent(
            asset.symbol, cascade_usd_5m, memory,
            day_ntl_vlm=float(getattr(asset, "day_ntl_vlm", 0) or 0),
        )
        if h:
            hits.append(h)

    if enabled.get("COMPRESSION", True) and atr_now is not None:
        px = asset.mid_px or asset.mark_px
        h = volatility_agent(asset.symbol, atr_now, px, memory)
        if h:
            hits.append(h)

    return hits


# =============================================================================
# §7  PIPELINE 8 LAYER
# =============================================================================
# L0 Universe → L1 Trigger → L2 Horizon → L3 Confirm → L4 Timing
# → L5 Context → L6 Veto+Tier → L7 Delivery (queue; Telegram di §12–13)


@dataclass
class PipelineSignal:
    """Sinyal lolos L6, siap delivery."""
    signal_id: str
    symbol: str
    direction: str
    horizon: str
    tier: str
    setup_type: str
    trigger_type: str
    entry_low: float
    entry_high: float
    stop_loss: float
    tp1: float
    tp2: float
    rr: float
    confidence: float
    base_confidence: float
    context_mult: float
    confirm_count: int
    active_agent_count: int
    reasoning: str
    created_at: datetime
    valid_until: datetime
    sl_basis: str = "atr"
    entry_basis: str = "atr"
    state: str = "PENDING"
    confluence: int = 0          # 0–5 score (§IV.7 / §XII)
    real_count: int = 0          # non-fallback confirms (tier gate)



# --- CoinGecko sector fallback (§III.4 tier-2, zero-auth, NOT price source) ---
_CG_LIST_CACHE: tuple[float, dict[str, str]] = (0.0, {})  # mono → {symbol_upper: id}
_CG_LIST_TTL = 86400.0



# Hard overrides — ticker collision di /coins/list (BTC≠batcat)
_CG_ID_OVERRIDE: dict[str, str] = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "BNB": "binancecoin",
    "XRP": "ripple", "DOGE": "dogecoin", "ADA": "cardano", "AVAX": "avalanche-2",
    "DOT": "polkadot", "LINK": "chainlink", "ATOM": "cosmos", "NEAR": "near",
    "APT": "aptos", "ARB": "arbitrum", "OP": "optimism", "SUI": "sui",
    "PEPE": "pepe", "WIF": "dogwifcoin", "BONK": "bonk", "WLD": "worldcoin-wld",
    "TAO": "bittensor", "AAVE": "aave", "UNI": "uniswap", "MKR": "maker",
    "LDO": "lido-dao", "CRV": "curve-dao-token", "PENDLE": "pendle",
    "ENA": "ethena", "JUP": "jupiter-exchange-solana", "PYTH": "pyth-network",
    "TIA": "celestia", "SEI": "sei-network", "INJ": "injective-protocol",
    "FET": "fetch-ai", "RENDER": "render-token", "HYPE": "hyperliquid",
    # Extended coverage (reduce /coins/list miss)
    "1INCH": "1inch",
    "ALGO": "algorand",
    "APE": "apecoin",
    "BLUR": "blur",
    "CAKE": "pancakeswap-token",
    "COMP": "compound-governance-token",
    "DYDX": "dydx-chain",
    "FIL": "filecoin",
    "GALA": "gala",
    "GRT": "the-graph",
    "ICP": "internet-computer",
    "IMX": "immutable-x",
    "JTO": "jito-governance-token",
    "KAS": "kaspa",
    "LTC": "litecoin",
    "MINA": "mina-protocol",
    "ONDO": "ondo-finance",
    "RUNE": "thorchain",
    "STRK": "starknet",
    "STX": "blockstack",
    "SUSHI": "sushi",
    "TRX": "tron"
}


async def _verify_cg_id_matches_ticker(
    cid: str,
    ticker: str,
    memory: "MemoryEngine | None" = None,
) -> bool:
    """Confirm /coins/{id} symbol field matches ticker (fail-closed on error)."""
    if not cid or not ticker:
        return False
    if not _circuit_allow("coingecko_rest"):
        return False

    async def _call() -> Any:
        await _cg_pace()
        return await http_get_json(
            f"https://api.coingecko.com/api/v3/coins/{cid}"
            f"?localization=false&tickers=false&market_data=false"
            f"&community_data=false&developer_data=false&sparkline=false",
            timeout=15.0,
        )

    try:
        raw = await with_retry("coingecko_rest", _call, memory)
    except Exception as e:
        logger.debug("cg verify fail-soft %s: %s", cid, type(e).__name__)
        return False
    if not isinstance(raw, dict):
        return False
    sym = str(raw.get("symbol") or "").upper().strip()
    return sym == ticker.upper()


async def _coingecko_heuristic_lookup(ticker: str) -> str | None:
    """Lapis 3: /coins/list cache → best candidate id (belum diverifikasi)."""
    global _CG_LIST_CACHE
    now_m = time.monotonic()
    if now_m - _CG_LIST_CACHE[0] < _CG_LIST_TTL and _CG_LIST_CACHE[1]:
        mapping = _CG_LIST_CACHE[1]
    else:
        if not _circuit_allow("coingecko_rest"):
            return (_CG_LIST_CACHE[1] or {}).get(ticker)

        async def _call() -> Any:
            await _cg_pace()
            return await http_get_json(
                "https://api.coingecko.com/api/v3/coins/list",
                timeout=25.0,
            )

        try:
            raw = await with_retry("coingecko_rest", _call, None)
        except Exception as e:
            logger.debug("coingecko list fail-soft: %s", type(e).__name__)
            # poison timestamp supaya tidak spam tiap call (TTL pendek 15m)
            _CG_LIST_CACHE = (now_m, _CG_LIST_CACHE[1] or {})
            return (_CG_LIST_CACHE[1] or {}).get(ticker)
        buckets: dict[str, list[tuple[str, str]]] = {}
        if isinstance(raw, list):
            for row in raw:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").upper()
                cid = str(row.get("id") or "").strip()
                name = str(row.get("name") or "").strip().lower()
                if not sym or not cid:
                    continue
                buckets.setdefault(sym, []).append((cid, name))
        mapping: dict[str, str] = {}
        for sym, cands in buckets.items():
            cands_sorted = sorted(
                cands,
                key=lambda t: (
                    0 if t[0] == sym.lower() else 1,
                    0 if t[1].startswith(sym.lower()) else 1,
                    len(t[0]),
                ),
            )
            mapping[sym] = cands_sorted[0][0]
        if mapping:
            _CG_LIST_CACHE = (now_m, mapping)
        else:
            _CG_LIST_CACHE = (now_m, _CG_LIST_CACHE[1] or {})
    return mapping.get(ticker)


# Pembatas laju CoinGecko (API publik ±30 request/menit). 2,5 dtk ≈ 24/menit.
_CG_MIN_INTERVAL_SEC = 2.5
_cg_last_call: list[float] = [0.0]


async def _cg_pace() -> None:
    """Jeda minimum antar panggilan CoinGecko. Dipakai di semua jalur CoinGecko."""
    wait = _CG_MIN_INTERVAL_SEC - (time.monotonic() - _cg_last_call[0])
    if wait > 0:
        await asyncio.sleep(wait)
    _cg_last_call[0] = time.monotonic()


async def _coingecko_symbol_id(
    symbol: str,
    memory: "MemoryEngine | None" = None,
) -> str | None:
    """Map HL ticker → CoinGecko id — 3 lapis.

    1. _CG_ID_OVERRIDE (kurasi manual, conf 1.0)
    2. symbol_cg_id table (self-learned, conf ≥ 0.6)
    3. /coins/list heuristic + verify /coins/{id} → learn
    """
    ticker = _base_ticker(symbol)
    if not ticker:
        return None

    # Lapis 1: override manual
    if ticker in _CG_ID_OVERRIDE:
        return _CG_ID_OVERRIDE[ticker]

    # Lapis 2: learned cache (DB)
    if memory is not None:
        cached = memory.get_cg_id(ticker)
        if cached is not None and cached[1] >= 0.6:
            return cached[0]

    # Lapis 3: heuristic + verify
    cid = await _coingecko_heuristic_lookup(ticker)
    if not cid:
        return None
    ok = await _verify_cg_id_matches_ticker(cid, ticker, memory)
    if not ok:
        logger.debug(
            "cg id reject · %s → %s (symbol mismatch)",
            ticker, cid,
        )
        return None
    if memory is not None:
        memory.learn_cg_id(
            ticker, cid, source="heuristic+verify", confidence=0.85,
        )
    return cid


def _cg_categories_to_tag(cats: list) -> str:
    """Kategori CoinGecko → tag sektor. Tanpa kecocokan → OTHER."""
    for cat in cats:
        key = str(cat or "").strip().lower().replace(" ", "-")
        for cg_key, tag in _CG_CATEGORY_MAP.items():
            if cg_key in key or key in cg_key:
                return tag
        low = str(cat or "").lower()
        if "meme" in low:
            return "MEME"
        if re.search(r"\bdefi\b", low) or re.search(r"\bdex\b", low):
            return "DEFI"
        if "layer 1" in low or "layer-1" in low:
            return "L1"
        if "layer 2" in low or "layer-2" in low or "rollup" in low:
            return "L2"
        if "artificial intelligence" in low or low == "ai":
            return "AI"
        if "game" in low:
            return "GAMEFI"
        if "stable" in low:
            return "STABLE"
        if "real-world" in low or "rwa" in low:
            return "RWA"
    return "OTHER"


async def coingecko_sector_status(
    symbol: str,
    memory: "MemoryEngine | None" = None,
) -> tuple[str | None, str]:
    """(tag, status). status: 'ok' (tag valid, bisa OTHER) · 'unresolved' (koin tidak ada di
    CoinGecko) · 'error' (jaringan/circuit — jangan disimpan, coba lagi nanti)."""
    cid = await _coingecko_symbol_id(symbol, memory)
    if not cid:
        return None, "unresolved"
    if not _circuit_allow("coingecko_rest"):
        return None, "error"

    async def _call() -> Any:
        await _cg_pace()
        return await http_get_json(
            f"https://api.coingecko.com/api/v3/coins/{cid}"
            f"?localization=false&tickers=false&market_data=false"
            f"&community_data=false&developer_data=false&sparkline=false",
            timeout=20.0,
        )

    try:
        raw = await with_retry("coingecko_rest", _call, None)
    except Exception as e:
        logger.debug("coingecko coin fail-soft %s: %s", symbol, type(e).__name__)
        return None, "error"
    if not isinstance(raw, dict):
        return None, "error"
    cats = raw.get("categories") or []
    if not isinstance(cats, list):
        return None, "error"
    return _cg_categories_to_tag(cats), "ok"


async def coingecko_sector_tag(
    symbol: str,
    memory: "MemoryEngine | None" = None,
) -> str | None:
    """Wrapper kompatibel: tag bila ok, None bila tidak bisa ditentukan."""
    tag, status = await coingecko_sector_status(symbol, memory)
    return tag if status == "ok" else None


# Peta cadangan koin → sektor dari daftar taksonomi (_SECTORS). Dipakai HANYA untuk narasi
# di Snapshot; tidak menyentuh skor. Koin yang masuk dua sektor (mis. RENDER: AI & DEPIN)
# mengambil sektor pertama sesuai urutan _SECTORS, deterministik.
def _build_sector_seed() -> dict[str, str]:
    seed: dict[str, str] = {}
    for sd in _SECTORS:
        for coin in sd.examples:
            seed.setdefault(coin.upper(), sd.tag)
    return seed


_SECTOR_SEED_BY_COIN = _build_sector_seed()


def narrative_sector_for(memory: "MemoryEngine | None", symbol: str) -> str | None:
    """Tag sektor untuk narasi: tag DB (hasil scan) → peta cadangan taksonomi.
    k-prefix HL (kPEPE) dibaca sebagai PEPE bila basenya ada di peta."""
    tag = get_symbol_sector(memory, symbol) if memory is not None else None
    if tag and str(tag).upper() != "OTHER":
        return str(tag).upper()
    canon = canon_hl_symbol(symbol)
    if canon in _SECTOR_SEED_BY_COIN:
        return _SECTOR_SEED_BY_COIN[canon]
    if canon[:1] == "k" and canon[1:].upper() in _SECTOR_SEED_BY_COIN:
        return _SECTOR_SEED_BY_COIN[canon[1:].upper()]
    return _SECTOR_SEED_BY_COIN.get(canon.upper())


def get_symbol_sector(memory: "MemoryEngine | None", symbol: str) -> str | None:
    """Read the sector tag written by the optional Gemini sector scan."""
    if memory is None or memory._conn is None:
        return None
    row = memory._conn.execute(
        "SELECT sector FROM symbol_metadata WHERE symbol = ?", (symbol,)
    ).fetchone()
    if row is None:
        return None
    sector = row["sector"]
    return str(sector) if sector else None


US10Y_HIGH = 4.5
US10Y_LOW = 3.5
US10Y_VALID = (0.0, 15.0)
DXY_HIGH = 105.0
DXY_LOW = 100.0
DXY_VALID = (50.0, 200.0)


async def context_modifier(
    symbol: str,
    direction: str,
    anchor: str | None,
    *,
    us10y: float | None = None,
    dxy: float | None = None,
    fear_greed: float | None = None,
    anchor_corr: float | None = None,
    news_bias: str | None = None,
    sector: str | None = None,
    sector_bias: str | None = None,
    stablecoin_flow_7d_pct: float | None = None,
    cryptopanic_bias: str | None = None,
) -> float:
    """
    L5 Context — multiplier 0.5–1.2 (§I.2).
    Fail-soft: data kosong → 1.0 (netral).
    US10Y / DXY / F&G / corr / RSS / sector / stablecoin flow / CryptoPanic.
    """
    mult = 1.0
    _ = (symbol, anchor)
    if us10y is not None and not (US10Y_VALID[0] <= us10y <= US10Y_VALID[1]):
        logger.debug("context_modifier · us10y=%s di luar rentang → diabaikan", us10y)
        us10y = None
    if dxy is not None and not (DXY_VALID[0] <= dxy <= DXY_VALID[1]):
        logger.debug("context_modifier · dxy=%s di luar rentang → diabaikan", dxy)
        dxy = None
    n_in = sum(x is not None for x in (
        us10y, dxy, fear_greed, anchor_corr, news_bias,
        sector, sector_bias, stablecoin_flow_7d_pct, cryptopanic_bias,
    ))
    if n_in == 0:
        logger.debug("context_modifier · no inputs → neutral")
    if us10y is not None:
        if us10y >= US10Y_HIGH:
            mult *= 0.92 if direction == "LONG" else 1.05
        elif us10y <= US10Y_LOW:
            mult *= 1.05 if direction == "LONG" else 0.95
    # DXY kuat → risk-off crypto; lemah → risk-on
    if dxy is not None:
        if dxy >= DXY_HIGH:
            mult *= 0.94 if direction == "LONG" else 1.04
        elif dxy <= DXY_LOW:
            mult *= 1.03 if direction == "LONG" else 0.97
    if fear_greed is not None:
        if fear_greed <= 25:
            mult *= 1.08 if direction == "LONG" else 0.94
        elif fear_greed <= 40:
            mult *= 1.03 if direction == "LONG" else 0.97
        elif fear_greed >= 75:
            mult *= 0.94 if direction == "LONG" else 1.08
        elif fear_greed >= 60:
            mult *= 0.97 if direction == "LONG" else 1.03
    if anchor_corr is not None:
        if anchor_corr >= 0.75:
            mult *= 0.97
        elif anchor_corr <= 0.2:
            mult *= 1.03
    if news_bias in ("BULLISH", "BEARISH"):
        if news_bias == "BULLISH":
            mult *= 1.04 if direction == "LONG" else 0.96
        else:
            mult *= 1.04 if direction == "SHORT" else 0.96
    if sector and sector_bias in ("BULLISH", "BEARISH"):
        if sector_bias == "BULLISH":
            mult *= 1.03 if direction == "LONG" else 0.97
        else:
            mult *= 1.03 if direction == "SHORT" else 0.97
    # DefiLlama stablecoin circulating 7d % — naik = dana baru masuk pasar
    if stablecoin_flow_7d_pct is not None:
        if stablecoin_flow_7d_pct >= 1.5:
            mult *= 1.03 if direction == "LONG" else 0.97
        elif stablecoin_flow_7d_pct <= -1.5:
            mult *= 0.97 if direction == "LONG" else 1.03
    if cryptopanic_bias in ("BULLISH", "BEARISH"):
        if cryptopanic_bias == "BULLISH":
            mult *= 1.03 if direction == "LONG" else 0.97
        else:
            mult *= 1.03 if direction == "SHORT" else 0.97
    return clamp(mult, 0.5, 1.2)



# Official FOMC decision days 2026–2027 (statement ~18:00 UTC = 14:00 ET)
_FOMC_DECISION_DAYS: tuple[str, ...] = (
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-05-05", "2027-06-16",
    "2027-07-28", "2027-09-15", "2027-11-03", "2027-12-15",
)


def _first_friday(year: int, month: int) -> date:
    """Jumat pertama dalam bulan (tanggal saja; jam rilis ditentukan MACRO_RELEASE_TIMES_ET)."""
    d = date(year, month, 1)
    while d.weekday() != 4:  # Mon=0 … Fri=4
        d += timedelta(days=1)
    return d


def _et_to_utc(day: date, hhmm: str) -> datetime:
    """Jam rilis New York (ET) pada tanggal `day` → instan UTC, mengikuti DST AS pada tanggal itu.
    Contoh: 08:30 ET = 12:30 UTC saat EDT (Mar–Nov 1), 13:30 UTC saat EST."""
    hh, mm = (int(x) for x in hhmm.split(":"))
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    off = _us_eastern_offset_hours(noon)  # -4 (EDT) atau -5 (EST)
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=UTC) - timedelta(hours=off)


def builtin_macro_events(horizon_days: int = MACRO_BUILTIN_HORIZON_DAYS) -> list[dict]:
    """
    Builtin schedule (bukan scrape Forex Factory):
      FOMC resmi, NFP (Jumat pertama), Jobless Claims (Kamis 12:30Z),
      CPI approx mid-month 12:30Z.
    Selalu tersedia tanpa Gemini/env — L6 blackout tidak buta.
    """
    now = now_utc()
    end = now + timedelta(days=horizon_days)
    out: list[dict] = []
    for day in _FOMC_DECISION_DAYS:
        try:
            dt = _et_to_utc(date.fromisoformat(day), MACRO_RELEASE_TIMES_ET["FOMC"])
        except ValueError:
            continue
        if now - timedelta(hours=2) <= dt <= end:
            out.append({"name": "FOMC", "at": dt, "impact": "high"})
    # NFP: first Friday of current + next months
    y, m = now.year, now.month
    for _ in range(max(3, horizon_days // 28 + 2)):
        nfp = _et_to_utc(_first_friday(y, m), MACRO_RELEASE_TIMES_ET["NFP"])
        if now - timedelta(hours=2) <= nfp <= end:
            out.append({"name": "NFP", "at": nfp, "impact": "high"})
        m += 1
        if m > 12:
            m = 1
            y += 1
    # Jobless Claims — setiap Kamis 08:30 ET (medium), dikonversi per tanggal (DST)
    d0 = (now - timedelta(hours=2)).date()
    d1 = end.date()
    cur = d0
    while cur <= d1:
        if cur.weekday() == 3:  # Thursday
            dt = _et_to_utc(cur, MACRO_RELEASE_TIMES_ET["Jobless Claims"])
            if now - timedelta(hours=2) <= dt <= end:
                out.append({"name": "Jobless Claims", "at": dt, "impact": "medium"})
        cur += timedelta(days=1)
    # CPI approx — tanggal 12 tiap bulan 12:30 UTC (high); bukan BLS exact
    y, m = now.year, now.month
    for _ in range(max(3, horizon_days // 28 + 2)):
        try:
            dt = _et_to_utc(date(y, m, 12), MACRO_RELEASE_TIMES_ET["CPI"])
        except ValueError:
            dt = None
        if dt is not None and now - timedelta(hours=2) <= dt <= end:
            out.append({"name": "CPI (approx)", "at": dt, "impact": "high"})
        m += 1
        if m > 12:
            m = 1
            y += 1
    out.sort(key=lambda x: x["at"])
    return out


# Nama yang sama untuk rilis yang sama dari sumber berbeda (builtin vs feed Gemini).
_MACRO_NAME_ALIASES: dict[str, str] = {
    "UNEMPLOYMENT CLAIMS": "JOBLESS CLAIMS",
    "INITIAL JOBLESS CLAIMS": "JOBLESS CLAIMS",
    "CPI (APPROX)": "CPI",
    "CPI (APPROXIMATE)": "CPI",
}


def _macro_name_key(name: str) -> str:
    """Kunci dedup nama event makro (huruf besar, alias disatukan)."""
    k = " ".join(str(name or "").upper().split())
    return _MACRO_NAME_ALIASES.get(k, k)


def _normalize_macro_items(data: list) -> list[dict]:
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("event") or "macro").strip()
        at_raw = item.get("at") or item.get("time") or item.get("when")
        if not name or not at_raw:
            continue
        try:
            if isinstance(at_raw, datetime):
                dt = at_raw
            else:
                dt = datetime.fromisoformat(str(at_raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        impact = str(item.get("impact") or "high").strip().lower()
        if impact not in ("high", "medium", "low"):
            impact = "high"
        out.append({"name": name, "at": dt, "impact": impact})
    return out


def _normalize_feed_items(items: list) -> list[dict]:
    """Feed FF: {title, country, date (ISO+offset), impact}. Hanya high/medium; holiday/low dibuang."""
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        imp = str(it.get("impact") or "").strip().lower()
        ccy = str(it.get("country") or "").strip().upper()
        if not title or imp not in ("high", "medium"):
            continue
        try:
            dt = datetime.fromisoformat(str(it.get("date") or ""))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        out.append({"name": title[:40], "at": dt.astimezone(UTC), "impact": imp, "ccy": ccy})
    return out


def is_macro_veto_event(ccy: str, impact: str) -> bool:
    """True bila event feed boleh memicu jeda entry (whitelist mata uang, lihat MACRO_VETO_CCY_HIGH_ONLY)."""
    c = (ccy or "").upper()
    if c == "USD":
        return impact in ("high", "medium")
    return c in MACRO_VETO_CCY_HIGH_ONLY and impact == "high"


def macro_feed_events(memory: "MemoryEngine | None", *, veto_only: bool = True) -> list[dict]:
    """Event dari feed tersimpan. veto_only=True → hanya yang boleh memicu jeda entry."""
    if memory is None:
        return []
    raw = (memory.get_runtime("macro_feed_json") or "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[dict] = []
    for it in items if isinstance(items, list) else []:
        try:
            at = datetime.fromisoformat(str(it["at"]))
        except (KeyError, TypeError, ValueError):
            continue
        name = str(it.get("name") or "")
        ccy = str(it.get("ccy") or "")
        impact = str(it.get("impact") or "high")
        if not name or (veto_only and not is_macro_veto_event(ccy, impact)):
            continue
        out.append({"name": name, "at": at, "impact": impact, "ccy": ccy})
    return out


async def refresh_macro_feed(memory: "MemoryEngine | None") -> int:
    """Ambil kalender publik (feed tidak resmi). Cache 1 jam; gagal → retry 15 menit. Fail-soft."""
    if memory is None or not MACRO_FEED_ENABLED:
        return 0
    try:
        last = float(memory.get_runtime("macro_feed_ts") or 0.0)
    except (TypeError, ValueError):
        last = 0.0
    if time.time() - last < MACRO_FEED_TTL_SEC:
        return 0
    try:
        raw = await http_get_json(MACRO_FEED_URL, timeout=MACRO_FEED_TIMEOUT_SEC)
    except Exception as e:  # noqa: BLE001
        memory.set_runtime("macro_feed_ok", "0")
        memory.set_runtime(
            "macro_feed_ts",
            str(time.time() - MACRO_FEED_TTL_SEC + MACRO_FEED_RETRY_SEC),
        )
        logger.info("📅 macro feed · gagal (%s) · retry 15m · builtin+AI tetap aktif", type(e).__name__)
        return 0
    items = _normalize_feed_items(raw if isinstance(raw, list) else [])
    memory.set_runtime("macro_feed_json", json.dumps([
        {"name": it["name"], "at": it["at"].isoformat(), "impact": it["impact"], "ccy": it["ccy"]}
        for it in items
    ]))
    memory.set_runtime("macro_feed_ok", "1")
    memory.set_runtime("macro_feed_ts", str(time.time()))
    logger.info("📅 macro feed · %d event high/medium", len(items))
    return len(items)


# ---- Kalender crypto (INFO SAJA, tidak memblok entry) ----
def _easter_sunday(year: int) -> "date":
    """Easter Sunday (algoritma Meeus/Jones/Butcher, kalender Gregorian)."""
    from datetime import date as _date
    a = year % 19
    b, c = divmod(year, 100)
    d, e_ = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e_ + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = ((h + l_ - 7 * m + 114) % 31) + 1
    return _date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> "date":
    """Weekday: Senin=0 … Minggu=6. n>0 = ke-n dalam bulan; n=-1 = terakhir."""
    from datetime import date as _date
    if n > 0:
        first = _date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = _date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _nyse_observed(d: "date") -> "date":
    """Aturan NYSE: libur jatuh di Sabtu → diamati Jumat; Minggu → Senin."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def us_market_holidays(year: int) -> dict:
    """Hari libur bursa AS (NYSE) untuk satu tahun. Perkiraan: tanpa early-close & penutupan khusus."""
    from datetime import date as _date
    h: dict = {}
    jan1 = _date(year, 1, 1)
    if jan1.weekday() == 6:          # Minggu → Senin 2 Jan diamati
        h[_date(year, 1, 2)] = "New Year"
    elif jan1.weekday() != 5:        # Sabtu → tidak ada pengamatan
        h[jan1] = "New Year"
    h[_nth_weekday(year, 1, 0, 3)] = "MLK Day"
    h[_nth_weekday(year, 2, 0, 3)] = "Presidents Day"
    h[_easter_sunday(year) - timedelta(days=2)] = "Good Friday"
    h[_nth_weekday(year, 5, 0, -1)] = "Memorial Day"
    h[_nyse_observed(_date(year, 6, 19))] = "Juneteenth"
    h[_nyse_observed(_date(year, 7, 4))] = "Independence Day"
    h[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    h[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving"
    h[_nyse_observed(_date(year, 12, 25))] = "Christmas"
    return h


def next_deribit_monthly_expiry(now: datetime) -> datetime:
    """Opsi bulanan Deribit: Jumat terakhir tiap bulan, 08:00 UTC."""
    for k in range(0, 3):
        idx = now.month - 1 + k
        y, m = now.year + idx // 12, idx % 12 + 1
        d = _nth_weekday(y, m, 4, -1)
        at = datetime(d.year, d.month, d.day, 8, 0, tzinfo=UTC)
        if at > now:
            return at
    raise RuntimeError("unreachable")


def next_cme_quarterly_expiry(now: datetime) -> datetime | None:
    """Futures CME kuartalan (Mar/Jun/Sep/Dec), perkiraan: Jumat terakhir bulan kontrak. Jam tidak dipakai."""
    for y in (now.year, now.year + 1):
        for m in (3, 6, 9, 12):
            d = _nth_weekday(y, m, 4, -1)
            at = datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC)
            if at > now:
                return at
    return None


def crypto_info_events(now: datetime, horizon_days: int = 45) -> list[dict]:
    """Event konteks crypto. SELALU info: tidak pernah masuk parse_macro_events / veto_checks."""
    end = now + timedelta(days=horizon_days)
    out: list[dict] = []
    dv = next_deribit_monthly_expiry(now)
    if dv <= end:
        out.append({"name": "Opsi Deribit bulanan", "at": dv, "kind": "deribit"})
    cme = next_cme_quarterly_expiry(now)
    if cme is not None and cme <= end:
        out.append({"name": "Futures CME kuartalan", "at": cme, "kind": "cme"})
    years = {now.year, end.year}
    for y in years:
        for d, name in us_market_holidays(y).items():
            if now.date() <= d <= end.date():
                out.append({
                    "name": f"Bursa AS libur · {name}",
                    "at": datetime(d.year, d.month, d.day, tzinfo=UTC),
                    "kind": "us_holiday",
                })
    out.sort(key=lambda x: x["at"])
    return out


def parse_macro_events(
    memory: "MemoryEngine | None" = None,
) -> list[dict]:
    """
    §V.3 #12 Macro calendar role (builtin + Gemini + env) — bukan scrape FF.
    Merge (dedup by name+day):
      1. builtin (FOMC + NFP) — selalu ada
      2. memory runtime macro_events_json (Gemini harian)
      3. CRYPTONE_MACRO_EVENTS env JSON (override manual)
    Env/Gemini entries menang atas builtin untuk name+hari yang sama.
    """
    merged: dict[tuple[str, str], dict] = {}

    def _put(items: list[dict], *, prefer: bool) -> None:
        for ev in items:
            key = (_macro_name_key(ev["name"]), ev["at"].strftime("%Y-%m-%d"))
            if prefer or key not in merged:
                merged[key] = ev

    _put(builtin_macro_events(), prefer=False)
    _put(macro_feed_events(memory, veto_only=True), prefer=False)

    raw = ""
    if memory is not None:
        raw = (memory.get_runtime("macro_events_json") or "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                _put(_normalize_macro_items(data), prefer=True)
        except json.JSONDecodeError:
            logger.warning("macro_events runtime invalid JSON — ignore")

    env_raw = (os.environ.get("CRYPTONE_MACRO_EVENTS") or "").strip()
    if env_raw:
        try:
            data = json.loads(env_raw)
            if isinstance(data, list):
                _put(_normalize_macro_items(data), prefer=True)
        except json.JSONDecodeError:
            logger.warning("CRYPTONE_MACRO_EVENTS invalid JSON — ignore")

    out = sorted(merged.values(), key=lambda x: x["at"])
    return out


def macro_events_today(memory: "MemoryEngine | None" = None) -> list[dict]:
    """High/medium events in local-UTC calendar day (today)."""
    now = now_utc()
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + timedelta(days=1)
    return [
        ev for ev in parse_macro_events(memory)
        if day0 <= ev["at"] < day1 and ev["impact"] in ("high", "medium")
    ]


def _fmt_macro_wib(dt: datetime, *, with_date: bool = False) -> str:
    """UTC event → WIB. Naive = UTC."""
    w = _as_wib(dt)
    if with_date:
        hari = ("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min")[w.weekday()]
        bulan = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")[w.month - 1]
        return f"{hari} {w.day:02d} {bulan} {w:%H:%M} WIB"
    return w.strftime("%H:%M WIB")


_MACRO_DAY_ID = ("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min")
_MACRO_MON_ID = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")


def _macro_day_label(dt: datetime) -> str:
    w = _as_wib(dt)
    return f"{_MACRO_DAY_ID[w.weekday()]} {w.day:02d} {_MACRO_MON_ID[w.month - 1]}"


def _macro_trim(name: str, n: int = 32) -> str:
    s = str(name).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def format_macro_digest(memory: "MemoryEngine | None" = None) -> str:
    """Digest kalender harian (jam WIB), dikelompokkan per hari. Hanya event yang boleh memicu jeda entry."""
    now = now_utc()
    events = parse_macro_events(memory)
    today = macro_events_today(memory)
    today_ids = {(ev["name"], ev["at"].isoformat()) for ev in today}
    week = sorted(
        (
            ev for ev in events
            if now - timedelta(hours=1) <= ev["at"] <= now + timedelta(days=7)
            and ev["impact"] in ("high", "medium")
            and (ev["name"], ev["at"].isoformat()) not in today_ids
        ),
        key=lambda ev: ev["at"],
    )[:MACRO_DIGEST_WEEK_MAX]

    def _dot(ev) -> str:
        return "🔴" if ev["impact"] == "high" else "🟠"

    lines = ["📅 Kalender Makro · WIB", "🔴 high   🟠 medium", "━" * 22, "",
             f"Hari ini · {_macro_day_label(now)}"]
    if today:
        for ev in today:
            delta = (ev["at"] - now).total_seconds() / 60.0
            window = EVENT_BLACKOUT_MIN if ev.get("impact") == "high" else EVENT_BLACKOUT_MEDIUM_MIN
            warn = "  ⛔ jeda entry" if abs(delta) < window else ""
            lines.append(f"{_as_wib(ev['at']):%H:%M}  {_macro_trim(ev['name'])}  {_dot(ev)}{warn}")
    else:
        lines.append("Tidak ada event besar")
    if week:
        lines += ["", "7 hari ke depan"]
        last_day = None
        for ev in week:
            day = _macro_day_label(ev["at"])
            if day != last_day:
                lines.append(day)
                last_day = day
            lines.append(f"{_as_wib(ev['at']):%H:%M}  {_macro_trim(ev['name'])}  {_dot(ev)}")
    return "\n".join(lines)


def minutes_to_next_macro(
    memory: "MemoryEngine | None" = None,
) -> tuple[float | None, str | None, str | None]:
    """
    Menit ke event makro berikutnya (high/medium).
    Prioritas: env override → runtime (Gemini) → CRYPTONE_MACRO_EVENTS.
    Return (minutes, event_name, impact) atau (None, None, None).
    impact = "high" | "medium" | "override".
    """
    raw = (os.environ.get("CRYPTONE_MINUTES_TO_NEXT_MACRO") or "").strip()
    if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
        return float(raw), "override", "high"
    events = parse_macro_events(memory)
    if not events:
        return None, None, None
    now = now_utc()
    # Window per impact: high ±60m, medium ±30m
    near = None  # (abs_delta, delta, name, impact)
    future = None
    for ev in events:
        impact = str(ev.get("impact") or "high").lower()
        if impact == "low":
            continue
        window = EVENT_BLACKOUT_MIN if impact == "high" else EVENT_BLACKOUT_MEDIUM_MIN
        delta_m = (ev["at"] - now).total_seconds() / 60.0
        if -window <= delta_m <= window:
            if near is None or abs(delta_m) < near[0]:
                near = (abs(delta_m), delta_m, str(ev["name"]), impact)
        elif delta_m > 0 and (future is None or delta_m < future[0]):
            future = (delta_m, str(ev["name"]), impact)
    if near is not None:
        return near[1], near[2], near[3]
    if future is not None:
        return future[0], future[1], future[2]
    return None, None, None



def macro_risk_lane(
    memory: "MemoryEngine | None" = None,
) -> tuple[str, str]:
    """Blueprint gerbang makro: HIJAU / KUNING / MERAH.

    MERAH  — dalam jendela blackout event high/medium, atau black swan ON
    KUNING — BS elevated, atau event high < 6 jam, atau F&G ekstrem (≤15 / ≥85)
    HIJAU  — normal

    Dipakai Snapshot + soft demote tier (bukan pengganti veto hard blackout).
    """
    # Black swan hard
    bs = "0"
    if memory is not None:
        try:
            bs = str(memory.get_runtime("black_swan_mode") or "0")
        except Exception:
            bs = "0"
    if bs == "1":
        return "MERAH", "black swan aktif · hentikan entry baru"

    mins, ev_name, ev_impact = minutes_to_next_macro(memory)
    if mins is not None and ev_name:
        impact = (ev_impact or "high").lower()
        window = EVENT_BLACKOUT_MIN if impact == "high" else EVENT_BLACKOUT_MEDIUM_MIN
        if abs(mins) < window:
            return "MERAH", f"blackout {ev_name} · {mins:+.0f}m"

    if bs == "ELEVATED":
        return "KUNING", "black swan elevated · hanya setup kuat"

    # Event high dalam 6 jam (belum blackout)
    if mins is not None and ev_name and (ev_impact or "high").lower() == "high":
        if 0 < mins <= 360:
            return "KUNING", f"{ev_name} dalam {mins / 60:.1f} jam · waspada volatilitas"

    # Fear & Greed ekstrem (fail-soft)
    fng = None
    if memory is not None:
        try:
            raw = (memory.get_runtime("last_fng") or "").strip()
            if raw:
                fng = float(raw)
        except (TypeError, ValueError):
            fng = None
    if fng is None:
        try:
            fng = _FNG_CACHE.get("value")
        except Exception:
            fng = None
    if fng is not None:
        try:
            fv = float(fng)
            if fv <= 15:
                return "KUNING", f"F&G {fv:.0f} ekstrem"  # label lengkap ada di baris Sentimen
            if fv >= 85:
                return "KUNING", f"F&G {fv:.0f} ekstrem"
        except (TypeError, ValueError):
            pass

    if mins is not None and ev_name and mins > 0:
        return "HIJAU", f"normal · next {ev_name} {mins / 60:.1f} jam"
    return "HIJAU", "normal"


def veto_checks(
    memory: "MemoryEngine | None",
    symbol: str,
    confidence_final: float,
    confidence_floor: float = CONFIDENCE_FLOOR_COLD,
    setup_type: str | None = None,
    direction: str | None = None,
) -> tuple[bool, str]:
    """
    L6 Veto. Return (ok, reason).
    - concurrent limit
    - symbol cooldown
    - confidence floor
    Blackout event (Forex Factory) → fail-soft skip kalau env kosong.
    """
    if confidence_final < confidence_floor:
        return False, f"confidence {confidence_final:.2f} < floor {confidence_floor:.2f}"
    # Macro blackout dulu (env-only, tidak butuh DB)
    mins, ev_name, ev_impact = minutes_to_next_macro(memory)
    if mins is not None:
        window = EVENT_BLACKOUT_MIN if (ev_impact or "high") == "high" else EVENT_BLACKOUT_MEDIUM_MIN
        if abs(mins) < window:
            label = ev_name or "macro"
            return False, f"macro blackout {label} ({ev_impact or 'high'}) {mins:.0f}m"
    if memory is None:
        return True, "ok"
    if memory.count_active_signals() >= MAX_CONCURRENT_SIGNALS:
        return False, "max concurrent signals"
    n_l, n_s = memory.count_active_by_direction()
    d = (direction or "").upper()
    if d == "LONG" and n_l >= MAX_LONG_ACTIVE:
        return False, f"max long active {n_l}"
    if d == "SHORT" and n_s >= MAX_SHORT_ACTIVE:
        return False, f"max short active {n_s}"
    # total risk = count — redundant dengan concurrent. Directional cap yang nyata.
    if memory.has_active_symbol(symbol):
        return False, "symbol still active"
    if memory.symbol_post_loss_blocked(symbol):
        return False, "post-loss penalty box"
    if memory.symbol_on_cooldown(symbol):
        return False, "symbol cooldown"
    if memory.setup_signals_paused(setup_type):
        return False, "setup-loss pause"
    if memory.signals_paused():
        return False, "global-loss pause"
    return True, "ok"


# Read-through cache ATR 1h. ATR14 dari bar 1h berubah lambat, jadi refetch tiap
# cycle 5 menit untuk ~178 simbol itu boros (178 REST call serial). Hanya hasil
# fetch LIVE yang di-cache; fallback DB TIDAK pernah di-cache
# supaya data buruk tidak "menempel" sampai TTL habis.
# Trade-off: baris metric_atr (basis P20 compression) terisi ~1 sampel per TTL
# per simbol, bukan per cycle — sampel 5-menit berdekatan sangat berautokorelasi
# jadi distribusi P20 nyaris tidak berubah, hanya cold-start (<30 sampel) lebih lama.
ATR_CACHE_TTL_SEC = 900.0            # 15 menit = 3 cycle default
ATR_PREFETCH_CONCURRENCY = 6         # paralel terbatas, hindari burst rate-limit HL
# Jejak audit fail-closed: ATR tak tersedia (candle+DB kosong) → WARNING, tapi
# maksimal 1x per simbol per jam (outage HL = ~178 simbol × tiap cycle → spam).
ATR_UNAVAILABLE_WARN_TTL_SEC = 3600.0
_ATR_WARN_COUNT = 0
_ATR_WARN_WINDOW = 0.0
_HL_TRUNC_WARNED: dict[str, float] = {}
_HL_LAST_TRUNCATED: dict[str, bool] = {}
_HL_TRUNC_WARN_TTL = 3600.0
_ATR_UNAVAILABLE_WARNED: dict[str, float] = {}
_ATR_CACHE: dict[str, tuple[float, float]] = {}  # symbol:tf → (monotonic_ts, atr)


def _atr_tf_for_horizon(horizon: str | None) -> str:
    """SCALPING → 15m, SWING → 4h, else 1h. Lifetime match SL width."""
    h = (horizon or "").upper()
    if h == "SCALPING":
        return "15m"
    if h == "SWING":
        return "4h"
    return "1h"


def _atr_cache_key(symbol: str, tf: str = "1h") -> str:
    return f"{symbol}:{tf}"


def _atr_cache_get(symbol: str, tf: str = "1h") -> float | None:
    hit = _ATR_CACHE.get(_atr_cache_key(symbol, tf))
    if hit is None:
        return None
    if time.monotonic() - hit[0] >= ATR_CACHE_TTL_SEC:
        _ATR_CACHE.pop(_atr_cache_key(symbol, tf), None)
        return None
    return hit[1]


async def estimate_atr(
    symbol: str,
    price: float,
    memory: "MemoryEngine | None",
    horizon: str | None = None,
) -> float | None:
    """
    ATR dari candle HL, TF ikut horizon:
      SCALPING → 15m (lifetime 2h, SL tidak bunuh diri wick 1h)
      INTRADAY → 1h
      SWING → 4h (lifetime 7d, SL tidak terlalu mepet noise)
    Fallback histori DB TF yang sama, umur ≤ 6 jam. Tanpa keduanya → None.
    """
    tf = _atr_tf_for_horizon(horizon)
    cached = _atr_cache_get(symbol, tf)
    if cached is not None:
        return cached
    end_ms = int(now_utc().timestamp() * 1000)
    # window cukup untuk 14-period ATR
    hours = {"15m": 24, "1h": 48, "4h": 168}.get(tf, 48)
    start_ms = end_ms - hours * 3600 * 1000
    try:
        candles = await hl_candle_snapshot(symbol, tf, start_ms, end_ms, memory)
        trunc = _HL_LAST_TRUNCATED.get(f"{symbol}:{tf}", False)
        if trunc and len(candles) < 20:
            logger.debug("estimate_atr %s: truncated %d bars — skip", symbol, len(candles))
            candles = []
        atr = compute_atr(candles, period=14)
        if atr and atr > 0:
            if memory is not None and not _DRY_RUN.get():
                # Floor ke bucket 5 menit supaya refetch dalam cycle yang
                # sama tidak menumpuk baris baru (UNIQUE keyed by timestamp
                # mikrodetik, jadi harus di-bucket eksplisit).
                ts = now_utc()
                bucket = ts.replace(second=0, microsecond=0) - timedelta(
                    minutes=ts.minute % 5
                )
                await memory.enqueue_write("metric_atr", {
                    "symbol": symbol,
                    "timeframe": tf,
                    "value": atr,
                    "recorded_at": bucket.isoformat(),
                })
            _ATR_CACHE[_atr_cache_key(symbol, tf)] = (time.monotonic(), atr)
            _ATR_UNAVAILABLE_WARNED.pop(symbol, None)
            return atr
    except DataUnavailable as e:
        logger.debug("ATR fetch %s fail-soft: %s", symbol, e)
    if memory is not None:
        # Fallback DB hanya kalau umur ≤ 6 jam — jangan pakai ATR basi
        fresh = memory.get_atr_fresh(symbol, tf, max_age_hours=6.0)
        if fresh is not None:
            return fresh
    now_m = time.monotonic()
    last = _ATR_UNAVAILABLE_WARNED.get(symbol)
    # Global cap: max 8 warning/jam (hindari 178× spam saat HL outage)
    global _ATR_WARN_COUNT, _ATR_WARN_WINDOW
    if now_m - _ATR_WARN_WINDOW >= 3600.0:
        _ATR_WARN_WINDOW = now_m
        _ATR_WARN_COUNT = 0
    if (last is None or now_m - last >= ATR_UNAVAILABLE_WARN_TTL_SEC) and _ATR_WARN_COUNT < 8:
        _ATR_UNAVAILABLE_WARNED[symbol] = now_m
        _ATR_WARN_COUNT += 1
        logger.warning(
            "estimate_atr %s: candle & histori DB kosong → None "
            "(fail-closed: tidak membentuk SL/TP dari ATR fabrikasi)",
            symbol,
        )
    else:
        logger.debug("estimate_atr %s: ATR tidak tersedia → None", symbol)
    return None




def warm_htf_cache(memory: "MemoryEngine") -> int:
    """Seed _HTF_CACHE from runtime_settings htf_4h:* after restart."""
    if not memory._conn:
        return 0
    try:
        rows = memory._conn.execute(
            "SELECT key, value FROM runtime_settings "
            "WHERE key LIKE 'htf_4h:%'"
        ).fetchall()
    except Exception:
        return 0
    now_m = time.monotonic()
    n = 0
    for r in rows:
        key = str(r["key"] or "")
        sym = key.split(":", 1)[1] if ":" in key else ""
        val = str(r["value"] or "").strip().upper()
        if not sym or val not in ("UP", "DOWN", "RANGE", "NA"):
            continue
        # Runtime HTF dari run sebelumnya — treat as fresh.
        # htf_bias_gate re-fetch dalam TTL kalau perlu.
        _HTF_CACHE[sym] = (now_m, val)
        n += 1
    if n:
        logger.info("📈 HTF warm-up · %d dari runtime", n)
    return n


def warm_atr_cache(memory: "MemoryEngine") -> int:
    """Seed _ATR_CACHE from metric_atr (latest per symbol, 4h). Fail-soft.

    Cycle 1 only needs warm data; estimate_atr refetches fresh within TTL.
    4h avoids stale ATR after regime shift (2d was too long).
    """
    if not memory._conn:
        return 0
    try:
        cutoff = (now_utc() - timedelta(hours=4)).isoformat()
        rows = memory._conn.execute(
            "SELECT symbol, timeframe, value, recorded_at FROM metric_atr "
            "WHERE recorded_at >= ? "
            "ORDER BY symbol, timeframe, recorded_at DESC",
            (cutoff,),
        ).fetchall()
    except Exception as e:
        logger.debug("ATR warm fail-soft: %s", type(e).__name__)
        return 0
    now_m = time.monotonic()
    seen: set[str] = set()
    n = 0
    for r in rows:
        sym = str(r["symbol"] or "")
        tf = str(r["timeframe"] or "1h")
        key = f"{sym}:{tf}"
        if not sym or key in seen:
            continue
        seen.add(key)
        try:
            val = float(r["value"])
            if val <= 0:
                continue
            # DB-warm = full TTL. Data DB masih valid, jangan paksa refetch.
            _ATR_CACHE[_atr_cache_key(sym, tf)] = (now_m, val)
            n += 1
        except (TypeError, ValueError):
            continue
    if n:
        logger.info("📊 ATR warm-up · %d dari DB", n)
    return n


_ATR_PREFETCH_HORIZONS: tuple[str, ...] = ("SCALPING", "INTRADAY", "SWING")


async def prefetch_atr(
    items: list[tuple[str, float]],
    memory: "MemoryEngine | None",
) -> int:
    """
    Hangatkan _ATR_CACHE untuk simbol yang belum segar, paralel terbatas
    (ATR_PREFETCH_CONCURRENCY). Fail-soft per simbol. Return jumlah simbol
    yang benar-benar di-fetch (cache miss) — dipakai untuk observability.
    """
    todo = [
        (s, p) for s, p in items
        if any(_atr_cache_get(s, _atr_tf_for_horizon(hz)) is None
               for hz in _ATR_PREFETCH_HORIZONS)
    ]
    if not todo:
        return 0
    sem = asyncio.Semaphore(ATR_PREFETCH_CONCURRENCY)

    async def _one(sym: str, px: float) -> None:
        async with sem:
            for hz in _ATR_PREFETCH_HORIZONS:
                tf = _atr_tf_for_horizon(hz)
                if _atr_cache_get(sym, tf) is not None:
                    continue
                try:
                    await estimate_atr(sym, px, memory, horizon=hz)
                except Exception as e:  # noqa: BLE001
                    logger.debug(
                        "ATR prefetch %s %s fail-soft: %s",
                        sym, hz, type(e).__name__,
                    )

    await asyncio.gather(*(_one(s, p) for s, p in todo))
    return len(todo)


@dataclass
class SwingPoint:
    idx: int              # index di list candles yang dipakai
    price: float
    kind: str             # "HIGH" | "LOW"
    bar_time: datetime


@dataclass
class StructureEvent:
    kind: str              # "BOS" | "CHoCH"
    direction: str         # "UP" | "DOWN" — arah struktur baru setelah event
    level: float           # level swing yang ditembus
    at: datetime


@dataclass
class SweepEvent:
    direction: str         # "LONG" | "SHORT" — bias yang divalidasi sweep ini
    swept_level: float
    wick_price: float      # extreme (low utk sweep-low, high utk sweep-high)
    close_price: float
    at: datetime


@dataclass
class FVGZone:
    """Fair Value Gap 3-candle (ICT-style, simplified)."""
    direction: str         # LONG = bullish gap (support), SHORT = bearish gap
    low: float
    high: float
    at: datetime
    bar_idx: int


@dataclass
class StructureContext:
    """
    Output structure detector: dipakai analyst_timing_structural buat SL/TP/entry.
    swings sudah urut ascending by idx (chronological).
    """
    swings: list[SwingPoint]
    events: list[StructureEvent]
    last_trend: str            # "UP" | "DOWN" | "RANGE"
    sweep: SweepEvent | None   # sweep paling baru yang belum expired (kalau ada)
    atr: float
    nearest_fvg: FVGZone | None = None
    fvg_zones: list | None = None


def find_swing_points(
    candles: list[Candle],
    lookback: int = STRUCT_SWING_LOOKBACK,
) -> list[SwingPoint]:
    """
    Fractal swing high/low murni: pivot[i] adalah HIGH kalau high[i] adalah
    max ketat di window [i-lookback, i+lookback], demikian juga LOW.
    Tidak pakai repaint-look-ahead di luar window tetap (standar fractal),
    sengaja O(n×lookback) simpel — n kecil (≤ beberapa ratus bar).
    Anti look-ahead: pivot di idx baru terkonfirmasi setelah `lookback` bar kanan
    (waktu konfirmasi = idx + lookback). Konsumen tidak boleh memakai pivot sebelum
    itu. Break tidak bisa terjadi di dalam jendela konfirmasi, karena break itu
    sendiri membatalkan pivot.
    """
    n = len(candles)
    out: list[SwingPoint] = []
    if n < (2 * lookback + 1):
        return out
    for i in range(lookback, n - lookback):
        window = candles[i - lookback: i + lookback + 1]
        hi = candles[i].high
        lo = candles[i].low
        if hi == max(c.high for c in window) and hi > max(
            c.high for c in window if c is not candles[i]
        ):
            out.append(SwingPoint(idx=i, price=hi, kind="HIGH", bar_time=candles[i].bar_time))
        elif lo == min(c.low for c in window) and lo < min(
            c.low for c in window if c is not candles[i]
        ):
            out.append(SwingPoint(idx=i, price=lo, kind="LOW", bar_time=candles[i].bar_time))
    return out


def detect_structure_events(
    candles: list[Candle],
    swings: list[SwingPoint],
) -> tuple[list[StructureEvent], str]:
    """
    BOS = close menembus swing terakhir SEARAH trend berjalan (kontinuasi).
    CHoCH = close menembus swing terakhir BERLAWANAN trend berjalan (reversal).
    Trend disimpulkan dari urutan HH/HL (UP), LH/LL (DOWN), campur (RANGE).
    Fail-soft: swing < 2 → return ([], "RANGE").
    """
    if len(swings) < 2:
        return [], "RANGE"

    events: list[StructureEvent] = []
    trend = "RANGE"
    last_high: SwingPoint | None = None
    last_low: SwingPoint | None = None

    for sw in swings:
        if sw.kind == "HIGH":
            if last_high is not None:
                broke_close = None
                # Cari candle setelah swing high ini yang close-nya menembus level
                # Batasi lookahead: break >20 bar lalu = struktur stale
                _end = min(len(candles), sw.idx + 1 + STRUCT_BOS_LOOKAHEAD_BARS)
                for c in candles[sw.idx + 1:_end]:
                    if c.close > sw.price:
                        broke_close = c
                        break
                if broke_close is not None:
                    kind = "BOS" if trend == "UP" else "CHoCH"
                    events.append(StructureEvent(
                        kind=kind, direction="UP",
                        level=sw.price, at=broke_close.bar_time,
                    ))
                    trend = "UP"
            last_high = sw
        else:  # LOW
            if last_low is not None:
                broke_close = None
                _end = min(len(candles), sw.idx + 1 + STRUCT_BOS_LOOKAHEAD_BARS)
                for c in candles[sw.idx + 1:_end]:
                    if c.close < sw.price:
                        broke_close = c
                        break
                if broke_close is not None:
                    kind = "BOS" if trend == "DOWN" else "CHoCH"
                    events.append(StructureEvent(
                        kind=kind, direction="DOWN",
                        level=sw.price, at=broke_close.bar_time,
                    ))
                    trend = "DOWN"
            last_low = sw

    return events, trend


def detect_liquidity_sweep(
    candles: list[Candle],
    swings: list[SwingPoint],
    atr: float,
    max_age_bars: int = STRUCT_SWEEP_MAX_AGE_BARS,
) -> SweepEvent | None:
    """
    Sweep = wick menembus swing level lalu close balik ke sisi lain (rejection).
    Sweep-low (bullish, validasi LONG): low candle < swing LOW terakhir,
    tapi close kembali di atas level minus toleransi close-back.
    Sweep-high (bearish, validasi SHORT): mirror.
    Hanya sweep pada `max_age_bars` terakhir yang dianggap masih relevan
    (fail-soft: sweep lama tidak dipakai buat entry sekarang).
    """
    if not candles or atr <= 0:
        return None
    lows = [s for s in swings if s.kind == "LOW"]
    highs = [s for s in swings if s.kind == "HIGH"]
    n = len(candles)
    recent = candles[-max_age_bars:]
    start_idx = n - len(recent)

    best: SweepEvent | None = None
    for offset, c in enumerate(recent):
        idx = start_idx + offset
        # sweep-low: cari swing low sebelum candle ini
        prior_lows = [s for s in lows if s.idx < idx]
        if prior_lows:
            level = prior_lows[-1].price
            wick = c.low
            if wick < level:
                dip = level - wick
                if dip >= atr * STRUCT_SWEEP_WICK_MIN_ATR and c.close >= level - atr * STRUCT_SWEEP_CLOSE_BACK_MAX_ATR:
                    best = SweepEvent(
                        direction="LONG", swept_level=level,
                        wick_price=wick, close_price=c.close, at=c.bar_time,
                    )
        # sweep-high: cari swing high sebelum candle ini
        prior_highs = [s for s in highs if s.idx < idx]
        if prior_highs:
            level = prior_highs[-1].price
            wick = c.high
            if wick > level:
                spike = wick - level
                if spike >= atr * STRUCT_SWEEP_WICK_MIN_ATR and c.close <= level + atr * STRUCT_SWEEP_CLOSE_BACK_MAX_ATR:
                    best = SweepEvent(
                        direction="SHORT", swept_level=level,
                        wick_price=wick, close_price=c.close, at=c.bar_time,
                    )
    return best


def detect_fvg_zones(
    candles: list[Candle],
    atr: float,
    max_age_bars: int = STRUCT_FVG_MAX_AGE_BARS,
) -> list[FVGZone]:
    """
    FVG 3-candle:
    - Bullish (LONG): candle[i-2].high < candle[i].low  → gap di tengah
    - Bearish (SHORT): candle[i-2].low > candle[i].high
    Hanya FVG dengan lebar ≥ 0.1×ATR dan ≤ 1.5×ATR, di max_age_bars terakhir.
    """
    if atr <= 0 or len(candles) < 3:
        return []
    out: list[FVGZone] = []
    start = max(2, len(candles) - max_age_bars)
    for i in range(start, len(candles)):
        c0, c2 = candles[i - 2], candles[i]
        # bullish gap
        if c0.high < c2.low:
            gap_lo, gap_hi = c0.high, c2.low
            w = gap_hi - gap_lo
            if 0.1 * atr <= w <= 1.5 * atr:
                out.append(FVGZone(
                    direction="LONG", low=gap_lo, high=gap_hi,
                    at=c2.bar_time, bar_idx=i,
                ))
        # bearish gap
        if c0.low > c2.high:
            gap_lo, gap_hi = c2.high, c0.low
            w = gap_hi - gap_lo
            if 0.1 * atr <= w <= 1.5 * atr:
                out.append(FVGZone(
                    direction="SHORT", low=gap_lo, high=gap_hi,
                    at=c2.bar_time, bar_idx=i,
                ))
    return out


def nearest_aligned_fvg(
    zones: list[FVGZone],
    direction: str,
    price: float,
    atr: float,
    max_dist_atr: float = 2.0,
) -> FVGZone | None:
    """FVG searah terdekat ke harga, dalam radius max_dist_atr."""
    aligned = [z for z in zones if z.direction == direction]
    if not aligned:
        return None
    best = None
    best_d = None
    for z in aligned:
        mid = (z.low + z.high) / 2.0
        d = abs(mid - price)
        if d > max_dist_atr * atr:
            continue
        if best is None or d < best_d:
            best, best_d = z, d
    return best


def build_structure_context(
    candles: list[Candle],
    atr: float,
) -> StructureContext | None:
    """
    Entry point tunggal structure detector. Return None kalau data kurang
    (fail-soft — caller fallback ke jalur ATR murni, TIDAK block sinyal).
    """
    if atr <= 0 or len(candles) < STRUCT_MIN_CANDLES:
        return None
    swings = find_swing_points(candles)
    if len(swings) < 2:
        return None
    events, trend = detect_structure_events(candles, swings)
    sweep = detect_liquidity_sweep(candles, swings, atr)
    fvgs = detect_fvg_zones(candles, atr)
    nearest = fvgs[-1] if fvgs else None
    return StructureContext(
        swings=swings, events=events, last_trend=trend,
        sweep=sweep, atr=atr, nearest_fvg=nearest, fvg_zones=fvgs or None,
    )


# Structure / HTF cycle caches — 15m structure bucket, 30–60m HTF bias
_STRUCT_CACHE: dict[tuple[str, int], tuple[float, "StructureContext | None"]] = {}
_STRUCT_CACHE_TTL = 900.0  # 15m
_HTF_CACHE: dict[str, tuple[float, str]] = {}  # symbol → (mono, trend) trend=UP|DOWN|RANGE|NA
_HTF_CACHE_TTL = 1800.0  # 30m


def htf_cached_trend(symbol: str) -> str | None:
    """Trend 4H dari cache HANYA kalau masih segar (< _HTF_CACHE_TTL). None = belum tahu / basi."""
    hit = _HTF_CACHE.get(symbol)
    if hit is None:
        return None
    if (time.monotonic() - hit[0]) >= _HTF_CACHE_TTL:
        return None
    return str(hit[1])


async def get_structure_context(
    symbol: str,
    atr: float,
    memory: "MemoryEngine | None" = None,
) -> StructureContext | None:
    """
    Fetch candle 15m + build structure context. Fail-soft penuh: exception
    apa pun (network/data) → None, caller lanjut pakai jalur ATR lama.
    Cached per symbol ~15m (structure TF bucket).
    """
    now_m = time.monotonic()
    bucket = int(now_m // _STRUCT_CACHE_TTL)
    key = (symbol, bucket)
    hit = _STRUCT_CACHE.get(key)
    if hit is not None and (now_m - hit[0]) < _STRUCT_CACHE_TTL:
        return hit[1]
    end_ms = int(now_utc().timestamp() * 1000)
    bar_sec = 15 * 60
    start_ms = end_ms - STRUCT_LOOKBACK_BARS * bar_sec * 1000
    try:
        candles = await hl_candle_snapshot(
            symbol, STRUCT_TIMEFRAME, start_ms, end_ms, memory,
        )
        candles = drop_forming_candles(candles, bar_sec)
        if _HL_LAST_TRUNCATED.get(f"{symbol}:{STRUCT_TIMEFRAME}", False):
            if len(candles) < STRUCT_MIN_CANDLES:
                logger.debug("%s structure truncated %d bars — fail-closed", symbol, len(candles))
                return None
            logger.debug("%s structure truncated but sufficient (%d bars)", symbol, len(candles))
    except DataUnavailable as e:
        # Transient network/circuit — jangan cache, retry cycle berikutnya
        logger.debug("%s structure fetch transient: %s", symbol, e)
        return None
    except Exception as e:
        logger.debug("%s structure fetch fail-soft: %s", symbol, e)
        _STRUCT_CACHE[key] = (now_m, None)
        return None
    ctx = build_structure_context(candles, atr)
    _STRUCT_CACHE[key] = (now_m, ctx)
    # prune old buckets
    # Evict by age (2+ buckets) or hard cap — universe bisa >178
    if len(_STRUCT_CACHE) > 200:
        for k in list(_STRUCT_CACHE.keys()):
            if k[1] < bucket - 1:
                _STRUCT_CACHE.pop(k, None)
        if len(_STRUCT_CACHE) > 400:
            # hard prune oldest half by bucket
            for k in sorted(_STRUCT_CACHE.keys(), key=lambda x: x[1])[: len(_STRUCT_CACHE) // 2]:
                _STRUCT_CACHE.pop(k, None)
    return ctx


def _htf_apply_direction(trend: str, direction: str) -> tuple[bool, str]:
    """Map cached/computed 4H trend to allow/deny for signal direction."""
    if trend in ("NA", "INSUFFICIENT"):
        return True, f"htf_{trend.lower()}"
    if direction == "LONG" and trend == "DOWN":
        return False, "htf_down_vs_long"
    if direction == "SHORT" and trend == "UP":
        return False, "htf_up_vs_short"
    return True, f"htf_{trend.lower()}"


async def htf_bias_gate(
    symbol: str,
    direction: str,
    memory: "MemoryEngine | None",
) -> tuple[bool, str]:
    """
    HTF 4H bias gate (P0 trading).
    LONG ditolak kalau 4H jelas DOWN (lower highs + lower lows).
    SHORT ditolak kalau 4H jelas UP.
    Fail-soft: data kurang → allow (True).
    Cached per symbol ~30m (trend only — direction applied at read).
    """
    now_m = time.monotonic()
    cached = _HTF_CACHE.get(symbol)
    if cached is not None and (now_m - cached[0]) < _HTF_CACHE_TTL:
        return _htf_apply_direction(cached[1], direction)
    end_ms = int(now_utc().timestamp() * 1000)
    start_ms = end_ms - 30 * 4 * 3600 * 1000  # 30 bar 4H
    candles: list[Candle] = []
    pair = _hl_sym_to_binance_pair(symbol)
    candles = []
    # Skip Binance REST for unknown k-prefix (pair=None) — hindari
    # 3× retry ke ?symbol=None tiap cycle → rate-limit risk.
    if pair:
        try:
            candles = await binance_klines(pair, "4h", limit=31, memory=memory)
        except Exception:
            candles = []
    if len(candles) < 30:
        try:
            candles = await hl_candle_snapshot(symbol, "4h", start_ms, end_ms, memory)
            if _HL_LAST_TRUNCATED.get(f"{symbol}:4h", False) and len(candles) < 30:
                logger.debug("%s HTF truncated %d bars — INSUFFICIENT", symbol, len(candles))
                return _htf_apply_direction("INSUFFICIENT", direction)
        except Exception:
            return _htf_apply_direction("NA", direction)
    if len(candles) < 30:
        return _htf_apply_direction("INSUFFICIENT", direction)
    candles = drop_forming_candles(candles, 4 * 3600)
    if len(candles) < 30:
        return _htf_apply_direction("INSUFFICIENT", direction)
    recent = candles[-30:]
    closes = [c.close for c in recent]
    # Slope close 30 bar — monotonic 3×10 terlalu ketat (UP/DOWN hampir never)
    n = len(closes)
    xs = list(range(n))
    mx = (n - 1) / 2.0
    my = sum(closes) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, closes))
    den = sum((x - mx) ** 2 for x in xs) or 1.0
    slope = num / den
    slope_pct = slope / my if my else 0.0
    # 0.3% per 4h bar ≈ 1.8%/hari — drift noise tidak jadi trend
    trend = "RANGE"
    if slope_pct > 0.003 and closes[-1] > closes[0]:
        trend = "UP"
    elif slope_pct < -0.003 and closes[-1] < closes[0]:
        trend = "DOWN"
    _HTF_CACHE[symbol] = (time.monotonic(), trend)
    if memory is not None:
        try:
            memory.set_runtime(f"htf_4h:{symbol}", trend)
        except Exception:
            pass
    if len(_HTF_CACHE) > 300:
        _now = time.monotonic()
        for _s, (_ts, _) in list(_HTF_CACHE.items()):
            if _now - _ts >= 2 * _HTF_CACHE_TTL:
                _HTF_CACHE.pop(_s, None)
    return _htf_apply_direction(trend, direction)


def calibrate_confidence(
    memory: "MemoryEngine | None",
    conf: float,
    symbol: str,
    setup_type: str | None,
) -> tuple[float, str]:
    """
    Tarik confidence model ke frekuensi kemenangan REAL (setup lalu simbol) lewat
    shrinkage Bayesian: conf' = (1-w)·conf + w·winrate, w = n/(n+CAL_SHRINK_K).
    PARTIAL berbobot PARTIAL_WEIGHT. Tanpa data → conf tidak berubah (return note "").
    Bukan `conf × trust_score`: perkalian literal menghukum simbol baru (trust 0.5
    → conf separuh) dan tidak membedakan sampel 2 vs 200. Perubahan dibatasi
    [-CAL_MAX_DOWN, +CAL_MAX_UP] supaya history era lama / sampel tipis tidak bisa
    membekukan setup (conf < floor → tak ada sinyal baru → tak ada data pulih).
    """
    if memory is None:
        return conf, ""
    cur = conf
    parts: list[str] = []
    scopes: list[tuple[str, dict[str, str]]] = []
    if setup_type:
        scopes.append(("setup", {"setup_type": setup_type}))
    if symbol:
        scopes.append(("sym", {"symbol": symbol}))
    for label, kw in scopes:
        wins, partials, losses = memory.outcome_counts(**kw)
        n = wins + partials + losses
        if n <= 0:
            continue
        winrate = (wins + PARTIAL_WEIGHT * partials) / n
        w = n / (n + CAL_SHRINK_K)
        cur = (1.0 - w) * cur + w * winrate
        parts.append(f"{label} n={n} wr={winrate:.2f}")
    if not parts:
        return conf, ""
    cur = clamp(cur, conf - CAL_MAX_DOWN, conf + CAL_MAX_UP)
    cur = clamp(cur, 0.0, 0.97)
    return cur, f"cal {conf:.2f}→{cur:.2f} ({'; '.join(parts)})"


async def process_trigger(
    asset: AssetCtx,
    trigger: TriggerHit,
    memory: "MemoryEngine | None",
    anchor: str | None,
    cascade_side: str | None = None,
    corr_map: dict[str, float] | None = None,
    hl_book: "HLBookBuffer | None" = None,
    hl_trade_flow: "HLTradeFlowBuffer | None" = None,
    atr_hint: float | None = None,
    netflow_hint: float | None = None,
    netflow_p80: float | None = None,
    netflow_p20: float | None = None,
    oi_history: "OISnapshotBuffer | None" = None,
) -> PipelineSignal | None:
    """
    Satu trigger → L2→L6. Return PipelineSignal atau None (gagal gate).
    cascade_side: LONG/SHORT dari side liquidasi (BUY liq = short cascade pressure).
    hl_book: buffer L2 book HL (opsional). Kalau ada data segar → microstructure
    jadi real confirm (is_fallback=False), buka jalur real_count untuk Tier A/B.
    None / stale / no data → tetap fallback ke funding_proxy seperti semula.
    """
    _PROCESS_SKIP_REASON.set(None)
    horizon = classify_horizon(trigger)
    if not horizon:
        return None

    direction = trigger.direction_bias
    if direction == "NEUTRAL":
        if cascade_side in ("LONG", "SHORT"):
            direction = resolve_cascade_direction(cascade_side, memory) or cascade_side
        elif trigger.trigger_type == "volatility_compression":
            # Breakout detect dari candle 1h — hidupkan COMPRESSION (bukan dead code)
            try:
                end_ms = int(now_utc().timestamp() * 1000)
                start_ms = end_ms - 30 * 3_600_000  # ~30 bar 1h
                bars = await hl_candle_snapshot(
                    asset.symbol, "1h", start_ms, end_ms, memory,
                )
                direction = compression_breakout_direction(bars or [], lookback=20) or "NEUTRAL"
            except Exception:
                direction = "NEUTRAL"
            if direction not in ("LONG", "SHORT"):
                _PROCESS_SKIP_REASON.set("no_breakout")
                logger.debug(
                    "%s COMPRESSION skip · no breakout yet", asset.symbol,
                )
                return None
        else:
            _PROCESS_SKIP_REASON.set("neutral_no_side")
            return None

    # HTF 4H bias gate — cascade adalah event-driven exception (§B2).
    htf_ok, htf_note = True, "cascade_skip"
    if trigger.trigger_type != "cascade":
        htf_ok, htf_note = await htf_bias_gate(asset.symbol, direction, memory)
        if not htf_ok:
            logger.debug("%s HTF reject %s %s", asset.symbol, direction, htf_note)
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                f"htf:{htf_note}", atr_hint=atr_hint,
            )
            return None

    # L3 confirms
    # Dengan L2 book ter-wire: imbalance real dari HLBookBuffer (real confirm).
    # Tanpa data segar (buffer off/stale/symbol belum subscribed): fallback ke
    # funding-proxy (tetap ACTIVE, bukan "no data") supaya N≥2 bersama
    # cross_exchange. Flow off kalau wallets kosong (§X.2).
    hl_px = asset.mid_px or asset.mark_px
    ref_px, ref_src = await cross_exchange_price(asset.symbol, memory)

    imbalance = hl_book.get_imbalance(asset.symbol) if hl_book is not None else None
    micro = microstructure_confirm(direction, imbalance=imbalance, absorption=None)
    if micro.detail == "no data":
        fund_ok = (
            (direction == "SHORT" and asset.funding > 0)
            or (direction == "LONG" and asset.funding < 0)
        )
        micro = ConfirmResult(
            "microstructure",
            fund_ok,
            "funding_proxy" if fund_ok else "funding_proxy_no_align",
            is_fallback=True,  # echo funding, bukan book real
        )
    trade_imbalance = (
        hl_trade_flow.get_imbalance(asset.symbol)
        if hl_trade_flow is not None else None
    )

    # Flow agent — Etherscan exchange netflow (§X). Prefer cycle-level hint.
    netflow_usd: float | None = netflow_hint
    nf_p80, nf_p20 = netflow_p80, netflow_p20
    if netflow_usd is None:
        try:
            netflow_usd = await compute_exchange_netflow_usd(memory, lookback_hours=6.0)
            if netflow_usd is not None and memory is not None:
                hist = netflow_history_from_db(memory)
                if len(hist) >= 5:
                    nf_p80 = percentile(hist, 80)
                    nf_p20 = percentile(hist, 20)
                else:
                    nf_p80, nf_p20 = 50_000.0, -50_000.0
        except Exception as e:
            logger.debug("%s flow fetch fail-soft: %s", asset.symbol, type(e).__name__)
            netflow_usd = None

    xref = cross_exchange_confirm(hl_px, ref_px, source=ref_src)
    # ΔOI selalu dihitung bila buffer warm — dipakai confirm L3 + squeeze_micro_score
    oi_delta = None
    if oi_history is not None and trigger.trigger_type != "cascade":
        try:
            oi_delta = oi_history.get_delta(asset.symbol, asset.open_interest, hl_px)
        except Exception:
            oi_delta = None
    confirms = [
        micro,
        trade_flow_confirm(direction, trade_imbalance),
        flow_confirm(direction, netflow_usd, nf_p80, nf_p20),
        xref,
    ]
    # Kalau semua xref mati (GH Actions block Binance/Bybit): satu agent
    # pengganti supaya L3 tidak stuck N=1. Prioritas: ΔOI×Δharga REAL (bila
    # snapshot sudah warm & bukan cascade) → membuka real_count=3 / Tier A;
    # kalau tidak, oi_structure (echo funding, is_fallback). DIGANTI, bukan
    # ditambah, jadi n_active & ambang `need` tidak berubah.
    if xref.detail == "no xref data":
        if oi_delta is not None:
            confirms.append(oi_delta_confirm(direction, oi_delta))
        else:
            confirms.append(oi_structure_confirm(direction, asset.funding, asset.open_interest))

    passed, conf_count, real_count, n_active = evaluate_confirms(confirms)
    if not passed:
        # WARNING saat semua confirm fallback/real=0 — bedakan "no trigger" vs "no data"
        if real_count == 0:
            # Cold-start (OI warm ~10m + WS) → DEBUG, bukan WARNING spam
            cold = time.monotonic() < _COLD_START_UNTIL
            log_fn = logger.debug if cold else logger.warning
            log_fn(
                "⚠️ %s L3 real_count=0 · confirms=%d/%d · %s · "
                "(WS/OI cold atau cross-exchange down — bukan no-trigger)",
                asset.symbol, conf_count, n_active,
                [f"{r.agent}:{r.confirmed}{'F' if getattr(r,'is_fallback',False) else ''}"
                 for r in confirms],
            )
        else:
            logger.debug(
                "%s L3 fail confirms=%d real=%d n=%d %s",
                asset.symbol, conf_count, real_count, n_active,
                [f"{r.agent}:{r.confirmed}" for r in confirms],
            )
        reason_cf = (
            f"confirms_fail:real{real_count}_conf{conf_count}_n{n_active}"
        )
        # Soft regime bias (fail-soft). Extreme funding skew + RSS:
        # - opposing FUNDING_SQUEEZE wajib real_count >= 2
        # - aligned direction boleh lolos real_count=0 kalau conf sudah cukup
        relaxed = False
        if memory is not None and trigger.trigger_type != "cascade":
            try:
                # funding skew from latest snapshot
                rows = latest_funding_rows_6h(memory, 6.0)
                total = len(rows)
                pos = sum(1 for r in rows if float(r["rate"] or 0) > 0)
                skew = (pos / total * 100.0) if total else None
                rss = rss_news_bias()
                oppose = (
                    (skew is not None and skew >= 75 and rss == "BEARISH" and direction == "LONG"
                     and trigger.setup_type == "FUNDING_SQUEEZE")
                    or (skew is not None and skew <= 25 and rss == "BULLISH" and direction == "SHORT"
                        and trigger.setup_type == "FUNDING_SQUEEZE")
                )
                aligned = (
                    (skew is not None and skew >= 75 and rss == "BEARISH" and direction == "SHORT")
                    or (skew is not None and skew <= 25 and rss == "BULLISH" and direction == "LONG")
                )
                need = min_confirm_required(n_active) or 99
                if oppose and real_count < 2:
                    logger.debug(
                        "%s regime_oppose FUNDING_SQUEEZE %s skew=%.0f rss=%s real=%d<2",
                        asset.symbol, direction, skew or 0, rss, real_count,
                    )
                    await log_shadow_rejection(
                        memory, asset, trigger, direction, horizon,
                        "regime_oppose", atr_hint=atr_hint,
                    )
                    return None
                if aligned and conf_count >= need and real_count == 0:
                    relaxed = True
                    logger.debug(
                        "%s regime_confirm_relaxed %s skew=%.0f rss=%s conf=%d real=0",
                        asset.symbol, direction, skew or 0, rss, conf_count,
                    )
            except Exception:
                relaxed = False
        if not relaxed:
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                reason_cf, atr_hint=atr_hint,
            )
            return None

    if memory is not None and corr_map:
        n_corr_active = memory.count_active_in_corr_cluster(
            corr_map, CORR_CLUSTER_THRESHOLD, new_symbol=asset.symbol,
        )
        if n_corr_active >= MAX_CORRELATED_SIGNALS:
            logger.debug(
                "%s correlation_cluster_reject active=%d threshold=%.2f",
                asset.symbol, n_corr_active, CORR_CLUSTER_THRESHOLD,
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                "correlation_cluster", atr_hint=atr_hint,
            )
            return None

    # Horizon ATR wajib — atr_hint dari pipeline adalah 1h (L0 filter),
    # jangan dipakai untuk timing SCALPING/SWING.
    atr = await estimate_atr(
        asset.symbol, hl_px, memory, horizon=horizon,
    )
    if atr is None and atr_hint is not None and horizon in (None, "INTRADAY"):
        atr = atr_hint  # 1h hint OK hanya untuk INTRADAY
    if atr is None:
        return None

    # Data-quality gate (harga/funding/OI/ATR sane) — fail-closed sebelum timing.
    # Cascade: ATR tetap wajib valid numerik; floor ATR% longgar di gate berikutnya.
    dq_ok, dq_reason = market_data_ok(
        asset, atr, require_atr=True,
    )
    if not dq_ok:
        _PROCESS_SKIP_REASON.set(f"data_quality:{dq_reason}")
        logger.debug("%s data_quality reject · %s", asset.symbol, dq_reason)
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            f"data_quality:{dq_reason}", atr_hint=atr,
        )
        return None

    # L0/L4 ATR% gate — coin terlalu mati tidak layak trade (§I.2 / §IV.4)
    # Cascade exception: event-driven, boleh ATR kecil.
    if trigger.trigger_type != "cascade" and hl_px > 0:
        atr_pct = atr / hl_px
        if atr_pct < ATR_PCT_MIN_FILTER:
            logger.debug(
                "%s atr_pct_reject %.4f < %.4f",
                asset.symbol, atr_pct, ATR_PCT_MIN_FILTER,
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                "atr_pct_reject", atr_hint=atr,
            )
            return None

    # Structure selalu fetch: cascade = SCALPING (FIX-2 BOS/CHoCH);
    # funding/compression wajib anti-printer. Cached di get_structure_context.
    structure_quick = await get_structure_context(asset.symbol, atr, memory)

    # FUNDING_SQUEEZE: tanpa structure context = printer noise → reject
    # Cascade tetap event-driven (boleh tanpa structure).
    if trigger.trigger_type == "funding_extreme" and structure_quick is None:
        logger.debug("%s funding_no_structure", asset.symbol)
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            "funding_no_structure", atr_hint=atr,
        )
        return None

    if (
        structure_quick is not None
        and structure_quick.sweep is not None
        and trigger.trigger_type != "cascade"
        and structure_quick.sweep.direction != direction
    ):
        logger.debug(
            "%s sweep_oppose %s vs %s",
            asset.symbol, structure_quick.sweep.direction, direction,
        )
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            "sweep_oppose", atr_hint=atr, structure=structure_quick,
        )
        return None

    if structure_quick is not None:
        event_direction = "UP" if direction == "LONG" else "DOWN"
        has_event = any(
            event.kind in {"BOS", "CHoCH"}
            and event.direction == event_direction
            for event in structure_quick.events
        )
        sweep_aligned = (
            structure_quick.sweep is not None
            and structure_quick.sweep.direction == direction
        )
        # Funding INTRADAY: wajib BOS/CHoCH ATAU sweep searah (no silent ATR-only)
        if trigger.trigger_type == "funding_extreme" and not (has_event or sweep_aligned):
            logger.debug(
                "%s funding_no_bos_sweep %s",
                asset.symbol, event_direction,
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                "structure_no_event", atr_hint=atr, structure=structure_quick,
            )
            return None
        if horizon == "SCALPING" and not has_event:
            logger.debug(
                "%s structure_event_missing %s direction=%s horizon=%s",
                asset.symbol, event_direction, direction, horizon,
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                "structure_event_missing_scalp", atr_hint=atr,
                structure=structure_quick,
            )
            return None
        if horizon == "INTRADAY" and not (has_event or sweep_aligned):
            logger.debug(
                "%s structure_event_or_sweep_missing %s direction=%s",
                asset.symbol, event_direction, direction,
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                "structure_event_missing_intraday", atr_hint=atr,
                structure=structure_quick,
            )
            return None
        trend_opposes = (
            (direction == "LONG" and structure_quick.last_trend == "DOWN")
            or (direction == "SHORT" and structure_quick.last_trend == "UP")
        )
        if trigger.trigger_type != "cascade" and trend_opposes:
            if not sweep_aligned:
                logger.debug(
                    "%s trend_oppose %s vs %s",
                    asset.symbol, structure_quick.last_trend, direction,
                )
                await log_shadow_rejection(
                    memory, asset, trigger, direction, horizon,
                    "trend_oppose", atr_hint=atr, structure=structure_quick,
                )
                return None
            # Counter-trend lewat sweep: butuh bukti REAL independen, bukan
            # sweep sendirian (lihat COUNTER_TREND_MIN_REAL_CONFIRMS).
            if real_count < COUNTER_TREND_MIN_REAL_CONFIRMS:
                logger.debug(
                    "%s counter_trend_sweep_weak %s vs %s real=%d<%d",
                    asset.symbol, structure_quick.last_trend, direction,
                    real_count, COUNTER_TREND_MIN_REAL_CONFIRMS,
                )
                await log_shadow_rejection(
                    memory, asset, trigger, direction, horizon,
                    "counter_trend_weak", atr_hint=atr, structure=structure_quick,
                )
                return None

    # FUNDING_SQUEEZE — skor mikro blueprint (sapuan/OI-reset/funding/flow)
    # Wajib ≥ SQUEEZE_MICRO_MIN_SCORE sebelum timing. Gagal → shadow, bukan live.
    squeeze_score = 0
    squeeze_bits: list[str] = []
    if trigger.setup_type == "FUNDING_SQUEEZE":
        squeeze_score, squeeze_bits = squeeze_micro_score(
            direction=direction,
            funding_rate=float(asset.funding or 0.0),
            structure=structure_quick,
            oi_delta=oi_delta,
            trade_imbalance=trade_imbalance,
        )
        if squeeze_score < SQUEEZE_MICRO_MIN_SCORE:
            logger.info(
                "⏸ %s FS squeeze_score %d/4 <%d · %s",
                asset.symbol, squeeze_score, SQUEEZE_MICRO_MIN_SCORE,
                ",".join(squeeze_bits) or "none",
            )
            await log_shadow_rejection(
                memory, asset, trigger, direction, horizon,
                f"squeeze_score:{squeeze_score}/4",
                atr_hint=atr, structure=structure_quick,
            )
            return None

    # §P1 — coba timing struktural dulu (SL di swing/sweep, entry di zona sweep).
    # Fail-soft: structure context tidak cukup / tidak ada swing searah →
    # fallback penuh ke analyst_timing ATR lama (tidak ada jalur silent-guess).
    # FS + sweep aligned → structural path (SL di balik sapuan) diutamakan.
    timing = None
    structure = structure_quick
    if structure is not None:
        timing = analyst_timing_structural(
            direction, hl_px, atr, horizon, trigger.strength, conf_count, structure,
        )
    if timing is None:
        timing = analyst_timing(
            direction, hl_px, atr, horizon, trigger.strength, conf_count,
        )
    if timing is None:
        logger.debug(
            "%s timing reject · struct=%s atr=%.4g dir=%s hz=%s",
            asset.symbol, structure is not None, atr, direction, horizon,
        )
        sub = "structural" if structure is not None else "atr"
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            f"timing_reject:{sub}", atr_hint=atr, structure=structure,
        )
        return None

    # L5 — FRED US10Y+DXY, F&G, DefiLlama, CryptoPanic, RSS (fail-soft)
    us10y = await fred_latest("DGS10") if _env_ok("FRED_API_KEY") else None
    dxy = await fred_dxy() if _env_ok("FRED_API_KEY") else None
    fng = await fear_greed_latest()
    stable_pct = await defillama_stablecoin_flow_7d_pct(memory)
    if stable_pct is not None:
        try:
            persist_onchain_flow_runtime(memory, stable_pct=stable_pct)
        except Exception:
            pass
    cp_bias = await cryptopanic_news_bias(memory)
    if corr_map is None and anchor:
        try:
            corr_map = await correlation_vs_anchor([asset.symbol], anchor, memory)
        except Exception as e:
            logger.debug("%s correlation fail-soft: %s", asset.symbol, type(e).__name__)
            corr_map = {}
    anchor_corr = (corr_map or {}).get(asset.symbol)
    sector = get_symbol_sector(memory, asset.symbol)
    ctx_mult = await context_modifier(
        asset.symbol, direction, anchor,
        us10y=us10y, dxy=dxy, fear_greed=fng, anchor_corr=anchor_corr,
        news_bias=rss_news_bias(asset.symbol),
        sector=sector,
        sector_bias=sector_news_bias(sector),
        stablecoin_flow_7d_pct=stable_pct,
        cryptopanic_bias=cp_bias,
    )
    # Soft ceiling 0.97 — conf 100% hanya teoritis, tidak realistis di production
    conf_final = clamp(timing.base_confidence * ctx_mult, 0.0, 0.97)
    # Kalibrasi outcome-driven (rolling 30 hari, live only) SEBELUM floor veto.
    conf_final, cal_note = calibrate_confidence(
        memory, conf_final, asset.symbol, trigger.setup_type,
    )

    # L6 veto + tier
    ok, reason = veto_checks(
        memory, asset.symbol, conf_final, setup_type=trigger.setup_type,
        direction=direction,
    )
    if not ok:
        logger.debug("%s L6 veto: %s", asset.symbol, reason)
        # Semua L6 veto measurable → shadow (bukan cuma confidence floor)
        _vr = str(reason or "").lower()
        if _vr.startswith("confidence"):
            _shadow_key = "veto:confidence"
        elif "macro blackout" in _vr:
            _shadow_key = "veto:macro_blackout"
        elif "max concurrent" in _vr:
            _shadow_key = "veto:max_concurrent"
        elif "still active" in _vr:
            _shadow_key = "veto:symbol_active"
        elif "post-loss" in _vr:
            _shadow_key = "veto:post_loss"
        elif "cooldown" in _vr:
            _shadow_key = "veto:cooldown"
        elif "setup-loss" in _vr:
            _shadow_key = "veto:setup_pause"
        elif "global-loss" in _vr:
            _shadow_key = "veto:global_pause"
        else:
            _shadow_key = f"veto:{_vr.split()[0][:24]}" if _vr else "veto:unknown"
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            _shadow_key, atr_hint=atr, structure=structure_quick,
            would_be_confidence=conf_final,
        )
        return None

    tier = assign_tier(timing.rr, real_count)
    if tier == "A":
        _a_why = _tier_a_reject_reason(
            trigger, direction, timing, structure_quick, atr,
            squeeze_score=squeeze_score if trigger.setup_type == "FUNDING_SQUEEZE" else None,
        )
        if _a_why:
            # FS / setup yang gagal syarat A: demote ke B (tetap radar), jangan bunuh signal bagus.
            # TREND yang bos_stale/extended tetap ditolak total (kualitas jelek).
            if trigger.setup_type == "FUNDING_SQUEEZE" and _a_why in (
                "squeeze_score_low", "no_market_target",
            ):
                logger.info(
                    "↓ tier A→B %s · %s · score=%s",
                    asset.symbol, _a_why, squeeze_score,
                )
                tier = "B"
            elif _a_why == "setup_excluded":
                logger.info("↓ tier A→B %s · setup_excluded", asset.symbol)
                tier = "B"
            else:
                logger.info("⏸ tier A ditolak %s · %s", asset.symbol, _a_why)
                await log_shadow_rejection(
                    memory, asset, trigger, direction, horizon,
                    f"tier_a:{_a_why}",
                    atr_hint=atr, structure=structure_quick,
                )
                return None
    # Blueprint gerbang makro KUNING: pangkas prioritas (A→B). MERAH sudah di veto blackout.
    try:
        _lane, _lane_note = macro_risk_lane(memory)
        if _lane == "KUNING" and tier == "A":
            logger.info(
                "↓ tier A→B %s · makro KUNING · %s", asset.symbol, _lane_note,
            )
            tier = "B"
    except Exception:
        pass
    sess_ok, sess_note = session_allows(horizon, tier)
    if not sess_ok:
        logger.info("⏸ session reject %s · %s · tier %s", asset.symbol, sess_note, tier)
        await log_shadow_rejection(
            memory, asset, trigger, direction, horizon,
            "session:reject",
            atr_hint=atr, structure=structure_quick,
        )
        return None
    lifetime_h = SIGNAL_LIFETIME_HOURS.get(horizon, 24)
    created = now_utc()
    valid_until = created + timedelta(hours=lifetime_h)
    sid = str(uuid.uuid4())

    # Confluence score (display + mild boost max +5% conf)
    has_struct = structure_quick is not None
    struct_aligned = False
    if has_struct:
        event_direction = "UP" if direction == "LONG" else "DOWN"
        struct_aligned = any(
            e.kind in {"BOS", "CHoCH"} and e.direction == event_direction
            for e in structure_quick.events
        ) or (
            structure_quick.sweep is not None
            and structure_quick.sweep.direction == direction
        )
    micro_real = any(
        r.agent == "microstructure" and r.confirmed and not r.is_fallback
        for r in confirms
    )
    conf_score = compute_confluence(
        real_count=real_count,
        has_structure=has_struct,
        structure_aligned=struct_aligned,
        htf_ok=htf_ok,
        micro_real=micro_real,
        cascade_boost=(trigger.trigger_type == "cascade"),
    )
    # Mild boost only — tidak menggantikan confirm gate
    conf_final = clamp(conf_final * (1.0 + 0.01 * conf_score), 0.0, 0.97)

    reasoning = (
        f"{trigger.setup_type} | {trigger.trigger_type} "
        f"raw={trigger.raw_value:.6g} thr={trigger.threshold:.6g} "
        f"str={trigger.strength:.2f} | confirm {conf_count}/{n_active} "
        f"(real {real_count}) | confu {conf_score}/5 | "
        f"ctx×{ctx_mult:.2f} | sl={timing.sl_basis} entry={timing.entry_basis}"
        + (f" | squeeze {squeeze_score}/4:{','.join(squeeze_bits)}"
           if trigger.setup_type == "FUNDING_SQUEEZE" else "")
        + (f" | {cal_note}" if cal_note else "")
    )

    return PipelineSignal(
        signal_id=sid,
        symbol=asset.symbol,
        direction=direction,
        horizon=horizon,
        tier=tier,
        setup_type=trigger.setup_type,
        trigger_type=trigger.trigger_type,
        entry_low=timing.entry_low,
        entry_high=timing.entry_high,
        stop_loss=timing.stop_loss,
        tp1=timing.tp1,
        tp2=timing.tp2,
        rr=timing.rr,
        confidence=conf_final,
        base_confidence=timing.base_confidence,
        context_mult=ctx_mult,
        confirm_count=conf_count,
        active_agent_count=n_active,
        real_count=real_count,
        reasoning=reasoning,
        created_at=created,
        valid_until=valid_until,
        sl_basis=timing.sl_basis,
        entry_basis=timing.entry_basis,
        state="PENDING",
        confluence=conf_score,
    )



# ── Shadow journal (§ empiris gate measurement) ──────────────────────────
SHADOW_MAX_PER_CYCLE = 8
_SHADOW_BUCKET_SEC = 300.0  # align cycle ~5m
_SHADOW_CYCLE_COUNT = 0
_SHADOW_CYCLE_BUCKET = -1


def _shadow_budget_ok(cycle_n: int | None = None) -> bool:
    """Cap shadow writes per 5m wall-clock bucket (cycle_n optional)."""
    global _SHADOW_CYCLE_COUNT, _SHADOW_CYCLE_BUCKET
    bucket = int(time.time() // _SHADOW_BUCKET_SEC)
    if bucket != _SHADOW_CYCLE_BUCKET:
        _SHADOW_CYCLE_BUCKET = bucket
        _SHADOW_CYCLE_COUNT = 0
    if _SHADOW_CYCLE_COUNT >= SHADOW_MAX_PER_CYCLE:
        return False
    _SHADOW_CYCLE_COUNT += 1
    return True


async def log_shadow_rejection(
    memory: "MemoryEngine | None",
    asset: "AssetCtx",
    trigger: "TriggerHit",
    direction: str,
    horizon: str,
    reason: str,
    *,
    atr_hint: float | None = None,
    structure: "StructureContext | None" = None,
    would_be_confidence: float | None = None,
    cycle_n: int | None = None,
) -> None:
    """
    Rekam counterfactual: sinyal yang di-veto gate, dengan SL/TP formula sama
    seperti live (structural dulu, fallback ATR).
    Bukan active_signals / Telegram. Outcome di-backfill lewat
    backfill_shadow_outcomes() setelah valid_until.
    """
    if memory is None or direction not in ("LONG", "SHORT") or not horizon:
        return
    if _DRY_RUN.get():
        return
    if not _shadow_budget_ok(cycle_n):
        return
    try:
        px = float(getattr(asset, "mid_px", None) or getattr(asset, "mark_px", None) or 0)
        if px <= 0:
            return
        atr = atr_hint
        if atr is None or atr <= 0:
            atr = await estimate_atr(asset.symbol, px, memory)
        if not atr or atr <= 0:
            return
        strength = float(getattr(trigger, "strength", 0.5) or 0.5)
        timing = None
        if structure is not None:
            timing = analyst_timing_structural(
                direction, px, float(atr), horizon, strength, 0, structure,
            )
        if timing is None:
            timing = analyst_timing(
                direction, px, float(atr), horizon, strength, 0,
            )
        if timing is None:
            return
        import uuid as _uuid
        sid = f"shadow:{_uuid.uuid4()}"
        now = now_utc()
        life_h = float(SIGNAL_LIFETIME_HOURS.get(horizon, 24))
        exp = now + timedelta(hours=life_h)
        await memory.enqueue_write("signal_history", {
            "signal_id": sid,
            "symbol": asset.symbol,
            "direction": direction,
            "horizon": horizon,
            "tier": "C",
            "entry_zone_low": timing.entry_low,
            "entry_zone_high": timing.entry_high,
            "stop_loss": timing.stop_loss,
            "original_stop": timing.stop_loss,
            "tp1": timing.tp1,
            "tp2": timing.tp2,
            "rr": timing.rr,
            "confidence": float(would_be_confidence) if would_be_confidence is not None else 0.0,
            "trigger_type": getattr(trigger, "trigger_type", None),
            "reasoning": f"SHADOW · {reason}",
            "setup_type": getattr(trigger, "setup_type", None) or "UNKNOWN",
            "last_checked_at": now.isoformat(),
            "created_at": now.isoformat(),
            "valid_until": exp.isoformat(),
            "state": "PENDING",
            "is_simulated": 0,
            "is_shadow": 1,
            "reject_reason": reason[:80],
            "sl_basis": timing.sl_basis,
            "entry_basis": timing.entry_basis,
        })
        # no active_signals — shadow tidak di-monitor live path
        logger.debug("👻 shadow · %s %s · %s", asset.symbol, direction, reason)
    except Exception as e:
        logger.debug("shadow skip %s: %s", getattr(asset, "symbol", "?"), type(e).__name__)


SL_SWEEP_MULTS: tuple[float, ...] = (0.75, 1.0, 1.25, 1.5, 2.0)
"""Kelipatan risiko asli (jarak SL). 1.0 = SL sekarang (cek parity)."""


def walk_trade_path(
    direction: str,
    entry_lo: float,
    entry_hi: float,
    stop: float,
    tp1: float,
    tp2: float,
    bars,
    *,
    thin_frac: float = 0.3,
) -> dict:
    """
    Pure: resolve jalur harga 1 trade. SATU sumber kebenaran untuk shadow
    backfill dan SL sweep. Aturan sama dengan live monitor:
    - arm hanya saat zone tersentuh (bar tipis < thin_frac×risk diabaikan)
    - SL > TP2 > TP1 per bar (konservatif)
    - setelah TP1: SL pindah ke BE, R = blend 50/50 (lewat _realized_rr)
    - R selalu memakai risiko awal (stop asli), bukan stop hipotetis lain
    Return: outcome, reason, rr, exit_px, tp1_hit, entered.
    """
    entry_mid = (float(entry_lo) + float(entry_hi)) / 2.0
    risk = abs(entry_mid - float(stop)) or 1e-12
    entered = False
    already_tp1 = False
    cur_stop = float(stop)
    outcome: str | None = None
    reason: str | None = None
    exit_px: float | None = None
    last_close: float | None = None
    for bar in bars:
        hi = float(getattr(bar, "high", 0) or 0)
        lo = float(getattr(bar, "low", 0) or 0)
        if hi <= 0 or lo <= 0:
            continue
        c = float(getattr(bar, "close", 0) or 0)
        if c > 0:
            last_close = c
        if not entered:
            if hi >= entry_lo and lo <= entry_hi:
                if hi - lo < thin_frac * risk:
                    continue  # wick tipis: jangan arm (sama dengan backfill)
                entered = True
                # fall through: bar yang arm juga boleh hit SL/TP
            else:
                continue
        oc, rs, px = simulate_bar_outcome(
            direction, entry_lo, entry_hi, cur_stop, tp1, tp2, hi, lo,
            already_tp1=already_tp1,
        )
        if oc is None:
            continue
        if oc == "PARTIAL" and rs == "TP1":
            already_tp1 = True
            cur_stop = entry_mid  # live parity: SL ke BE
            continue
        outcome, reason, exit_px = oc, rs, px
        break
    if outcome is None:
        if already_tp1:
            outcome, reason = "PARTIAL", "expired_post_tp1"
            exit_px = last_close if last_close else entry_mid
        else:
            outcome, reason = "NEUTRAL", "arm_timeout"
    tp1_hit = already_tp1 or outcome == "PROFIT"
    rr: float | None = None
    min_risk = max(abs(entry_mid) * 0.0005, 1e-8)
    if exit_px is not None and risk >= min_risk:
        rr = _realized_rr(
            direction, entry_lo, entry_hi, stop, float(exit_px),
            tp1=tp1 if tp1 and tp1 > 0 else None, tp1_hit=tp1_hit,
        )
        rr = max(-8.0, min(8.0, float(rr)))
    return {
        "outcome": outcome,
        "reason": reason,
        "rr": rr,
        "exit_px": exit_px,
        "tp1_hit": tp1_hit,
        "entered": entered,
    }


def path_excursion(
    direction: str,
    entry_lo: float,
    entry_hi: float,
    stop: float,
    bars,
    *,
    thin_frac: float = 0.3,
) -> tuple[bool, float, float]:
    """
    Pure: MFE/MAE UNCENSORED (dalam unit risiko awal) dari SELURUH bar sesudah
    arm — tidak berhenti di SL/TP. Tanpa ini, MAE trade yang kena SL terpotong
    oleh SL itu sendiri (censored) dan sweep akan bias ke SL lebar.
    Return: (armed, mfe_r, mae_r).
    """
    entry_mid = (float(entry_lo) + float(entry_hi)) / 2.0
    risk = abs(entry_mid - float(stop)) or 1e-12
    entered = False
    mfe = 0.0
    mae = 0.0
    for bar in bars:
        hi = float(getattr(bar, "high", 0) or 0)
        lo = float(getattr(bar, "low", 0) or 0)
        if hi <= 0 or lo <= 0:
            continue
        if not entered:
            if hi >= entry_lo and lo <= entry_hi:
                if hi - lo < thin_frac * risk:
                    continue
                entered = True
            else:
                continue
        if direction.upper() == "LONG":
            fav = (hi - entry_mid) / risk
            adv = (entry_mid - lo) / risk
        else:
            fav = (entry_mid - lo) / risk
            adv = (hi - entry_mid) / risk
        mfe = max(mfe, fav)
        mae = max(mae, adv)
    return entered, mfe, mae


def sweep_stop_price(direction: str, entry_lo: float, entry_hi: float,
                     orig_stop: float, mult: float) -> float:
    """SL hipotetis = entry_mid ∓ mult×risiko asli. mult=1.0 → stop asli."""
    entry_mid = (float(entry_lo) + float(entry_hi)) / 2.0
    risk = abs(entry_mid - float(orig_stop))
    if direction.upper() == "LONG":
        return entry_mid - mult * risk
    return entry_mid + mult * risk


def pick_stable_sl_mult(
    first: dict[float, float],
    second: dict[float, float],
    n_first: int,
    n_second: int,
    *,
    min_n: int = 15,
    min_edge_r: float = 0.05,
) -> float | None:
    """
    Anti-overfit: rekomendasi hanya kalau argmax E sama di DUA paruh waktu
    berbeda, sampel tiap paruh ≥ min_n, dan E terbaik unggul ≥ min_edge_r
    dibanding SL sekarang (mult 1.0). Selain itu → None (jangan ubah SL).
    """
    if n_first < min_n or n_second < min_n or not first or not second:
        return None
    b1 = max(first, key=lambda k: first[k])
    b2 = max(second, key=lambda k: second[k])
    if b1 != b2:
        return None
    if 1.0 in first and first[b1] - first[1.0] < min_edge_r:
        return None
    return b1


async def backfill_shadow_outcomes(
    memory: "MemoryEngine",
    *,
    limit: int = 30,
) -> int:
    """
    Resolve shadow rows yang sudah lewat valid_until.
    Walk candle 15m dengan simulate_bar_outcome (aturan = live monitor).
    """
    if not memory._conn:
        return 0
    now = now_utc()
    rows = memory._conn.execute(
        "SELECT signal_id, symbol, direction, entry_zone_low, entry_zone_high, "
        "stop_loss, tp1, tp2, created_at, valid_until "
        "FROM signal_history "
        "WHERE COALESCE(is_shadow,0) = 1 AND outcome IS NULL "
        "AND valid_until < ? "
        "ORDER BY valid_until ASC LIMIT ?",
        (now.isoformat(), limit),
    ).fetchall()
    n_done = 0
    for row in rows:
        try:
            sid = str(row["signal_id"])
            sym = str(row["symbol"])
            direction = str(row["direction"])
            entry_lo = float(row["entry_zone_low"] or 0)
            entry_hi = float(row["entry_zone_high"] or 0)
            stop = float(row["stop_loss"] or 0)
            tp1 = float(row["tp1"] or 0)
            tp2 = float(row["tp2"] or 0)
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            valid = datetime.fromisoformat(str(row["valid_until"]).replace("Z", "+00:00"))
            if valid.tzinfo is None:
                valid = valid.replace(tzinfo=UTC)
            start_ms = int(created.timestamp() * 1000)
            end_ms = int(valid.timestamp() * 1000)
            candles = await hl_candle_snapshot(sym, "15m", start_ms, end_ms, memory)
            if _HL_LAST_TRUNCATED.get(f"{sym}:15m", False) and len(candles) < 8:
                memory.resolve_signal(sid, "NEUTRAL", reason="shadow_truncated")
                n_done += 1
                continue
            if not candles:
                memory.resolve_signal(sid, "NEUTRAL", reason="shadow_no_candles")
                n_done += 1
                continue
            if entry_lo <= 0 or entry_hi < entry_lo:
                memory.resolve_signal(sid, "NEUTRAL", reason="shadow_bad_entry")
                n_done += 1
                continue
            res = walk_trade_path(
                direction, entry_lo, entry_hi, stop, tp1, tp2, candles,
            )
            outcome = res["outcome"]
            reason = f"shadow_{res['reason']}"
            rr = res["rr"]
            memory.resolve_signal(
                sid, outcome, realized_rr=rr,
                tp1_hit=res["tp1_hit"] or None, reason=reason,
            )
            n_done += 1
        except Exception as e:
            logger.debug("shadow backfill fail: %s", type(e).__name__)
    if n_done:
        logger.info("👻 shadow backfill · %d resolved", n_done)
    return n_done



async def record_excursions(
    memory: "MemoryEngine",
    *,
    limit: int = 10,
) -> int:
    """
    Rekam MFE/MAE uncensored + replay SL sweep untuk sinyal yang sudah closed
    (live & shadow). Window = [armed_at|created_at, valid_until] — path penuh,
    tidak berhenti di SL. Hanya sinyal dengan valid_until lewat (window final).
    Hot path live TIDAK disentuh; job ini jalan di periodic loop.
    """
    if not memory._conn:
        return 0
    now = now_utc()
    rows = memory._conn.execute(
        "SELECT s.signal_id, s.symbol, s.direction, s.entry_zone_low, "
        "s.entry_zone_high, s.original_stop, s.tp1, s.tp2, s.setup_type, "
        "s.is_shadow, s.created_at, s.armed_at, s.valid_until "
        "FROM signal_history s "
        "LEFT JOIN signal_excursion e ON e.signal_id = s.signal_id "
        "WHERE e.signal_id IS NULL AND s.outcome IS NOT NULL "
        "AND s.valid_until < ? AND s.original_stop IS NOT NULL "
        "ORDER BY s.valid_until ASC LIMIT ?",
        (now.isoformat(), limit),
    ).fetchall()
    n_done = 0
    for row in rows:
        sid = str(row["signal_id"])
        try:
            direction = str(row["direction"]).upper()
            entry_lo = float(row["entry_zone_low"] or 0)
            entry_hi = float(row["entry_zone_high"] or 0)
            orig_stop = float(row["original_stop"] or 0)
            tp1 = float(row["tp1"] or 0)
            tp2 = float(row["tp2"] or 0)
            start_raw = row["armed_at"] or row["created_at"]
            start = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
            valid = datetime.fromisoformat(str(row["valid_until"]).replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            if valid.tzinfo is None:
                valid = valid.replace(tzinfo=UTC)
            candles = []
            if entry_lo > 0 and entry_hi >= entry_lo and valid > start:
                sym = str(row["symbol"])
                candles = await hl_candle_snapshot(
                    sym, "15m",
                    int(start.timestamp() * 1000),
                    int(valid.timestamp() * 1000), memory,
                )
                if _HL_LAST_TRUNCATED.get(f"{sym}:15m", False) and len(candles) < 8:
                    continue  # data tidak lengkap → coba lagi nanti, jangan tulis
                if not candles and (now_utc() - start) < timedelta(hours=24):
                    continue  # candle belum tersedia → coba lagi cycle berikutnya
            armed, mfe, mae = (False, 0.0, 0.0)
            sweep: dict[str, float | None] = {}
            parity = None
            if candles and entry_hi >= entry_lo > 0:
                armed, mfe, mae = path_excursion(
                    direction, entry_lo, entry_hi, orig_stop, candles,
                )
                for m in SL_SWEEP_MULTS:
                    stop_m = sweep_stop_price(
                        direction, entry_lo, entry_hi, orig_stop, m,
                    )
                    r = walk_trade_path(
                        direction, entry_lo, entry_hi, stop_m, tp1, tp2, candles,
                    )["rr"]
                    sweep[str(m)] = None if r is None else round(float(r), 6)
                parity = sweep.get("1.0")
            memory._conn.execute(
                "INSERT OR REPLACE INTO signal_excursion (signal_id, setup_type, "
                "is_shadow, created_at, armed, n_bars, mfe_r, mae_r, parity_rr, "
                "sweep_json, computed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid, row["setup_type"], 1 if row["is_shadow"] else 0,
                    str(row["created_at"]), 1 if armed else 0, len(candles),
                    round(mfe, 6) if armed else None,
                    round(mae, 6) if armed else None,
                    parity, json.dumps(sweep), now.isoformat(),
                ),
            )
            memory._conn.commit()
            n_done += 1
        except Exception as e:
            logger.debug("excursion record fail %s: %s", sid, type(e).__name__)
    if n_done:
        logger.info("📐 excursion · %d recorded", n_done)
    return n_done


def build_sl_sweep_report(memory: "MemoryEngine", *, min_n: int = 15) -> str:
    """
    Laporan SL sweep per setup (live saja untuk keputusan). Tampilkan E per
    multiplier, split 2 paruh waktu, dan rekomendasi HANYA jika stabil.
    Plus parity-check shadow: mismatch realized_rr tersimpan vs replay ulang.
    """
    if not memory._conn:
        return ""
    rows = memory._conn.execute(
        "SELECT e.setup_type, e.is_shadow, e.created_at, e.sweep_json, "
        "e.parity_rr, s.realized_rr FROM signal_excursion e "
        "JOIN signal_history s ON s.signal_id = e.signal_id "
        "WHERE e.armed = 1 AND e.sweep_json IS NOT NULL "
        "ORDER BY e.created_at ASC",
    ).fetchall()
    lines = ["", "══ SL Sweep (MAE uncensored · TP harga tetap) ══"]
    shadow_total = shadow_mis = 0
    by_setup: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for r in rows:
        if r["is_shadow"]:
            if r["parity_rr"] is not None and r["realized_rr"] is not None:
                shadow_total += 1
                if abs(float(r["realized_rr"]) - float(r["parity_rr"])) > 0.05:
                    shadow_mis += 1
            continue
        try:
            sw = json.loads(r["sweep_json"] or "{}")
        except (TypeError, ValueError):
            continue
        by_setup[str(r["setup_type"] or "?")].append((str(r["created_at"]), sw))
    if not by_setup:
        lines.append("Belum ada sinyal live ter-rekam (perlu window closed).")
    for setup in sorted(by_setup):
        items = by_setup[setup]
        n = len(items)
        mults = [m for m in (str(x) for x in SL_SWEEP_MULTS)]
        def _e(group, m):
            vals = [g[1][m] for g in group if g[1].get(m) is not None]
            return (sum(vals) / len(vals)) if vals else None
        half = n // 2
        first, second = items[:half], items[half:]
        e_all = {float(m): _e(items, m) for m in mults}
        e_1 = {float(m): _e(first, m) for m in mults if _e(first, m) is not None}
        e_2 = {float(m): _e(second, m) for m in mults if _e(second, m) is not None}
        lines.append(f"{setup}  n={n}")
        for m in mults:
            ev = e_all.get(float(m))
            if ev is None:
                continue
            tag = "  ← SL sekarang" if float(m) == 1.0 else ""
            lines.append(f"  SL×{float(m):<4} E {ev:+.3f}R{tag}")
        pick = pick_stable_sl_mult(e_1, e_2, len(first), len(second), min_n=min_n)
        if pick is None:
            lines.append("  Rekomendasi: belum stabil — SL JANGAN diubah")
        else:
            lines.append(f"  Rekomendasi: SL×{pick} (stabil di 2 paruh)")
    if shadow_total:
        lines.append(
            f"Parity shadow (realized tersimpan vs replay): "
            f"{shadow_mis}/{shadow_total} mismatch"
        )
    return "\n".join(lines)


def shadow_sanity_check(memory: "MemoryEngine", *, days: int = 7) -> list[str]:
    """
    Deteksi pattern tidak fisis di shadow outcomes (look-ahead / SL bug / degenerate).
    Return list warning strings — kosong kalau sample tipis.
    """
    if not memory._conn:
        return []
    cutoff = (now_utc() - timedelta(days=days)).isoformat()
    rows = memory._conn.execute(
        "SELECT reject_reason, outcome, realized_rr FROM signal_history "
        "WHERE COALESCE(is_shadow,0)=1 AND outcome IS NOT NULL "
        "AND resolved_at >= ?",
        (cutoff,),
    ).fetchall()
    if len(rows) < 20:
        return []
    from collections import defaultdict
    buckets: dict[str, list] = defaultdict(list)
    for r in rows:
        buckets[str(r["reject_reason"] or "?")].append(r)
    warns: list[str] = []
    for gate, items in buckets.items():
        proven = [
            i for i in items
            if i["outcome"] in ("PROFIT", "LOSS", "PARTIAL")
        ]
        if len(proven) < 8:
            continue
        wins = sum(1 for i in proven if i["outcome"] == "PROFIT")
        wr = wins / len(proven)
        if wr > 0.70:
            warns.append(
                f"⚠️ {gate} WR={wr:.0%} proven={len(proven)}/{len(items)} "
                f"— suspicious high"
            )
        high_rr = [
            float(i["realized_rr"] or 0)
            for i in proven
            if i["realized_rr"] is not None and abs(float(i["realized_rr"])) > 5.0
        ]
        if high_rr:
            warns.append(
                f"⚠️ {gate} {len(high_rr)} shadow |R|>5 — cek SL/TP normalize"
            )
        types = {i["outcome"] for i in proven}
        if len(types) == 1 and len(proven) >= 20:
            only = next(iter(types))
            warns.append(
                f"⚠️ {gate} semua proven={only} n={len(proven)} — degenerate"
            )
    return warns



def format_gate_drift_report(
    memory: "MemoryEngine",
    *,
    short_days: int = 7,
    long_days: int = 30,
    min_n_short: int = 5,
) -> str:
    """
    Bandingkan E[R] gate window pendek vs panjang.
    short << long → gate baru-baru ini MENJADI benar (dulu ketat).
    short >> long → gate baru-baru ini MENJADI terlalu ketat.
    """
    if not memory._conn:
        return "Gate drift · no DB"
    from collections import defaultdict

    def _agg(since_iso: str) -> dict[str, tuple[int, float]]:
        rows = memory._conn.execute(
            "SELECT reject_reason, realized_rr FROM signal_history "
            "WHERE COALESCE(is_shadow,0)=1 "
            "AND outcome IN ('PROFIT','LOSS','PARTIAL') "
            "AND created_at >= ?",
            (since_iso,),
        ).fetchall()
        buckets: dict[str, list[float]] = defaultdict(list)
        for r in rows:
            raw = float(r["realized_rr"] or 0.0)
            buckets[str(r["reject_reason"] or "unknown")].append(
                max(-8.0, min(8.0, raw))
            )
        return {
            k: (len(v), sum(v) / len(v) if v else 0.0)
            for k, v in buckets.items()
        }

    now = now_utc()
    short = _agg((now - timedelta(days=short_days)).isoformat())
    long_ = _agg((now - timedelta(days=long_days)).isoformat())
    if not short and not long_:
        return f"Gate drift · 0 proven in {long_days}d (butuh sample)"
    lines = [
        f"Gate Drift · {short_days}d vs {long_days}d",
        "─" * 24,
    ]
    for gate in sorted(set(short) | set(long_)):
        ns, es = short.get(gate, (0, 0.0))
        nl, el = long_.get(gate, (0, 0.0))
        if ns < min_n_short and nl < min_n_short:
            continue
        # Low proven di kedua window → noise, skip
        if max(ns, nl) < 8:
            continue
        short_g = gate if len(gate) <= 20 else gate[:18] + "…"
        if ns < min_n_short:
            lines.append(f"• {short_g}  thin")
            continue
        delta = es - el
        if delta < -0.20:
            sig = "🔻"
        elif delta > 0.20:
            sig = "🔺"
        else:
            sig = "·"
        lines.append(
            f"• {short_g}  {sig} {es:+.2f}→{el:+.2f}R"
        )
    if len(lines) <= 2:
        lines.append("(belum ada gate dengan sample cukup)")
    return "\n".join(lines)


def format_shadow_gate_report(memory: "MemoryEngine", *, days: int = 30) -> str:
    """Gate precision dari shadow journal — empiris keep/loosen/tighten."""
    if not memory._conn:
        return "Shadow report · no DB"
    cutoff = (now_utc() - timedelta(days=days)).isoformat()
    rows = memory._conn.execute(
        "SELECT reject_reason, outcome, realized_rr FROM signal_history "
        "WHERE COALESCE(is_shadow,0) = 1 AND outcome IS NOT NULL "
        "AND created_at >= ?",
        (cutoff,),
    ).fetchall()
    if not rows:
        return f"Shadow report · 0 resolved in {days}d (butuh sample)"
    from collections import defaultdict
    buckets: dict[str, list] = defaultdict(list)
    for r in rows:
        reason = str(r["reject_reason"] or "unknown")
        buckets[reason].append(r)
    min_info = 0.20  # proven/n — di bawah ini gate cuma filter noise, bukan arah
    scored: list[tuple[float, str, int, float, float, float, str]] = []
    for reason, items in buckets.items():
        n = len(items)
        proven = [i for i in items if i["outcome"] in ("PROFIT", "LOSS", "PARTIAL")]
        info = (len(proven) / n) if n > 0 else 0.0
        if not proven or info < min_info:
            label = "⚪ low-info" if n >= 5 else "(thin)"
            scored.append((0.0, reason, n, float("nan"), 0.0, info, label))
            continue
        wins = sum(1 for i in proven if i["outcome"] == "PROFIT")
        parts = sum(1 for i in proven if i["outcome"] == "PARTIAL")
        wr = (wins + 0.5 * parts) / len(proven) * 100
        rrs = [
            max(-8.0, min(8.0, float(i["realized_rr"])))
            for i in proven if i["realized_rr"] is not None
        ]
        exp_r = sum(rrs) / len(rrs) if rrs else 0.0
        cost = n * exp_r  # + = alpha terbuang
        if exp_r > 0.15 and wr > 55:
            verd = "🔴 terlalu ketat"
        elif exp_r < -0.10:
            verd = "🟢 keep"
        else:
            verd = "⚠️ review"
        scored.append((abs(cost), reason, n, wr, exp_r, info, verd))
    scored.sort(key=lambda x: -x[0])
    # Compact mobile blocks
    lines = [
        f"🧬 Shadow · {days}d · {len(rows)}",
        "━" * 20,
    ]
    for _, reason, n, wr, exp_r, info, verd in scored[:8]:
        short = reason if len(reason) <= 22 else reason[:20] + "…"
        if wr != wr:  # NaN = low-info
            lines.append(f"⚪ {short}  n={n}  low")
            continue
        icon = "🔴" if "ketat" in verd else ("🟢" if "keep" in verd else "⚠️")
        cost = n * exp_r
        cost_s = f"  ·  cost {cost:+.0f}R" if "ketat" in verd and cost > 5 else ""
        lines.append(
            f"{icon} {short}  n={n}"
        )
        lines.append(
            f"   WR {wr:.0f}%  ·  E {exp_r:+.2f}R{cost_s}"
        )
    lines.append("")
    lines.append("Counterfactual · bukan push.")
    return "\n".join(lines)



def symbol_regret_score(
    memory: "MemoryEngine",
    *,
    days: int = 30,
    top_n: int = 5,
    halflife_days: float = 15.0,
) -> list[tuple[str, float, int]]:
    """
    Alpha terbuang per symbol: Σ max(0, shadow_R) × decay weight.
    Halflife 15d — shadow kemarin > shadow 3 minggu lalu.
    Return [(symbol, weighted_regret_R, n_shadow_proven), ...] top_n.
    """
    if not memory._conn:
        return []
    from collections import defaultdict
    now = now_utc()
    cutoff = (now - timedelta(days=days)).isoformat()
    rows = memory._conn.execute(
        "SELECT symbol, realized_rr, created_at FROM signal_history "
        "WHERE COALESCE(is_shadow,0) = 1 "
        "AND outcome IN ('PROFIT','LOSS','PARTIAL') "
        "AND created_at >= ?",
        (cutoff,),
    ).fetchall()
    bucket: dict[str, float] = defaultdict(float)
    counts: dict[str, int] = defaultdict(int)
    hl = max(1e-6, float(halflife_days))
    for r in rows:
        ts = _parse_ts(r["created_at"])
        if ts is None:
            continue
        age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
        w = 0.5 ** (age_days / hl)
        rr = max(-8.0, min(8.0, float(r["realized_rr"] or 0.0)))
        if rr > 0:
            bucket[str(r["symbol"])] += rr * w
        counts[str(r["symbol"])] += 1
    scored = [(s, v, counts[s]) for s, v in bucket.items()]
    scored.sort(key=lambda x: -x[1])
    return scored[:top_n]


async def persist_signal(
    memory: MemoryEngine,
    sig: PipelineSignal,
    simulated: bool = False,
) -> None:
    """Dual-write signal_history + active_signals (satu flush)."""
    ts = sig.created_at.isoformat()
    exp = sig.valid_until.isoformat()
    await memory.enqueue_write("signal_history", {
        "signal_id": sig.signal_id,
        "symbol": sig.symbol,
        "direction": sig.direction,
        "horizon": sig.horizon,
        "tier": sig.tier,
        "entry_zone_low": sig.entry_low,
        "entry_zone_high": sig.entry_high,
        "stop_loss": sig.stop_loss,
        "original_stop": sig.stop_loss,
        "tp1": sig.tp1,
        "tp2": sig.tp2,
        "rr": sig.rr,
        "confidence": sig.confidence,
        "trigger_type": sig.trigger_type,
        "reasoning": sig.reasoning,
        "setup_type": sig.setup_type,
        "last_checked_at": ts,
        "created_at": ts,
        "valid_until": exp,
        "state": "PENDING",
        "is_simulated": 1 if simulated else 0,
        "sl_basis": getattr(sig, "sl_basis", None) or "atr",
        "entry_basis": getattr(sig, "entry_basis", None) or "atr",
    })
    await memory.enqueue_write("active_signals", {
        "signal_id": sig.signal_id,
        "symbol": sig.symbol,
        "expires_at": exp,
    })
    await memory.flush_writes()


SECTOR_TAG_MAX_PER_CYCLE = 10          # koin diproses per cycle (CoinGecko + AI fallback)
SECTOR_OTHER_RECHECK_SEC = 7 * 86400.0  # OTHER dicek ulang setelah 7 hari
SECTOR_ERROR_BACKOFF_SEC = 1800.0      # gagal jaringan → coba lagi setelah 30 menit
_sector_retry_after: dict[str, float] = {}  # symbol → monotonic until (in-memory)
_sector_task: list = [None]                  # referensi task background (cegah GC)


def sector_tagging_enabled() -> bool:
    """Aktif secara default. Matikan dengan CRYPTONE_ENABLE_SECTOR_TAG=0."""
    return os.environ.get("CRYPTONE_ENABLE_SECTOR_TAG", "1").strip() != "0"


def _sector_row_fresh(sector: str | None, updated_at: str | None, now: datetime) -> bool:
    if not sector:
        return False
    if str(sector).upper() != "OTHER":
        return True
    try:
        age = now - datetime.fromisoformat(str(updated_at))
    except (TypeError, ValueError):
        return False
    return age.total_seconds() < SECTOR_OTHER_RECHECK_SEC


async def run_sector_tagging(memory: "MemoryEngine", pool: list) -> int:
    """Tag sektor untuk koin dalam `pool` (urutan prioritas). Return jumlah yang ditulis.
    Urutan: CoinGecko dulu. Gemini hanya bila CoinGecko tidak bisa memetakan koin itu.
    Gagal jaringan tidak ditulis (dicoba lagi setelah backoff), jadi tidak pernah jadi OTHER palsu."""
    if memory is None or memory._conn is None or not sector_tagging_enabled():
        return 0
    rows = memory._conn.execute(
        "SELECT symbol, sector, updated_at FROM symbol_metadata"
    ).fetchall()
    have = {str(r["symbol"]): (r["sector"], r["updated_at"]) for r in rows}
    now = now_utc()
    mono = time.monotonic()
    gemini = get_gemini_client(memory)
    processed = 0
    written = 0
    for asset in pool:
        if processed >= SECTOR_TAG_MAX_PER_CYCLE:
            break
        sym = asset.symbol
        if sym in have and _sector_row_fresh(have[sym][0], have[sym][1], now):
            continue
        if _sector_retry_after.get(sym, 0.0) > mono:
            continue
        if not _circuit_allow("coingecko_rest"):
            break
        processed += 1
        tag, status = await coingecko_sector_status(sym, memory)
        if status == "error":
            _sector_retry_after[sym] = mono + SECTOR_ERROR_BACKOFF_SEC
            continue
        if status == "unresolved":
            if not gemini.available():
                tag = "OTHER"  # tidak ada di CoinGecko dan AI tidak ada → catat, cek ulang 7 hari
            elif gemini.is_paused():
                _sector_retry_after[sym] = mono + SECTOR_ERROR_BACKOFF_SEC
                continue
            else:
                try:
                    tag = await gemini.sector_tag(
                        sym, hint_universe=[a.symbol for a in pool[:8]],
                    )
                except Exception as ex:  # noqa: BLE001 — fail-soft
                    logger.debug("sector ai fail-soft %s: %s", sym, type(ex).__name__)
                    tag = None
                if not tag:
                    _sector_retry_after[sym] = mono + SECTOR_ERROR_BACKOFF_SEC
                    continue
        memory._conn.execute(
            "INSERT INTO symbol_metadata (symbol, sector, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET sector=excluded.sector, "
            "updated_at=excluded.updated_at",
            (sym, str(tag).upper(), now.isoformat()),
        )
        _sector_retry_after.pop(sym, None)
        written += 1
    if written:
        memory._conn.commit()
        logger.info("sector tag · %d ditulis (%d diproses)", written, processed)
    return written


def _spawn_sector_tagging(memory: "MemoryEngine", pool: list) -> None:
    """Jalankan tagging di background; hanya satu run sekaligus."""
    t = _sector_task[0]
    if t is not None and not t.done():
        return

    async def _runner() -> None:
        try:
            await run_sector_tagging(memory, pool)
        except Exception as ex:  # noqa: BLE001 — background tidak boleh menjatuhkan scan
            logger.warning("sector tag background fail-soft: %s", type(ex).__name__)

    _sector_task[0] = asyncio.get_running_loop().create_task(_runner())


async def run_universe_scan(
    memory: "MemoryEngine | None" = None,
    pinned: list[str] | None = None,
) -> tuple[list[AssetCtx], str | None]:
    """
    L0: fetch meta, filter candidates, pilih market anchor.
    Returns (candidates, anchor_symbol).
    """
    assets = await hl_meta_and_asset_ctxs(memory)
    try:  # HIP-3 (saham/komoditas) ikut jadwal scan, tapi terpisah dari universe inti
        await refresh_hip3_cache(memory)
    except Exception:  # noqa: BLE001
        pass
    candidates = filter_universe_candidates(assets, pinned=pinned)
    anchor = get_market_anchor(memory, assets)
    if memory is not None and anchor:
        memory.set_runtime("last_anchor", anchor)
    if memory is not None and assets:
        # Tagging sektor = enrichment di background: tidak boleh memperlambat scan utama.
        # Kandidat dulu, lalu koin berfunding ekstrem (kandidat narasi), lalu sisanya.
        seen: set[str] = set()
        pool: list[AssetCtx] = []
        for a in list(candidates) + sorted(assets, key=lambda x: -abs(x.funding)):
            if a.symbol not in seen:
                seen.add(a.symbol)
                pool.append(a)
        _spawn_sector_tagging(memory, pool)
    if memory is not None:
        # Bucket per 5 menit — konsisten dengan pola metric_atr supaya
        # run berulang / cycle rapat tidak inflate metric_funding.
        now_ts = now_utc()
        bucket_ts = now_ts.replace(second=0, microsecond=0) - timedelta(
            minutes=now_ts.minute % 5
        )
        ts = bucket_ts.isoformat()
        # Breadth memakai SELURUH universe yang punya harga, bukan kandidat
        # yang lolos filter volume. Filter volume turun saat weekend dan
        # akan membuat denominator breadth ikut menyusut (52 -> 16 simbol)
        # sehingga persentase long/short jadi bias. Kandidat tetap dipakai
        # untuk scan ATR/L1 (budget REST), itu urusan terpisah.
        breadth_universe = [a for a in assets if (a.mid_px or a.mark_px) > 0]
        for a in breadth_universe:
            await memory.enqueue_write("metric_funding", {
                "symbol": a.symbol,
                "rate": a.funding,
                "recorded_at": ts,
            })
            # Volume per koin: basis volume sektor (naik/turun vs 24 jam lalu).
            await memory.enqueue_write("metric_volume", {
                "symbol": a.symbol,
                "day_ntl_vlm": float(a.day_ntl_vlm or 0.0),
                "recorded_at": ts,
            })
        memory.prune_volume_snapshots(VOLUME_KEEP_SEC)
        try:
            total_vlm = sum(float(a.day_ntl_vlm or 0.0) for a in breadth_universe)
            memory._conn.execute(
                "INSERT OR REPLACE INTO metric_universe_volume "
                "(recorded_at, total_ntl_vlm, n_assets) VALUES (?, ?, ?)",
                (ts, total_vlm, len(breadth_universe)),
            )
            memory._conn.commit()
        except Exception:  # noqa: BLE001 — snapshot volume fail-soft
            pass
        await memory.flush_writes()
    return candidates, anchor


# ----- HL book warm-up (bounded, menggantikan sleep tetap 0.3s) -----
# Book l2 HL di-subscribe lewat reconcile loop (tiap HL_BOOK_RECONCILE_SEC).
# Simbol kandidat yang baru masuk cycle ini belum punya snapshot → imbalance None
# → micro jatuh ke funding_proxy. Tunggu sampai cukup kandidat siap, dengan batas
# keras: tidak pernah menahan cycle lebih lama dari HL_WARMUP_MAX_SEC.
HL_WARMUP_MAX_SEC = HL_BOOK_RECONCILE_SEC + 0.5   # satu reconcile tick + snapshot
HL_WARMUP_READY_FRAC = 1.0                        # tunggu SEMUA kandidat (HL selalu kirim snapshot saat subscribe)
HL_WARMUP_POLL_SEC = 0.2


async def _await_hl_book_warmup(symbols: list[str]) -> dict:
    """Return {ready, total, waited}. Fail-soft: lewat batas → lanjut apa adanya."""
    book = get_hl_book_buffer()
    total = len(symbols)
    # Reconcile hanya subscribe HL_BOOK_SUB_BATCH per tick → kandidat > batch butuh
    # beberapa tick. Budget = MAX per tick × jumlah tick yang dibutuhkan.
    ticks = max(1, math.ceil(total / HL_BOOK_SUB_BATCH))
    budget = HL_WARMUP_MAX_SEC * ticks
    t0 = time.monotonic()
    while True:
        ready = sum(1 for s in symbols if book.get_imbalance(s) is not None)
        waited = time.monotonic() - t0
        if total == 0 or ready >= total * HL_WARMUP_READY_FRAC or waited >= budget:
            return {"ready": ready, "total": total, "waited": waited}
        await asyncio.sleep(HL_WARMUP_POLL_SEC)



EXPLORER_TOP_N = 10
EXPLORER_RUNTIME_KEY = "explorer_top_coins"


def write_explorer_top_coins(memory, candidates, n: int = EXPLORER_TOP_N) -> list[str]:
    """Simpan top-N koin by volume 24h (kandidat cycle ini) untuk menu Explorer.
    Fail-soft: gagal tulis tidak boleh mengganggu cycle."""
    try:
        ordered = sorted(
            (a for a in candidates if getattr(a, "symbol", None)),
            key=lambda a: float(getattr(a, "day_ntl_vlm", 0) or 0),
            reverse=True,
        )
        syms = [canon_hl_symbol(str(a.symbol)) for a in ordered[:n]]
        if syms and memory is not None:
            memory.set_runtime(EXPLORER_RUNTIME_KEY, json.dumps(syms))
            memory.set_runtime("explorer_top_coins_ts", str(time.time()))
        return syms
    except Exception:  # noqa: BLE001
        return []


async def run_pipeline_cycle(
    memory: MemoryEngine,
    pinned: list[str] | None = None,
    cascade_map: dict[str, float] | None = None,
    cascade_side_map: dict[str, str] | None = None,
    dry_run: bool = False,
) -> list[PipelineSignal]:
    """
    Satu cycle penuh L0–L6.
    cascade_map: symbol → USD cascade 5m (dari WS buffer; kosong = no cascade trigger).
    cascade_side_map: symbol → LONG|SHORT dominant liquidation bias.
    """
    _DRY_RUN.set(bool(dry_run))
    # Tulis dulu event WS yang menumpuk sejak cycle lalu. Tanpa ini, cycle yang
    # berhenti lebih awal (kill switch / universe kosong / black swan) tidak pernah
    # flush, dan queue melampaui cap → event di-drop diam-diam.
    try:
        await memory.flush_writes()
    except Exception as e:  # noqa: BLE001
        logger.debug("pre-cycle flush fail-soft: %s", type(e).__name__)
    if memory.kill_switch_active():
        logger.warning("🛑 KILL SWITCH aktif — pipeline skip (env/runtime)")
        return []
    cascade_map = cascade_map or {}
    cascade_side_map = cascade_side_map or {}
    try:
        candidates, anchor = await run_universe_scan(memory, pinned=pinned)
    except DataUnavailable as e:
        logger.error("L0 fail-soft skip cycle: %s", e)
        return []

    if not candidates:
        logger.info("L0: no candidates")
        return []

    # Keep HL book subscriptions in sync with this cycle's candidates only —
    # 178 universe symbols tidak perlu semua di-subscribe, cukup yang lolos L0.
    get_hl_book_buffer().set_symbols([a.symbol for a in candidates])
    get_hl_trade_flow_buffer().set_symbols([a.symbol for a in candidates])
    # Snapshot OI/harga tiap cycle → basis ΔOI×Δharga (oi_delta_confirm).
    await persist_oi_snapshots(memory, get_oi_snapshot_buffer().record(candidates))
    # Tunggu book HL siap untuk kandidat (bounded; lihat _await_hl_book_warmup)
    _warm = await _await_hl_book_warmup([a.symbol for a in candidates])
    logger.log(
        logging.INFO if _warm["ready"] < _warm["total"] else logging.DEBUG,
        "HL book warm-up · %d/%d kandidat siap · %.1fs",
        _warm["ready"], _warm["total"], _warm["waited"],
    )

    # Compute once per cycle; process_trigger and black-swan share this map.
    corr_map: dict[str, float] = {}
    if anchor:
        try:
            # Volume-desc so correlation sample = liquid names (not random tail)
            by_vol = sorted(
                candidates,
                key=lambda a: float(getattr(a, "day_ntl_vlm", 0) or 0),
                reverse=True,
            )
            corr_map = await correlation_vs_anchor(
                [a.symbol for a in by_vol], anchor, memory,
                top_n=_CORR_MAX_SYMBOLS,  # sample cap internal = coverage penuh
            )
        except Exception as e:
            logger.debug("cycle correlation fail-soft: %s", type(e).__name__)

    # L5 context prewarm (TTL-cached) — parallel, once per cycle
    try:
        await asyncio.gather(
            fear_greed_latest(),
            fred_latest("DGS10") if _env_ok("FRED_API_KEY") else asyncio.sleep(0),
            fred_dxy() if _env_ok("FRED_API_KEY") else asyncio.sleep(0),
            defillama_stablecoin_flow_7d_pct(memory),
            return_exceptions=True,
        )
        # Simpan stable ke runtime dari cache modul (UI Snapshot/Breadth)
        try:
            if _STABLE_CACHE[1] is not None:
                persist_onchain_flow_runtime(memory, stable_pct=float(_STABLE_CACHE[1]))
        except Exception:
            pass
    except Exception:
        pass

    # Black swan gate: freeze sinyal baru (§VII.3)
    # Evaluasi penuh tiap 3 cycle (~15m) — state jarang berubah, hemat 5–8s
    _bs_every = 3
    try:
        _bs_last = int(memory.get_runtime("bs_last_eval_cycle") or "0")
    except (TypeError, ValueError):
        _bs_last = 0
    _bs_cycle = int(getattr(memory, "_cycle_n_hint", 0) or 0)
    # Cycle throttle + wall-clock OR — setelah restart cycle_n reset, wall-clock
    # tetap paksa eval ≤15m (hindari skip BS sampai cycle mengejar bs_last lama).
    try:
        _bs_ts = float(memory.get_runtime("bs_last_eval_mono") or "0")
    except (TypeError, ValueError):
        _bs_ts = 0.0
    _wall_due = (time.time() - _bs_ts) >= 900.0  # 15m
    if _bs_cycle > 0:
        _cycle_due = (
            (_bs_cycle - _bs_last) >= _bs_every
            or _bs_last == 0
            or _bs_cycle < _bs_last  # restart: cycle counter reset
        )
    else:
        _cycle_due = False
    _do_bs = _wall_due or _cycle_due
    if _do_bs:
        bs = await check_black_swan(
            memory, anchor, candidates, cascade_map, corr_map=corr_map,
        )
        if _bs_cycle > 0:
            memory.set_runtime("bs_last_eval_cycle", str(_bs_cycle))
        memory.set_runtime("bs_last_eval_mono", str(time.time()))
    else:
        # Reuse last mode from runtime — no heavy recompute
        _mode = (memory.get_runtime("black_swan_mode") or "0")
        bs = BlackSwanState(
            active=_mode == "1",
            indicators=[],
            count=0,
            mode="BLACK_SWAN" if _mode == "1" else (
                "ELEVATED" if _mode == "ELEVATED" else "NORMAL"
            ),
            started_at=None,
        )
    if bs.active:
        logger.warning("cycle skip new signals — BLACK SWAN %s", bs.indicators)
        return []
    elevated_tier_a_only = (bs.mode == "ELEVATED") or (
        (memory.get_runtime("black_swan_mode") or "") == "ELEVATED"
    )
    if elevated_tier_a_only:
        logger.info("elevated risk · Tier A only this cycle")

    paused_until = memory.get_runtime("signals_paused_until") if memory else None
    if paused_until:
        try:
            pu = datetime.fromisoformat(str(paused_until).replace("Z", "+00:00"))
            if pu.tzinfo is None:
                pu = pu.replace(tzinfo=UTC)
            if now_utc() < pu:
                logger.info("⏸ signals paused until %s — skip new", str(paused_until)[:19])
                return []
            memory.set_runtime("signals_paused_until", "")
        except (ValueError, TypeError):
            pass

    setup_enabled = memory.get_setup_enabled()
    # Setup yang sedang kena circuit-breaker (3 LOSS beruntun pada setup itu)
    # di-skip di L1 — bukan baru ditolak di L6 setelah seluruh kerja L2–L5
    # (fetch structure/HTF) terbuang — dan pause-nya dicatat di INFO supaya
    # terlihat di live log tanpa harus cek DB manual.
    paused_setups: list[str] = []
    for _st in list(setup_enabled):
        if setup_enabled.get(_st, True) and memory.setup_signals_paused(_st):
            setup_enabled[_st] = False
            _until = str(memory.get_runtime(f"setup_paused_until:{_st}") or "")
            paused_setups.append(f"{_st} until {_until[:19]}")
    if paused_setups:
        logger.info("⏸ setup-loss pause aktif · %s — L1 skip", " | ".join(paused_setups))
    produced: list[PipelineSignal] = []

    # Market funding polarity (observability — bukan filter)
    n_fund_pos = sum(1 for a in candidates if a.funding > 0)
    n_fund_neg = sum(1 for a in candidates if a.funding < 0)
    n_fund_zero = len(candidates) - n_fund_pos - n_fund_neg

    # Jangan rank berdasarkan |funding|: itu membuat FUNDING_SQUEEZE
    # memonopoli ATR budget dan COMPRESSION tidak pernah mendapat L1.
    # Cascade boleh diprioritaskan karena event-driven, tetapi funding level
    # tidak boleh menentukan urutan scan.
    # Daftar koin untuk menu Explorer (top volume kandidat cycle ini)
    write_explorer_top_coins(memory, candidates)
    ranked = sorted(
        candidates,
        key=lambda a: float((cascade_map or {}).get(a.symbol, 0.0)),
        reverse=True,
    )
    setup_counts: dict[str, int] = defaultdict(int)

    # ATR untuk semua kandidat yang akan discan: cache read-through + fetch
    # paralel terbatas. Tanpa ini L1 penuh = ~178 REST call serial per cycle.
    try:
        # Prefetch ATR untuk PERSIS daftar yang dipindai loop di bawah (ranked
        # tanpa cooldown/active), dibatasi 40 → loop selalu cache-hit, tidak ada
        # fetch serial tambahan. Universe post-filter (~14) jauh di bawah batas.
        scan_items = [
            (a.symbol, a.mid_px or a.mark_px)
            for a in ranked[:40]
            if not memory.symbol_on_cooldown(a.symbol)
            and not memory.has_active_symbol(a.symbol)
        ]
        n_atr_fetched = await prefetch_atr(scan_items, memory)
        # INFO hanya kalau fetch berarti (cold/warm-up); cycle rutin → DEBUG.
        logger.log(
            logging.INFO if n_atr_fetched >= 5 else logging.DEBUG,
            "ATR prefetch · fetched=%d cache_hit=%d",
            n_atr_fetched, len(scan_items) - n_atr_fetched,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("ATR prefetch skip fail-soft: %s", type(e).__name__)

    # Etherscan netflow once per cycle (cache internal + share ke semua trigger)
    cycle_netflow: float | None = None
    cycle_nf_p80 = cycle_nf_p20 = None
    try:
        cycle_netflow = await compute_exchange_netflow_usd(memory, lookback_hours=6.0)
        if cycle_netflow is not None:
            hist = netflow_history_from_db(memory)
            if len(hist) >= 5:
                cycle_nf_p80 = percentile(hist, 80)
                cycle_nf_p20 = percentile(hist, 20)
            else:
                cycle_nf_p80, cycle_nf_p20 = 50_000.0, -50_000.0
            persist_onchain_flow_runtime(
                memory,
                netflow_usd=cycle_netflow,
                netflow_p80=cycle_nf_p80,
                netflow_p20=cycle_nf_p20,
            )
    except Exception as e:
        logger.debug("cycle netflow fail-soft: %s", type(e).__name__)

    # Diagnostic counters (L1 → L6)
    n_trig_long = 0
    n_trig_short = 0
    n_trig_neutral = 0
    n_gate_fail = 0
    gate_buckets: dict[str, int] = {}
    n_skip_setup = 0  # no_breakout / neutral — bukan quality reject
    n_cooldown = 0

    active_now = memory.count_active_signals()
    for asset in ranked:
        if len(produced) >= MAX_SIGNALS_PER_CYCLE:
            break
        if active_now + len(produced) >= MAX_CONCURRENT_SIGNALS:
            break
        if memory.symbol_on_cooldown(asset.symbol):
            n_cooldown += 1
            continue
        if memory.has_active_symbol(asset.symbol):
            n_cooldown += 1  # still active → treat as blocked
            continue

        cas = cascade_map.get(asset.symbol, 0.0)
        # Full L1 untuk setiap kandidat (skip berdasarkan funding = bias
        # struktural). Biaya ATR ditekan oleh prefetch_atr + _ATR_CACHE di atas;
        # di sini estimate_atr hampir selalu cache hit.
        atr_guess = await estimate_atr(
            asset.symbol, asset.mid_px or asset.mark_px, memory,
        )
        hits = scan_triggers_for_asset(
            asset, atr_guess, cas, memory, setup_enabled=setup_enabled,
        )
        # TREND_CONTINUATION selalu dicek (bukan fallback): setup struktural sering
        # lolos L3 saat funding-trigger ditolak. Struktur di-cache 15m, HTF 30m.
        if setup_enabled.get("TREND_CONTINUATION", True) and atr_guess is not None:
            try:
                mh = await momentum_trend_agent(asset, atr_guess, memory)
                if mh:
                    hits.append(mh)
            except Exception as e:  # noqa: BLE001 — fail-soft per simbol, tapi TIDAK diam-diam
                # Sebelumnya `pass`: kegagalan agen tren hilang tanpa jejak di log,
                # padahal ini pemicu utama TREND_CONTINUATION.
                logger.warning(
                    "trend agent error %s: %s", asset.symbol, type(e).__name__,
                )
        if not hits:
            continue

        # Prioritas event-driven: CASCADE > strength tertinggi
        # (funding tidak boleh selalu menang cuma karena urutan list)
        hits.sort(
            key=lambda h: (
                0 if h.setup_type == "CASCADE_SCALP" else 1,
                -float(h.strength or 0.0),
            )
        )

        for trigger in hits:
            _cap = (
                MAX_CASCADE_PER_CYCLE
                if trigger.setup_type == "CASCADE_SCALP"
                else MAX_SIGNALS_PER_SETUP_PER_CYCLE
            )
            if setup_counts[trigger.setup_type] >= _cap:
                continue
            bias = trigger.direction_bias
            if bias == "LONG":
                n_trig_long += 1
            elif bias == "SHORT":
                n_trig_short += 1
            else:
                n_trig_neutral += 1

            c_side = None
            if trigger.trigger_type == "cascade" or trigger.setup_type == "CASCADE_SCALP":
                c_side = (cascade_side_map or {}).get(asset.symbol)
            _PROCESS_SKIP_REASON.set(None)
            try:
                sig = await process_trigger(
                    asset, trigger, memory, anchor, cascade_side=c_side,
                    corr_map=corr_map, hl_book=get_hl_book_buffer(),
                    hl_trade_flow=get_hl_trade_flow_buffer(),
                    oi_history=get_oi_snapshot_buffer(),
                    atr_hint=atr_guess,
                    netflow_hint=cycle_netflow,
                    netflow_p80=cycle_nf_p80,
                    netflow_p20=cycle_nf_p20,
                )
            except Exception as e:  # noqa: BLE001 — 1 symbol fail ≠ cycle mati
                logger.warning(
                    "process_trigger fail-soft · %s · %s · %s",
                    asset.symbol, trigger.setup_type, type(e).__name__,
                )
                n_gate_fail += 1
                continue
            if sig is None:
                # no_breakout / neutral = setup belum applicable
                # data_quality:* / HTF / lainnya = gate reject (diagnosa live)
                reason = _PROCESS_SKIP_REASON.get()
                if reason in ("no_breakout", "neutral_no_side"):
                    n_skip_setup += 1
                else:
                    n_gate_fail += 1
                    key = (reason or "other").split(":")[0][:16]
                    gate_buckets[key] = gate_buckets.get(key, 0) + 1
                continue
            if elevated_tier_a_only and sig.tier != "A":
                n_gate_fail += 1
                logger.debug("%s elevated skip tier %s", asset.symbol, sig.tier)
                continue
            if not dry_run:
                await persist_signal(memory, sig, simulated=False)
            # dry_run: NO DB write (§XIII.3) — sinyal tetap di-return untuk log
            produced.append(sig)
            setup_counts[sig.setup_type] += 1
            break  # satu sinyal per symbol per cycle

    # Persist shadow + signal rows sebelum summary (jangan tunda sampai cycle end)
    if memory is not None:
        try:
            await memory.flush_writes()
        except Exception as e:
            logger.debug("cycle flush fail-soft: %s", type(e).__name__)

    n_sig_long = sum(1 for s in produced if s.direction == "LONG")
    n_sig_short = sum(1 for s in produced if s.direction == "SHORT")
    # Setup mix (transparan — kenapa bukan 100% funding)
    from collections import Counter
    setup_cnt = Counter(s.setup_type for s in produced)
    setup_note = " · ".join(f"{k}={v}" for k, v in sorted(setup_cnt.items())) if setup_cnt else "—"

    # Circuit snapshot (transparan)
    circ = []
    for src in ("hyperliquid_rest", "binance_rest", "bybit_rest"):
        st = _circuit[src]
        ou = float(st.get("open_until") or 0)
        left = ou - time.monotonic()
        if left > 0:
            # >25m sisa → hampir pasti ban/geo, bukan transient
            tag = "GEO" if left > 1500 else "OPEN"
            circ.append(f"{src}={tag}")
        else:
            circ.append(f"{src}=ok")
    bs_mode = "0"
    if memory is not None:
        bs_mode = str(memory.get_runtime("black_swan_mode") or "0")
    book_note = ""
    try:
        book_note = get_hl_book_buffer().status_note()
    except Exception:
        pass
    cas_note = ""
    try:
        buf = get_cascade_buffer()
        n_cas = len(buf.snapshot_usd()) if hasattr(buf, "snapshot_usd") else 0
        cas_note = f"{n_cas} sym · ws={'up' if buf.connected else 'down'}"
    except Exception:
        pass
    if memory is not None:
        try:
            _fv = _FNG_CACHE.get("value")
            if _fv is not None:
                _fv_f = float(_fv)
                cur = memory.get_runtime("last_fng")
                if cur is None or abs(float(cur) - _fv_f) > 0.5:
                    memory.set_runtime("last_fng", str(_fv_f))
                    try:
                        memory.set_runtime("last_fng_ts", str(time.time()))
                    except Exception:
                        pass
        except (TypeError, ValueError):
            pass
        except Exception:
            pass

    n_shadow_cycle = 0
    if memory is not None and memory._conn:
        try:
            # Approksimasi: shadow di-create dalam 6 menit terakhir (≈1 cycle)
            _cut = (now_utc() - timedelta(minutes=6)).isoformat()
            n_shadow_cycle = int(memory._conn.execute(
                "SELECT COUNT(*) AS n FROM signal_history "
                "WHERE COALESCE(is_shadow,0)=1 AND created_at >= ?",
                (_cut,),
            ).fetchone()["n"] or 0)
        except Exception:
            n_shadow_cycle = 0
    try:
        maybe_queue_squeeze_watch(memory)
    except Exception:
        pass
    log_cycle_summary(
        memory=memory,
        candidates=len(candidates),
        fund_pos=n_fund_pos,
        fund_neg=n_fund_neg,
        fund_zero=n_fund_zero,
        trig_l=n_trig_long,
        trig_s=n_trig_short,
        trig_n=n_trig_neutral,
        gate_fail=n_gate_fail,
        gate_breakdown=gate_buckets,
        cooldown=n_cooldown,
        sig_n=len(produced),
        sig_l=n_sig_long,
        sig_s=n_sig_short,
        anchor=anchor,
        circ_notes=circ,
        book_note=book_note,
        cascade_note=cas_note,
        bs_mode=bs_mode,
        setup_note=setup_note,
        skip_setup=n_skip_setup,
        paused_note=("; ".join(paused_setups) if paused_setups else ""),
        shadow_n=n_shadow_cycle,
    )
    return produced


# =============================================================================
# §8  BLACK SWAN DETECTOR
# =============================================================================
# 7 indikator, trigger 3/7 (§VII). Fail-soft: indikator tanpa data = diam.

@dataclass
class BlackSwanState:
    active: bool
    indicators: list[str]
    count: int
    mode: str  # NORMAL | WATCH | ELEVATED | BLACK_SWAN
    started_at: datetime | None = None


def _ind_atr_spike(atr_now: float | None, atr_hist: list[float]) -> bool:
    """#1 ATR > P99."""
    if atr_now is None or len(atr_hist) < MIN_SAMPLE_DYNAMIC:
        return False
    return atr_now > percentile(atr_hist, 99)


def _ind_volume_cascade(vol_5m: float | None, vol_hist: list[float]) -> bool:
    """#2 Volume 5m > P99."""
    if vol_5m is None or len(vol_hist) < MIN_SAMPLE_DYNAMIC:
        return False
    return vol_5m > percentile(vol_hist, 99)


def _ind_correlation_break(
    anchor_velocity_1h: float | None,
    top2_avg_velocity_1h: float | None,
    *,
    threshold: float = BS_CORRELATION_BREAK_PCT,
) -> bool:
    """#3 Anchor OR top2 correlated avg *1h velocity* > 5% in same direction.

    B7 fix: caller passes 1h velocity, not 24h change. 24h ±3% is routine
    noise for crypto majors and was triggering false-positive BS states.
    """
    if anchor_velocity_1h is not None and abs(anchor_velocity_1h) > threshold:
        return True
    if (
        top2_avg_velocity_1h is not None
        and abs(top2_avg_velocity_1h) > threshold
        and anchor_velocity_1h is not None
        and (anchor_velocity_1h * top2_avg_velocity_1h) > 0
    ):
        return True
    return False


def _ind_funding_flip(
    funding_now: float | None,
    funding_1h_ago: float | None,
    *,
    min_delta: float = BS_FUNDING_FLIP_MIN_DELTA,
) -> bool:
    """#4 Sign flip + |Δrate| > min_delta.

    HL funding tipikal ±1e-4..±5e-4 (per jam). Default min_delta =
    BS_FUNDING_FLIP_MIN_DELTA (1e-4); |now| harus ≥ BS_FUNDING_FLIP_MIN_ABS
    (1e-4) agar BS#4 tidak false-positive dari noise kecil.
    """
    if funding_now is None or funding_1h_ago is None:
        return False
    if funding_now == 0 or funding_1h_ago == 0:
        return False
    if (funding_now > 0) == (funding_1h_ago > 0):
        return False
    if abs(funding_now) < BS_FUNDING_FLIP_MIN_ABS:
        return False
    return abs(funding_now - funding_1h_ago) > min_delta


def _ind_mega_cascade(cascade_usd_5m: float | None) -> bool:
    """#5 Liquidation ≥ $50M / 5m."""
    if cascade_usd_5m is None:
        return False
    return cascade_usd_5m >= BS_MEGA_CASCADE_USD


def _ind_cross_exchange_div(hl_px: float | None, xref_px: float | None) -> bool:
    """#6 HL vs ref >1%."""
    if hl_px is None or xref_px is None or xref_px <= 0:
        return False
    return abs(hl_px - xref_px) / xref_px > BS_XREF_DIV_MAX


def _ind_news_spike(headline_count: int | None, baseline_median: float | None) -> bool:
    """
    #7 News spike — relatif ke median (bukan absolut +20 yang tidak scale).
    """
    if headline_count is None or baseline_median is None or baseline_median <= 0:
        return False
    return headline_count >= max(
        BS_NEWS_SPIKE_MEDIAN_MULT * baseline_median,
        baseline_median + BS_NEWS_SPIKE_MEDIAN_ADD,
    )

def evaluate_black_swan_indicators(
    *,
    atr_now: float | None = None,
    atr_hist: list[float] | None = None,
    vol_5m: float | None = None,
    vol_hist: list[float] | None = None,
    anchor_velocity_1h: float | None = None,
    top2_avg_velocity_1h: float | None = None,
    funding_now: float | None = None,
    funding_1h_ago: float | None = None,
    cascade_usd_5m: float | None = None,
    hl_px: float | None = None,
    xref_px: float | None = None,
    headline_count: int | None = None,
    news_baseline: float | None = None,
) -> BlackSwanState:
    """
    Evaluasi 7 indikator. Tanpa data → indikator diam (fail-soft).
    Trigger: count >= BLACK_SWAN_TRIGGER_COUNT (3).
    """
    flags: list[tuple[str, bool]] = [
        ("atr_spike", _ind_atr_spike(atr_now, atr_hist or [])),
        ("volume_cascade", _ind_volume_cascade(vol_5m, vol_hist or [])),
        ("correlation_break", _ind_correlation_break(anchor_velocity_1h, top2_avg_velocity_1h)),
        ("funding_flip", _ind_funding_flip(funding_now, funding_1h_ago)),
        ("mega_cascade", _ind_mega_cascade(cascade_usd_5m)),
        ("cross_exchange_div", _ind_cross_exchange_div(hl_px, xref_px)),
        ("news_spike", _ind_news_spike(headline_count, news_baseline)),
    ]
    active_names = [name for name, on in flags if on]
    count = len(active_names)
    if count >= BLACK_SWAN_TRIGGER_COUNT:
        mode = "BLACK_SWAN"
        active = True
    elif count >= 2:
        mode = "ELEVATED"
        active = False
    elif count == 1:
        # WATCH: satu indikator menyala. Bukan mode risiko: caller memperlakukannya
        # seperti NORMAL (black_swan_mode tetap "0"), hanya tampil di UI.
        mode = "WATCH"
        active = False
    else:
        mode = "NORMAL"
        active = False
    return BlackSwanState(
        active=active,
        indicators=active_names,
        count=count,
        mode=mode,
        started_at=now_utc() if active else None,
    )


def bs_indicator_readings(
    *,
    atr_now: float | None = None,
    atr_hist: list[float] | None = None,
    vol_5m: float | None = None,
    vol_hist: list[float] | None = None,
    anchor_velocity_1h: float | None = None,
    top2_avg_velocity_1h: float | None = None,
    funding_now: float | None = None,
    funding_1h_ago: float | None = None,
    cascade_usd_5m: float | None = None,
    hl_px: float | None = None,
    xref_px: float | None = None,
    headline_count: int | None = None,
    news_baseline: float | None = None,
) -> dict[str, dict[str, float]]:
    """Nilai mentah + ambang tiap indikator, untuk UI ('seberapa dekat'). Tidak mengubah keputusan.
    Indikator yang data-nya belum cukup tidak masuk dict (UI menampilkannya sebagai 'data belum cukup')."""
    out: dict[str, dict[str, float]] = {}
    ah = atr_hist or []
    if atr_now is not None and len(ah) >= MIN_SAMPLE_DYNAMIC:
        out["atr_spike"] = {"value": float(atr_now), "threshold": float(percentile(ah, 99))}
    vh = vol_hist or []
    if vol_5m is not None and len(vh) >= MIN_SAMPLE_DYNAMIC:
        out["volume_cascade"] = {"value": float(vol_5m), "threshold": float(percentile(vh, 99))}
    cands = [abs(x) for x in (anchor_velocity_1h, top2_avg_velocity_1h) if x is not None]
    if cands:
        out["correlation_break"] = {"value": float(max(cands)), "threshold": BS_CORRELATION_BREAK_PCT}
    if funding_now is not None and funding_1h_ago is not None:
        # Mengikuti _ind_funding_flip: nilai hanya terisi bila tanda berbalik & |now| cukup besar.
        # Indikator ini biner (berbalik / tidak), jadi 'value' = 0 selama tanda sama. Itu BUKAN
        # error: UI memakai now/prev/sign_flip (rate per JAM) untuk menjelaskan posisinya.
        sign_flip = funding_now * funding_1h_ago < 0
        flipped = sign_flip and abs(funding_now) >= BS_FUNDING_FLIP_MIN_ABS
        out["funding_flip"] = {
            "value": float(abs(funding_now - funding_1h_ago)) if flipped else 0.0,
            "threshold": BS_FUNDING_FLIP_MIN_DELTA,
            "now": float(funding_now),
            "prev": float(funding_1h_ago),
            "sign_flip": 1.0 if sign_flip else 0.0,
        }
    if cascade_usd_5m is not None:
        out["mega_cascade"] = {"value": float(cascade_usd_5m), "threshold": float(BS_MEGA_CASCADE_USD)}
    if hl_px is not None and xref_px is not None and xref_px > 0:
        out["cross_exchange_div"] = {
            "value": float(abs(hl_px - xref_px) / xref_px),
            "threshold": BS_XREF_DIV_MAX,
        }
    if headline_count is not None and news_baseline is not None and news_baseline > 0:
        out["news_spike"] = {
            "value": float(headline_count),
            "threshold": float(max(BS_NEWS_SPIKE_MEDIAN_MULT * news_baseline,
                                   news_baseline + BS_NEWS_SPIKE_MEDIAN_ADD)),
        }
    return out


def _persist_black_swan_watch(memory: "MemoryEngine", state: "BlackSwanState", readings: dict | None = None) -> None:
    """Simpan status WATCH + last eval untuk UI. black_swan_mode tidak disentuh
    di sini (state machine tetap di check_black_swan). Fail-soft."""
    try:
        ts = now_utc().isoformat()
        # Selalu simpan evaluasi terakhir → UI NORMAL juga bisa tampilkan grid 7 indikator
        memory.set_runtime(
            "black_swan_last_eval",
            json.dumps({
                "count": state.count,
                "indicators": list(state.indicators or []),
                "mode": state.mode,
                "ts": ts,
                "readings": readings or {},
            }),
        )
        if state.mode == "WATCH":
            memory.set_runtime(
                "black_swan_watch",
                json.dumps({
                    "count": state.count,
                    "indicators": state.indicators,
                    "ts": ts,
                }),
            )
        else:
            memory.set_runtime("black_swan_watch", "")
    except Exception as e:  # noqa: BLE001
        logger.debug("black_swan_watch persist fail-soft: %s", type(e).__name__)


def _bs_hours_since(started_at) -> float:
    """Jam sejak black_swan_started_at. Parse gagal → 99h (anggap hold habis)."""
    try:
        st = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if st.tzinfo is None:
            st = st.replace(tzinfo=UTC)
        return (now_utc() - st).total_seconds() / 3600.0
    except (ValueError, TypeError):
        return 99.0


def _close_blackswan_log(memory: "MemoryEngine", *, resumed: bool) -> None:
    """Tutup baris blackswan_log yang masih terbuka."""
    if not memory._conn:
        return
    memory._conn.execute(
        "UPDATE blackswan_log SET ended_at = ?, was_resumed = ? "
        "WHERE ended_at IS NULL",
        (now_utc().isoformat(), 1 if resumed else 0),
    )
    memory._conn.commit()


async def check_black_swan(
    memory: MemoryEngine,
    anchor: str | None,
    candidates: list[AssetCtx],
    cascade_map: dict[str, float] | None = None,
    corr_map: dict[str, float] | None = None,
) -> BlackSwanState:
    """
    Satu pass detektor dari data yang sudah ada di cycle.
    Cascade/news penuh menyusul WS + RSS job.
    """
    cascade_map = cascade_map or {}
    atr_now = None
    atr_hist: list[float] = []
    funding_now = None
    hl_px = None
    xref_px = None
    cascade_total = sum(cascade_map.values()) if cascade_map else None

    funding_1h = None
    if anchor:
        for a in candidates:
            if a.symbol == anchor:
                funding_now = a.funding
                hl_px = a.mid_px or a.mark_px
                break
        atr_hist = memory.get_atr_history(anchor, "1h")
        # Prefer ATR cache cycle ini (segar) — hist DB bisa basi berjam-jam
        atr_now = _atr_cache_get(anchor)
        if atr_now is None and atr_hist:
            atr_now = atr_hist[-1]
        xref_px, _ = await cross_exchange_price(anchor, memory)
        # funding ~1h ago from DB
        funding_1h = memory.get_funding_near(
            anchor, now_utc() - timedelta(hours=1), tolerance_min=90,
        )
        if corr_map is None:
            # Fallback saja: pipeline selalu kirim corr_map (dict, bisa kosong).
            # 24h drop hanya dibutuhkan di jalur ini.
            drops: dict[str, float] = {}
            for a in candidates[:15]:
                if a.symbol == anchor:
                    continue
                px = a.mid_px or a.mark_px
                if a.prev_day_px and a.prev_day_px > 0 and px:
                    drops[a.symbol] = (px - a.prev_day_px) / a.prev_day_px
            try:
                corr_map = await correlation_vs_anchor(
                    list(drops), anchor, memory,
                )
            except Exception as e:
                logger.debug("black-swan correlation fail-soft: %s", type(e).__name__)
                corr_map = {}

    # Volume 5m from 1m candles; also reused for anchor 1h velocity (B7 fix).
    vol_5m: float | None = None
    vol_hist: list[float] = []
    anchor_drop_1h: float | None = None
    if anchor:
        try:
            end_ms = int(now_utc().timestamp() * 1000)
            start_ms = end_ms - 4 * 3600 * 1000
            bars = await hl_candle_snapshot(anchor, "1m", start_ms, end_ms, memory)
            if bars:
                vol_5m = sum(bar.volume for bar in bars[-5:])
                for i in range(5, len(bars)):
                    vol_hist.append(sum(bar.volume for bar in bars[i - 5:i]))
                if len(bars) >= 60 and bars[-60].close > 0:
                    anchor_drop_1h = (
                        (bars[-1].close - bars[-60].close) / bars[-60].close
                    )
        except Exception as e:
            logger.debug("bs volume/velocity fail-soft: %s", type(e).__name__)

    # B7 fix: top-2 correlated 1h velocity (2 extra calls per cycle).
    top2_avg_1h: float | None = None
    if anchor and corr_map:
        ranked_c = sorted(corr_map.items(), key=lambda t: abs(t[1]), reverse=True)[:2]
        if len(ranked_c) >= 2:
            end_ms = int(now_utc().timestamp() * 1000)
            start_ms = end_ms - 3 * 3600 * 1000
            vel: list[float] = []
            for sym, _ in ranked_c:
                try:
                    sb = await hl_candle_snapshot(sym, "1h", start_ms, end_ms, memory)
                except Exception:
                    continue
                if len(sb) >= 2 and sb[-2].close > 0:
                    vel.append((sb[-1].close - sb[-2].close) / sb[-2].close)
            if len(vel) >= 2:
                top2_avg_1h = sum(vel) / len(vel)

    # news volume from DB (RSS job fills news_volume_5m)
    headline_count = None
    news_baseline = None
    if memory._conn:
        try:
            row = memory._conn.execute(
                "SELECT headline_count FROM news_volume_5m "
                "ORDER BY bucket_start DESC LIMIT 1"
            ).fetchone()
            if row:
                headline_count = int(row["headline_count"])
            rows = memory._conn.execute(
                "SELECT headline_count FROM news_volume_5m "
                "ORDER BY bucket_start DESC LIMIT 30"
            ).fetchall()
            if len(rows) >= 5:
                vals = sorted(float(r["headline_count"]) for r in rows)
                news_baseline = vals[len(vals) // 2]
        except Exception:
            pass

    bs_inputs = dict(
        atr_now=atr_now,
        atr_hist=atr_hist,
        vol_5m=vol_5m,
        vol_hist=vol_hist,
        cascade_usd_5m=cascade_total,
        funding_now=funding_now,
        funding_1h_ago=funding_1h,
        hl_px=hl_px,
        xref_px=xref_px,
        anchor_velocity_1h=anchor_drop_1h,
        top2_avg_velocity_1h=top2_avg_1h,
        headline_count=headline_count,
        news_baseline=news_baseline,
    )
    state = evaluate_black_swan_indicators(**bs_inputs)
    _persist_black_swan_watch(memory, state, bs_indicator_readings(**bs_inputs))

    prev_mode = memory.get_runtime("black_swan_mode", "0") or "0"
    started_at = memory.get_runtime("black_swan_started_at")

    if state.active:
        logger.warning(
            "BLACK SWAN MODE indicators=%s count=%d",
            state.indicators, state.count,
        )
        memory.set_runtime("black_swan_mode", "1")
        if prev_mode != "1":
            memory.set_runtime("black_swan_started_at", now_utc().isoformat())
            memory.extend_signal_validity(extra_hours=BS_SIGNAL_EXTEND_H)
            # Flag untuk live loop kirim Telegram alert (hindari circular queue)
            memory.set_runtime(
                "black_swan_alert_pending",
                json.dumps({"indicators": state.indicators, "count": state.count}),
            )
            if memory._conn:
                memory._conn.execute(
                    "INSERT INTO blackswan_log "
                    "(triggered_indicators, trigger_count, started_at) "
                    "VALUES (?, ?, ?)",
                    (json.dumps(state.indicators), state.count, now_utc().isoformat()),
                )
                memory._conn.commit()
    elif state.mode == "ELEVATED":
        # §VII.4 berlaku juga untuk BS → ELEVATED, bukan hanya BS → NORMAL.
        hours = _bs_hours_since(started_at) if (prev_mode == "1" and started_at) else None
        if hours is not None and hours < BLACK_SWAN_MIN_DURATION_H:
            memory.set_runtime("black_swan_mode", "1")
            state = BlackSwanState(
                active=True,
                mode="BLACK_SWAN",
                indicators=state.indicators,
                count=state.count,
            )
            logger.info(
                "BLACK SWAN hold (→ELEVATED) · %.1fh < min %dh",
                hours, BLACK_SWAN_MIN_DURATION_H,
            )
        else:
            if hours is not None:
                _close_blackswan_log(memory, resumed=False)
                memory.set_runtime("black_swan_started_at", "")
            memory.set_runtime("black_swan_mode", "ELEVATED")
            logger.info("elevated risk · indicators=%s — Tier A only", state.indicators)
    else:
        # Auto-resume §VII.4: min 2h in BS before clear
        if prev_mode == "1" and started_at:
            hours = _bs_hours_since(started_at)
            if hours < BLACK_SWAN_MIN_DURATION_H:
                # stay in BS until min duration even if indicators cooled
                memory.set_runtime("black_swan_mode", "1")
                state = BlackSwanState(
                    active=True,
                    mode="BLACK_SWAN",
                    indicators=state.indicators,
                    count=state.count,
                )
                logger.info(
                    "BLACK SWAN hold · %.1fh < min %dh",
                    hours, BLACK_SWAN_MIN_DURATION_H,
                )
            else:
                memory.set_runtime("black_swan_mode", "0")
                memory.set_runtime("black_swan_started_at", "")
                _close_blackswan_log(memory, resumed=True)
                logger.info("BLACK SWAN resume · held %.1fh · indicators clear", hours)
                memory.set_runtime(
                    "black_swan_alert_pending",
                    json.dumps({"resume": True, "hours": round(hours, 1)}),
                )
        else:
            memory.set_runtime("black_swan_mode", "0")

    return state


# =============================================================================
# §9  CORRELATION ENGINE
# =============================================================================
# Pairwise return correlation vs market anchor. Dipakai BS #3 + L5 context.

def returns_from_prices(prices: list[float]) -> list[float]:
    out: list[float] = []
    for i in range(1, len(prices)):
        if prices[i - 1] > 0:
            out.append((prices[i] - prices[i - 1]) / prices[i - 1])
    return out


def pearson(xs: list[float], ys: list[float]) -> float | None:
    n = min(len(xs), len(ys))
    if n < 10:
        return None
    xs, ys = xs[-n:], ys[-n:]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 0 or dy <= 0:
        return None
    return num / (dx * dy)


async def fetch_close_series(
    symbol: str,
    interval: str = "1h",
    hours: int = 72,
    memory: "MemoryEngine | None" = None,
) -> list[float]:
    end_ms = int(now_utc().timestamp() * 1000)
    start_ms = end_ms - hours * 3600 * 1000
    try:
        candles = await hl_candle_snapshot(symbol, interval, start_ms, end_ms, memory)
        if _HL_LAST_TRUNCATED.get(f"{symbol}:{interval}", False) and len(candles) < hours // 2:
            logger.debug("%s close series truncated %d — empty", symbol, len(candles))
            return []
        return [c.close for c in candles]
    except DataUnavailable:
        return []


# Correlation cache: key → (monotonic_ts, result_dict). TTL 10m (BS + L5).
_CORR_CACHE: dict[str, tuple[float, dict[str, float]]] = {}
_CORR_TTL_SEC = 1800.0  # 30m — cycle 5m → ~6 cycles/hit; hemat HL REST
_CORR_MAX_SYMBOLS = 40          # coverage cluster gate (universe 178; top vol)
_CORR_CONCURRENCY = 8           # batch fetch 1h closes


async def correlation_vs_anchor(
    symbols: list[str],
    anchor: str,
    memory: "MemoryEngine | None" = None,
    top_n: int = 5,
) -> dict[str, float]:
    """
    Return dict symbol → corr vs anchor (sorted abs desc, top_n).
    Parallel fetch (semaphore 6) + sample max 25 + TTL cache 10m.
    Fail-soft: symbol tanpa data di-skip.
    """
    if not anchor or not symbols:
        return {}
    # Sample: keep order (caller should pass volume-sorted); drop self; cap.
    sample = [s for s in symbols if s != anchor][:_CORR_MAX_SYMBOLS]
    if not sample:
        return {}
    # Full sample in key — [:15] collided when tail symbols changed
    cache_key = f"{anchor}|{','.join(sorted(sample))}|{top_n}"
    now_m = time.monotonic()
    hit = _CORR_CACHE.get(cache_key)
    if hit is not None and (now_m - hit[0]) < _CORR_TTL_SEC:
        return dict(hit[1])

    anchor_px = await fetch_close_series(anchor, memory=memory)
    anchor_ret = returns_from_prices(anchor_px)
    if len(anchor_ret) < 10:
        return {}

    sem = asyncio.Semaphore(_CORR_CONCURRENCY)
    scored: list[tuple[str, float]] = []

    async def _one(sym: str) -> None:
        async with sem:
            try:
                px = await fetch_close_series(sym, memory=memory)
                ret = returns_from_prices(px)
                r = pearson(anchor_ret, ret)
                if r is not None:
                    scored.append((sym, r))
            except Exception:
                pass

    await asyncio.gather(*(_one(s) for s in sample))
    scored.sort(key=lambda t: abs(t[1]), reverse=True)
    out = {s: r for s, r in scored[:top_n]}
    if out:
        _CORR_CACHE[cache_key] = (now_m, dict(out))
        # prune stale keys opportunistically
        if len(_CORR_CACHE) > 32:
            dead = [k for k, (ts, _) in _CORR_CACHE.items() if now_m - ts >= _CORR_TTL_SEC]
            for k in dead:
                _CORR_CACHE.pop(k, None)
    return out


# =============================================================================
# §10  LLM CLIENT (Gemini)
# =============================================================================
# Math first, LLM second. Rate limit 15/min. Cache di llm_cache.

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
# Verifikasi dokumentasi Gemini (Nov 2026): gemini-3.8-flash = Stable/GA.
# Model 2.5 (Vertex AI: retire 20 Okt 2026; Gemini API: tanggal belum diumumkan
# per halaman deprecation terakhir, tapi akses bisa berhenti kapan saja) — jangan
# dikembalikan ke daftar ini. Cek ulang halaman deprecation sebelum mengandalkan
# tanggal apa pun. 2.0 dan 1.5 sudah tidak aktif.
GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_MODEL_CANDIDATES = (
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
GEMINI_MODEL_DISCOVERY_TTL_SEC = 3600
GEMINI_MODEL_BLOCK_SEC = 6 * 3600.0  # limit:0 / kuota harian → model dimatikan sementara
GEMINI_CAPACITY_MODEL_BLOCK_SEC = 600.0  # 503 pada satu model → model itu dilewati 10 menit (bukan pause global)
GEMINI_PAUSE_MIN_SEC = 30.0          # batas bawah pause dari retryDelay
GEMINI_INTERACTIONS_MODEL = os.environ.get(
    "CRYPTONE_GEMINI_INTERACTIONS_MODEL", "models/gemini-3.8-flash"
) or "models/gemini-3.8-flash"
# Interactions API = opsi SDK; generateContent REST tetap jalur utama yang didukung.
# Default False: opt-in via env, uji dengan key nyata + versi SDK yang dipakai
# sebelum enable. Jangan ubah default tanpa test key nyata.
# Gemini 3.x: temperature/top_p/top_k diabaikan backend (panduan resmi).
# Kita tidak lagi mengirimnya; determinisme diatur lewat thinking_level.
# thinking default model = MEDIUM; kita set eksplisit supaya task ringan hemat.
def _gemini_user_parts(prompt: str, images: list[tuple[str, bytes]] | None) -> list[dict]:
    """Bagian pesan user: teks dulu, lalu gambar inline (base64). Tanpa gambar = hanya teks."""
    parts: list[dict] = [{"text": prompt}]
    for mime, data in images or []:
        parts.append({"inline_data": {
            "mime_type": mime,
            "data": base64.b64encode(data).decode("ascii"),
        }})
    return parts


def _gemini_rest_body(prompt: str, images: list[tuple[str, bytes]] | None, max_tokens: int,
                      thinking_level: str, use_search: bool = False,
                      contents: list | None = None, tool_decls: list | None = None) -> dict:
    """Body REST generateContent.
    - contents: riwayat multi-turn (function calling); bila None dibentuk dari prompt+gambar.
    - tool_decls: function declarations milik kita (client-side).
    - use_search: tool Google Search (grounding). Tidak digabung dengan tool_decls."""
    body: dict = {
        "contents": contents if contents is not None else [{"parts": _gemini_user_parts(prompt, images)}],
        "generationConfig": _gemini_rest_generation_config(max_tokens, thinking_level),
    }
    if tool_decls:
        body["tools"] = [{"functionDeclarations": tool_decls}]
    elif use_search:
        body["tools"] = [{"google_search": {}}]
    return body


def _gemini_parse_calls(raw: dict) -> tuple[list, list]:
    """functionCall dari respons Gemini + bagian model mentah (dikirim balik utuh di giliran berikutnya)."""
    calls: list = []
    model_parts: list = []
    for cand in (raw or {}).get("candidates") or []:
        parts = ((cand or {}).get("content") or {}).get("parts") or []
        if parts:
            model_parts = parts
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("functionCall"), dict):
                calls.append(part["functionCall"])
    return calls, model_parts


def _gemini_rest_generation_config(max_tokens: int, thinking_level: str) -> dict:
    return {
        "maxOutputTokens": max_tokens,
        "thinkingConfig": {"thinkingLevel": thinking_level},
    }


def _gemini_truncated(raw: dict) -> bool:
    """True bila jawaban berhenti karena batas token (thinking ikut menghabiskan maxOutputTokens).
    Jawaban terpotong tidak boleh dipakai maupun di-cache."""
    return any(
        str((cand or {}).get("finishReason") or "").upper() == "MAX_TOKENS"
        for cand in (raw or {}).get("candidates") or []
    )


def _gemini_interactions_generation_config(max_tokens: int, thinking_level: str) -> dict:
    return {"max_output_tokens": max_tokens, "thinking_level": thinking_level}


GEMINI_USE_INTERACTIONS = os.environ.get("CRYPTONE_GEMINI_USE_INTERACTIONS", "0").strip() in ("1", "true", "yes")

# Sector taxonomy — sumber tunggal, dipakai oleh parser dan prompt.
def _parse_sector_tag(text: str) -> str | None:
    """Ambil tag valid pertama dari response LLM. Return None kalau
    tidak ada token yang cocok dengan whitelist — mencegah 'The' / 'Layer'
    / potongan penjelasan tersimpan sebagai sector."""
    if not text:
        return None
    for token in text.replace(",", " ").replace(".", " ").split():
        t = token.strip("\"'`;:()[]!?*").upper()
        if t in _ALLOWED_SECTORS:
            return t
    return None


@dataclass
class LLMResult:
    text: str
    function_name: str
    latency_ms: float
    cached: bool = False
    success: bool = True
    error: str | None = None
    function_calls: list | None = None   # functionCall dari model (function calling)
    model_parts: list | None = None      # bagian model mentah; dikirim balik utuh (thoughtSignature)


def _gemini_part_text(parts) -> str:
    """Gabung teks dari parts Gemini, SKIP part reasoning (thought=true).
    Model thinking bisa mengembalikan reasoning sebagai part biasa; jangan
    ikut masuk ke jawaban yang ditampilkan ke user / disimpan di cache."""
    out = ""
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        if part.get("thought"):
            continue
        out += part.get("text") or ""
    return out


_BRIEF_LEAK_MARKERS = (
    "checking constraint", "constraint", "minimal emoji", "bahasa indonesia,",
    "let me ", "let's ", "i need to", "i will ", "draft:", "thinking",
    "wait,", "okay, so",
)
_BRIEF_MAX_SENT_ECHO = re.compile(r"\bmax\s+\d+\s+sentence", re.IGNORECASE)


def is_clean_market_brief(text: str | None) -> bool:
    """Validasi brief Gemini: panjang wajar, ada angka, bukan echo prompt /
    reasoning bocor, bukan teks terpotong (max_tokens)."""
    t = (text or "").strip()
    if len(t) < 60 or " " not in t or not any(ch.isdigit() for ch in t):
        return False
    if t[0] in "([{":
        return False
    low = t.lower()
    if any(m in low for m in _BRIEF_LEAK_MARKERS):
        return False
    if _BRIEF_MAX_SENT_ECHO.search(t):
        return False
    # terpotong: berakhir di huruf/koma/titik dua dsb. (bukan kalimat selesai)
    if t[-1].isalpha() or t[-1] in ",;:-—(":
        return False
    return True


# ----- Fact-check brief Gemini (deterministik, tanpa LLM) -----
_BRIEF_PCT_RE = re.compile(r"(\d{1,3}(?:[.,]\d+)?)\s*%")
_BRIEF_HIGH_FUNDING_RE = re.compile(
    r"(funding[^.\n]{0,60}?\b(tinggi|sangat|ekstrem|ekstrim|extreme|high|expensive|mahal|overheat)\b)"
    r"|(\b(tinggi|sangat|ekstrem|ekstrim|extreme|high|expensive|mahal)\b[^.\n]{0,30}?funding)",
    re.IGNORECASE,
)


_BRIEF_COUNT_RE = re.compile(r"(\d{1,4})\s*(?:simbol|koin|symbols?|coins?)\b", re.IGNORECASE)
_BRIEF_VOL_RE = re.compile(r"volume\s+(tinggi|tipis|menurun|normal)\b", re.IGNORECASE)
_BRIEF_VOL_LABEL = {"tinggi": "TINGGI", "tipis": "TIPIS", "menurun": "MENURUN", "normal": "NORMAL"}


def brief_fact_violation(
    text: str | None,
    mag: str,
    allowed_pcts: set[float],
    *,
    counts: set[int] | None = None,
    vol_label: str | None = None,
) -> str | None:
    """Return alasan penolakan, atau None kalau brief konsisten dengan data.
    - Setiap persentase di teks harus turunan dari breadth yang dikirim (±1 pp).
    - Setiap jumlah koin/simbol di teks harus sama dengan total/long/short yang dikirim (counts).
    - Kata 'volume <label>' harus sama dengan label volume sekarang (vol_label).
    - Magnitude FLAT → funding tidak boleh disebut tinggi/ekstrem/mahal."""
    t = text or ""
    for m in _BRIEF_PCT_RE.finditer(t):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            return f"pct_unparsed:{m.group(1)}"
        if not any(abs(v - a) <= 1.0 for a in allowed_pcts):
            return f"pct_not_in_data:{m.group(1)}"
    if counts is not None:
        for m in _BRIEF_COUNT_RE.finditer(t):
            n = int(m.group(1))
            if n not in counts:
                return f"count_not_in_data:{n}"
    if vol_label:
        for m in _BRIEF_VOL_RE.finditer(t):
            word = _BRIEF_VOL_LABEL.get(m.group(1).lower(), "")
            if word and word != str(vol_label).upper():
                return f"vol_mismatch:{m.group(1).lower()}"
    if mag == "FLAT" and _BRIEF_HIGH_FUNDING_RE.search(t):
        return "flat_called_high"
    return None



BRIEF_MAX_AGE_SEC = 3 * 3600.0  # di atas ini brief ditandai basi (tetap tampil)
BRIEF_STALE_HIDE_SEC = 6 * 3600.0  # di atas ini teks AI tidak lagi ditampilkan; ringkasan data menggantikan


def brief_plain(text: str | None) -> str:
    """Buang markup Markdown (*, _, `). Telegram tampil tanpa parse_mode → bintang mentah."""
    return re.sub(r"[*_`]", "", text or "").strip()


def brief_check(
    text: str | None,
    ok_age_sec: float | None,
    mag: str,
    pos: int,
    neg: int,
    total: int,
    *,
    vol_label: str | None = None,
    extra_pcts: list[float] | None = None,
    extra_counts: set[int] | None = None,
) -> tuple[str | None, str]:
    """(teks, alasan). teks None → alasan menjelaskan kenapa brief disembunyikan.
    extra_pcts: persen lain yang berasal dari data snapshot (volume, OI) dan boleh disebut brief."""
    t = brief_plain(text)
    if not t or ok_age_sec is None:
        return None, "belum pernah jadi"
    if ok_age_sec < 0:
        return None, "jam sistem salah"
    if not is_clean_market_brief(t):
        return None, "format tidak lolos cek"
    allowed = {pos / total * 100.0, neg / total * 100.0} if total > 0 else set()
    allowed.update(float(p) for p in (extra_pcts or []) if p is not None)
    # extra_counts: angka Ramai yang tampil di kartu Snapshot (long/short ramai) — boleh disebut brief.
    counts = {pos, neg, total} | set(extra_counts or ())
    bad = brief_fact_violation(t, mag, allowed, counts=counts, vol_label=vol_label)
    if bad is not None:
        kind, _, detail = bad.partition(":")
        return None, "angka tidak cocok data"
    return t, ""


def brief_age_note(ok_age_sec: float) -> str:
    """Catatan umur brief AI: selalu tampil, ditandai bila sudah basi."""
    if ok_age_sec < 3600.0:
        return f"{max(1, int(ok_age_sec // 60))} menit lalu"
    h = ok_age_sec / 3600.0
    return f"{h:.1f} jam lalu ⚠️" if ok_age_sec > BRIEF_MAX_AGE_SEC else f"{h:.1f} jam lalu"


_MAG_TEXT: dict[str, str] = {"FLAT": "datar", "TINGGI": "tinggi", "EKSTRIM": "ekstrem"}


def data_brief_text(*, ramai_long: int, ramai_short: int, mag: str) -> str:
    """Ringkasan satu kalimat dari angka yang sudah tampil di kartu. Tanpa angka baru."""
    mag_txt = _MAG_TEXT.get(mag, "belum jelas")
    if ramai_long == 0 and ramai_short == 0:
        return f"Tidak ada koin ramai, magnitude {mag_txt}."
    if ramai_long > ramai_short:
        lead = f"Ramai condong long ({ramai_long} vs {ramai_short})"
    elif ramai_short > ramai_long:
        lead = f"Ramai condong short ({ramai_short} vs {ramai_long})"
    else:
        lead = f"Ramai seimbang ({ramai_long} vs {ramai_short})"
    return f"{lead}, magnitude {mag_txt}."


def brief_display_text(
    text: str | None,
    ok_age_sec: float | None,
    mag: str,
    pos: int,
    neg: int,
    total: int,
    *,
    vol_label: str | None = None,
) -> str | None:
    """Brief yang aman ditampilkan SAAT INI, atau None (section disembunyikan)."""
    return brief_check(text, ok_age_sec, mag, pos, neg, total, vol_label=vol_label)[0]


def _llm_cache_key(function_name: str, prompt: str) -> str:
    h = hashlib.sha256(f"{function_name}:{prompt}".encode()).hexdigest()
    return f"{function_name}:{h[:32]}"


_GEMINI_SHARED: "GeminiClient | None" = None


def get_gemini_client(memory: "MemoryEngine | None" = None) -> "GeminiClient":
    """Satu instance per proses: pause, model terpilih, dan budget rate dibagi
    semua task (market brief, macro, sector tag). Sebelumnya tiap pemanggil
    membuat instance sendiri → pause hilang dan budget 14/menit tidak berlaku."""
    global _GEMINI_SHARED
    if _GEMINI_SHARED is None:
        _GEMINI_SHARED = GeminiClient(memory)
    elif memory is not None and _GEMINI_SHARED.memory is None:
        _GEMINI_SHARED.memory = memory
        _GEMINI_SHARED._load_blocked()
    return _GEMINI_SHARED


@dataclass
class GeminiQuotaInfo:
    kind: str                 # "zero" | "daily" | "minute" | "unknown"
    retry_sec: float | None   # dari RetryInfo.retryDelay bila ada
    message: str              # pesan error dari server (dipotong), untuk log


def parse_gemini_error(text: str) -> GeminiQuotaInfo:
    """Klasifikasi body error 429 Gemini.

    - zero:   quotaValue "0" atau pesan 'limit: 0' → model tidak tersedia untuk
              key/tier ini. Pause tidak membantu; pindah model.
    - daily:  quotaId berisi PerDay → kuota habis sampai reset. Pindah model.
    - minute: quotaId PerMinute / lainnya → rate limit sesaat. Tunggu retryDelay.
    - unknown: body tidak bisa dibaca → perlakuan konservatif (pause default).
    """
    raw = (text or "").strip()
    msg = raw[:200]
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        return GeminiQuotaInfo("unknown", None, msg)
    if isinstance(data, list) and data:
        data = data[0]
    err = (data or {}).get("error") or {}
    msg = str(err.get("message") or msg)[:200]
    kind = "unknown"
    retry: float | None = None
    for d in err.get("details") or []:
        if not isinstance(d, dict):
            continue
        t = str(d.get("@type") or "")
        if t.endswith("RetryInfo"):
            rd = str(d.get("retryDelay") or "").strip()
            try:
                if rd.endswith("s"):
                    retry = float(rd[:-1])
            except ValueError:
                retry = None
        if t.endswith("QuotaFailure"):
            for v in d.get("violations") or []:
                if not isinstance(v, dict):
                    continue
                qid = str(v.get("quotaId") or "")
                qval = str(v.get("quotaValue") or "").strip()
                if qval == "0":
                    kind = "zero"
                elif kind != "zero" and "PerDay" in qid:
                    kind = "daily"
                elif kind == "unknown" and qid:
                    kind = "minute"
    if kind == "unknown" and "limit: 0" in msg.lower():
        kind = "zero"
    if kind == "unknown" and msg:
        kind = "minute"
    return GeminiQuotaInfo(kind, retry, msg)


def _read_http_error_body(e: "urllib.error.HTTPError") -> str:
    try:
        return e.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


class GeminiClient:
    def _persist_pause(self, pause_sec: float) -> None:
        """Simpan batas pause (epoch) ke DB supaya tidak spam API setelah restart."""
        if self._memory is None:
            return
        try:
            self._memory.set_runtime("gemini_skip_until_epoch", str(time.time() + pause_sec))
        except Exception:  # noqa: BLE001 — pause tetap berlaku di memori walau DB gagal
            pass

    def _restore_pause(self) -> None:
        if self._memory is None:
            return
        try:
            until_epoch = float(self._memory.get_runtime("gemini_skip_until_epoch") or 0.0)
        except (TypeError, ValueError):
            return
        remaining = until_epoch - time.time()
        if remaining > 0:
            self._skip_until = time.monotonic() + remaining

    """Thin Gemini REST client — fail-soft, cached."""

    def __init__(self, memory: "MemoryEngine | None" = None):
        self._memory = memory
        self.api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.memory = memory
        self._calls_this_minute = 0
        self._minute_start = time.monotonic()
        self._consecutive_failures = 0
        self._skip_until = 0.0
        self._model_name: str | None = None
        self._model_checked_at = 0.0
        self._sdk_client: Any | None = None
        self._sdk_import_failed = False
        self._blocked_models: dict[str, float] = {}  # model → epoch until
        self._capacity_until: dict[str, float] = {}  # model → monotonic until (503, in-memory)
        self._load_blocked()

        self._restore_pause()
    def available(self) -> bool:
        return bool(self.api_key)

    # ---- blokir model per kuota (persisted lintas restart) ----
    def _load_blocked(self) -> None:
        if self.memory is None:
            return
        try:
            raw = self.memory.get_runtime("gemini_blocked_models") or "{}"
            data = json.loads(raw)
        except Exception:
            return
        now_e = time.time()
        if isinstance(data, dict):
            self._blocked_models = {
                str(k): float(v) for k, v in data.items()
                if isinstance(v, (int, float)) and float(v) > now_e
            }

    def _persist_blocked(self) -> None:
        if self.memory is None:
            return
        try:
            self.memory.set_runtime(
                "gemini_blocked_models", json.dumps(self._blocked_models),
            )
        except Exception:
            pass

    def _block_model(self, model: str, sec: float) -> None:
        self._blocked_models[model] = time.time() + sec
        self._persist_blocked()
        logger.warning("▸ gemini model blocked · %s · %.0fh", model, sec / 3600)

    def _model_blocked(self, model: str) -> bool:
        until = self._blocked_models.get(model)
        if until is None:
            return False
        if time.time() >= until:
            self._blocked_models.pop(model, None)
            return False
        return True

    def _blocked_set(self) -> set[str]:
        return {m for m in list(self._blocked_models) if self._model_blocked(m)}

    def _capacity_blocked(self, model: str) -> bool:
        until = self._capacity_until.get(model)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._capacity_until.pop(model, None)
            return False
        return True

    def _next_capacity_model(self, tried: set[str]) -> str | None:
        """Kandidat cadangan berikutnya (urutan GEMINI_MODEL_CANDIDATES) yang belum dicoba
        dan tidak sedang diblokir kuota maupun kapasitas. None bila semua sudah habis."""
        for m in GEMINI_MODEL_CANDIDATES:
            if m in tried or self._model_blocked(m) or self._capacity_blocked(m):
                continue
            return m
        return None

    async def _rotate_on_quota(
        self, *, function_name: str, model: str, tried: set[str],
        info: GeminiQuotaInfo,
    ) -> str | None:
        """Blokir model yang kena kuota-0/harian, lalu pilih kandidat berikutnya."""
        self._block_model(model, GEMINI_MODEL_BLOCK_SEC)
        nxt = await self._discover_model(
            force=True, exclude=tried | self._blocked_set(),
        )
        if nxt in tried or self._model_blocked(nxt):
            return None
        logger.info(
            "▸ gemini model rotate · %s → %s · %s · %s",
            model, nxt, function_name, info.kind,
        )
        return nxt

    def is_paused(self) -> bool:
        """True selama cooldown internal (503/429/timeout beruntun) aktif."""
        return time.monotonic() < self._skip_until

    def pause_remaining(self) -> float:
        return max(0.0, self._skip_until - time.monotonic())

    def _gate_error(self) -> str:
        """Error gerbang: 'gemini paused' (cooldown) vs 'rate limited' (kuota/menit)."""
        return "gemini paused" if self.is_paused() else "rate limited"

    def _note_capacity_error(self, err: Exception | str | None, *, code: int | None = None) -> float:
        """503 / high-demand / UNAVAILABLE → pause panjang. Return pause sec applied."""
        msg = str(err or "").lower()
        name = type(err).__name__.lower() if isinstance(err, Exception) else ""
        is_cap = (
            code in (503, 429, 500)
            or "503" in msg
            or "429" in msg
            or "unavailable" in msg
            or "high demand" in msg
            or "resource exhausted" in msg
            or "ratelimit" in name
            or "toomany" in name
        )
        if is_cap:
            # 503 high demand: 15 menit; 429: 2 menit
            pause = GEMINI_PAUSE_HIGH_DEMAND_SEC if (code == 503 or "503" in msg or "high demand" in msg) else GEMINI_PAUSE_RATE_LIMIT_SEC
            new_until = time.monotonic() + pause
            if new_until <= self._skip_until:
                return pause  # already paused longer — no re-log
            self._skip_until = new_until
            self._persist_pause(pause)
            self._consecutive_failures += 1
            return pause
        return 0.0

    def _get_interactions_client(self) -> Any | None:
        """Lazily load the official google-genai SDK when installed."""
        if self._sdk_import_failed:
            return None
        if self._sdk_client is not None:
            return self._sdk_client
        try:
            from google import genai
            self._sdk_client = genai.Client(api_key=self.api_key)
        except (ImportError, ModuleNotFoundError):
            self._sdk_import_failed = True
            return None
        except Exception as e:
            self._sdk_import_failed = True
            logger.warning(
                "▸ gemini interactions client unavailable · %s",
                type(e).__name__,
            )
            return None
        return self._sdk_client

    @staticmethod
    def _interaction_text(interaction: Any) -> str:
        """Extract final text across google-genai SDK response shapes."""
        # Top-level first (some SDK shapes put text here)
        for attr in ("text", "output_text", "output", "content"):
            v = (
                interaction.get(attr) if isinstance(interaction, dict)
                else getattr(interaction, attr, None)
            )
            if isinstance(v, str) and v.strip():
                return v.strip()
            nested = getattr(v, "text", None) if v is not None else None
            if isinstance(nested, str) and nested.strip():
                return nested.strip()

        steps = (
            interaction.get("steps")
            if isinstance(interaction, dict)
            else getattr(interaction, "steps", None)
        ) or []
        for step in reversed(steps):
            values = []
            if isinstance(step, dict):
                values.extend([
                    step.get("text"),
                    step.get("output_text"),
                    step.get("content"),
                    step.get("output"),
                ])
            else:
                values.extend([
                    getattr(step, "text", None),
                    getattr(step, "output_text", None),
                    getattr(step, "content", None),
                    getattr(step, "output", None),
                ])
            for value in values:
                if isinstance(value, str) and value.strip():
                    return value.strip()
                nested = getattr(value, "text", None)
                if isinstance(nested, str) and nested.strip():
                    return nested.strip()
                # list of parts
                if isinstance(value, list):
                    for part in value:
                        pt = (
                            part.get("text") if isinstance(part, dict)
                            else getattr(part, "text", None)
                        )
                        if isinstance(pt, str) and pt.strip():
                            return pt.strip()
        return ""

    async def _generate_interactions(
        self,
        function_name: str,
        prompt: str,
        *,
        temperature: float,
        max_tokens: int,
        use_search: bool = False,
        thinking_level: str = "low",
    ) -> LLMResult | None:
        """Use google-genai Interactions API; None means use REST fallback.

        use_search/thinking_level default hemat quota (no browsing, low
        reasoning) — cocok untuk task klasifikasi singkat seperti
        sector_tag. Set use_search=True hanya untuk task yang memang
        butuh konteks live (mis. narrative/news detection nanti)."""
        client = self._get_interactions_client()
        if client is None:
            return None
        t0 = time.monotonic()
        try:
            def _create():
                kwargs: dict = {
                    "model": GEMINI_INTERACTIONS_MODEL,
                    "input": prompt,
                    "generation_config": _gemini_interactions_generation_config(
                        max_tokens, thinking_level,
                    ),
                }
                if use_search:
                    kwargs["tools"] = [{"type": "google_search"}]
                return client.interactions.create(**kwargs)

            interaction = await asyncio.to_thread(_create)
            text = self._interaction_text(interaction)
            ms = (time.monotonic() - t0) * 1000
            if not text:
                return LLMResult(
                    "", function_name, ms,
                    success=False, error="empty interactions response",
                )
            return LLMResult(text, function_name, ms, success=True)
        except Exception as e:
            ms = (time.monotonic() - t0) * 1000
            err_name = type(e).__name__
            pause = self._note_capacity_error(e)
            if pause >= 900:
                logger.info(
                    "▸ gemini capacity · %s · pause %.0fm (high demand)",
                    function_name, pause / 60,
                )
            else:
                logger.debug(
                    "▸ gemini interactions fail-soft · %s · %s",
                    function_name, err_name,
                )
            if pause <= 0:
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3:
                    self._skip_until = max(
                        self._skip_until, time.monotonic() + 120.0,
                    )
            return LLMResult(
                "", function_name, ms,
                success=False, error=err_name,
            )

    async def _discover_model(
        self,
        *,
        force: bool = False,
        exclude: set[str] | None = None,
    ) -> str:
        """Pick a generateContent model available to this API key."""
        now = time.monotonic()
        excluded = exclude or set()
        if (
            not force
            and self._model_name
            and now - self._model_checked_at < GEMINI_MODEL_DISCOVERY_TTL_SEC
        ):
            return self._model_name

        selected: str | None = None
        try:
            raw = await http_get_json(
                f"{GEMINI_BASE}/models?key={self.api_key}",
                timeout=15.0,
            )
            available: set[str] = set()
            for item in raw.get("models") or []:
                name = str(item.get("name") or "").removeprefix("models/")
                methods = {
                    str(method) for method in (
                        item.get("supportedGenerationMethods") or []
                    )
                }
                if name and "generateContent" in methods:
                    available.add(name)

            blocked = self._blocked_set()
            for candidate in GEMINI_MODEL_CANDIDATES:
                if (
                    candidate in available
                    and candidate not in excluded
                    and candidate not in blocked
                ):
                    selected = candidate
                    break

            if selected is None:
                generic = sorted(
                    name for name in available
                    if "flash" in name.lower()
                    and "image" not in name.lower()
                    and name not in excluded
                    and name not in blocked
                )
                selected = generic[0] if generic else None
            # Cross-run cache: last model that worked for this key
            if selected is None and self.memory is not None:
                cached_model = (self.memory.get_runtime("gemini_last_good_model") or "").strip()
                if (
                    cached_model and cached_model in available
                    and cached_model not in excluded
                    and cached_model not in blocked
                ):
                    selected = cached_model
                    logger.info("▸ gemini model · from runtime cache · %s", selected)
        except Exception as e:
            logger.warning("▸ gemini model discovery failed · %s", type(e).__name__)

        self._model_name = selected or GEMINI_MODEL
        self._model_checked_at = now
        if selected and self.memory is not None:
            try:
                self.memory.set_runtime("gemini_last_good_model", selected)
            except Exception:
                pass
        prev = getattr(self, "_model_logged", None)
        if prev != self._model_name:
            logger.info("▸ gemini model selected · %s", self._model_name)
            self._model_logged = self._model_name
        return self._model_name

    def _rate_ok(self) -> bool:
        now = time.monotonic()
        if now - self._minute_start >= 60:
            self._minute_start = now
            self._calls_this_minute = 0
        if now < self._skip_until:
            return False
        return self._calls_this_minute < 14  # margin di bawah 15

    def _cache_get(self, key: str) -> str | None:
        if not self.memory or not self.memory._conn:
            return None
        row = self.memory._conn.execute(
            "SELECT response, expires_at FROM llm_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if not row:
            return None
        try:
            exp = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if now_utc() > exp:
                return None
        except ValueError:
            return None
        return row["response"]

    def _cache_put(self, key: str, function_name: str, response: str, ttl_h: float = 4.0) -> None:
        if not self.memory or not self.memory._conn:
            return
        exp = (now_utc() + timedelta(hours=ttl_h)).isoformat()
        self.memory._conn.execute(
            "INSERT OR REPLACE INTO llm_cache "
            "(cache_key, response, function_name, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, response, function_name, now_utc().isoformat(), exp),
        )
        self.memory._conn.commit()

    async def generate(
        self,
        function_name: str,
        prompt: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 512,
        use_cache: bool = True,
        cache_ttl_h: float = 4.0,
        use_search: bool = False,
        thinking_level: str = "low",
        timeout_sec: float = 30.0,
        images: list[tuple[str, bytes]] | None = None,
        contents: list | None = None,
        tool_decls: list | None = None,
    ) -> LLMResult:
        if not self.available():
            return LLMResult("", function_name, 0, success=False, error="no api key")
        if images or use_search or contents is not None or tool_decls:
            use_cache = False  # gambar atau hasil pencarian web tidak boleh dicache lintas pesan

        key = _llm_cache_key(function_name, prompt)
        if use_cache:
            cached = self._cache_get(key)
            if cached is not None:
                return LLMResult(cached, function_name, 0, cached=True)

        if not self._rate_ok():
            return LLMResult("", function_name, 0, success=False, error=self._gate_error())

        # Count every outbound model request before it is made, including SDK calls.
        self._calls_this_minute += 1
        sdk_result = None
        # Gambar hanya lewat REST (SDK interactions tidak membawa bagian gambar di sini).
        if GEMINI_USE_INTERACTIONS and not images and contents is None and not tool_decls:
            sdk_result = await self._generate_interactions(
                function_name,
                prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                use_search=use_search,
                thinking_level=thinking_level,
            )
        if sdk_result is not None:
            if sdk_result.success and sdk_result.text:
                if use_cache:
                    self._cache_put(
                        key, function_name, sdk_result.text, ttl_h=cache_ttl_h,
                    )
                self._consecutive_failures = 0
                return sdk_result
            # REST uses the same key and will hit the same quota after SDK 429.
            if sdk_result.error and "RateLimit" in (sdk_result.error or ""):
                self._skip_until = max(
                    self._skip_until, time.monotonic() + 120.0,
                )
                return sdk_result
            # Empty interactions → REST fallback HANYA untuk task yang butuh teks andal
            # (market_brief). Task lain tetap skip untuk hemat quota.
            err_s = (sdk_result.error or "") if sdk_result else ""
            allow_rest = function_name in ("market_brief", "signal_reasoning")  # task user-triggered, dicache 24 jam
            if (
                not allow_rest
                and (
                    not err_s
                    or "empty" in err_s.lower()
                    or "interactions failed" in err_s.lower()
                )
            ):
                return sdk_result if sdk_result is not None else LLMResult(
                    "", function_name, 0, success=False, error="empty interactions",
                )
            if allow_rest and ("empty" in err_s.lower() or not err_s):
                logger.info("▸ gemini REST fallback · %s · empty interactions", function_name)
            else:
                logger.debug("▸ gemini REST fallback · %s", err_s)

        body = _gemini_rest_body(prompt, images, max_tokens, thinking_level, use_search,
                                 contents=contents, tool_decls=tool_decls)
        t0 = time.monotonic()
        try:
            model = await self._discover_model()
            if self._capacity_blocked(model):
                # model utama sedang 503 → mulai dari cadangan yang sehat (bila ada)
                model = self._next_capacity_model(set()) or model
            raw = None
            tried: set[str] = set()
            for attempt in range(len(GEMINI_MODEL_CANDIDATES) + 2):
                url = (
                    f"{GEMINI_BASE}/models/{model}:generateContent"
                    f"?key={self.api_key}"
                )
                if attempt > 0:
                    # percobaan ulang = request baru: tetap di bawah gate kuota
                    if not self._rate_ok():
                        return LLMResult(
                            "", function_name, (time.monotonic() - t0) * 1000,
                            success=False, error=self._gate_error(),
                        )
                    self._calls_this_minute += 1
                tried.add(model)
                try:
                    raw = await http_post_json(url, body, timeout=timeout_sec)
                    break
                except urllib.error.HTTPError as e:
                    code = int(getattr(e, "code", 0) or 0)
                    if code == 404:
                        old_model = model
                        model = await self._discover_model(
                            force=True, exclude=tried | self._blocked_set(),
                        )
                        if model in tried:
                            raise
                        logger.warning(
                            "▸ gemini model fallback · %s → %s", old_model, model,
                        )
                        continue
                    if code == 503:
                        # Kapasitas penuh di model ini → coba cadangan berikutnya, tanpa jeda.
                        self._capacity_until[model] = time.monotonic() + GEMINI_CAPACITY_MODEL_BLOCK_SEC
                        nxt = self._next_capacity_model(tried)
                        if nxt is not None:
                            logger.info(
                                "▸ gemini 503 · %s · %s → %s (cadangan)",
                                function_name, model, nxt,
                            )
                            model = nxt
                            continue
                        raise  # semua cadangan sudah dicoba → pause kapasitas (jadwal refresh berlaku)
                    if code == 429:
                        info = parse_gemini_error(_read_http_error_body(e))
                        ms429 = (time.monotonic() - t0) * 1000
                        if info.kind in ("zero", "daily"):
                            nxt = await self._rotate_on_quota(
                                function_name=function_name, model=model,
                                tried=tried, info=info,
                            )
                            if nxt is not None:
                                model = nxt
                                continue
                            # Semua kandidat habis kuota → pause sampai blokir terdekat selesai
                            self._skip_until = max(
                                self._skip_until,
                                time.monotonic() + GEMINI_PAUSE_RATE_LIMIT_SEC,
                            )
                            logger.warning(
                                "▸ gemini 429 · %s · semua model kuota habis · %s",
                                function_name, info.message,
                            )
                            return LLMResult(
                                "", function_name, ms429,
                                success=False, error="HTTP 429",
                            )
                        # rate limit sesaat: tunggu retryDelay, jangan ganti model
                        pause = max(
                            GEMINI_PAUSE_MIN_SEC,
                            info.retry_sec or GEMINI_PAUSE_RATE_LIMIT_SEC,
                        )
                        self._skip_until = max(
                            self._skip_until, time.monotonic() + pause,
                        )
                        logger.info(
                            "▸ gemini 429 · %s · %s · pause %.0fs · %s",
                            function_name, info.kind, pause, info.message,
                        )
                        return LLMResult(
                            "", function_name, ms429,
                            success=False, error="HTTP 429",
                        )
                    raise
            assert raw is not None
            ms = (time.monotonic() - t0) * 1000
            if self.memory is not None:
                try:
                    self.memory.set_runtime("gemini_last_good_model", model)
                except Exception:
                    pass
            if _gemini_truncated(raw):
                return LLMResult(
                    "", function_name, ms,
                    success=False, error="truncated: max tokens",
                )
            calls, model_parts = _gemini_parse_calls(raw)
            if calls:
                self._consecutive_failures = 0
                return LLMResult("", function_name, ms, success=True,
                                 function_calls=calls, model_parts=model_parts)
            text = ""
            for cand in raw.get("candidates") or []:
                text += _gemini_part_text((cand.get("content") or {}).get("parts"))
            if not text:
                return LLMResult(
                    "", function_name, ms,
                    success=False, error="empty response",
                )
            if use_cache:
                self._cache_put(key, function_name, text, ttl_h=cache_ttl_h)
            self._consecutive_failures = 0
            if self.memory is not None:
                await self.memory.enqueue_write("llm_call_log", {
                    "function_name": function_name,
                    "latency_ms": ms,
                    "success": 1,
                    "error_type": None,
                    "recorded_at": now_utc().isoformat(),
                })
            return LLMResult(text.strip(), function_name, ms, success=True)
        except urllib.error.HTTPError as e:
            ms = (time.monotonic() - t0) * 1000
            code = int(getattr(e, "code", 0) or 0)
            pause = self._note_capacity_error(e, code=code)
            if pause >= 900:
                logger.info(
                    "▸ gemini HTTP %d · %s · capacity pause %.0fm",
                    code, function_name, pause / 60,
                )
            elif code in (500, 502, 503, 504):
                logger.info(
                    "▸ gemini HTTP %d · %s · pause %.0fs",
                    code, function_name, max(pause, 60),
                )
                if pause <= 0:
                    self._skip_until = max(
                        self._skip_until, time.monotonic() + 120.0,
                    )
            else:
                logger.warning(
                    "▸ gemini HTTP %d · %s", code, function_name,
                )
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3:
                    self._skip_until = max(
                        self._skip_until, time.monotonic() + GEMINI_PAUSE_CONSECUTIVE_SEC,
                    )
            return LLMResult(
                "", function_name, ms,
                success=False, error=f"HTTP {code}",
            )
        except Exception as e:
            ms = (time.monotonic() - t0) * 1000
            pause = self._note_capacity_error(e)
            if pause <= 0:
                self._consecutive_failures += 1
                if self._consecutive_failures >= 3:
                    self._skip_until = max(
                        self._skip_until, time.monotonic() + 120.0,
                    )
            logger.debug(
                "▸ gemini fail-soft · %s · %s", function_name, type(e).__name__,
            )
            return LLMResult(
                "", function_name, ms,
                success=False, error=str(e)[:80] or type(e).__name__,
            )

    async def sector_tag(
        self, symbol: str, hint_universe: list[str] | None = None,
    ) -> str | None:
        """Tag sector kasar untuk universe (cache 24h).

        Response yang tidak cocok dengan whitelist DIBUANG dari cache
        supaya symbol bisa dicoba ulang di cycle berikutnya — bukan
        'teracuni 24 jam' oleh jawaban seperti 'The' atau 'Layer'."""
        prompt = _sector_prompt(symbol, hint_universe)
        r = await self.generate(
            "sector_tag", prompt, max_tokens=8, cache_ttl_h=24.0,
        )
        if not r.success or not r.text:
            return None
        tag = _parse_sector_tag(r.text)
        if tag is None:
            # Invalid response: drop cache entry so next call retries
            # instead of serving the same garbage for 24h.
            if self.memory and self.memory._conn:
                key = _llm_cache_key("sector_tag", prompt)
                self.memory._conn.execute(
                    "DELETE FROM llm_cache WHERE cache_key = ?", (key,),
                )
                self.memory._conn.commit()
            return None
        return tag


    async def _generate_rest_only(
        self,
        function_name: str,
        prompt: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 512,
        cache_ttl_h: float = 4.0,
        thinking_level: str = "low",
    ) -> LLMResult:
        """generateContent REST only — no interactions SDK (hemat quota)."""
        if not self.available():
            return LLMResult("", function_name, 0, success=False, error="no api key")
        if time.monotonic() < self._skip_until:
            return LLMResult("", function_name, 0, success=False, error=self._gate_error())
        key = _llm_cache_key(function_name, prompt)
        cached = self._cache_get(key)
        if cached is not None:
            return LLMResult(cached, function_name, 0, cached=True)
        if not self._rate_ok():
            return LLMResult("", function_name, 0, success=False, error=self._gate_error())
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": _gemini_rest_generation_config(
                max_tokens, thinking_level,
            ),
        }
        t0 = time.monotonic()
        try:
            model = await self._discover_model()
            url = (
                f"{GEMINI_BASE}/models/{model}:generateContent"
                f"?key={self.api_key}"
            )
            self._calls_this_minute += 1
            raw = await http_post_json(url, body, timeout=30.0)
            ms = (time.monotonic() - t0) * 1000
            text_out = ""
            for cand in (raw or {}).get("candidates") or []:
                text_out += _gemini_part_text((cand.get("content") or {}).get("parts"))
            if not text_out.strip():
                return LLMResult("", function_name, ms, success=False, error="empty")
            # Macro/calendar expects JSON array — jangan cache response jelek
            if function_name in ("macro_calendar", "macro_events") and (
                "[" not in text_out or "]" not in text_out
            ):
                return LLMResult(
                    "", function_name, ms, success=False, error="no_json_marker",
                )
            self._cache_put(key, function_name, text_out.strip(), ttl_h=cache_ttl_h)
            self._consecutive_failures = 0
            return LLMResult(text_out.strip(), function_name, ms, success=True)
        except Exception as e:
            ms = (time.monotonic() - t0) * 1000
            err = type(e).__name__
            msg = str(e)
            if "429" in msg or "RateLimit" in err or "RESOURCE_EXHAUSTED" in msg:
                self._skip_until = max(self._skip_until, time.monotonic() + 120.0)
                err = "RateLimitError"
            self._consecutive_failures += 1
            if self._consecutive_failures >= 3:
                self._skip_until = max(self._skip_until, time.monotonic() + 60.0)
            return LLMResult("", function_name, ms, success=False, error=err)


    async def refresh_macro_calendar(
        self,
        memory: "MemoryEngine | None" = None,
    ) -> list[dict]:
        """
        Isi kalender makro via Gemini (1×/hari). Fail-soft [].
        Simpan runtime macro_events_json → L6 veto otomatis.
        Rate-limit: max 1 attempt/day; jangan spam interactions API.
        """
        mem = memory if memory is not None else self.memory
        if mem is None or not self.available():
            return []
        today = now_utc().strftime("%Y-%m-%d")
        if (mem.get_runtime("macro_events_day") or "") == today:
            return parse_macro_events(mem)

        # Already rate-limited this session → skip without more 429 noise
        if time.monotonic() < self._skip_until:
            logger.info(
                "📅 macro calendar · gemini paused (rate-limit) · env override OK"
            )
            mem.set_runtime("macro_events_day", today)  # don't retry every restart today
            return parse_macro_events(mem)

        prompt = _macro_prompt(today, existing_events=builtin_macro_events())
        r = await self._generate_rest_only(
            "macro_calendar",
            prompt,
            max_tokens=400,
            temperature=0.1,
            cache_ttl_h=12.0,
        )

        if not r or not r.success or not r.text:
            err = (r.error if r else "empty") or "empty"
            # Transient network/HTTP → JANGAN kunci hari (retry di cycle/restart berikutnya)
            transient = err in (
                "HTTPError", "TimeoutError", "ClientError", "ClientConnectorError",
                "ServerTimeoutError", "aiohttp", "OSError", "empty",
            ) or "timeout" in err.lower() or "connection" in err.lower()
            if "RateLimit" in err or "rate limit" in err.lower() or "429" in err:
                self._skip_until = max(self._skip_until, time.monotonic() + 120.0)
                mem.set_runtime("macro_events_day", today)  # quota habis → stop hari ini
                logger.info(
                    "📅 macro calendar · rate-limited · builtin FOMC+NFP tetap aktif"
                )
            elif transient:
                logger.info(
                    "📅 macro calendar · gemini transient (%s) · retry later · builtin OK",
                    err,
                )
            else:
                # Response jelek / parse issue model → kunci hari, jangan spam
                mem.set_runtime("macro_events_day", today)
                logger.info(
                    "📅 macro calendar · gemini empty (%s) · builtin FOMC+NFP aktif",
                    err,
                )
            return parse_macro_events(mem)

        # Sukses → kunci hari
        mem.set_runtime("macro_events_day", today)

        raw_text = r.text.strip()
        if "```" in raw_text:
            parts = raw_text.split("```")
            raw_text = parts[1] if len(parts) > 1 else raw_text
            if raw_text.lstrip().lower().startswith("json"):
                raw_text = raw_text.lstrip()[4:]
        start_i = raw_text.find("[")
        end_i = raw_text.rfind("]")
        if start_i < 0 or end_i <= start_i:
            logger.warning("📅 macro calendar · no JSON array in response")
            return parse_macro_events(mem)
        try:
            data = json.loads(raw_text[start_i : end_i + 1])
        except json.JSONDecodeError:
            logger.warning("📅 macro calendar · JSON parse fail")
            return parse_macro_events(mem)
        if not isinstance(data, list):
            return parse_macro_events(mem)

        cleaned: list[dict] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            at = item.get("at") or item.get("time")
            if not name or not at:
                continue
            impact = str(item.get("impact") or "high").lower()
            if impact not in ("high", "medium", "low"):
                impact = "high"
            cleaned.append({"name": name, "at": str(at), "impact": impact})
        # Sanity: drop out-of-range / time-rule mismatch / hallucination
        _now = now_utc()
        _horizon = _now + timedelta(days=MACRO_HORIZON_DAYS)
        validated: list[dict] = []
        for ev in cleaned:
            try:
                dt = datetime.fromisoformat(str(ev["at"]).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
            except (ValueError, TypeError):
                continue
            if not (_now - timedelta(hours=12) <= dt <= _horizon):
                logger.warning(
                    "📅 macro calendar · drop out-of-range · %s @ %s",
                    ev.get("name"), ev.get("at"),
                )
                continue
            if not _validate_macro_time(str(ev.get("name") or ""), dt):
                logger.warning(
                    "📅 macro · time mismatch · %s @ %s (expected %s ET)",
                    ev.get("name"),
                    dt.strftime("%H:%MZ"),
                    MACRO_RELEASE_TIMES_ET.get(str(ev.get("name") or "")),
                )
                continue
            if len(str(ev.get("name") or "")) > 40:
                continue
            if len(validated) >= MACRO_MAX_EVENTS:
                break
            validated.append(ev)
        if cleaned and not validated:
            logger.warning(
                "📅 macro calendar · %d events rejected by sanity (LLM hallucination?)",
                len(cleaned),
            )
        cleaned = validated
        payload = json.dumps(cleaned, separators=(",", ":"))
        mem.set_runtime("macro_events_json", payload)
        logger.info(
            "📅 macro calendar · gemini · %d events · day=%s",
            len(cleaned), today,
        )
        return parse_macro_events(mem)



# =============================================================================
# §11  BOOTSTRAP / BACKTEST
# =============================================================================

async def hl_funding_history(
    coin: str,
    start_ms: int,
    end_ms: int | None = None,
    memory: "MemoryEngine | None" = None,
) -> list[tuple[datetime, float]]:
    """Historical funding rates. Return list (time_utc, rate)."""
    payload: dict[str, Any] = {
        "type": "fundingHistory",
        "coin": coin,
        "startTime": start_ms,
    }
    if end_ms is not None:
        payload["endTime"] = end_ms

    async def _call():
        await _hl_rate_gate()
        return await http_post_json(HL_INFO_URL, payload)

    try:
        raw = await with_retry("hyperliquid_rest", _call, memory)
    except DataUnavailable:
        return []
    out: list[tuple[datetime, float]] = []
    if not isinstance(raw, list):
        return out
    for row in raw:
        try:
            t_ms = int(row["time"])
            rate = float(row.get("fundingRate") or row.get("funding") or 0)
            out.append((datetime.fromtimestamp(t_ms / 1000.0, tz=UTC), rate))
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def run_bootstrap(days: int = 60) -> None:
    """
    Entry point --bootstrap (§XIII.3).
    Isi metric_funding + metric_atr top candidates → threshold P95/P20 real.
    """
    days = max(7, min(int(days), 90))
    db_path = os.environ.get("CRYPTONE_DB_PATH", "./data/cryptone_v45.db")
    logger.info("══════════════════════════════════════")
    logger.info("📥 BOOTSTRAP · %d days · db %s", days, db_path)
    logger.info("══════════════════════════════════════")

    memory = MemoryEngine(db_path)
    memory.start()

    try:
        candidates, anchor = await run_universe_scan(memory, pinned=None)
    except DataUnavailable as e:
        logger.error("Bootstrap abort · L0 fail: %s", e)
        memory.close()
        return

    if not candidates:
        logger.error("Bootstrap abort · no candidates")
        memory.close()
        return

    ranked = sorted(candidates, key=lambda a: a.day_ntl_vlm, reverse=True)
    targets: list[str] = []
    if anchor:
        targets.append(anchor)
    for a in ranked:
        if a.symbol not in targets:
            targets.append(a.symbol)
        if len(targets) >= 25:
            break

    end_ms = int(now_utc().timestamp() * 1000)
    start_ms = end_ms - days * 24 * 3600 * 1000
    funding_rows = 0
    atr_rows = 0

    for i, sym in enumerate(targets, 1):
        logger.info("  ├─ [%d/%d] %s", i, len(targets), sym)
        hist = await hl_funding_history(sym, start_ms, end_ms, memory)
        for ts, rate in hist:
            await memory.enqueue_write("metric_funding", {
                "symbol": sym,
                "rate": rate,
                "recorded_at": ts.isoformat(),
                "is_simulated": 0,
            })
            funding_rows += 1
        try:
            candles = await hl_candle_snapshot(sym, "1h", start_ms, end_ms, memory)
            if len(candles) >= 15:
                for j in range(14, len(candles), 6):
                    window = candles[j - 14: j + 1]
                    atr = compute_atr(window, period=14)
                    if atr and atr > 0:
                        await memory.enqueue_write("metric_atr", {
                            "symbol": sym,
                            "timeframe": "1h",
                            "value": atr,
                            "recorded_at": candles[j].bar_time.isoformat(),
                            "is_simulated": 0,
                        })
                        atr_rows += 1
        except DataUnavailable as e:
            logger.warning("  │  ⚠ candles %s skip: %s", sym, e)
        await memory.flush_writes()
        await asyncio.sleep(0.35)

    if memory._conn:
        memory._conn.execute(
            "INSERT OR REPLACE INTO bootstrap_meta "
            "(id, bootstrapped_at, bootstrap_days) VALUES (1, ?, ?)",
            (now_utc().isoformat(), days),
        )
        memory._conn.commit()

    # Report dari DB, bukan counter lokal — INSERT OR IGNORE membuat
    # counter lokal menyesatkan saat run ulang di DB yang sama.
    n_fund = n_atr = 0
    if memory._conn:
        n_fund = int(memory._conn.execute(
            "SELECT COUNT(*) FROM metric_funding"
        ).fetchone()[0])
        n_atr = int(memory._conn.execute(
            "SELECT COUNT(*) FROM metric_atr"
        ).fetchone()[0])
    logger.info(
        "📥 BOOTSTRAP DONE · symbols=%d · funding_total=%d (+%d attempted) · "
        "atr_total=%d (+%d attempted) · anchor=%s",
        len(targets), n_fund, funding_rows, n_atr, atr_rows, anchor,
    )
    memory.close()


# =============================================================================
# §11b  STRATEGY VALIDATION (P2) — metrics, costs, walk-forward, calibration
# =============================================================================
# Radar ≠ executor. Dua lapisan laporan:
#   1) Signal performance  — kualitas arah/entry/SL/TP (realized_rr DB, tanpa biaya)
#   2) Execution simulation — realized_rr − fee − slippage (asumsi fill)
# NEUTRAL tidak masuk expectancy (bukan trade terbukti). PARTIAL = PARTIAL_WEIGHT.


@dataclass
class CostAssumptions:
    """Biaya eksekusi dalam satuan R (bukan USD) — portabel lintas simbol."""
    fee_r: float = 0.04          # round-trip fee ≈ 0.04R default
    slippage_r: float = 0.03     # slippage fill ≈ 0.03R


@dataclass
class TradeRecord:
    signal_id: str
    symbol: str
    direction: str
    horizon: str
    tier: str
    setup_type: str
    outcome: str
    realized_rr: float
    confidence: float
    created_at: datetime | None
    resolved_at: datetime | None
    is_simulated: bool


@dataclass
class StrategyMetrics:
    n_trades: int                # PROFIT+LOSS+PARTIAL (NEUTRAL excluded)
    n_neutral: int
    wins: int
    losses: int
    partials: int
    win_rate: float              # (W + PARTIAL_WEIGHT*P) / n_trades
    expectancy_r: float          # mean realized R (signal layer)
    expectancy_exec_r: float     # mean R after costs
    profit_factor: float          # gross_profit / |gross_loss|; inf if no loss
    max_drawdown_r: float        # peak-to-trough on cumulative R (signal)
    max_drawdown_exec_r: float
    avg_rr: float
    sum_r: float
    sum_exec_r: float


@dataclass
class CalibrationBucket:
    lo: float
    hi: float
    n: int
    win_rate: float
    avg_rr: float
    expectancy_r: float


@dataclass
class WalkForwardWindow:
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime


def apply_execution_costs(realized_rr: float, costs: CostAssumptions | None = None) -> float:
    c = costs or CostAssumptions()
    return float(realized_rr) - float(c.fee_r) - float(c.slippage_r)


def equity_curve(rr_series: list[float]) -> list[float]:
    """Cumulative R starting at 0."""
    eq: list[float] = []
    s = 0.0
    for r in rr_series:
        s += float(r)
        eq.append(s)
    return eq


def max_drawdown_r(rr_series: list[float]) -> float:
    """
    Maximum peak-to-trough decline on cumulative R (positive number).
    Empty → 0.0.
    """
    if not rr_series:
        return 0.0
    eq = equity_curve(rr_series)
    peak = eq[0]
    max_dd = 0.0
    for v in eq:
        if v > peak:
            peak = v
        dd = peak - v
        if dd > max_dd:
            max_dd = dd
    return max_dd


def profit_factor(rr_series: list[float]) -> float:
    """Gross profit / |gross loss|. No losses → +inf if any profit else 0."""
    gp = sum(r for r in rr_series if r > 0)
    gl = sum(r for r in rr_series if r < 0)
    if gl >= 0:
        return float("inf") if gp > 0 else 0.0
    return gp / abs(gl)


def compute_strategy_metrics(
    trades: list[TradeRecord],
    costs: CostAssumptions | None = None,
) -> StrategyMetrics:
    """
    Agregat performa dari TradeRecord.
    NEUTRAL dihitung terpisah; expectancy hanya dari trade terbukti.
    """
    c = costs or CostAssumptions()
    proven = [t for t in trades if t.outcome in ("PROFIT", "LOSS", "PARTIAL")]
    neutrals = sum(1 for t in trades if t.outcome == "NEUTRAL")
    if not proven:
        return StrategyMetrics(
            n_trades=0, n_neutral=neutrals, wins=0, losses=0, partials=0,
            win_rate=0.0, expectancy_r=0.0, expectancy_exec_r=0.0,
            profit_factor=0.0, max_drawdown_r=0.0, max_drawdown_exec_r=0.0,
            avg_rr=0.0, sum_r=0.0, sum_exec_r=0.0,
        )
    wins = sum(1 for t in proven if t.outcome == "PROFIT")
    losses = sum(1 for t in proven if t.outcome == "LOSS")
    partials = sum(1 for t in proven if t.outcome == "PARTIAL")
    n = len(proven)
    wr = (wins + PARTIAL_WEIGHT * partials) / n
    rr = [float(t.realized_rr) for t in proven]
    rr_exec = [apply_execution_costs(r, c) for r in rr]
    sum_r = sum(rr)
    sum_exec = sum(rr_exec)
    return StrategyMetrics(
        n_trades=n,
        n_neutral=neutrals,
        wins=wins,
        losses=losses,
        partials=partials,
        win_rate=wr,
        expectancy_r=sum_r / n,
        expectancy_exec_r=sum_exec / n,
        profit_factor=profit_factor(rr),
        max_drawdown_r=max_drawdown_r(rr),
        max_drawdown_exec_r=max_drawdown_r(rr_exec),
        avg_rr=sum_r / n,
        sum_r=sum_r,
        sum_exec_r=sum_exec,
    )


def _parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        exp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        return exp
    except (ValueError, TypeError):
        return None




def _realized_rr(
    direction: str,
    entry_low: float,
    entry_high: float,
    original_stop: float,
    exit_px: float,
    tp1: float | None = None,
    tp1_hit: bool = False,
) -> float:
    """Realized R memakai risiko awal, dengan bobot 50/50 setelah TP1."""
    entry = (float(entry_low) + float(entry_high)) / 2.0
    risk = abs(entry - float(original_stop))
    if risk <= 0:
        return 0.0
    if direction == "LONG":
        r_exit = (exit_px - entry) / risk
    else:
        r_exit = (entry - exit_px) / risk
    if tp1_hit and tp1 is not None:
        tp1_f = float(tp1)
        # guard: tp1 == entry → partial leg 0 (hindari artefak)
        r_tp1 = abs(tp1_f - entry) / risk if abs(tp1_f - entry) > 1e-12 * max(abs(entry), 1.0) else 0.0
        return 0.5 * r_tp1 + 0.5 * r_exit
    return r_exit


_NO_PRICE_WARNED: dict[str, float] = {}
_NO_PRICE_WARN_TTL = 3600.0




def load_resolved_trades(
    memory: "MemoryEngine",
    *,
    setup_type: str | None = None,
    symbol: str | None = None,
    horizon: str | None = None,
    tier: str | None = None,
    live_only: bool = True,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[TradeRecord]:
    """Baca signal_history resolved → TradeRecord (urutan resolved_at ASC)."""
    if not memory._conn:
        return []
    sql = (
        "SELECT signal_id, symbol, direction, horizon, tier, setup_type, "
        "outcome, realized_rr, confidence, created_at, resolved_at, is_simulated "
        "FROM signal_history WHERE outcome IS NOT NULL"
    )
    params: list[Any] = []
    if live_only:
        sql += " AND is_simulated = 0 AND COALESCE(is_shadow, 0) = 0"
    if setup_type:
        sql += " AND setup_type = ?"
        params.append(setup_type)
    if symbol:
        sql += " AND symbol = ?"
        params.append(symbol)
    if horizon:
        sql += " AND horizon = ?"
        params.append(horizon)
    if tier:
        sql += " AND tier = ?"
        params.append(tier)
    if since is not None:
        sql += " AND COALESCE(resolved_at, created_at) >= ?"
        params.append(since.isoformat())
    if until is not None:
        sql += " AND COALESCE(resolved_at, created_at) < ?"
        params.append(until.isoformat())
    sql += " ORDER BY COALESCE(resolved_at, created_at) ASC"
    out: list[TradeRecord] = []
    for r in memory._conn.execute(sql, params).fetchall():
        out.append(TradeRecord(
            signal_id=str(r["signal_id"]),
            symbol=str(r["symbol"]),
            direction=str(r["direction"] or ""),
            horizon=str(r["horizon"] or ""),
            tier=str(r["tier"] or ""),
            setup_type=str(r["setup_type"] or ""),
            outcome=str(r["outcome"]),
            realized_rr=float(r["realized_rr"] or 0.0),
            confidence=float(r["confidence"] or 0.0),
            created_at=_parse_ts(r["created_at"]),
            resolved_at=_parse_ts(r["resolved_at"]),
            is_simulated=bool(r["is_simulated"]),
        ))
    return out


def confidence_calibration(
    trades: list[TradeRecord],
    buckets: list[tuple[float, float]] | None = None,
) -> list[CalibrationBucket]:
    """
    Kelompokkan trade terbukti per bucket confidence; bandingkan win_rate & expectancy.
    Default: [0.5–0.6), [0.6–0.7), [0.7–0.8), [0.8–0.9), [0.9–1.01).
    """
    edges = buckets or [
        (0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 1.01),
    ]
    proven = [t for t in trades if t.outcome in ("PROFIT", "LOSS", "PARTIAL")]
    result: list[CalibrationBucket] = []
    for lo, hi in edges:
        group = [t for t in proven if lo <= t.confidence < hi]
        if not group:
            result.append(CalibrationBucket(lo, hi, 0, 0.0, 0.0, 0.0))
            continue
        m = compute_strategy_metrics(group)
        result.append(CalibrationBucket(
            lo=lo, hi=hi, n=m.n_trades,
            win_rate=m.win_rate, avg_rr=m.avg_rr, expectancy_r=m.expectancy_r,
        ))
    return result


def drop_forming_candles(
    candles: list[Candle],
    tf_seconds: int,
    now: datetime | None = None,
) -> list[Candle]:
    """
    Buang bar yang BELUM TUTUP (bar_time + durasi > now). HL candleSnapshot dan
    Binance klines menyertakan bar yang sedang terbentuk sebagai elemen terakhir.
    Keputusan berbasis close (BOS/CHoCH, bias HTF) tidak boleh memakai close yang
    belum final, karena nilainya bisa berubah sebelum bar tutup. Bar tanpa
    bar_time dibuang (fail-closed). Cek SL/TP tidak memakai fungsi ini: high/low
    intrabar memang sudah terjadi di pasar.
    """
    if not candles or tf_seconds <= 0:
        return list(candles or [])
    cutoff = now or now_utc()
    span = timedelta(seconds=tf_seconds)
    return [c for c in candles if c.bar_time is not None and c.bar_time + span <= cutoff]


def walk_forward_windows(
    start: datetime,
    end: datetime,
    *,
    train_days: int = 30,
    test_days: int = 7,
    step_days: int | None = None,
) -> list[WalkForwardWindow]:
    """
    Sliding windows: [train) lalu [test). step default = test_days (non-overlap test).
    Tidak menggeser test ke masa depan melebihi `end`.
    train_days hanya memisahkan jendela: tidak ada parameter yang di-fit, jadi
    train tidak dipakai untuk kalibrasi. Ini stabilitas out-of-sample, bukan optimasi.
    step_days < 1 ditolak (return []); tanpa guard ini loop tidak pernah maju.
    """
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    if end <= start or train_days < 1 or test_days < 1:
        return []
    step = step_days if step_days is not None else test_days
    if step < 1:
        return []
    out: list[WalkForwardWindow] = []
    cursor = start
    while True:
        train_end = cursor + timedelta(days=train_days)
        test_start = train_end
        test_end = test_start + timedelta(days=test_days)
        if test_end > end:
            break
        out.append(WalkForwardWindow(
            train_start=cursor, train_end=train_end,
            test_start=test_start, test_end=test_end,
        ))
        cursor = cursor + timedelta(days=step)
    return out


def walk_forward_metrics(
    trades: list[TradeRecord],
    windows: list[WalkForwardWindow],
    costs: CostAssumptions | None = None,
) -> list[tuple[WalkForwardWindow, StrategyMetrics]]:
    """Hitung metrics per jendela test (out-of-sample slice)."""
    out: list[tuple[WalkForwardWindow, StrategyMetrics]] = []
    for w in windows:
        slice_t = [
            t for t in trades
            if t.resolved_at is not None
            and w.test_start <= t.resolved_at < w.test_end
        ]
        out.append((w, compute_strategy_metrics(slice_t, costs)))
    return out


def build_walk_forward_report(
    memory: "MemoryEngine",
    *,
    costs: CostAssumptions | None = None,
    live_only: bool = True,
    since: datetime | None = None,
    until: datetime | None = None,
    lookback_days: int = 90,
    train_days: int = 30,
    test_days: int = 7,
) -> str:
    """
    Stabilitas out-of-sample per jendela test (non-overlap). Tidak ada parameter
    yang di-fit, jadi laporan ini mengukur KONSISTENSI performa antar periode,
    bukan validasi optimasi. Jendela tanpa trade ditampilkan sebagai n=0.
    """
    end = until or now_utc()
    start = since or (end - timedelta(days=lookback_days))
    windows = walk_forward_windows(
        start, end, train_days=train_days, test_days=test_days,
    )
    head = (
        f"Walk-forward OOS · {start:%d/%m} → {end:%d/%m} UTC · "
        f"test {test_days}d · {len(windows)} jendela"
    )
    if not windows:
        return head + "\nData tidak cukup untuk satu jendela (perlu train + test)."
    trades = load_resolved_trades(
        memory, live_only=live_only, since=start, until=end,
    )
    rows = walk_forward_metrics(trades, windows, costs)
    lines = [head]
    for w, m in rows:
        label = f"{w.test_start:%d/%m}–{w.test_end:%d/%m}"
        if m.n_trades == 0:
            lines.append(f"{label}  n=0")
            continue
        lines.append(
            f"{label}  n={m.n_trades}  WR {m.win_rate:.0%}  E {m.expectancy_r:+.2f}R"
        )
    traded = [m for _, m in rows if m.n_trades]
    if traded:
        positive = sum(1 for m in traded if m.expectancy_r > 0)
        lines.append(
            f"Jendela ber-E positif: {positive}/{len(traded)} dari jendela yang punya trade"
        )
    else:
        lines.append("Belum ada trade di jendela test.")
    return "\n".join(lines)


def simulate_bar_outcome(
    direction: str,
    entry_lo: float,
    entry_hi: float,
    stop: float,
    tp1: float,
    tp2: float,
    bar_high: float,
    bar_low: float,
    *,
    already_tp1: bool = False,
    atr: float = 0.0,
) -> tuple[str | None, str | None, float | None]:
    """
    Resolusi 1 bar OHLC — aturan SAMA dengan monitor live (konservatif):
    Priority SL > TP2 > TP1. Return (outcome, reason, exit_px) atau (None,None,None)
    jika belum resolve. Tidak mengklaim urutan intra-bar yang tidak diketahui.
    """
    entry_mid = (float(entry_lo) + float(entry_hi)) / 2.0
    atr_est = float(atr) if atr > 0 else abs(entry_mid - float(stop)) / 1.5
    tol_tp = atr_est * HIT_TOLERANCE_ATR_DEFAULT
    tol_sl = atr_est * 0.02
    direction = direction.upper()
    if direction == "LONG":
        sl_valid = stop > 0 and entry_mid > 0 and stop <= entry_mid + 1e-12
        sl_hit = sl_valid and bar_low <= (stop + tol_sl)
        tp2_hit = tp2 > 0 and bar_high >= (tp2 - tol_tp)
        tp1_hit = tp1 > 0 and bar_high >= (tp1 - tol_tp)
    else:
        sl_valid = stop > 0 and entry_mid > 0 and stop >= entry_mid - 1e-12
        sl_hit = sl_valid and bar_high >= (stop - tol_sl)
        tp2_hit = tp2 > 0 and bar_low <= (tp2 + tol_tp)
        tp1_hit = tp1 > 0 and bar_low <= (tp1 + tol_tp)
    if sl_hit:
        outcome = "PARTIAL" if already_tp1 else "LOSS"
        return outcome, "SL", float(stop)
    if tp2_hit:
        return "PROFIT", "TP2", float(tp2)
    if tp1_hit and not already_tp1:
        return "PARTIAL", "TP1", float(tp1)
    return None, None, None


def format_strategy_report(
    metrics: StrategyMetrics,
    *,
    title: str = "Strategy Report",
    costs: CostAssumptions | None = None,
    by_setup: dict[str, StrategyMetrics] | None = None,
    calibration: list[CalibrationBucket] | None = None,
) -> str:
    """Laporan teks siap log / Telegram (tanpa markdown berat)."""
    c = costs or CostAssumptions()
    pf = metrics.profit_factor
    pf_s = "∞" if pf == float("inf") else f"{pf:.2f}"
    lines = [
        f"══ {title} ══",
        f"Trades (proven)  {metrics.n_trades}   NEUTRAL {metrics.n_neutral}",
        f"W/L/P            {metrics.wins}/{metrics.losses}/{metrics.partials}",
        f"Win rate         {metrics.win_rate * 100:.1f}%  (W+{PARTIAL_WEIGHT}×P)",
        f"Expectancy       {metrics.expectancy_r:+.3f}R   "
        f"(exec {metrics.expectancy_exec_r:+.3f}R)",
        f"Profit factor    {pf_s}",
        f"Max drawdown     {metrics.max_drawdown_r:.2f}R  "
        f"(exec {metrics.max_drawdown_exec_r:.2f}R)",
        f"Sum R            {metrics.sum_r:+.2f}   "
        f"(exec {metrics.sum_exec_r:+.2f})",
        f"Costs assumed    fee={c.fee_r:.3f}R  slip={c.slippage_r:.3f}R",
    ]
    if by_setup:
        lines.append("— per setup —")
        for name, m in sorted(by_setup.items()):
            lines.append(
                f"  {name}: n={m.n_trades}  E={m.expectancy_r:+.3f}R  "
                f"WR={m.win_rate * 100:.0f}%  DD={m.max_drawdown_r:.2f}R"
            )
    if calibration:
        lines.append("— confidence calibration —")
        for b in calibration:
            if b.n == 0:
                lines.append(f"  [{b.lo:.2f},{b.hi:.2f}): n=0")
            else:
                lines.append(
                    f"  [{b.lo:.2f},{b.hi:.2f}): n={b.n}  "
                    f"WR={b.win_rate * 100:.0f}%  E={b.expectancy_r:+.3f}R"
                )
    return "\n".join(lines)


def build_strategy_report(
    memory: "MemoryEngine",
    *,
    costs: CostAssumptions | None = None,
    live_only: bool = True,
    since: datetime | None = None,
    until: datetime | None = None,
) -> str:
    """Aggregate full report dari DB: overall + per-setup + calibration."""
    c = costs or CostAssumptions()
    trades = load_resolved_trades(
        memory, live_only=live_only, since=since, until=until,
    )
    overall = compute_strategy_metrics(trades, c)
    setups = sorted({t.setup_type for t in trades if t.setup_type})
    by_setup = {
        s: compute_strategy_metrics(
            [t for t in trades if t.setup_type == s], c,
        )
        for s in setups
    }
    cal = confidence_calibration(trades)
    base = format_strategy_report(
        overall, title="Strategy Validation", costs=c,
        by_setup=by_setup or None, calibration=cal,
    )
    wf = build_walk_forward_report(
        memory, costs=c, live_only=live_only, since=since, until=until,
    )
    return base + "\n" + build_sl_sweep_report(memory) + "\n" + wf


def _env_ok(key: str) -> bool:
    v = os.environ.get(key, "").strip()
    return bool(v)


FRED_BASE = "https://api.stlouisfed.org/fred"


async def probe_fred() -> tuple[bool, str]:
    """Hit FRED series DGS10 (US10Y) — zero cost, validate key."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        return False, "no key"
    url = (
        f"{FRED_BASE}/series/observations"
        f"?series_id=DGS10&api_key={key}&file_type=json&sort_order=desc&limit=1"
    )
    try:
        raw = await http_get_json(url, timeout=12.0)
        obs = (raw.get("observations") or [])
        if not obs:
            return False, "empty observations"
        v = obs[0].get("value", ".")
        if v in (".", "", None):
            return True, "key ok (stale point)"
        return True, f"US10Y={v}"
    except Exception as e:
        return False, type(e).__name__


# FRED series cache: series_id → (monotonic_ts, value). TTL 1h.
_FRED_SERIES_CACHE: dict[str, tuple[float, float]] = {}
_FRED_SERIES_TTL = 3600.0


async def fred_latest(series_id: str) -> float | None:
    """Ambil observasi terakhir numeric. Fail-soft → None. TTL cache 1h per series."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        return None
    now_m = time.monotonic()
    cached = _FRED_SERIES_CACHE.get(series_id)
    if cached is not None and (now_m - cached[0]) < _FRED_SERIES_TTL:
        return cached[1]
    url = (
        f"{FRED_BASE}/series/observations"
        f"?series_id={series_id}&api_key={key}&file_type=json"
        f"&sort_order=desc&limit=5"
    )
    try:
        raw = await http_get_json(url, timeout=12.0)
        for obs in raw.get("observations") or []:
            v = obs.get("value")
            if v not in (".", "", None):
                val = float(v)
                _FRED_SERIES_CACHE[series_id] = (now_m, val)
                return val
    except Exception:
        if cached is not None:
            return cached[1]
        return None
    return None


# Fear & Greed — alternative.me (free, no key). TTL cache 15m.
_FNG_CACHE: dict[str, Any] = {"ts": 0.0, "value": None}
_FNG_TTL_SEC = 900.0
FNG_URL = "https://api.alternative.me/fng/?limit=1"



# §V.3 #8 — thin RSS headline volume (BS#7 + L5 news bias input)
# Primary L5 news (CryptoPanic API paid since Apr 2026 → RSS-only)
RSS_FEEDS = (
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://www.theblock.co/rss.xml",
    "https://decrypt.co/feed",
    "https://bitcoinmagazine.com/.rss/full/",
    "https://thedefiant.io/feed",
    "https://blockworks.co/feed",
    "https://news.google.com/rss/search?q=cryptocurrency+OR+bitcoin+OR+ethereum+when:1d&hl=en-US&gl=US&ceid=US:en",
)
_RSS_LAST_POLL = 0.0
_RSS_LAST_COUNT = 0
_RSS_CACHE_BIAS: str | None = None

# Kata arah jelas (bukan etf/sec/approval — itu konteks di _AMBIGUOUS_DIRECTION)
_RSS_BULL_PATTERN = re.compile(
    r"\b("
    r"surge[sd]?|rally|rallies|rallied|soar(?:s|ed)?|jump(?:s|ed)?|"
    r"all[- ]?time high|ath|bullish|breakout|"
    r"inflow|inflows|adoption|partnership|listing|launch|upgrade|"
    r"milestone|record high"
    r")\b",
    re.IGNORECASE,
)
_RSS_BEAR_PATTERN = re.compile(
    r"\b("
    r"hack(?:ed|s)?|exploit(?:ed|s)?|breach|lawsuit|"
    r"sues|sued|ban(?:ned|s)?|crash(?:es|ed)?|plunge[sd]?|dump(?:s|ed)?|"
    r"bearish|outflow|outflows|delist(?:ed)?|fraud|rug(?:ged)?|scam|"
    r"liquidat(?:ed|ion|ions)?|halt(?:s|ed)?|freeze|frozen"
    r")\b",
    re.IGNORECASE,
)
# (kata_netral, konteks_bull, konteks_bear) — etf/sec/approval
_AMBIGUOUS_DIRECTION: tuple[tuple[str, str, str], ...] = (
    (
        r"\betf\b",
        r"\b(approves?|approved|approval|launch|greenlight|listed)\b",
        r"\b(delays?|delayed|reject(?:s|ed)?|deny|denial|halt(?:s|ed)?|postpone[sd]?)\b",
    ),
    (
        r"\bsec\b",
        r"\b(approves?|approved|approval|clear(?:ed)?|greenlight)\b",
        r"\b(sues|sued|lawsuit|charges|investigat|probe)\b",
    ),
    (
        r"\b(?:approves?|approved|approval)\b",
        r"\b(etf|spot|listing|launch)\b",
        r"\b(delays?|delayed|reject(?:s|ed)?|deny|denial)\b",
    ),
)

# (epoch_ts, title) — wall-clock, sama dengan published_parsed feed.
# JANGAN campur dengan time.monotonic(): umur dihitung via time.time().
_RECENT_HEADLINES: list[tuple[float, str]] = []
_RSS_HEADLINE_TTL_SEC = 6 * 3600.0  # match poll window

_SECTOR_BIAS_CACHE: dict[str, str] = {}


def _score_headline(title: str) -> int:
    """+1 bull, -1 bear, 0 netral. Handle kata ambigu (ETF/SEC) + negation ringan."""
    if not title:
        return 0
    bull = len(_RSS_BULL_PATTERN.findall(title))
    bear = len(_RSS_BEAR_PATTERN.findall(title))
    for neut_word, bull_ctx, bear_ctx in _AMBIGUOUS_DIRECTION:
        if re.search(neut_word, title, re.IGNORECASE):
            if re.search(bull_ctx, title, re.IGNORECASE):
                bull += 1
            elif re.search(bear_ctx, title, re.IGNORECASE):
                bear += 1
    neg_matches = len(re.findall(
        r"\b(not|no|fails? to|unable to|won't|doesn't)\b",
        title, re.IGNORECASE,
    ))
    if neg_matches > 0:
        # Negation membatalkan signal, bukan membalik (hindari double-count salah)
        bull = max(0, bull - neg_matches)
        bear = max(0, bear - neg_matches)
    if bull > bear:
        return 1
    if bear > bull:
        return -1
    return 0


# Ticker pendek / generik — whole-word saja sering false-positive ("AI tokens").
_AMBIGUOUS_TICKERS: frozenset[str] = frozenset({"AI", "OP", "W", "IO", "T", "S"})
_AMBIGUOUS_FULL: dict[str, str] = {
    "AI": "artificial intelligence",
    "OP": "optimism",
    "W": "wormhole",
    "IO": "io.net",
}


def _symbol_mentioned(title: str, symbol: str) -> bool:
    """Whole-word match, case-insensitive.

    Normalisasi HL ticker → basis name via _base_ticker.
    Ticker pendek/ambigu (AI, OP, W, …): butuh full-name ATAU ≥2 mention.
    """
    if not symbol or not title:
        return False
    ticker = _base_ticker(symbol)
    if not ticker:
        return False
    pat = r"\b" + re.escape(ticker) + r"\b"
    matches = re.findall(pat, title, re.IGNORECASE)
    if ticker in _AMBIGUOUS_TICKERS or len(ticker) <= 2:
        full = _AMBIGUOUS_FULL.get(ticker)
        if full and re.search(r"\b" + re.escape(full) + r"\b", title, re.IGNORECASE):
            return True
        return len(matches) >= 2
    return len(matches) >= 1
def _recompute_sector_bias() -> None:
    """Aggregate recent (dalam TTL) headlines per sector into _SECTOR_BIAS_CACHE."""
    global _SECTOR_BIAS_CACHE
    agg: dict[str, list[int]] = defaultdict(list)
    now_e = time.time()
    for ts, title in _RECENT_HEADLINES:
        if now_e - ts > _RSS_HEADLINE_TTL_SEC:
            continue
        score = _score_headline(title)
        if score == 0:
            continue
        tl = title.lower()
        for sector, kws in _RSS_SECTOR_KEYWORDS.items():
            hit = False
            for kw in kws:
                if len(kw) < 5:
                    # short token (ai/l1/l2/rwa/defi) → whole-word only
                    if re.search(rf"\b{re.escape(kw)}\b", tl):
                        hit = True
                        break
                elif kw in tl:
                    hit = True
                    break
            if hit:
                agg[sector].append(score)
    out: dict[str, str] = {}
    for sector, scores in agg.items():
        total = sum(scores)
        if total >= RSS_BIAS_NET_MIN:
            out[sector] = "BULLISH"
        elif total <= -RSS_BIAS_NET_MIN:
            out[sector] = "BEARISH"
    _SECTOR_BIAS_CACHE = out


async def poll_rss_headline_count(memory: "MemoryEngine | None" = None) -> int:
    """
    Poll multi-RSS feeds for L5 news bias + volume.
    Window: 6h (bukan 30m — crypto outlet jarang publish tiap menit).
    Fail-soft: network/parse error → last count / 0.
    Rate: max 1 poll / 5 menit.
    """
    global _RSS_LAST_POLL, _RSS_LAST_COUNT, _RSS_CACHE_BIAS, _RECENT_HEADLINES
    now_m = time.monotonic()
    if now_m - _RSS_LAST_POLL < 300 and _RSS_LAST_POLL > 0:
        return _RSS_LAST_COUNT

    def _sync_poll() -> tuple[int, str | None, list[tuple[float, str]]]:
        try:
            import feedparser  # type: ignore
            import calendar
        except ImportError:
            logger.warning("RSS · feedparser not installed · pip install feedparser")
            return 0, None, []
        # Beberapa outlet blok User-Agent default Python
        try:
            feedparser.USER_AGENT = (
                "CryptoneBot/4.5 (+https://github.com/cryptonebot/cryptone; RSS L5)"
            )
        except Exception:
            pass
        ua = getattr(feedparser, "USER_AGENT", "CryptoneBot/4.5")
        headers = {
            "User-Agent": ua,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        }

        def _parse(url: str):
            # request_headers optional — mock/test boleh parse(url) saja
            try:
                return feedparser.parse(url, request_headers=headers)
            except TypeError:
                return feedparser.parse(url)

        now_epoch = time.time()
        cutoff = now_epoch - 6 * 3600  # 6 jam — cukup untuk bias + volume
        total = bull = bear = 0
        titles: list[tuple[float, str]] = []
        seen: set[str] = set()
        feeds_ok = 0
        feeds_fail = 0
        for url in RSS_FEEDS:
            try:
                feed = _parse(url)
            except Exception as e:
                feeds_fail += 1
                logger.debug("RSS fail %s: %s", url.split("/")[2], type(e).__name__)
                continue
            entries = list(getattr(feed, "entries", []) or [])
            # bozo + empty → treat soft-fail
            if not entries:
                feeds_fail += 1
                logger.debug(
                    "RSS empty %s status=%s bozo=%s",
                    url.split("/")[2],
                    getattr(feed, "status", "?"),
                    getattr(feed, "bozo_exception", None),
                )
                continue
            feeds_ok += 1
            for e in entries[:40]:
                title = (getattr(e, "title", "") or "").strip()
                if not title:
                    continue
                uid = (
                    getattr(e, "id", None)
                    or getattr(e, "link", None)
                    or title.lower()
                )
                uid = str(uid).strip().lower()
                if uid in seen:
                    continue
                seen.add(uid)
                published = None
                for key in ("published_parsed", "updated_parsed"):
                    st = getattr(e, key, None)
                    if st:
                        try:
                            published = calendar.timegm(st)
                        except (TypeError, ValueError, OverflowError):
                            published = None
                        if published:
                            break
                # Tanggal invalid / masa depan → treat as now
                if published is not None and published > now_epoch + 300:
                    published = now_epoch
                if published is not None and published < cutoff:
                    continue
                ts = float(published) if published is not None else now_epoch
                total += 1
                titles.append((ts, title))
                s = _score_headline(title)
                if s > 0:
                    bull += 1
                elif s < 0:
                    bear += 1
        # Fallback: kalau window 6h kosong tapi feed hidup, ambil top entries
        # (outlet batch publish — residual 0-headlines di startup malam/sepi)
        if total == 0 and feeds_ok > 0:
            seen.clear()
            for url in RSS_FEEDS:
                try:
                    feed = _parse(url)
                except Exception:
                    continue
                for e in list(getattr(feed, "entries", []) or [])[:8]:
                    title = (getattr(e, "title", "") or "").strip()
                    if not title:
                        continue
                    uid = str(
                        getattr(e, "id", None)
                        or getattr(e, "link", None)
                        or title.lower()
                    ).strip().lower()
                    if uid in seen:
                        continue
                    seen.add(uid)
                    total += 1
                    titles.append((now_epoch, title))
                    s = _score_headline(title)
                    if s > 0:
                        bull += 1
                    elif s < 0:
                        bear += 1
            if total:
                logger.info(
                    "RSS · fallback top-entries · %d headlines · feeds_ok=%d",
                    total, feeds_ok,
                )
        elif total == 0:
            logger.warning(
                "RSS · 0 headlines · feeds_ok=%d fail=%d · check feedparser/network",
                feeds_ok, feeds_fail,
            )
        bias = None
        if bull > bear + RSS_BIAS_NET_MIN:
            bias = "BULLISH"
        elif bear > bull + RSS_BIAS_NET_MIN:
            bias = "BEARISH"
        return total, bias, titles

    try:
        count, bias, titles = await asyncio.to_thread(_sync_poll)
    except Exception as e:
        logger.debug("RSS poll fail-soft: %s", type(e).__name__)
        return _RSS_LAST_COUNT

    _RSS_LAST_POLL = now_m
    _RSS_LAST_COUNT = count
    _RSS_CACHE_BIAS = bias
    # Rolling merge: keep prior headlines still inside TTL (wall-clock epoch).
    # Poll ini lebih dulu → menang saat dedup; yang lewat TTL dibuang.
    now_e = time.time()
    merged: list[tuple[float, str]] = []
    seen_t: set[str] = set()
    for ts, title in list(titles) + list(_RECENT_HEADLINES):
        if now_e - ts > _RSS_HEADLINE_TTL_SEC:
            continue
        key = title.lower()
        if key in seen_t:
            continue
        seen_t.add(key)
        merged.append((min(ts, now_e), title))   # clamp jam feed yang di masa depan
    _RECENT_HEADLINES = merged[:200]
    _recompute_sector_bias()

    if memory is not None:
        bucket = now_utc().replace(second=0, microsecond=0)
        bucket = bucket - timedelta(minutes=bucket.minute % 5)
        await memory.enqueue_write("news_volume_5m", {
            "bucket_start": bucket.isoformat(),
            "headline_count": int(count),
            "recorded_at": now_utc().isoformat(),
        })
        await memory.flush_writes()
    return count


def rss_news_bias(symbol: str | None = None) -> str | None:
    """
    Sentiment bias from recent crypto headlines.

    symbol provided → only headlines mentioning that symbol (whole-word).
    No symbol-specific headlines found → falls back to global market bias.
    No symbol → market-wide bias (legacy behavior).
    """
    if symbol:
        now_e = time.time()
        scores: list[int] = []
        for ts, title in _RECENT_HEADLINES:
            if now_e - ts > _RSS_HEADLINE_TTL_SEC:
                continue
            if _symbol_mentioned(title, symbol):
                scores.append(_score_headline(title))
        if scores:
            total = sum(scores)
            if total >= RSS_BIAS_NET_MIN:
                return "BULLISH"
            if total <= -RSS_BIAS_NET_MIN:
                return "BEARISH"
            # Ambiguous symbol-level signal → fall through to global.
    return _RSS_CACHE_BIAS


def sector_news_bias(sector: str | None) -> str | None:
    """Sector-level sentiment from recent headlines (populated per RSS poll)."""
    if not sector:
        return None
    return _SECTOR_BIAS_CACHE.get(sector)


async def fear_greed_latest() -> float | None:
    """
    Crypto Fear & Greed Index 0–100. Fail-soft → None.
    Cache 15 menit biar 1 cycle tidak spam API per symbol.
    """
    now = time.monotonic()
    if _FNG_CACHE["value"] is not None and (now - _FNG_CACHE["ts"]) < _FNG_TTL_SEC:
        return _FNG_CACHE["value"]
    try:
        raw = await http_get_json(FNG_URL, timeout=10.0)
        data = (raw.get("data") or [])
        if not data:
            return None
        val = float(data[0].get("value"))
        _FNG_CACHE["value"] = val
        _FNG_CACHE["ts"] = now
        return val
    except Exception:
        return _FNG_CACHE["value"]  # stale ok



# --- L5 extra sources: DXY (FRED), DefiLlama, CryptoPanic ---
_DXY_CACHE: tuple[float, float | None] = (0.0, None)
_STABLE_CACHE: tuple[float, float | None] = (0.0, None)
_DXY_TTL = 3600.0
_STABLE_TTL = 1800.0


async def fred_dxy() -> float | None:
    """FRED DTWEXBGS (Trade Weighted USD) as DXY proxy — cache 1h."""
    global _DXY_CACHE
    now_m = time.monotonic()
    if now_m - _DXY_CACHE[0] < _DXY_TTL and _DXY_CACHE[1] is not None:
        return _DXY_CACHE[1]
    val = await fred_latest("DTWEXBGS")
    if val is not None:
        _DXY_CACHE = (now_m, val)
    return val



def read_onchain_flow_snapshot(memory: "MemoryEngine | None" = None) -> dict:
    """Snapshot on-chain untuk UI (sync, fail-soft).

    Sumber: runtime (ditulis tiap cycle) + cache modul DefiLlama / netflow.
    Return keys: stable_7d_pct, netflow_usd, netflow_p80, netflow_p20, ts.
    """
    out: dict = {
        "stable_7d_pct": None,
        "netflow_usd": None,
        "netflow_p80": None,
        "netflow_p20": None,
        "ts": None,
        "netflow_configured": bool(parse_exchange_wallets()) and _env_ok("ETHERSCAN_API_KEY"),
    }
    # Runtime (cycle terakhir)
    if memory is not None:
        try:
            s = memory.get_runtime("last_stablecoin_7d_pct")
            if s not in (None, ""):
                out["stable_7d_pct"] = float(s)
            n = memory.get_runtime("last_netflow_usd")
            if n not in (None, ""):
                out["netflow_usd"] = float(n)
            p80 = memory.get_runtime("last_netflow_p80")
            p20 = memory.get_runtime("last_netflow_p20")
            if p80 not in (None, ""):
                out["netflow_p80"] = float(p80)
            if p20 not in (None, ""):
                out["netflow_p20"] = float(p20)
            ts = memory.get_runtime("last_onchain_ts")
            if ts not in (None, ""):
                out["ts"] = float(ts)
        except (TypeError, ValueError):
            pass
    # Fallback cache modul (TTL-bound, bisa lebih segar dari runtime)
    try:
        global _STABLE_CACHE
        if _STABLE_CACHE[1] is not None:
            if out["stable_7d_pct"] is None:
                out["stable_7d_pct"] = float(_STABLE_CACHE[1])
    except Exception:
        pass
    try:
        global _NETFLOW_CACHE
        if _NETFLOW_CACHE[1] is not None and out["netflow_usd"] is None:
            out["netflow_usd"] = float(_NETFLOW_CACHE[1])
    except Exception:
        pass
    return out


def persist_onchain_flow_runtime(
    memory: "MemoryEngine | None",
    *,
    stable_pct: float | None = None,
    netflow_usd: float | None = None,
    netflow_p80: float | None = None,
    netflow_p20: float | None = None,
) -> None:
    """Tulis cache on-chain ke runtime supaya Snapshot/Breadth sync tanpa async."""
    if memory is None:
        return
    try:
        if stable_pct is not None:
            memory.set_runtime("last_stablecoin_7d_pct", str(float(stable_pct)))
        if netflow_usd is not None:
            memory.set_runtime("last_netflow_usd", str(float(netflow_usd)))
        if netflow_p80 is not None:
            memory.set_runtime("last_netflow_p80", str(float(netflow_p80)))
        if netflow_p20 is not None:
            memory.set_runtime("last_netflow_p20", str(float(netflow_p20)))
        memory.set_runtime("last_onchain_ts", str(time.time()))
    except Exception:
        logger.debug("persist_onchain_flow_runtime fail-soft")

async def defillama_stablecoin_flow_7d_pct(
    memory: "MemoryEngine | None" = None,
) -> float | None:
    """
    §V.3 #7 — % change total stablecoin circulating USD over ~7d.
    Positive = net mint/inflow (dana baru masuk). Fail-soft None.
    """
    global _STABLE_CACHE
    now_m = time.monotonic()
    if now_m - _STABLE_CACHE[0] < _STABLE_TTL and _STABLE_CACHE[1] is not None:
        return _STABLE_CACHE[1]
    if not _circuit_allow("defillama_rest"):
        return _STABLE_CACHE[1]

    async def _call() -> Any:
        return await http_get_json(
            "https://stablecoins.llama.fi/stablecoincharts/all",
            timeout=20.0,
        )

    try:
        raw = await with_retry("defillama_rest", _call, memory)
    except Exception as e:
        logger.debug("defillama fail-soft: %s", type(e).__name__)
        return _STABLE_CACHE[1]

    rows: list = []
    if isinstance(raw, list):
        rows = raw
    elif isinstance(raw, dict):
        rows = raw.get("data") or raw.get("charts") or []
    if len(rows) < 8:
        return _STABLE_CACHE[1]

    def _usd(point: Any) -> float | None:
        if not isinstance(point, dict):
            return None
        t = point.get("totalCirculatingUSD") or point.get("totalCirculating")
        if isinstance(t, dict):
            v = t.get("peggedUSD") or t.get("USD") or next(iter(t.values()), None)
        else:
            v = t
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    latest = _usd(rows[-1])
    older = _usd(rows[-8]) if len(rows) >= 8 else _usd(rows[0])
    if latest is None or older is None or older <= 0:
        return _STABLE_CACHE[1]
    pct = (latest - older) / older * 100.0
    _STABLE_CACHE = (now_m, pct)
    return pct


async def cryptopanic_news_bias(
    memory: "MemoryEngine | None" = None,
) -> str | None:
    """
    §V.3 #9 role — aggregated news bias.
    CryptoPanic API free tier discontinued (Apr 2026, now paid).
    Replacement: expanded multi-RSS aggregate (same bias signal, $0).
    """
    _ = memory
    # Ensure fresh poll if stale; bias filled by poll_rss_headline_count
    if _RSS_LAST_POLL <= 0 or (time.monotonic() - _RSS_LAST_POLL) > 300:
        try:
            await poll_rss_headline_count(memory)
        except Exception:
            pass
    return _RSS_CACHE_BIAS



def _src_icon(ok: bool | None) -> str:
    if ok is True:
        return "✅"
    if ok is False:
        return "❌"
    return "⚪"


async def probe_sources() -> dict[str, dict[str, Any]]:
    """
    Probe semua source yang relevan. Transparent status untuk log.
    ok: True/False/None (None = not configured / not probed).
    """
    status: dict[str, dict[str, Any]] = {}

    # --- Env / keys (no network) ---
    if _env_ok("GEMINI_API_KEY"):
        status["gemini"] = {"ok": True, "note": f"key set · model={GEMINI_MODEL}"}
    else:
        status["gemini"] = {"ok": False, "note": "GEMINI_API_KEY missing"}
    has_token = _env_ok("CRYPTONE_TELEGRAM_BOT_TOKEN")
    has_user = _env_ok("CRYPTONE_USER_CHAT_ID")
    has_op = _env_ok("CRYPTONE_OPERATOR_CHAT_ID")
    if has_token and has_user and has_op:
        tg_ok, tg_note = True, "token+user+operator"
    elif has_token and (has_user or has_op):
        tg_ok, tg_note = True, "token+1 chat (live prefers both)"
    elif has_token:
        tg_ok, tg_note = False, "token set · chat missing"
    else:
        tg_ok, tg_note = False, "token missing"
    status["telegram"] = {"ok": tg_ok, "note": tg_note}
    if _env_ok("ETHERSCAN_API_KEY"):
        try:
            t0 = time.monotonic()
            es_ok, es_note = await probe_etherscan()
            ms = (time.monotonic() - t0) * 1000
            status["etherscan"] = {
                "ok": es_ok,
                "note": f"{es_note} · {ms:.0f}ms",
            }
        except Exception as e:
            status["etherscan"] = {"ok": False, "note": str(e)[:50]}
    else:
        status["etherscan"] = {
            "ok": None,
            "note": "optional, no ETHERSCAN_API_KEY",
        }
    if _env_ok("FRED_API_KEY"):
        try:
            t0 = time.monotonic()
            fred_ok, fred_note = await probe_fred()
            ms = (time.monotonic() - t0) * 1000
            status["fred"] = {"ok": fred_ok, "note": f"{fred_note} · {ms:.0f}ms"}
        except Exception as e:
            status["fred"] = {"ok": False, "note": str(e)[:50]}
    else:
        status["fred"] = {
            "ok": None,
            "note": "no FRED_API_KEY in env (add to live.yml)",
        }
    n_w = len(parse_exchange_wallets())
    if n_w > 0 and _env_ok("ETHERSCAN_API_KEY"):
        status["wallets"] = {"ok": True, "note": f"{n_w} exchange wallets · flow on"}
    elif n_w > 0:
        status["wallets"] = {"ok": False, "note": f"{n_w} wallets but no ETHERSCAN key"}
    else:
        status["wallets"] = {
            "ok": None,
            "note": "flow agent off · set CRYPTONE_EXCHANGE_WALLETS",
        }

    # --- Hyperliquid (critical) ---
    t0 = time.monotonic()
    try:
        assets = await hl_meta_and_asset_ctxs(memory=None)
        ms = (time.monotonic() - t0) * 1000
        status["hyperliquid"] = {
            "ok": bool(assets),
            "note": f"universe={len(assets)} {ms:.0f}ms" if assets else "empty",
            "assets": assets,
        }
    except Exception as e:
        status["hyperliquid"] = {"ok": False, "note": str(e)[:80], "assets": []}

    # --- Binance / Bybit (cross-check) ---
    t0 = time.monotonic()
    try:
        if not _circuit_allow("binance_rest"):
            status["binance"] = {"ok": False, "note": "circuit OPEN"}
        else:
            px = await binance_premium_price("BTCUSDT", memory=None)
            ms = (time.monotonic() - t0) * 1000
            status["binance"] = {
                "ok": px is not None,
                "note": f"BTC={px:.1f} {ms:.0f}ms" if px else f"unreachable {ms:.0f}ms",
            }
    except Exception as e:
        status["binance"] = {"ok": False, "note": str(e)[:60]}

    t0 = time.monotonic()
    try:
        if not _circuit_allow("bybit_rest"):
            status["bybit"] = {"ok": False, "note": "circuit OPEN"}
        else:
            px = await bybit_ticker_price("BTCUSDT", memory=None)
            ms = (time.monotonic() - t0) * 1000
            status["bybit"] = {
                "ok": px is not None,
                "note": f"BTC={px:.1f} {ms:.0f}ms" if px else f"unreachable {ms:.0f}ms",
            }
    except Exception as e:
        status["bybit"] = {"ok": False, "note": str(e)[:60]}

    # --- Fear & Greed (free, no key) ---
    t0 = time.monotonic()
    try:
        fng = await fear_greed_latest()
        ms = (time.monotonic() - t0) * 1000
        if fng is not None:
            label = (
                "Extreme Fear" if fng <= 25 else
                "Fear" if fng <= 45 else
                "Neutral" if fng <= 55 else
                "Greed" if fng <= 75 else
                "Extreme Greed"
            )
            status["fear_greed"] = {
                "ok": True,
                "note": f"{fng:.0f} {label} · {ms:.0f}ms",
            }
        else:
            status["fear_greed"] = {"ok": False, "note": f"empty · {ms:.0f}ms"}
    except Exception as e:
        status["fear_greed"] = {"ok": False, "note": str(e)[:50]}

    # --- Cascade WS (status; connects on --live) ---
    buf = get_cascade_buffer()
    if buf.connected:
        status["binance_ws_liq"] = {"ok": True, "note": buf.status_note()}
    elif buf.last_error:
        status["binance_ws_liq"] = {"ok": False, "note": buf.status_note()}
    else:
        status["binance_ws_liq"] = {
            "ok": None,
            "note": "wired · starts with live loop",
        }

    # --- HL L2 book WS (status; connects on --live) ---
    hl_buf = get_hl_book_buffer()
    if hl_buf.connected:
        status["hl_ws"] = {"ok": True, "note": hl_buf.status_note()}
    elif hl_buf.last_error:
        status["hl_ws"] = {"ok": False, "note": hl_buf.status_note()}
    else:
        status["hl_ws"] = {
            "ok": None,
            "note": "wired · starts with live loop",
        }

    # --- RSS multi-feed (CryptoPanic role, $0) ---
    try:
        n_head = await poll_rss_headline_count(None)
        bias = _RSS_CACHE_BIAS or "flat"
        status["rss_news"] = {
            "ok": True if n_head > 0 else None,
            "note": f"{n_head} headlines · bias={bias} · {len(RSS_FEEDS)} feeds",
        }
    except Exception as e:
        status["rss_news"] = {"ok": False, "note": str(e)[:50]}
    # DefiLlama stablecoin
    try:
        t0 = time.monotonic()
        pct = await defillama_stablecoin_flow_7d_pct(None)
        ms = (time.monotonic() - t0) * 1000
        if pct is not None:
            status["defillama"] = {
                "ok": True,
                "note": f"stable 7d {pct:+.2f}% · {ms:.0f}ms",
            }
        else:
            status["defillama"] = {
                "ok": False,
                "note": f"empty · {ms:.0f}ms",
            }
    except Exception as e:
        status["defillama"] = {"ok": False, "note": str(e)[:50]}
    # §V.3 #12 Forex Factory role — builtin FOMC/NFP + Gemini/env merge
    mins, evn, _imp = minutes_to_next_macro()
    n_ev = len(parse_macro_events())
    n_today = len(macro_events_today())
    if mins is not None:
        status["macro_calendar"] = {
            "ok": True,
            "note": f"next={evn} {mins:.0f}m · events={n_ev} · today={n_today}",
        }
    elif n_ev > 0:
        status["macro_calendar"] = {
            "ok": True,
            "note": f"events={n_ev} · today={n_today} · FOMC+NFP seed",
        }
    else:
        status["macro_calendar"] = {
            "ok": False,
            "note": "empty calendar (unexpected)",
        }

    return status


def log_source_banner(status: dict[str, dict[str, Any]]) -> None:
    """
    Tree log modern — source + system/UI capability map.
    ✅ hidup/done · ❌ gagal · ⚪ skip/belum wired
    """
    def note(name: str) -> str:
        st = status.get(name) or {}
        return str(st.get("note") or "")[:48]

    def leaf(name: str, label: str, last: bool = False, pipe: str = "│") -> str:
        st = status.get(name) or {}
        icon = _src_icon(st.get("ok"))
        br = "└─" if last else "├─"
        return f"  {pipe}  {br} {icon} {label} · {note(name)}"

    def feat(ok: bool, label: str, detail: str = "", last: bool = False, pipe: str = "│") -> str:
        icon = "✅" if ok else "⚪"
        br = "└─" if last else "├─"
        tail = f" · {detail}" if detail else ""
        return f"  {pipe}  {br} {icon} {label}{tail}"

    n_ok = sum(1 for s in status.values() if s.get("ok") is True)
    n_fail = sum(1 for s in status.values() if s.get("ok") is False)
    n_skip = sum(1 for s in status.values() if s.get("ok") is None)

    quiet_on = QUIET_HOURS_ENABLED and os.environ.get(
        "CRYPTONE_QUIET_HOURS", "1"
    ).strip() not in ("0", "false", "False", "no")
    mode = os.environ.get("CRYPTONE_DELIVERY_MODE", DEFAULT_DELIVERY_MODE)

    lines = [
        "📡 SOURCES",
        "  ├─ 📈 MARKET",
        leaf("hyperliquid", "Hyperliquid"),
        leaf("binance", "Binance REST"),
        leaf("bybit", "Bybit REST"),
        leaf("binance_ws_liq", "Binance WS liq"),
        leaf("hl_ws", "HL WS L2 book", last=True),
        "  ├─ 🧠 AI / MACRO",
        leaf("gemini", "Gemini"),
        leaf("fred", "FRED US10Y"),
        leaf("fear_greed", "Fear&Greed"),
        leaf("etherscan", "Etherscan"),
        leaf("wallets", "Wallet flow", last=True),
        "  ├─ 📨 DELIVERY",
        leaf("telegram", "Telegram Bot API", last=True),
        "  ├─ 📰 NEWS",
        leaf("rss_news", "RSS feeds"),
        leaf("defillama", "DefiLlama"),
        leaf("macro_calendar", "Macro calendar (builtin)", last=True),
        f"  ── sources {n_ok} live · {n_fail} down · {n_skip} skip",
        "",
        "🧩 SYSTEM / GATES",
        feat(True, "Funding + Cascade + Compression triggers"),
        feat(True, "Structure BOS/CHoCH/sweep + FVG entry"),
        feat(True, "Funding wajib structure (anti-printer)"),
        feat(True, "ATR% gate + HTF 4H + session filter"),
        feat(True, "Post-loss penalty + consec circuit"),
        feat(True, "PENDING→ARMED + time-stop + outcome"),
        feat(True, "Confluence 0–5 + Tier A/B/C"),
        feat(True, "Quiet hours + delivery mode", f"{mode}"),
        feat(True, "Etherscan flow agent (env wallets)"),
        feat(True, "HL real confirm: book + taker-flow + ΔOI"),
        feat(True, "Conf kalibrasi outcome live 30d (shrinkage)"),
        feat(True, "ATR cache + prefetch · kuota per setup"),
        feat(True, "OI change series persist (metric_oi)", last=True),
        "",
        "📱 TELEGRAM SUPER APP",
        feat(True, "Menu tombol (Radar/Market/BS/…)"),
        feat(True, "Long-poll UI loop (responsive)"),
        feat(True, "Kartu sinyal + Reasoning button"),
        feat(True, "Journal / Performance / Accuracy"),
        feat(True, "Breadth + Settings view"),
        feat(quiet_on, "Quiet hours", f"{QUIET_START_HOUR_WIB:02d}–{QUIET_END_HOUR_WIB:02d} WIB"),
        feat(True, "Settings tombol (mode/setup/pause)"),
        feat(True, "Position calculator (calc RISK ENTRY SL)"),
        feat(True, "Chart render (matplotlib)"),
        feat(True, "Alert dedup + shadow journal", last=True),
    ]
    for ln in lines:
        logger.info(ln)


def log_cycle_header(
    cycle_n: int,
    elapsed_m: int,
    left_m: int,
    active: int,
) -> None:
    """Header cycle — satu blok rapi."""
    logger.info("──────────────────────────────────────")
    logger.info(
        "🔄 CYCLE %d  ·  ⏱ %dm elapsed  ·  left %dm  ·  active %d",
        cycle_n, elapsed_m, left_m, active,
    )



def detect_market_regime(
    memory: "MemoryEngine | None",
    anchor: str | None,
    *,
    fund_pos: int = 0,
    fund_total: int = 0,
) -> str:
    """
    Rule-based regime tag — deterministik, no LLM.
    Dipakai Market Snapshot + log cycle.
    """
    trend_4h = "NA"
    if anchor:
        trend_4h = htf_cached_trend(anchor) or "NA"
    pct_long = (fund_pos / max(fund_total, 1)) * 100.0
    vol_ratio = 1.0
    if anchor and memory is not None:
        try:
            atr_now = _atr_cache_get(anchor)
            hist = memory.get_atr_history(anchor, "1h") if hasattr(memory, "get_atr_history") else []
            if atr_now and hist and len(hist) >= 5:
                mid = sorted(hist)[len(hist) // 2]
                if mid > 0:
                    vol_ratio = float(atr_now) / float(mid)
        except Exception:
            pass
    if vol_ratio >= 1.8:
        return "volatile"
    if trend_4h == "UP" and pct_long < 45:
        return "trending_up_healthy"
    if trend_4h == "DOWN" and pct_long > 55:
        return "trending_down_healthy"
    if trend_4h == "UP" and pct_long > 70:
        return "trending_up_crowded"
    if trend_4h == "DOWN" and pct_long < 30:
        return "trending_down_crowded"
    if trend_4h in ("RANGE", "range"):
        return "ranging"
    return "mixed"


def log_cycle_summary(
    *,
    memory: "MemoryEngine | None" = None,
    candidates: int,
    fund_pos: int,
    fund_neg: int,
    fund_zero: int,
    trig_l: int,
    trig_s: int,
    trig_n: int,
    gate_fail: int,
    gate_breakdown: dict | None = None,
    cooldown: int,
    sig_n: int,
    sig_l: int,
    sig_s: int,
    anchor: str | None,
    circ_notes: list[str],
    book_note: str = "",
    cascade_note: str = "",
    bs_mode: str = "0",
    setup_note: str = "",
    skip_setup: int = 0,
    paused_note: str = "",
    shadow_n: int = 0,
) -> None:
    """
    Ringkasan cycle multi-baris — transparan, scan-friendly.
    """
    gate_bd_s = ""
    if gate_breakdown:
        ranked = sorted(gate_breakdown.items(), key=lambda x: -x[1])
        parts = [f"{k}={v}" for k, v in ranked[:4]]
        if parts:
            gate_bd_s = " (" + ",".join(parts) + ")"
        if len(ranked) > 4:
            logger.debug(
                "gate full · %s",
                " ".join(f"{k}={v}" for k, v in ranked),
            )
    bs_label = {
        "1": "🚨 BLACK_SWAN",
        "ELEVATED": "⚠️ ELEVATED",
    }.get(bs_mode, "✅ normal")
    circ_s = " · ".join(circ_notes) if circ_notes else "—"
    trig_tot = trig_l + trig_s + trig_n
    lines = [
        f"  ├─ universe {candidates} · anchor {anchor or '—'} · "
        f"funding +{fund_pos}/−{fund_neg}/{fund_zero}",
        f"  ├─ funnel   trig={trig_tot}(L{trig_l}/S{trig_s}/N{trig_n}) "
        f"gate_fail={gate_fail}{gate_bd_s} skip={skip_setup} cd={cooldown} "
        f"sig={sig_n}(L{sig_l}/S{sig_s})",
        f"  ├─ shadow   {shadow_n}  (budget {SHADOW_MAX_PER_CYCLE}/5m)",
        f"  ├─ risk     {bs_label}",
    ]
    if paused_note:
        lines.append(f"  ├─ paused   {paused_note}")
    if setup_note:
        lines.append(f"  ├─ setups   {setup_note}")
    if book_note:
        lines.append(f"  ├─ book     {book_note}")
    if cascade_note:
        lines.append(f"  ├─ cascade  {cascade_note}")
    try:
        _cm = cascade_mode(memory)
        lines.append(f"  ├─ cascade_mode  {_cm}")
    except Exception:
        pass
    lines.append(f"  └─ circuit  {circ_s}")
    logger.info("📊 CYCLE DETAIL")
    for ln in lines:
        logger.info(ln)



async def run_preflight() -> bool:
    """Entry point --check. Validasi env + koneksi critical source (§XIII.3)."""
    logger.info("Preflight start")
    status = await probe_sources()
    log_source_banner(status)

    if not status.get("gemini", {}).get("ok"):
        logger.warning("Preflight · Gemini soft-off (opsional)")

    hl = status.get("hyperliquid", {})
    if not hl.get("ok"):
        logger.error("Critical source hyperliquid FAIL: %s", hl.get("note"))
        return False

    assets = hl.get("assets") or []
    candidates = filter_universe_candidates(assets)
    anchor = get_market_anchor(None, assets)
    logger.info(
        "Preflight OK · universe=%d · candidates=%d · anchor=%s",
        len(assets), len(candidates), anchor,
    )
    xref_ok = status.get("binance", {}).get("ok") or status.get("bybit", {}).get("ok")
    if not xref_ok:
        logger.warning(
            "Cross-exchange FAIL (Binance+Bybit) — L3 pakai oi_structure fallback"
        )
    return True


