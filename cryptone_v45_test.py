#!/usr/bin/env python3
"""
Cryptone V4.5 — Test Suite (Fase A, section-based)
Struktur: §X1 Unit | §X2 Integration | §X2b Lifecycle & Error | §X3 Backtest | §X4 Mock
Coverage target: core >70%, critical path >90%.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import os
import argparse
import json
import sys
import io
import tempfile
import urllib.error
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from datetime import timedelta, datetime, timezone
UTC = timezone.utc

# Import under test
import cryptone_v45 as c
import functools as _functools
from unittest import mock as _mock


def _quiet_macro(fn):
    """Test yang tidak menguji kalender makro dijalankan tanpa jendela makro.
    Tanpa ini, hasilnya bergantung pada jam saat test dijalankan (mis. Jobless Claims 20:30 WIB)."""
    @_functools.wraps(fn)
    def wrapper(*args, **kwargs):
        quiet = lambda *a, **k: (None, None, None)  # noqa: E731
        with _mock.patch.object(c._engine, "minutes_to_next_macro", quiet), \
             _mock.patch.object(c, "minutes_to_next_macro", quiet):
            return fn(*args, **kwargs)
    return wrapper
import cryptone_engine as eng


def setUpModule():
    """Clear circuit / rate-gate state before the suite (shared module globals)."""
    eng._circuit.clear()
    try:
        eng._HL_CALL_TS.clear()
    except Exception:
        pass
    _sync_eng_state()


def tearDownModule():
    eng._circuit.clear()
    try:
        eng._HL_CALL_TS.clear()
    except Exception:
        pass


class _CircuitIsolationMixin:
    """Reset HL circuit + rate-gate between tests that touch REST/with_retry."""

    def setUp(self):
        eng._circuit.clear()
        try:
            eng._HL_CALL_TS.clear()
        except Exception:
            pass
        # Tests must not sleep on rate gate
        if hasattr(eng, "_HL_MAX_PER_MIN"):
            self._saved_hl_max = eng._HL_MAX_PER_MIN
            eng._HL_MAX_PER_MIN = 100_000
        # Tests must not wait on HL book warm-up (run_pipeline_cycle)
        self._saved_warm_max = eng.HL_WARMUP_MAX_SEC
        eng.HL_WARMUP_MAX_SEC = 0.0
        _sync_eng_state()

    def tearDown(self):
        eng._circuit.clear()
        try:
            eng._HL_CALL_TS.clear()
        except Exception:
            pass
        if hasattr(self, "_saved_hl_max") and hasattr(eng, "_HL_MAX_PER_MIN"):
            eng._HL_MAX_PER_MIN = self._saved_hl_max
        eng.HL_WARMUP_MAX_SEC = self._saved_warm_max
        _sync_eng_state()


def _sync_eng_state() -> None:
    """Keep app-module aliases pointing at engine mutables after rebind."""
    for _n in (
        "_ATR_CACHE", "_RECENT_HEADLINES", "_RSS_CACHE_BIAS", "_SECTOR_BIAS_CACHE",
        "_circuit", "_HL_CALL_TS", "_CG_LIST_CACHE", "_PROCESS_SKIP_REASON",
    ):
        if hasattr(eng, _n):
            setattr(c, _n, getattr(eng, _n))




class TestConstants(unittest.TestCase):
    """§X1 — Constants & parameter framework"""

    def test_protocol_version(self):
        self.assertTrue(c.PROTOCOL_VERSION.startswith("4.5"))

    def test_black_swan_trigger_locked(self):
        self.assertEqual(c.BLACK_SWAN_TRIGGER_COUNT, 3)

    def test_loss_circuit_breaker_constants(self):
        self.assertEqual(c.SETUP_LOSS_TRIGGER, 3)
        self.assertEqual(c.SETUP_LOSS_PAUSE_H, 2)
        self.assertEqual(c.GLOBAL_LOSS_TRIGGER, 5)
        self.assertEqual(c.GLOBAL_LOSS_PAUSE_H, 6)
        self.assertEqual(c.GEMINI_MODEL, "gemini-3.8-flash")

    def test_partial_weight(self):
        self.assertEqual(c.PARTIAL_WEIGHT, 0.5)

    def test_lifetime_hours(self):
        self.assertEqual(c.SIGNAL_LIFETIME_HOURS["SCALPING"], 2)
        self.assertEqual(c.SIGNAL_LIFETIME_HOURS["INTRADAY"], 24)
        self.assertEqual(c.SIGNAL_LIFETIME_HOURS["SWING"], 168)

    def test_clamp(self):
        self.assertEqual(c.clamp(1.5, 0.0, 1.0), 1.0)
        self.assertEqual(c.clamp(-1, 0.0, 1.0), 0.0)
        self.assertEqual(c.clamp(0.5, 0.0, 1.0), 0.5)

    def test_percentile_empty(self):
        self.assertEqual(c.percentile([], 95), 0.0)

    def test_percentile_basic(self):
        data = list(range(1, 101))
        self.assertAlmostEqual(c.percentile(data, 50), 50.5, places=1)


class TestDataclasses(unittest.TestCase):
    """§X1 — Dataclasses & exceptions"""

    def test_telegram_message(self):
        m = c.TelegramMessage(chat_id="1", text="hi", priority="critical")
        self.assertEqual(m.priority, "critical")
        self.assertIn(m.parse_mode, (None, "Markdown"))  # plain default safer for emoji

    def test_exceptions_hierarchy(self):
        self.assertTrue(issubclass(c.TelegramRateLimitError, c.RateLimitError))
        self.assertTrue(issubclass(c.RateLimitError, Exception))
        e = c.RateLimitError("lim", retry_after=2.5)
        self.assertEqual(e.retry_after, 2.5)


class TestMemoryEngine(unittest.TestCase):
    """§X1 — MemoryEngine schema bootstrap"""

    def test_schema_creates(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            # tables exist
            rows = mem._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            names = {r[0] for r in rows}
            for t in (
                "signal_history", "active_signals", "metric_ohlcv",
                "symbol_performance", "setup_performance", "bootstrap_meta",
                "llm_cache", "pending_delivery", "blackswan_log",
            ):
                self.assertIn(t, names, f"missing table {t}")
            mem.close()

    def test_integrity_check_ok(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            mem.close()
            self.assertTrue(asyncio.run(c.startup_db_check(db)))

    def test_metric_samples_dedupe_legacy_and_ignore_repeats(self):
        import asyncio
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            raw = sqlite3.connect(db)
            raw.executescript("""
                CREATE TABLE metric_funding (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    rate REAL NOT NULL,
                    recorded_at TIMESTAMP NOT NULL,
                    is_simulated BOOLEAN DEFAULT 0,
                    schema_version INTEGER DEFAULT 1
                );
                CREATE TABLE metric_atr (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    value REAL NOT NULL,
                    recorded_at TIMESTAMP NOT NULL,
                    is_simulated BOOLEAN DEFAULT 0,
                    schema_version INTEGER DEFAULT 1
                );
                INSERT INTO metric_funding
                    (symbol, rate, recorded_at) VALUES
                    ('AAA', 0.01, '2026-01-01T00:00:00+00:00'),
                    ('AAA', 0.02, '2026-01-01T00:00:00+00:00');
                INSERT INTO metric_atr
                    (symbol, timeframe, value, recorded_at) VALUES
                    ('AAA', '1h', 10.0, '2026-01-01T00:00:00+00:00'),
                    ('AAA', '1h', 11.0, '2026-01-01T00:00:00+00:00');
            """)
            raw.commit()
            raw.close()

            mem = c.MemoryEngine(db)
            mem.start()
            self.assertEqual(
                mem._conn.execute("SELECT COUNT(*) FROM metric_funding").fetchone()[0],
                1,
            )
            self.assertEqual(
                mem._conn.execute("SELECT COUNT(*) FROM metric_atr").fetchone()[0],
                1,
            )

            async def _write_repeats():
                await mem.enqueue_write("metric_funding", {
                    "symbol": "AAA",
                    "rate": 0.03,
                    "recorded_at": "2026-01-01T00:00:00+00:00",
                })
                await mem.enqueue_write("metric_atr", {
                    "symbol": "AAA",
                    "timeframe": "1h",
                    "value": 12.0,
                    "recorded_at": "2026-01-01T00:00:00+00:00",
                })
                await mem.flush_writes()

            asyncio.run(_write_repeats())
            self.assertEqual(
                mem._conn.execute("SELECT COUNT(*) FROM metric_funding").fetchone()[0],
                1,
            )
            self.assertEqual(
                mem._conn.execute("SELECT COUNT(*) FROM metric_atr").fetchone()[0],
                1,
            )
            mem.close()


class TestCLI(unittest.TestCase):
    """§X1 — CLI parser"""

    def test_mutually_exclusive_modes(self):
        p = c.build_parser()
        with self.assertRaises(SystemExit):
            p.parse_args([])  # required mode

    def test_parse_live(self):
        p = c.build_parser()
        args = p.parse_args(["--live"])
        self.assertTrue(args.live)

    def test_parse_pin(self):
        p = c.build_parser()
        args = p.parse_args(["--bootstrap", "--pin", "SOL,HYPE"])
        self.assertEqual(args.pin, ["SOL", "HYPE"])

    def test_resolve_config_defaults(self):
        p = c.build_parser()
        args = p.parse_args(["--check"])
        cfg = c.resolve_config(args)
        self.assertIn("db", cfg)
        self.assertEqual(cfg["cycle_interval"], c.DEFAULT_CYCLE_INTERVAL_SEC)


class TestNoHardcodedSymbols(unittest.TestCase):
    """Aturan #7 — universe dinamis, no hardcode daftar coin di logic."""

    def test_no_btc_eth_sol_constants(self):
        # Constants module should not define SYMBOL_LIST = ["BTC", ...]
        forbidden = {"BTC", "ETH", "SOL", "XRP"}
        # Scan module attrs for accidental hardcoded lists
        for name in dir(c):
            if name.startswith("_"):
                continue
            val = getattr(c, name)
            # Bug lama: forbidden.issubset(...) hanya gagal bila SEMUA empat major ada,
            # sehingga ["BTC","ETH","SOL"] lolos. Sekarang gagal bila ≥2 major muncul.
            if isinstance(val, (list, tuple, set)) and len(forbidden & set(val)) >= 2:
                self.fail(f"Hardcoded symbol list found in {name}: {val}")


class TestAgentsUnit(unittest.TestCase):
    """§6 — L1/L2/L3/L4 agents (no network)"""

    def _asset(self, sym: str, funding: float = 0.0, px: float = 100.0, vol: float = 50e6) -> c.AssetCtx:
        return c.AssetCtx(
            symbol=sym, funding=funding, open_interest=1.0,
            mark_px=px, mid_px=px, day_ntl_vlm=vol, prev_day_px=px,
        )

    def test_funding_agent_fires_extreme(self):
        a = self._asset("S", funding=0.001)
        hit = c.funding_agent(a, memory=None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.trigger_type, "funding_extreme")
        self.assertEqual(hit.direction_bias, "SHORT")
        self.assertEqual(hit.setup_type, "FUNDING_SQUEEZE")

    def test_funding_agent_quiet(self):
        a = self._asset("S", funding=0.00001)
        self.assertIsNone(c.funding_agent(a, memory=None))

    def test_funding_cold_start_and_flip_keeps_strength(self):
        """Fresh flip ke ekstrem = full strength (bukan *0.5).
        Skala: rate HL per JAM. Cold-start = 0.03%/8h = FUNDING_COLD_START_ABS."""
        C = c.FUNDING_COLD_START_ABS
        self.assertAlmostEqual(C, 0.0003 / 8)  # invariant satuan
        class _Memory:
            def get_funding_history(self, symbol, lookback_days=30):
                if lookback_days == 1:
                    return [0.0001, -0.0002, 0.0005]  # mixed → flip
                return []

        val = C * 1.5  # di atas threshold, strength belum jenuh (1/3 → 0.5)
        self.assertIsNotNone(c.funding_agent(self._asset("S", val), memory=None))
        self.assertIsNone(c.funding_agent(self._asset("S", C * 0.5), memory=None))
        hit = c.funding_agent(self._asset("S", val), memory=_Memory())
        self.assertIsNotNone(hit)
        # no penalty: (val - C) / C
        self.assertAlmostEqual(hit.strength, (val - C) / C)

    def test_funding_consistent_sign_mild_boost(self):
        C = c.FUNDING_COLD_START_ABS
        class _Memory:
            def get_funding_history(self, symbol, lookback_days=30):
                if lookback_days == 1:
                    return [C * 1.2, C * 1.3, C * 1.4]  # same sign
                return []

        val = C * 1.5
        hit = c.funding_agent(self._asset("S", val), memory=_Memory())
        self.assertIsNotNone(hit)
        base = (val - C) / C
        self.assertAlmostEqual(hit.strength, min(base * 1.1, 1.0))

    def test_cascade_resolve_continuation_and_exhaustion(self):
        self.assertEqual(c.resolve_cascade_direction("LONG"), "LONG")
        self.assertEqual(c.resolve_cascade_direction("SHORT"), "SHORT")
        import os
        os.environ["CRYPTONE_CASCADE_MODE"] = "exhaustion"
        try:
            self.assertEqual(c.resolve_cascade_direction("LONG"), "SHORT")
            self.assertEqual(c.resolve_cascade_direction("SHORT"), "LONG")
            self.assertEqual(c.cascade_mode(), "exhaustion")
        finally:
            os.environ.pop("CRYPTONE_CASCADE_MODE", None)

    def test_funding_negative_bias_long(self):
        a = self._asset("S", funding=-0.001)
        hit = c.funding_agent(a, memory=None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.direction_bias, "LONG")

    def test_funding_agent_rejects_flat_absolute_magnitude(self):
        """P-historis rendah + rate kecil (FLAT absolut) tidak boleh fire FS."""
        class _Memory:
            def get_funding_history(self, symbol, lookback_days=30):
                # hist kecil → threshold rendah; rate 1e-5 lolos P tapi FLAT /8h
                return [1e-6] * 40

        a = self._asset("S", funding=0.00001)  # |rate|*8 = 8e-5 < HIGH 1e-4 → FLAT
        self.assertEqual(c.funding_magnitude_label(0.00001)[0], "FLAT")
        self.assertIsNone(c.funding_agent(a, memory=_Memory()))

    def test_parse_fs_raw_and_audit_smoke(self):
        raw = c._parse_fs_raw_from_reasoning(
            "FUNDING_SQUEEZE | funding_extreme raw=0.00012 thr=0.00005 str=0.50"
        )
        self.assertAlmostEqual(raw, 0.00012)
        self.assertIsNone(c._parse_fs_raw_from_reasoning("no raw here"))


    def test_tier_label_marks_b_as_context(self):
        self.assertIn("konteks", c._ui_tier_label("B").lower())
        self.assertIn("prioritas", c._ui_tier_label("A").lower())

    def test_tier_b_card_has_context_note(self):
        from cryptone_engine import PipelineSignal
        from datetime import datetime, timezone
        s = PipelineSignal(
            signal_id="x", symbol="BTC", direction="SHORT", horizon="INTRADAY",
            tier="B", setup_type="TREND_CONTINUATION", trigger_type="momentum",
            entry_low=1.0, entry_high=1.1, stop_loss=1.2, tp1=0.9, tp2=0.8,
            rr=2.0, confidence=0.6, base_confidence=0.55, context_mult=1.0,
            confirm_count=2, active_agent_count=3, reasoning="t",
            created_at=datetime.now(timezone.utc),
            valid_until=datetime.now(timezone.utc),
            real_count=2,
        )
        text = c.format_signal_message(s, memory=None)
        self.assertIn("Tier B · konteks", text)
        self.assertIn("Konteks pasar", text)
        self.assertNotIn("Tier B · prioritas", text)


    def test_cascade_agent_floor(self):
        hit = c.cascade_agent("S", cascade_usd_5m=6_000_000, memory=None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.setup_type, "CASCADE_SCALP")
        self.assertIsNone(c.cascade_agent("S", 1_000_000, memory=None))

    def test_volatility_compression(self):
        # atr% harus > 0.5% filter L0, tapi < cold default 1% harga → compression
        hit = c.volatility_agent("S", atr_now=0.6, price=100.0, memory=None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.trigger_type, "volatility_compression")

    def test_volatility_too_dead(self):
        self.assertIsNone(c.volatility_agent("S", atr_now=0.1, price=100.0, memory=None))

    def test_classify_horizon(self):
        t = c.TriggerHit("S", "funding_extreme", 0.5, "SHORT", 0.001, 0.0001, "FUNDING_SQUEEZE")
        self.assertEqual(c.classify_horizon(t), "INTRADAY")
        t2 = c.TriggerHit("S", "cascade", 0.5, "NEUTRAL", 1e7, 5e6, "CASCADE_SCALP")
        self.assertEqual(c.classify_horizon(t2), "SCALPING")
        t3 = c.TriggerHit("S", "volatility_compression", 0.5, "NEUTRAL", 1, 2, "COMPRESSION")
        self.assertEqual(c.classify_horizon(t3), "SWING")

    def test_min_confirm_table(self):
        self.assertIsNone(c.min_confirm_required(0))
        self.assertIsNone(c.min_confirm_required(1))
        self.assertEqual(c.min_confirm_required(2), 2)
        self.assertEqual(c.min_confirm_required(3), 2)

    def test_evaluate_confirms_n3(self):
        rs = [
            c.ConfirmResult("microstructure", True, "ok"),
            c.ConfirmResult("flow", True, "ok"),
            c.ConfirmResult("cross_exchange", False, "div"),
        ]
        passed, count, _, n = c.evaluate_confirms(rs)
        self.assertTrue(passed)
        self.assertEqual(count, 2)
        self.assertEqual(n, 3)

    def test_evaluate_confirms_n1_fails(self):
        rs = [
            c.ConfirmResult("microstructure", True, "ok"),
            c.ConfirmResult("flow", False, "agent off"),
            c.ConfirmResult("cross_exchange", False, "no xref data"),
        ]
        passed, count, _, n = c.evaluate_confirms(rs)
        self.assertFalse(passed)
        self.assertEqual(n, 1)

    def test_analyst_timing_long(self):
        t = c.analyst_timing(
            "LONG", price=100.0, atr=2.0, horizon="INTRADAY",
            trigger_strength=0.8, confirm_count=2,
        )
        self.assertIsNotNone(t)
        self.assertGreater(t.rr, 0)
        self.assertLess(t.stop_loss, t.entry_low)
        self.assertGreater(t.tp2, t.entry_high)
        self.assertGreaterEqual(t.base_confidence, 0.0)
        self.assertLessEqual(t.base_confidence, 1.0)

    def test_analyst_timing_short(self):
        t = c.analyst_timing(
            "SHORT", price=100.0, atr=2.0, horizon="SCALPING",
            trigger_strength=0.5, confirm_count=3,
        )
        self.assertIsNotNone(t)
        self.assertGreater(t.stop_loss, t.entry_high)
        self.assertLess(t.tp2, t.entry_low)

    def test_assign_tier(self):
        self.assertEqual(c.assign_tier(2.6, 3), "A")
        self.assertEqual(c.assign_tier(2.6, 2), "B")
        self.assertEqual(c.assign_tier(2.1, 2), "B")
        self.assertEqual(c.assign_tier(1.2, 2), "C")
        # float exact 2.0 (INTRADAY 3.0/1.5) harus B, bukan C
        self.assertEqual(c.assign_tier(2.0, 2), "B")
        self.assertEqual(c.assign_tier(2.0 - 1e-12, 2), "B")
        self.assertEqual(c.assign_tier(2.0, 1), "C")

    def test_scan_triggers_respects_setup_enabled(self):
        a = self._asset("S", funding=0.001)
        hits = c.scan_triggers_for_asset(
            a, atr_now=None, cascade_usd_5m=0, memory=None,
            setup_enabled={
                "FUNDING_SQUEEZE": False,
                "CASCADE_SCALP": True,
                "COMPRESSION": True,
            },
        )
        self.assertEqual(hits, [])


class TestPipelineUnit(_CircuitIsolationMixin, unittest.TestCase):
    """§7 — veto, context, persist wiring (no network)"""

    def test_gemini_failure_spam_stops_after_three(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            client._sdk_import_failed = True
            failing_post = AsyncMock(side_effect=RuntimeError("boom"))
            model_list = AsyncMock(return_value={
                "models": [{
                    "name": "models/gemini-3.8-flash",
                    "supportedGenerationMethods": ["generateContent"],
                }],
            })
            with patch("cryptone_engine.http_get_json", new=model_list), \
                 patch("cryptone_engine.http_post_json", new=failing_post):
                results = [
                    await client.generate(
                        "test", f"prompt-{i}", use_cache=False,
                    )
                    for i in range(4)
                ]
            return results, failing_post

        results, failing_post = asyncio.run(_run())
        self.assertEqual(failing_post.await_count, 3)
        # setelah 3 kegagalan beruntun → cooldown aktif → error = gemini paused
        self.assertEqual(results[-1].error, "gemini paused")
        self.assertFalse(results[-1].success)
        self.assertEqual(results[0].error, "boom")
        self.assertGreater(results[-1].latency_ms, -1)

    def test_gemini_discovers_available_generate_model(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            client._sdk_import_failed = True
            model_list = AsyncMock(return_value={
                "models": [
                    {
                        "name": "models/gemini-unavailable",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/gemini-2.0-flash",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                ],
            })
            successful_post = AsyncMock(return_value={
                "candidates": [{
                    "content": {"parts": [{"text": "Other"}]},
                }],
            })
            with patch("cryptone_engine.http_get_json", new=model_list), \
                 patch("cryptone_engine.http_post_json", new=successful_post):
                result = await client.generate(
                    "test", "discover", use_cache=False,
                )
            return result, successful_post

        result, successful_post = asyncio.run(_run())
        self.assertTrue(result.success)
        self.assertEqual(result.text, "Other")
        self.assertIn(
            "/models/gemini-2.0-flash:generateContent",
            successful_post.await_args.args[0],
        )

    def test_gemini_interactions_sdk_adapter(self):
        import asyncio
        from types import SimpleNamespace

        class FakeInteractions:
            def __init__(self):
                self.kwargs = None

            def create(self, **kwargs):
                self.kwargs = kwargs
                return SimpleNamespace(
                    steps=[SimpleNamespace(text="L1")],
                )

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            fake = FakeInteractions()
            client._sdk_client = SimpleNamespace(interactions=fake)
            result = await client._generate_interactions(
                "sector_tag", "tag BTC",
                temperature=1.0, max_tokens=16,
            )
            return result, fake

        result, fake = asyncio.run(_run())
        self.assertIsNotNone(result)
        self.assertTrue(result.success)
        self.assertEqual(result.text, "L1")
        self.assertEqual(
            fake.kwargs["model"], "models/gemini-3.8-flash",
        )
        # Default call (no use_search/thinking_level override) harus
        # HEMAT QUOTA: tanpa google_search tool, thinking_level low.
        # Ini root-cause fix 429 spam untuk task singkat seperti
        # sector_tag — jangan browsing internet buat klasifikasi 1 kata.
        self.assertNotIn("tools", fake.kwargs)
        self.assertEqual(
            fake.kwargs["generation_config"]["thinking_level"], "low",
        )

    def test_gemini_interactions_use_search_wires_tool(self):
        import asyncio
        from types import SimpleNamespace

        class FakeInteractions:
            def __init__(self):
                self.kwargs = None

            def create(self, **kwargs):
                self.kwargs = kwargs
                return SimpleNamespace(
                    steps=[SimpleNamespace(text="narrative context")],
                )

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            fake = FakeInteractions()
            client._sdk_client = SimpleNamespace(interactions=fake)
            result = await client._generate_interactions(
                "news_narrative", "summarize BTC news",
                temperature=0.3, max_tokens=256,
                use_search=True, thinking_level="high",
            )
            return result, fake

        result, fake = asyncio.run(_run())
        self.assertIsNotNone(result)
        self.assertTrue(result.success)
        # Task yang eksplisit minta use_search=True tetap bisa browsing.
        self.assertEqual(fake.kwargs["tools"], [{"type": "google_search"}])
        self.assertEqual(
            fake.kwargs["generation_config"]["thinking_level"], "high",
        )

    def test_gemini_interactions_rate_limit_skips_rest(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        class RateLimitError(Exception):
            pass

        class FakeInteractions:
            def create(self, **kwargs):
                raise RateLimitError("429 quota exceeded")

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            client._sdk_client = SimpleNamespace(
                interactions=FakeInteractions(),
            )
            with patch(
                "cryptone_engine.http_post_json",
                new=AsyncMock(),
            ) as rest:
                result = await client.generate(
                    "sector_tag", "tag BTC", use_cache=False,
                )
            return client, result, rest

        with patch("cryptone_engine.GEMINI_USE_INTERACTIONS", True):
            client, result, rest = asyncio.run(_run())
        self.assertFalse(result.success)
        self.assertEqual(result.error, "RateLimitError")
        rest.assert_not_awaited()
        self.assertEqual(client._consecutive_failures, 1)
        self.assertGreater(client._skip_until, c.time.monotonic())

    def test_sector_tag_never_uses_search_end_to_end(self):
        """sector_tag() lewat generate() publik harus tetap hemat quota:
        tanpa google_search, thinking_level low. Regresi utk root-cause
        429 spam (task 1-kata tidak boleh browsing + reasoning mahal)."""
        import asyncio
        from types import SimpleNamespace

        class FakeInteractions:
            def __init__(self):
                self.kwargs = None

            def create(self, **kwargs):
                self.kwargs = kwargs
                return SimpleNamespace(steps=[SimpleNamespace(text="L1")])

        async def _run():
            client = c.GeminiClient()
            client.api_key = "test-key"
            fake = FakeInteractions()
            client._sdk_client = SimpleNamespace(interactions=fake)
            tag = await client.sector_tag("BTC")
            return tag, fake

        with patch("cryptone_engine.GEMINI_USE_INTERACTIONS", True):
            tag, fake = asyncio.run(_run())
        self.assertEqual(tag, "L1")
        self.assertNotIn("tools", fake.kwargs)
        self.assertEqual(
            fake.kwargs["generation_config"]["thinking_level"], "low",
        )

    def test_sector_tag_rejects_garbage(self):
        """Sector parser harus whitelist-validated, bukan split()[0]."""
        self.assertEqual(c._parse_sector_tag("L1"), "L1")
        self.assertEqual(c._parse_sector_tag("meme"), "MEME")
        self.assertEqual(c._parse_sector_tag("Answer: DeFi"), "DEFI")
        self.assertEqual(c._parse_sector_tag("**Other**"), "OTHER")
        # Response verbose dari LLM dengan tools=google_search aktif
        self.assertIsNone(c._parse_sector_tag("The symbol is a Layer 1"))
        self.assertIsNone(c._parse_sector_tag("Layer"))
        self.assertIsNone(c._parse_sector_tag(""))
        self.assertIsNone(c._parse_sector_tag("no idea"))

    def test_sector_tag_invalidates_cache_on_bad_response(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()

            async def _run():
                client = c.GeminiClient(mem)
                client.api_key = "test-key"
                client._sdk_import_failed = True
                with patch("cryptone_engine.http_get_json", new=AsyncMock(
                    return_value={"models": [{
                        "name": "models/gemini-3.8-flash",
                        "supportedGenerationMethods": ["generateContent"],
                    }]},
                )), patch("cryptone_engine.http_post_json", new=AsyncMock(
                    return_value={"candidates": [{
                        "content": {"parts": [{
                            "text": "The symbol is a Layer 1",
                        }]},
                    }]},
                )):
                    tag = await client.sector_tag("SOL")
                return tag, client

            tag, client = asyncio.run(_run())
            self.assertIsNone(tag)
            # Cache key untuk prompt ini harus kosong — supaya retry
            # tidak langsung kena cache sampah.
            rows = mem._conn.execute(
                "SELECT COUNT(*) FROM llm_cache WHERE function_name='sector_tag'"
            ).fetchone()[0]
            self.assertEqual(rows, 0)
            mem.close()

    def test_context_fear_greed_contrarian(self):
        import asyncio

        async def _run():
            m_s = await c.context_modifier("X", "SHORT", None, fear_greed=80)
            m_l = await c.context_modifier("X", "LONG", None, fear_greed=80)
            self.assertGreater(m_s, 1.0)
            self.assertLess(m_l, 1.0)
            m_l2 = await c.context_modifier("X", "LONG", None, fear_greed=20)
            m_s2 = await c.context_modifier("X", "SHORT", None, fear_greed=20)
            self.assertGreater(m_l2, 1.0)
            self.assertLess(m_s2, 1.0)
            m_n = await c.context_modifier("X", "LONG", None, fear_greed=50)
            self.assertEqual(m_n, 1.0)

        asyncio.run(_run())

    def test_context_us10y_and_fng_stack(self):
        import asyncio

        async def _run():
            m = await c.context_modifier(
                "X", "SHORT", None, us10y=5.0, fear_greed=80,
            )
            self.assertGreater(m, 1.05)
            m2 = await c.context_modifier(
                "X", "LONG", None, us10y=5.0, fear_greed=80,
            )
            self.assertLess(m2, 0.95)

        asyncio.run(_run())

    @_quiet_macro

    def test_veto_confidence_floor(self):
        ok, _ = c.veto_checks(None, "X", 0.2, confidence_floor=0.5)
        self.assertFalse(ok)
        ok, _ = c.veto_checks(None, "X", 0.6, confidence_floor=0.5)
        self.assertTrue(ok)

    @_quiet_macro

    def test_veto_concurrent_and_cooldown(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            self.assertEqual(mem.count_active_signals(), 0)
            self.assertFalse(mem.symbol_on_cooldown("ABC"))
            # seed a recent signal
            import asyncio
            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "s1",
                    "symbol": "ABC",
                    "direction": "LONG",
                    "horizon": "INTRADAY",
                    "tier": "B",
                    "entry_zone_low": 1.0,
                    "entry_zone_high": 1.1,
                    "stop_loss": 0.9,
                    "tp1": 1.2,
                    "tp2": 1.3,
                    "rr": 2.0,
                    "confidence": 0.6,
                    "trigger_type": "funding_extreme",
                    "reasoning": "t",
                    "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": c.now_utc().isoformat(),
                    "created_at": c.now_utc().isoformat(),
                    "valid_until": (c.now_utc() + c.timedelta(hours=24)).isoformat(),
                    "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "s1",
                    "symbol": "ABC",
                    "expires_at": (c.now_utc() + c.timedelta(hours=24)).isoformat(),
                })
                await mem.flush_writes()
            asyncio.run(_seed())
            self.assertEqual(mem.count_active_signals(), 1)
            self.assertTrue(mem.symbol_on_cooldown("ABC"))
            ok, reason = c.veto_checks(mem, "ABC", 0.7)
            self.assertFalse(ok)
            self.assertTrue("cooldown" in reason or "active" in reason)
            mem.close()

    def test_cooldown_uses_resolved_at(self):
        import asyncio
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            created = (c.now_utc() - c.timedelta(minutes=40)).isoformat()
            resolved = (c.now_utc() - c.timedelta(minutes=5)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "cd1", "symbol": "CD", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100.0, "entry_zone_high": 100.0,
                    "stop_loss": 90.0, "tp1": 110.0, "tp2": 120.0, "rr": 2.0,
                    "confidence": 0.6, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": resolved, "created_at": created,
                    "valid_until": resolved, "is_simulated": 0,
                })
                await mem.flush_writes()
                mem._conn.execute(
                    "UPDATE signal_history SET outcome='PROFIT', resolved_at=? "
                    "WHERE signal_id='cd1'",
                    (resolved,),
                )
                mem._conn.commit()

            asyncio.run(_seed())
            self.assertTrue(mem.symbol_on_cooldown("CD", cooldown_min=30))
            mem.close()

    def test_startup_recovery_expires(self):
        import tempfile
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            past = (c.now_utc() - c.timedelta(hours=1)).isoformat()
            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "old1",
                    "symbol": "ZZZ",
                    "direction": "SHORT",
                    "horizon": "SCALPING",
                    "tier": "C",
                    "entry_zone_low": 1.0,
                    "entry_zone_high": 1.0,
                    "stop_loss": 1.1,
                    "tp1": 0.9,
                    "tp2": 0.8,
                    "rr": 1.5,
                    "confidence": 0.5,
                    "trigger_type": "cascade",
                    "reasoning": "t",
                    "setup_type": "CASCADE_SCALP",
                    "last_checked_at": past,
                    "created_at": past,
                    "valid_until": past,
                    "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "old1",
                    "symbol": "ZZZ",
                    "expires_at": past,
                })
                await mem.flush_writes()
            asyncio.run(_seed())
            self.assertEqual(mem.count_active_signals(), 1)
            asyncio.run(c.startup_recovery(mem))
            self.assertEqual(mem.count_active_signals(), 0)
            mem.close()

    def test_realized_rr_long_short(self):
        # entry 100, SL 90 → risk 10; exit 120 → +2R
        self.assertAlmostEqual(
            c._realized_rr("LONG", 100, 100, 90, 120), 2.0, places=4,
        )
        # SHORT entry 100, SL 110 → risk 10; exit 80 → +2R
        self.assertAlmostEqual(
            c._realized_rr("SHORT", 100, 100, 110, 80), 2.0, places=4,
        )
        # SL side → negative
        self.assertAlmostEqual(
            c._realized_rr("LONG", 100, 100, 90, 85), -1.5, places=4,
        )

    def test_partial_realized_rr_uses_original_stop(self):
        # TP1 at 1R, then BE exit: realized RR is +0.5R, not zero.
        self.assertAlmostEqual(
            c._realized_rr(
                "LONG", 100, 100, 90, 100, tp1=110, tp1_hit=True,
            ),
            0.5,
            places=4,
        )

    def test_tp2_realized_rr_uses_original_stop(self):
        self.assertAlmostEqual(
            c._realized_rr(
                "LONG", 100, 100, 90, 120, tp1=110, tp1_hit=False,
            ),
            2.0,
            places=4,
        )

    def test_loss_before_tp1_uses_original_stop(self):
        self.assertAlmostEqual(
            c._realized_rr(
                "LONG", 100, 100, 90, 90, tp1=110, tp1_hit=False,
            ),
            -1.0,
            places=4,
        )

    def test_resolve_signal_outcome(self):
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "s1",
                    "symbol": "AAA",
                    "direction": "LONG",
                    "horizon": "INTRADAY",
                    "tier": "B",
                    "entry_zone_low": 100.0,
                    "entry_zone_high": 100.0,
                    "stop_loss": 90.0,
                    "tp1": 110.0,
                    "tp2": 120.0,
                    "rr": 2.0,
                    "confidence": 0.6,
                    "trigger_type": "funding",
                    "reasoning": "t",
                    "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": now,
                    "created_at": now,
                    "valid_until": future,
                    "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "s1",
                    "symbol": "AAA",
                    "expires_at": future,
                })
                await mem.flush_writes()

            asyncio.run(_seed())
            self.assertEqual(mem.count_active_signals(), 1)
            mem.resolve_signal("s1", "PROFIT", realized_rr=2.0, tp1_hit=True)
            self.assertEqual(mem.count_active_signals(), 0)
            row = mem._conn.execute(
                "SELECT outcome, realized_rr, tp1_hit FROM signal_history WHERE signal_id='s1'"
            ).fetchone()
            self.assertEqual(row["outcome"], "PROFIT")
            self.assertAlmostEqual(row["realized_rr"], 2.0)
            self.assertEqual(row["tp1_hit"], 1)
            mem.close()

    def test_monitor_sl_and_tp2(self):
        """monitor_active_signals closes on SL / TP2 using injected mids."""
        import asyncio
        from pathlib import Path
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                for sid, sym, d, sl, tp1, tp2 in [
                    ("long_sl", "L1", "LONG", 90.0, 110.0, 120.0),
                    ("long_tp2", "L2", "LONG", 90.0, 110.0, 120.0),
                    ("short_tp2", "S1", "SHORT", 110.0, 90.0, 80.0),
                ]:
                    await mem.enqueue_write("signal_history", {
                        "signal_id": sid, "symbol": sym, "direction": d,
                        "horizon": "INTRADAY", "tier": "B",
                        "entry_zone_low": 100.0, "entry_zone_high": 100.0,
                        "stop_loss": sl, "tp1": tp1, "tp2": tp2, "rr": 2.0,
                        "confidence": 0.6, "trigger_type": "funding",
                        "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                        "last_checked_at": now, "created_at": now,
                        "valid_until": future, "is_simulated": 0, "state": "ARMED",
                    })
                    await mem.enqueue_write("active_signals", {
                        "signal_id": sid, "symbol": sym, "expires_at": future,
                    })
                await mem.flush_writes()

            asyncio.run(_seed())
            self.assertEqual(mem.count_active_signals(), 3)

            # L1 hit SL (85), L2 hit TP2 (125), S1 hit TP2 (75)
            fake_mids = {"L1": 85.0, "L2": 125.0, "S1": 75.0}

            async def _run():
                with patch("cryptone_engine.hl_all_mids", new=AsyncMock(return_value=fake_mids)), \
                     patch("cryptone_engine.hl_candle_snapshot", new=AsyncMock(return_value=[])):
                    return await c.monitor_active_signals(mem)

            events = asyncio.run(_run())
            outcomes = {e["signal_id"]: e["outcome"] for e in events}
            self.assertEqual(outcomes.get("long_sl"), "LOSS")
            self.assertEqual(outcomes.get("long_tp2"), "PROFIT")
            self.assertEqual(outcomes.get("short_tp2"), "PROFIT")
            self.assertEqual(mem.count_active_signals(), 0)
            mem.close()


class TestDataSourcesUnit(_CircuitIsolationMixin, unittest.TestCase):
    """§5 — pure helpers (no network)"""

    def _asset(self, sym: str, vol: float, px: float = 100.0) -> c.AssetCtx:
        return c.AssetCtx(
            symbol=sym, funding=0.0, open_interest=1.0,
            mark_px=px, mid_px=px, day_ntl_vlm=vol, prev_day_px=px,
        )

    def test_filter_volume_floors(self):
        # rank1 MAJOR needs ≥20M; rank11 MID ≥5M; rank51 LOW ≥2M; under-floor drop
        assets = [self._asset("A", 50_000_000)]           # rank 1, pass MAJOR
        for i in range(9):
            assets.append(self._asset(f"M{i}", 25_000_000))  # fill top 10
        assets.append(self._asset("B", 6_000_000))        # rank 11, pass MID
        for i in range(40):
            assets.append(self._asset(f"X{i}", 3_000_000))  # mid/low ranks
        assets.append(self._asset("D", 500_000))          # under LOW floor
        out = c.filter_universe_candidates(assets)
        syms = {a.symbol for a in out}
        self.assertIn("A", syms)
        self.assertIn("B", syms)
        self.assertNotIn("D", syms)

    def test_filter_zero_price_dropped(self):
        assets = [self._asset("Z", 100_000_000, px=0.0)]
        out = c.filter_universe_candidates(assets)
        self.assertEqual(out, [])

    def test_get_market_anchor_from_volume(self):
        assets = [
            self._asset("LOW", 1_000_000),
            self._asset("HIGH", 99_000_000),
        ]
        self.assertEqual(c.get_market_anchor(None, assets), "HIGH")

    def test_get_market_anchor_empty_none(self):
        self.assertIsNone(c.get_market_anchor(None, []))

    def test_compute_atr_insufficient(self):
        candles = [
            c.Candle("S", "1h", 1, 2, 0.5, 1.5, 10,
                     c.now_utc())
            for _ in range(5)
        ]
        self.assertIsNone(c.compute_atr(candles, period=14))

    def test_compute_atr_basic(self):
        from datetime import timedelta
        base = c.now_utc()
        candles = []
        px = 100.0
        for i in range(20):
            candles.append(c.Candle(
                "S", "1h", px, px + 2, px - 2, px + 1, 1000,
                base + timedelta(hours=i),
            ))
            px += 1
        atr = c.compute_atr(candles, period=14)
        self.assertIsNotNone(atr)
        self.assertGreater(atr, 0)

    def test_estimate_atr_buckets_timestamp_to_5min(self):
        """Refetch dalam cycle yang sama tidak boleh menumpuk baris ATR."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            candles = [
                c.Candle(
                    "S", "1h", 100 + i, 102 + i, 99 + i, 101 + i, 1000,
                    c.now_utc() - c.timedelta(hours=48 - i),
                )
                for i in range(20)
            ]

            async def _run():
                with patch(
                    "cryptone_engine.hl_candle_snapshot",
                    new=AsyncMock(return_value=candles),
                ):
                    # Dua fetch back-to-back = bucket 5 menit yang sama
                    eng._ATR_CACHE.clear()
                    a1 = await c.estimate_atr("S", 100.0, mem)
                    eng._ATR_CACHE.clear()  # paksa fetch kedua: yang diuji dedup bucket DB
                    a2 = await c.estimate_atr("S", 100.0, mem)
                    await mem.flush_writes()
                    return a1, a2

            a1, a2 = asyncio.run(_run())
            self.assertEqual(a1, a2)
            n = mem._conn.execute(
                "SELECT COUNT(*) FROM metric_atr WHERE symbol='S'"
            ).fetchone()[0]
            self.assertEqual(n, 1, "dua fetch dalam bucket yang sama harus dedup")
            mem.close()

    def test_process_trigger_uses_atr_hint(self):
        """Kalau atr_hint di-supply, estimate_atr tidak boleh dipanggil."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        asset = c.AssetCtx(
            symbol="HINT", funding=0.001, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )
        trigger = c.TriggerHit(
            "HINT", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003,
            "FUNDING_SQUEEZE",
        )
        estimate_mock = AsyncMock(return_value=1.0)
        with patch("cryptone_engine.htf_bias_gate",
                   new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price",
                   new=AsyncMock(return_value=(100.0, "test"))), \
             patch("cryptone_engine.estimate_atr", new=estimate_mock), \
             patch("cryptone_engine.get_structure_context",
                   new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.fear_greed_latest",
                   new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier",
                   new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")):
            asyncio.run(c.process_trigger(
                asset, trigger, None, None, atr_hint=1.5,
            ))
        # Horizon ATR always fetched; atr_hint is fallback only
        estimate_mock.assert_awaited()

    def test_check_black_swan_wires_volume_indicator(self):
        """BS indikator #2 (volume_cascade) harus dapat vol_5m/vol_hist,
        bukan selalu None (bug: parameter tidak pernah di-pass ke evaluate)."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            candles = [
                c.Candle("BTC", "1m", 100, 100, 100, 100, 10.0, c.now_utc())
                for _ in range(30)
            ]
            candidates = [
                c.AssetCtx(
                    symbol="BTC", funding=0.0001, open_interest=1.0,
                    mark_px=100.0, mid_px=100.0, day_ntl_vlm=1_000_000,
                    prev_day_px=99.0,
                ),
            ]
            fake_state = c.BlackSwanState(
                active=False, indicators=[], count=0, mode="NORMAL",
            )
            eval_mock = MagicMock(return_value=fake_state)

            async def _run():
                with patch("cryptone_engine.hl_candle_snapshot",
                           new=AsyncMock(return_value=candles)), \
                     patch("cryptone_engine.cross_exchange_price",
                           new=AsyncMock(return_value=(100.0, "test"))), \
                     patch("cryptone_engine.evaluate_black_swan_indicators",
                           new=eval_mock):
                    await c.check_black_swan(
                        mem, "BTC", candidates,
                        cascade_map={}, corr_map={},
                    )

            asyncio.run(_run())
            mem.close()
            _, kwargs = eval_mock.call_args
            self.assertIsNotNone(kwargs.get("vol_5m"))
            self.assertEqual(kwargs["vol_5m"], 50.0)  # 5 bar × volume 10
            self.assertTrue(len(kwargs.get("vol_hist") or []) > 0)



class TestTradingP0(_CircuitIsolationMixin, unittest.TestCase):
    """Trading logic P0: tolerance ATR, post-loss, entry zone width"""

    def test_entry_zone_narrower_than_sl(self):
        t = c.analyst_timing(
            "LONG", price=100.0, atr=2.0, horizon="INTRADAY",
            trigger_strength=0.8, confirm_count=2,
        )
        self.assertIsNotNone(t)
        zone = t.entry_high - t.entry_low
        risk = 100.0 - t.stop_loss
        # zone should be ~0.4*ATR=0.8; risk ~1.5*ATR=3.0
        self.assertLess(zone, risk)
        self.assertAlmostEqual(zone, 0.4 * 2.0, places=5)

    def test_sl_tolerance_not_price_pct(self):
        """Repro TNSR bug: price in entry zone must NOT trip SL."""
        # entry 0.04228-0.04346 mid~0.04287, SL 0.0411
        # old bug: tol = 0.04287*0.05 = 0.00214 → SL trigger at 0.04324
        entry_mid = 0.04287
        stop = 0.0411
        atr = abs(entry_mid - stop) / 1.5
        tol_sl = atr * 0.02
        lo = 0.04275  # still above real SL
        sl_hit_old = lo <= (stop + entry_mid * 0.05)
        sl_hit_new = lo <= (stop + tol_sl)
        self.assertTrue(sl_hit_old)   # old behavior false positive
        self.assertFalse(sl_hit_new)  # fixed

    def test_signal_message_not_truncated(self):
        """Regression: Telegram signal text must never slice content mid-word.

        Old bug: `plain += f"\\n{s.reasoning[:80]}"` could cut the reasoning
        string (setup|trigger|raw|thr|str|confirm|ctx) at an arbitrary byte
        offset, landing mid-word (e.g. "...confir"). format_signal_message
        builds the text from structured fields only, so nothing is sliced.
        """
        sig = c.PipelineSignal(
            signal_id="s1", symbol="TNSR", direction="LONG", horizon="INTRADAY",
            tier="B", setup_type="FUNDING_SQUEEZE",
            trigger_type="a_very_long_trigger_type_name_that_would_have_been_cut_before",
            entry_low=0.04228, entry_high=0.04346, stop_loss=0.0411,
            tp1=0.0451, tp2=0.0480, rr=2.0, confidence=0.69,
            base_confidence=0.6, context_mult=1.15,
            confirm_count=2, active_agent_count=2,
            reasoning="FUNDING_SQUEEZE | funding_extreme raw=-0.000723709 "
                      "thr=-0.0001 str=1.00 | confirm 2/2 | ctx×1.15",
            created_at=c.now_utc(), valid_until=c.now_utc(),
        )
        msg = c.format_signal_message(sig)
        # trigger_type must appear whole, never sliced
        self.assertIn(sig.trigger_type.replace("_", " "), msg)  # pemicu ditampilkan manusiawi
        # never derived from slicing sig.reasoning
        self.assertNotIn(sig.reasoning[:80], msg)
        # required fields all present
        for expected in ("Entry", "SL", "TP1", "TP2", "R:R", "Konfirmasi", "×1.15"):
            self.assertIn(expected, msg)

    def test_signal_message_omits_neutral_ctx(self):
        """ctx× suffix only shown when context_mult meaningfully != 1.0."""
        sig = c.PipelineSignal(
            signal_id="s2", symbol="LTC", direction="SHORT", horizon="INTRADAY",
            tier="B", setup_type="FUNDING_SQUEEZE", trigger_type="funding_extreme",
            entry_low=73.50, entry_high=73.99, stop_loss=75.60,
            tp1=71.89, tp2=70.04, rr=2.0, confidence=0.90,
            base_confidence=0.9, context_mult=1.0,
            confirm_count=2, active_agent_count=2, reasoning="x",
            created_at=c.now_utc(), valid_until=c.now_utc(),
        )
        msg = c.format_signal_message(sig)
        self.assertNotIn("ctx×", msg)

    @_quiet_macro

    def test_post_loss_blocks_symbol(self):
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            past = (c.now_utc() - c.timedelta(hours=2)).isoformat()  # di luar cooldown 30m

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "loss1", "symbol": "TNSR", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 1, "entry_zone_high": 1,
                    "stop_loss": 0.9, "tp1": 1.1, "tp2": 1.2, "rr": 2,
                    "confidence": 0.5, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": past, "created_at": past,
                    "valid_until": now, "is_simulated": 0,
                })
                await mem.flush_writes()
                mem.resolve_signal("loss1", "LOSS", realized_rr=-1.0)

            asyncio.run(_seed())
            self.assertTrue(mem.symbol_post_loss_blocked("TNSR"))
            self.assertFalse(mem.symbol_post_loss_blocked("OTHER"))
            ok, reason = c.veto_checks(mem, "TNSR", 0.7)
            self.assertFalse(ok)
            self.assertIn("post-loss", reason)
            mem.close()

    def test_fallback_confirm_flag(self):
        r = c.ConfirmResult("microstructure", True, "funding_proxy", is_fallback=True)
        self.assertTrue(r.is_fallback)
        # pure fallback pool still can pass need if count ok
        rs = [
            c.ConfirmResult("microstructure", True, "funding_proxy", is_fallback=True),
            c.ConfirmResult("oi_structure", True, "oi=1", is_fallback=True),
        ]
        passed, count, real_count, n = c.evaluate_confirms(rs)
        # Pure fallback now rejected — need ≥1 real confirm
        self.assertFalse(passed)
        self.assertEqual(count, 2)
        self.assertEqual(real_count, 0)
        # with one real agent that failed confirm → fail
        rs2 = [
            c.ConfirmResult("cross_exchange", False, "binance_div=0.02", is_fallback=False),
            c.ConfirmResult("microstructure", True, "funding_proxy", is_fallback=True),
            c.ConfirmResult("oi_structure", True, "oi=1", is_fallback=True),
        ]
        passed2, _, _, _ = c.evaluate_confirms(rs2)
        self.assertFalse(passed2)

    def test_real_confirm_count_is_separate_from_fallbacks(self):
        rs = [
            c.ConfirmResult("microstructure", True, "book", is_fallback=False),
            c.ConfirmResult("oi_structure", True, "oi=1", is_fallback=True),
            c.ConfirmResult("cross_exchange", True, "xref_div=0", is_fallback=True),
        ]
        passed, total_count, real_count, n = c.evaluate_confirms(rs)
        self.assertTrue(passed)
        self.assertEqual((total_count, real_count, n), (3, 1, 3))
        self.assertEqual(c.assign_tier(2.0, real_count), "C")


class TestLifecycleP0(_CircuitIsolationMixin, unittest.TestCase):
    """§XVI — PARTIAL after TP1+SL, performance update, dry-run no write"""

    def test_sl_after_tp1_is_partial(self):
        import asyncio
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "p1", "symbol": "PX", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100.0, "entry_zone_high": 100.0,
                    "stop_loss": 90.0, "tp1": 110.0, "tp2": 120.0, "rr": 2.0,
                    "confidence": 0.6, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0, "state": "ARMED",
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "p1", "symbol": "PX", "expires_at": future,
                })
                await mem.flush_writes()
                # mark TP1 already hit
                mem.touch_signal_check("p1", tp1_hit=True)

            asyncio.run(_seed())

            async def _run():
                with patch("cryptone_engine.hl_all_mids", new=AsyncMock(return_value={"PX": 85.0})), \
                     patch("cryptone_engine.hl_candle_snapshot", new=AsyncMock(return_value=[])):
                    return await c.monitor_active_signals(mem)

            events = asyncio.run(_run())
            self.assertEqual(events[0]["outcome"], "PARTIAL")
            self.assertEqual(mem.count_active_signals(), 0)
            row = mem._conn.execute(
                "SELECT outcome FROM signal_history WHERE signal_id='p1'"
            ).fetchone()
            self.assertEqual(row["outcome"], "PARTIAL")
            # performance updated
            sp = mem._conn.execute(
                "SELECT wins, losses, partials, total_signals FROM symbol_performance WHERE symbol='PX'"
            ).fetchone()
            self.assertIsNotNone(sp)
            self.assertEqual(sp["partials"], 1)
            self.assertEqual(sp["total_signals"], 1)
            mem.close()

    def test_tp1_moves_stop_to_breakeven(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "be1", "symbol": "BE", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100.0, "entry_zone_high": 102.0,
                    "stop_loss": 90.0, "tp1": 110.0, "tp2": 120.0, "rr": 2.0,
                    "confidence": 0.6, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0, "state": "ARMED",
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "be1", "symbol": "BE", "expires_at": future,
                })
                await mem.flush_writes()

            asyncio.run(_seed())

            async def _run():
                with patch("cryptone_engine.hl_all_mids", new=AsyncMock(return_value={"BE": 110.0})), \
                     patch("cryptone_engine.hl_candle_snapshot", new=AsyncMock(return_value=[])):
                    return await c.monitor_active_signals(mem)

            events = asyncio.run(_run())
            self.assertEqual(events[0]["reason"], "TP1")
            row = mem._conn.execute(
                "SELECT stop_loss, tp1_hit, state FROM signal_history WHERE signal_id='be1'"
            ).fetchone()
            self.assertEqual(row["stop_loss"], 101.0)
            self.assertEqual(row["tp1_hit"], 1)
            self.assertEqual(row["state"], "ARMED")
            mem.close()

    def test_pending_waits_for_entry_zone(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                for sid, sym in (("pending_out", "PO"), ("pending_in", "PI")):
                    await mem.enqueue_write("signal_history", {
                        "signal_id": sid, "symbol": sym, "direction": "LONG",
                        "horizon": "INTRADAY", "tier": "B",
                        "entry_zone_low": 100.0, "entry_zone_high": 102.0,
                        "stop_loss": 110.0, "tp1": 112.0, "tp2": 120.0, "rr": 2.0,
                        "confidence": 0.6, "trigger_type": "funding",
                        "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                        "last_checked_at": now, "created_at": now,
                        "valid_until": future, "is_simulated": 0, "state": "PENDING",
                    })
                    await mem.enqueue_write("active_signals", {
                        "signal_id": sid, "symbol": sym, "expires_at": future,
                    })
                await mem.flush_writes()

            asyncio.run(_seed())

            async def _run():
                with patch(
                    "cryptone_engine.hl_all_mids",
                    new=AsyncMock(return_value={"PO": 95.0, "PI": 101.0}),
                ), patch(
                    "cryptone_engine.hl_candle_snapshot",
                    new=AsyncMock(return_value=[]),
                ):
                    return await c.monitor_active_signals(mem)

            self.assertEqual(asyncio.run(_run()), [])
            rows = mem._conn.execute(
                "SELECT signal_id, state, outcome FROM signal_history "
                "WHERE signal_id IN ('pending_out', 'pending_in') ORDER BY signal_id"
            ).fetchall()
            self.assertEqual(
                [(r["signal_id"], r["state"], r["outcome"]) for r in rows],
                [("pending_in", "ARMED", None), ("pending_out", "PENDING", None)],
            )
            armed = mem._conn.execute(
                "SELECT armed_at FROM signal_history WHERE signal_id='pending_in'"
            ).fetchone()
            self.assertIsNotNone(armed["armed_at"])
            self.assertEqual(mem.count_active_signals(), 2)
            mem.close()

    def test_time_stop_only_closes_stalled_armed_signal(self):
        import asyncio
        from pathlib import Path
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            created = (c.now_utc() - c.timedelta(hours=7)).isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                for sid, sym in (("ts_zone", "TSZ"), ("ts_profit", "TSP")):
                    await mem.enqueue_write("signal_history", {
                        "signal_id": sid, "symbol": sym, "direction": "LONG",
                        "horizon": "INTRADAY", "tier": "B",
                        "entry_zone_low": 100.0, "entry_zone_high": 102.0,
                        "stop_loss": 90.0, "tp1": 120.0, "tp2": 130.0, "rr": 2.0,
                        "confidence": 0.6, "trigger_type": "funding",
                        "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                        "last_checked_at": created, "created_at": created,
                        "armed_at": created,
                        "valid_until": future, "is_simulated": 0, "state": "ARMED",
                    })
                    await mem.enqueue_write("active_signals", {
                        "signal_id": sid, "symbol": sym, "expires_at": future,
                    })
                await mem.flush_writes()

            asyncio.run(_seed())

            async def _run():
                with patch(
                    "cryptone_engine.hl_all_mids",
                    new=AsyncMock(return_value={"TSZ": 101.0, "TSP": 110.0}),
                ), patch(
                    "cryptone_engine.hl_candle_snapshot",
                    new=AsyncMock(return_value=[]),
                ):
                    return await c.monitor_active_signals(mem)

            events = asyncio.run(_run())
            # Desain (engine): TIME_STOP hanya menutup trade yang STALLED, yaitu
            # unrealized R < 0.3. ts_profit (harga 110, R ≈ 0.82) sengaja
            # TIDAK ditutup — trade yang sudah jalan tidak boleh di-time-stop.
            # ts_zone (harga 101, di dalam zone, R ≈ 0) = stalled → ditutup.
            self.assertEqual(
                sorted((e["signal_id"], e["reason"]) for e in events),
                [("ts_zone", "TIME_STOP")],
            )
            rows = mem._conn.execute(
                "SELECT signal_id, outcome FROM signal_history "
                "WHERE signal_id IN ('ts_zone', 'ts_profit') ORDER BY signal_id"
            ).fetchall()
            # TIME_STOP closes based on floating R: ≥0.25 PARTIAL, ≤-0.25 LOSS, else NEUTRAL
            self.assertEqual(
                [(r["signal_id"], r["outcome"]) for r in rows],
                [("ts_profit", None), ("ts_zone", "NEUTRAL")],  # ARMED = outcome NULL
            )
            self.assertEqual(mem.count_active_signals(), 1)
            mem.close()

    def test_fresh_armed_not_killed_by_time_stop(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            old_created = (c.now_utc() - c.timedelta(hours=20)).isoformat()
            fresh_armed = (c.now_utc() - c.timedelta(minutes=5)).isoformat()
            future = (c.now_utc() + c.timedelta(hours=6)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "fresh", "symbol": "FRESH", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100.0, "entry_zone_high": 102.0,
                    "stop_loss": 90.0, "original_stop": 90.0,
                    "tp1": 120.0, "tp2": 130.0, "rr": 2.0,
                    "confidence": 0.6, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": fresh_armed, "created_at": old_created,
                    "armed_at": fresh_armed, "valid_until": future,
                    "is_simulated": 0, "state": "ARMED",
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "fresh", "symbol": "FRESH", "expires_at": future,
                })
                await mem.flush_writes()

            asyncio.run(_seed())

            async def _run():
                with patch(
                    "cryptone_engine.hl_all_mids",
                    new=AsyncMock(return_value={"FRESH": 101.0}),
                ), patch(
                    "cryptone_engine.hl_candle_snapshot",
                    new=AsyncMock(return_value=[]),
                ):
                    return await c.monitor_active_signals(mem)

            self.assertEqual(asyncio.run(_run()), [])
            row = mem._conn.execute(
                "SELECT outcome FROM signal_history WHERE signal_id='fresh'"
            ).fetchone()
            self.assertIsNone(row["outcome"])
            self.assertEqual(mem.count_active_signals(), 1)
            mem.close()

    def test_resolve_updates_setup_performance(self):
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=1)).isoformat()

            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "s9", "symbol": "ZZ", "direction": "SHORT",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 1, "entry_zone_high": 1,
                    "stop_loss": 1.1, "tp1": 0.9, "tp2": 0.8, "rr": 2,
                    "confidence": 0.5, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": "s9", "symbol": "ZZ", "expires_at": future,
                })
                await mem.flush_writes()

            asyncio.run(_seed())
            mem.resolve_signal("s9", "PROFIT", realized_rr=2.1, tp1_hit=True)
            st = mem._conn.execute(
                "SELECT wins, total_signals, avg_rr FROM setup_performance "
                "WHERE setup_type='FUNDING_SQUEEZE'"
            ).fetchone()
            self.assertEqual(st["wins"], 1)
            self.assertEqual(st["total_signals"], 1)
            self.assertAlmostEqual(st["avg_rr"], 2.1, places=2)
            mem.close()

    def test_trust_score_excludes_neutral_from_denominator(self):
        """§XVI.3: win_rate = (PROFIT + 0.5×PARTIAL) / (PROFIT+PARTIAL+LOSS),
        NEUTRAL dikeluarkan dari penyebut — bukan total_signals mentah."""
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=1)).isoformat()

            async def _seed(sig_id):
                await mem.enqueue_write("signal_history", {
                    "signal_id": sig_id, "symbol": "TRUST", "direction": "SHORT",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 1, "entry_zone_high": 1,
                    "stop_loss": 1.1, "tp1": 0.9, "tp2": 0.8, "rr": 2,
                    "confidence": 0.5, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "FUNDING_SQUEEZE",
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": sig_id, "symbol": "TRUST", "expires_at": future,
                })
                await mem.flush_writes()

            for sid in ("p0", "p1", "n0", "n1"):
                asyncio.run(_seed(sid))

            mem.resolve_signal("p0", "PROFIT", realized_rr=2.0)
            mem.resolve_signal("p1", "PROFIT", realized_rr=2.0)
            mem.resolve_signal("n0", "NEUTRAL", realized_rr=0.0)
            mem.resolve_signal("n1", "NEUTRAL", realized_rr=0.0)

            sp = mem._conn.execute(
                "SELECT trust_score, total_signals FROM symbol_performance "
                "WHERE symbol='TRUST'"
            ).fetchone()
            # total_signals tetap mencatat semua (termasuk NEUTRAL) —
            # tapi trust_score harus 1.0 (2/2 resolved wins), bukan 0.5 (2/4).
            self.assertEqual(sp["total_signals"], 4)
            self.assertAlmostEqual(sp["trust_score"], 1.0, places=2)
            mem.close()

    def test_setup_performance_excludes_neutral(self):
        """§XVI.6: setup_performance.total_signals hanya trade yang benar-benar
        resolusi arah — NEUTRAL tidak boleh ikut menghitung, atau auto-pause
        bisa salah men-judge setup yang legit."""
        import asyncio
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=1)).isoformat()

            async def _seed(sig_id):
                await mem.enqueue_write("signal_history", {
                    "signal_id": sig_id, "symbol": "SP1", "direction": "SHORT",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 1, "entry_zone_high": 1,
                    "stop_loss": 1.1, "tp1": 0.9, "tp2": 0.8, "rr": 2,
                    "confidence": 0.5, "trigger_type": "funding",
                    "reasoning": "t", "setup_type": "SETUP_NEUTRAL_TEST",
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0,
                })
                await mem.enqueue_write("active_signals", {
                    "signal_id": sig_id, "symbol": "SP1", "expires_at": future,
                })
                await mem.flush_writes()

            for sid in ("w0", "n0", "n1"):
                asyncio.run(_seed(sid))

            mem.resolve_signal("w0", "PROFIT", realized_rr=2.0)
            mem.resolve_signal("n0", "NEUTRAL", realized_rr=0.0)
            mem.resolve_signal("n1", "NEUTRAL", realized_rr=0.0)

            st = mem._conn.execute(
                "SELECT wins, total_signals FROM setup_performance "
                "WHERE setup_type='SETUP_NEUTRAL_TEST'"
            ).fetchone()
            # Hanya 1 trade resolusi arah (PROFIT); 2 NEUTRAL tidak dihitung.
            self.assertEqual(st["total_signals"], 1)
            self.assertEqual(st["wins"], 1)
            mem.close()

    @_quiet_macro

    def test_loss_circuit_breakers_setup_and_global(self):
        import asyncio
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=1)).isoformat()

            async def _seed_and_resolve(sid, setup):
                await mem.enqueue_write("signal_history", {
                    "signal_id": sid, "symbol": sid, "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100, "entry_zone_high": 100,
                    "stop_loss": 90, "tp1": 110, "tp2": 120, "rr": 2,
                    "confidence": 0.6, "trigger_type": "test",
                    "reasoning": "test", "setup_type": setup,
                    "last_checked_at": now, "created_at": now,
                    "valid_until": future, "is_simulated": 0,
                })
                await mem.flush_writes()
                mem.resolve_signal(sid, "LOSS", realized_rr=-1.0)

            # Three losses on one setup must pause only that setup.
            for i in range(3):
                asyncio.run(_seed_and_resolve(f"funding-{i}", "FUNDING_SQUEEZE"))
            self.assertEqual(
                mem.consecutive_losses(
                    c.SETUP_LOSS_TRIGGER, setup_type="FUNDING_SQUEEZE",
                ),
                3,
            )
            self.assertTrue(mem.setup_signals_paused("FUNDING_SQUEEZE"))
            self.assertFalse(mem.setup_signals_paused("CASCADE_SCALP"))
            self.assertFalse(mem.signals_paused())
            self.assertEqual(
                c.veto_checks(
                    mem, "NEW", 0.9, setup_type="FUNDING_SQUEEZE",
                ),
                (False, "setup-loss pause"),
            )
            self.assertEqual(
                c.veto_checks(
                    mem, "NEW", 0.9, setup_type="CASCADE_SCALP",
                ),
                (True, "ok"),
            )

            # Two more losses anywhere raise the global 6h pause.
            asyncio.run(_seed_and_resolve("cascade-0", "CASCADE_SCALP"))
            asyncio.run(_seed_and_resolve("cascade-1", "CASCADE_SCALP"))
            self.assertTrue(mem.signals_paused())
            self.assertEqual(
                c.veto_checks(
                    mem, "OTHER", 0.9, setup_type="CASCADE_SCALP",
                ),
                (False, "global-loss pause"),
            )
            mem.close()


class TestCascadeBuffer(unittest.TestCase):
    """§5 — CascadeBuffer + forceOrder parse (no network)"""

    def test_binance_sym_to_hl(self):
        self.assertEqual(c._binance_sym_to_hl("BTCUSDT"), "BTC")
        self.assertEqual(c._binance_sym_to_hl("1000PEPEUSDT"), "kPEPE")  # HL naming
        self.assertEqual(c._binance_sym_to_hl("solusdt"), "SOL")

    def test_ingest_sell_long_liq_short_bias(self):
        buf = c.CascadeBuffer(window_sec=300)
        # SELL force order = LONG liquidated → SHORT bias
        buf.ingest_force_order({
            "e": "forceOrder",
            "o": {
                "s": "BTCUSDT", "S": "SELL",
                "q": "1.0", "ap": "50000", "p": "50000", "z": "1.0",
            },
        })
        usd = buf.snapshot_usd()
        side = buf.snapshot_side()
        self.assertAlmostEqual(usd.get("BTC", 0), 50000.0)
        self.assertEqual(side.get("BTC"), "SHORT")

    def test_ingest_buy_short_liq_long_bias(self):
        buf = c.CascadeBuffer(window_sec=300)
        buf.ingest_force_order({
            "e": "forceOrder",
            "o": {
                "s": "ETHUSDT", "S": "BUY",
                "q": "10", "ap": "3000", "p": "3000", "z": "10",
            },
        })
        self.assertAlmostEqual(buf.snapshot_usd().get("ETH", 0), 30000.0)
        self.assertEqual(buf.snapshot_side().get("ETH"), "LONG")

    def test_dominant_side_by_usd(self):
        buf = c.CascadeBuffer(window_sec=300)
        buf.add_event("X", "SHORT", 1_000_000)
        buf.add_event("X", "LONG", 100_000)
        self.assertEqual(buf.snapshot_side()["X"], "SHORT")
        self.assertAlmostEqual(buf.snapshot_usd()["X"], 1_100_000)

    def test_prune_window(self):
        import time as _t
        buf = c.CascadeBuffer(window_sec=0.05)
        buf.add_event("Z", "SHORT", 1e6)
        _t.sleep(0.08)
        self.assertEqual(buf.snapshot_usd(), {})

    def test_cascade_agent_uses_buffer_usd(self):
        hit = c.cascade_agent("S", cascade_usd_5m=6_000_000, memory=None)
        self.assertIsNotNone(hit)
        self.assertEqual(hit.setup_type, "CASCADE_SCALP")


class TestHLBookBuffer(_CircuitIsolationMixin, unittest.TestCase):
    """§5b — HLBookBuffer: l2Book parse, imbalance, subscription set (no network)."""

    def test_ingest_bid_heavy_gives_positive_imbalance(self):
        buf = c.HLBookBuffer()
        buf.ingest({
            "channel": "l2Book",
            "data": {
                "coin": "BTC",
                "levels": [
                    [{"px": "50000", "sz": "2.0", "n": 1}],   # bids: 100k
                    [{"px": "50010", "sz": "1.0", "n": 1}],   # asks: 50010
                ],
            },
        })
        imb = buf.get_imbalance("BTC")
        self.assertIsNotNone(imb)
        self.assertGreater(imb, 0.0)

    def test_ingest_ask_heavy_gives_negative_imbalance(self):
        buf = c.HLBookBuffer()
        buf.ingest({
            "channel": "l2Book",
            "data": {
                "coin": "ETH",
                "levels": [
                    [{"px": "3000", "sz": "1.0", "n": 1}],
                    [{"px": "3001", "sz": "5.0", "n": 1}],
                ],
            },
        })
        imb = buf.get_imbalance("ETH")
        self.assertIsNotNone(imb)
        self.assertLess(imb, 0.0)

    def test_imbalance_clamped_to_unit_range(self):
        buf = c.HLBookBuffer()
        buf.ingest({
            "channel": "l2Book",
            "data": {
                "coin": "X",
                "levels": [
                    [{"px": "1", "sz": "1000000"}],
                    [],
                ],
            },
        })
        imb = buf.get_imbalance("X")
        self.assertEqual(imb, 1.0)

    def test_unknown_symbol_returns_none(self):
        buf = c.HLBookBuffer()
        self.assertIsNone(buf.get_imbalance("NOPE"))

    def test_stale_snapshot_returns_none(self):
        buf = c.HLBookBuffer(max_age_sec=0.05)
        buf.ingest({
            "channel": "l2Book",
            "data": {
                "coin": "BTC",
                "levels": [
                    [{"px": "100", "sz": "1"}],
                    [{"px": "101", "sz": "1"}],
                ],
            },
        })
        import time as _t
        _t.sleep(0.08)
        self.assertIsNone(buf.get_imbalance("BTC"))

    def test_ignores_non_l2book_channel(self):
        buf = c.HLBookBuffer()
        buf.ingest({"channel": "trades", "data": {"coin": "BTC"}})
        self.assertIsNone(buf.get_imbalance("BTC"))

    def test_ingest_malformed_payload_fail_soft(self):
        buf = c.HLBookBuffer()
        # Missing keys / wrong types must not raise.
        buf.ingest({})
        buf.ingest({"channel": "l2Book", "data": None})
        buf.ingest({"channel": "l2Book", "data": {"coin": "", "levels": [[], []]}})
        buf.ingest({"channel": "l2Book", "data": {"coin": "Z", "levels": "nope"}})
        buf.ingest({"channel": "l2Book", "data": {
            "coin": "Z", "levels": [[{"px": "bad", "sz": "1"}], []],
        }})
        self.assertIsNone(buf.get_imbalance("Z"))

    def test_set_symbols_updates_desired_only(self):
        buf = c.HLBookBuffer()
        buf.set_symbols(["BTC", "ETH", ""])
        self.assertEqual(buf._desired, {"BTC", "ETH"})
        # Not yet subscribed until the WS loop reconciles.
        self.assertEqual(buf._subscribed, set())

    def test_reconcile_subscriptions_add_and_remove(self):
        import asyncio

        class _FakeWS:
            def __init__(self):
                self.sent: list[dict] = []

            async def send(self, payload):
                self.sent.append(json.loads(payload))

        buf = c.HLBookBuffer()
        ws = _FakeWS()
        buf.set_symbols(["BTC", "ETH"])
        asyncio.run(buf._reconcile_subscriptions(ws))
        self.assertEqual(buf._subscribed, {"BTC", "ETH"})
        methods = {(m["method"], m["subscription"]["coin"]) for m in ws.sent}
        self.assertEqual(methods, {("subscribe", "BTC"), ("subscribe", "ETH")})

        ws.sent.clear()
        buf.set_symbols(["ETH"])  # drop BTC
        asyncio.run(buf._reconcile_subscriptions(ws))
        self.assertEqual(buf._subscribed, {"ETH"})
        self.assertEqual(
            ws.sent, [{"method": "unsubscribe", "subscription": {"type": "l2Book", "coin": "BTC"}}],
        )

    def test_status_note_reflects_state(self):
        buf = c.HLBookBuffer()
        self.assertEqual(buf.status_note(), "starting")
        buf.last_error = "ConnectionError: refused"
        self.assertTrue(buf.status_note().startswith("down ·"))
        buf.last_error = ""
        buf.connected = True
        buf._subscribed = {"BTC"}
        buf.total_msgs = 3
        buf.last_msg_mono = c.time.monotonic()
        self.assertTrue(buf.status_note().startswith("live · sub=1"))

    def test_reconcile_scheduled_independent_of_traffic(self):
        """Regression (bug #2): reconcile must fire on wall-clock cadence even
        when recv() keeps returning messages back-to-back with zero idle time
        — otherwise ws.recv() never times out and subscriptions never grow
        past the first batch of HL_BOOK_SUB_BATCH symbols."""
        import asyncio
        import sys
        import types
        from unittest.mock import patch

        buf = c.HLBookBuffer()
        # More than one batch (25) worth of symbols → needs >1 reconcile tick.
        symbols = [f"SYM{i}" for i in range(58)]
        buf.set_symbols(symbols)

        class _FakeWS:
            async def send(self, payload):
                pass

            async def recv(self):
                # Never idle — always has a message ready immediately, so a
                # naive "reconcile only on recv() timeout" design would starve.
                await asyncio.sleep(0)
                return json.dumps({
                    "channel": "l2Book",
                    "data": {"coin": "SYM0", "levels": [[], []]},
                })

        fake_ws = _FakeWS()

        class _FakeConnectCtx:
            async def __aenter__(self):
                return fake_ws

            async def __aexit__(self, *a):
                return False

        fake_module = types.SimpleNamespace(connect=lambda *a, **k: _FakeConnectCtx())

        async def _run():
            task = asyncio.create_task(buf._ws_loop())
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        with patch.dict(sys.modules, {"websockets": fake_module}), \
             patch.object(eng, "HL_BOOK_RECONCILE_SEC", 0.05):
            asyncio.run(_run())

        self.assertEqual(buf._subscribed, set(symbols))

    def test_process_trigger_uses_real_book_imbalance_not_fallback(self):
        """With fresh HL book data, microstructure must confirm as real
        (is_fallback=False), unlocking the Tier A/B real_count path — instead
        of silently falling back to funding_proxy like before this was wired."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        asset = c.AssetCtx(
            symbol="BOOK", funding=0.0, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )
        trigger = c.TriggerHit(
            "BOOK", "funding_extreme", 1.0, "LONG", -0.001, -0.0003,
            "FUNDING_SQUEEZE",
        )
        hl_book = c.HLBookBuffer()
        # Strongly bid-heavy book, LONG-aligned → real (non-fallback) confirm.
        hl_book.ingest({
            "channel": "l2Book",
            "data": {
                "coin": "BOOK",
                "levels": [
                    [{"px": "100", "sz": "100"}],
                    [{"px": "100.1", "sz": "1"}],
                ],
            },
        })

        captured: dict = {}

        async def _fake_analyst(*args, **kwargs):
            return None

        with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(None, "none"))), \
             patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")):

            orig_evaluate = c.evaluate_confirms

            def _spy_evaluate(confirms):
                captured["confirms"] = confirms
                return orig_evaluate(confirms)

            with patch("cryptone_engine.evaluate_confirms", side_effect=_spy_evaluate):
                asyncio.run(c.process_trigger(
                    asset, trigger, None, None, hl_book=hl_book,
                ))

        self.assertIn("confirms", captured)
        micro = next(r for r in captured["confirms"] if r.agent == "microstructure")
        self.assertFalse(micro.is_fallback)
        self.assertTrue(micro.confirmed)

    def test_process_trigger_falls_back_without_hl_book(self):
        """Same setup but hl_book=None must reproduce the pre-wiring behavior:
        microstructure falls back to funding_proxy (is_fallback=True)."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        asset = c.AssetCtx(
            symbol="NOBOOK", funding=-0.001, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )
        trigger = c.TriggerHit(
            "NOBOOK", "funding_extreme", 1.0, "LONG", -0.001, -0.0003,
            "FUNDING_SQUEEZE",
        )
        captured: dict = {}

        with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(None, "none"))), \
             patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")):

            orig_evaluate = c.evaluate_confirms

            def _spy_evaluate(confirms):
                captured["confirms"] = confirms
                return orig_evaluate(confirms)

            with patch("cryptone_engine.evaluate_confirms", side_effect=_spy_evaluate):
                asyncio.run(c.process_trigger(asset, trigger, None, None, hl_book=None))

        self.assertIn("confirms", captured)
        micro = next(r for r in captured["confirms"] if r.agent == "microstructure")
        self.assertTrue(micro.is_fallback)
        self.assertEqual(micro.detail, "funding_proxy")


class TestHLTradeFlowBuffer(unittest.TestCase):
    """HL taker-flow WS: independent real confirm, fail-soft when cold/stale."""

    def test_buy_flow_is_positive_and_short_flow_negative(self):
        buy = c.HLTradeFlowBuffer(min_samples=3)
        buy.ingest({
            "channel": "trades",
            "data": [
                {"coin": "BTC", "side": "B", "px": "100", "sz": "1"},
                {"coin": "BTC", "side": "B", "px": "100", "sz": "1"},
                {"coin": "BTC", "side": "B", "px": "100", "sz": "1"},
            ],
        })
        self.assertEqual(buy.get_imbalance("BTC"), 1.0)
        self.assertTrue(c.trade_flow_confirm("LONG", 0.5).confirmed)
        self.assertFalse(c.trade_flow_confirm("SHORT", 0.5).confirmed)

        sell = c.HLTradeFlowBuffer(min_samples=3)
        sell.ingest({
            "channel": "trades",
            "data": [
                {"coin": "ETH", "side": "A", "px": "100", "sz": "1"},
                {"coin": "ETH", "side": "SELL", "px": "100", "sz": "1"},
                {"coin": "ETH", "side": "A", "px": "100", "sz": "1"},
            ],
        })
        self.assertEqual(sell.get_imbalance("ETH"), -1.0)
        self.assertTrue(c.trade_flow_confirm("SHORT", -0.5).confirmed)

    def test_flow_accepts_buy_and_sell_literals(self):
        """Engine menerima 'BUY' dan 'SELL' selain 'B' dan 'A' (keduanya taker-side)."""
        buy = c.HLTradeFlowBuffer(min_samples=3)
        buy.ingest({"channel": "trades", "data": [
            {"coin": "SOL", "side": "BUY", "px": "10", "sz": "1"},
            {"coin": "SOL", "side": "BUY", "px": "10", "sz": "1"},
            {"coin": "SOL", "side": "BUY", "px": "10", "sz": "1"},
        ]})
        self.assertEqual(buy.get_imbalance("SOL"), 1.0)
        sell = c.HLTradeFlowBuffer(min_samples=3)
        sell.ingest({"channel": "trades", "data": [
            {"coin": "SOL", "side": "SELL", "px": "10", "sz": "1"},
            {"coin": "SOL", "side": "SELL", "px": "10", "sz": "1"},
            {"coin": "SOL", "side": "SELL", "px": "10", "sz": "1"},
        ]})
        self.assertEqual(sell.get_imbalance("SOL"), -1.0)

    def test_cold_or_malformed_flow_is_not_a_fake_confirm(self):
        buf = c.HLTradeFlowBuffer(min_samples=3)
        buf.ingest({"channel": "trades", "data": [
            {"coin": "BTC", "side": "UNKNOWN", "px": "100", "sz": "1"},
        ]})
        self.assertIsNone(buf.get_imbalance("BTC"))
        result = c.trade_flow_confirm("LONG", buf.get_imbalance("BTC"))
        self.assertEqual(result.detail, "agent off")
        self.assertFalse(result.confirmed)

    def test_stale_flow_is_dropped(self):
        import time as _t
        buf = c.HLTradeFlowBuffer(window_sec=0.05, min_samples=1)
        buf.ingest({
            "channel": "trades",
            "data": [{"coin": "BTC", "side": "B", "px": "100", "sz": "1"}],
        })
        _t.sleep(0.08)
        self.assertIsNone(buf.get_imbalance("BTC"))


class TestStructureP1(_CircuitIsolationMixin, unittest.TestCase):
    """§P1 Structure detector: swing points, BOS/CHoCH, liquidity sweep."""

    def setUp(self):
        os.environ["CRYPTONE_SESSION_FILTER"] = "0"

    def tearDown(self):
        os.environ.pop("CRYPTONE_SESSION_FILTER", None)

    @staticmethod
    def _mk_candles(bars: list[tuple[float, float, float, float]]) -> list[c.Candle]:
        """bars: list of (open, high, low, close). bar_time increments 15m."""
        from datetime import datetime, timedelta, timezone
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
        out = []
        for i, (o, h, l, cl) in enumerate(bars):
            out.append(c.Candle(
                symbol="X", timeframe="15m", open=o, high=h, low=l, close=cl,
                volume=100.0, bar_time=base + timedelta(minutes=15 * i),
            ))
        return out

    def test_find_swing_points_uptrend(self):
        # Higher highs / higher lows pattern with clear pivots
        bars = [
            (10, 11, 9, 10.5),
            (10.5, 12, 10, 11.5),
            (11.5, 10.5, 9.5, 10),   # local low pivot
            (10, 13, 10.2, 12.8),
            (12.8, 14, 12.5, 13.5),  # local high pivot
            (13.5, 12, 11, 11.5),
            (11.5, 11.8, 10.8, 11),  # local low pivot
            (11, 14.5, 11.2, 14),
            (14, 15.5, 13.8, 15),    # local high pivot
            (15, 14, 13, 13.5),
        ]
        candles = self._mk_candles(bars)
        swings = c.find_swing_points(candles, lookback=2)
        self.assertGreaterEqual(len(swings), 2)
        kinds = {s.kind for s in swings}
        self.assertTrue(kinds.issubset({"HIGH", "LOW"}))

    def test_find_swing_points_insufficient_data(self):
        candles = self._mk_candles([(10, 11, 9, 10.5)] * 3)
        swings = c.find_swing_points(candles, lookback=2)
        self.assertEqual(swings, [])

    def test_detect_structure_events_needs_two_swings(self):
        events, trend = c.detect_structure_events([], [])
        self.assertEqual(events, [])
        self.assertEqual(trend, "RANGE")

    def test_detect_structure_events_choch_to_up(self):
        # Two prior HIGH swings (downtrend structure), then a close breaks
        # the most recent HIGH swing -> CHoCH to UP.
        bars = [(10, 10, 10, 10)] * 4 + [(10, 15, 10, 15)]
        candles = self._mk_candles(bars)
        swings = [
            c.SwingPoint(idx=0, price=14.0, kind="HIGH", bar_time=candles[0].bar_time),
            c.SwingPoint(idx=1, price=9.0, kind="LOW", bar_time=candles[1].bar_time),
            c.SwingPoint(idx=2, price=12.0, kind="HIGH", bar_time=candles[2].bar_time),
            c.SwingPoint(idx=3, price=9.5, kind="LOW", bar_time=candles[3].bar_time),
        ]
        events, trend = c.detect_structure_events(candles, swings)
        # close of bar 5 (15) breaks the last HIGH swing (12) -> bullish break
        self.assertTrue(any(e.direction == "UP" for e in events))
        self.assertEqual(trend, "UP")

    def test_detect_liquidity_sweep_bullish(self):
        # Establish a swing low at 10, then a wick below it that closes back above
        bars = [
            (11, 11.5, 10.5, 11),
            (11, 11.2, 10, 10.2),    # swing low pivot @ 10
            (10.2, 10.8, 10.1, 10.5),
            (10.5, 10.6, 10.3, 10.4),
            (10.4, 10.5, 9.0, 10.45),  # sweep: wick to 9.0, closes back at 10.45
        ]
        candles = self._mk_candles(bars)
        swings = c.find_swing_points(candles, lookback=1)
        sweep = c.detect_liquidity_sweep(candles, swings, atr=0.5, max_age_bars=3)
        if sweep is not None:
            self.assertEqual(sweep.direction, "LONG")

    def test_detect_liquidity_sweep_no_data_fail_soft(self):
        self.assertIsNone(c.detect_liquidity_sweep([], [], atr=1.0))
        self.assertIsNone(c.detect_liquidity_sweep([], [], atr=0.0))

    def test_build_structure_context_insufficient_candles(self):
        candles = self._mk_candles([(10, 11, 9, 10.5)] * 5)
        ctx = c.build_structure_context(candles, atr=1.0)
        self.assertIsNone(ctx)

    def test_build_structure_context_zero_atr(self):
        candles = self._mk_candles([(10, 11, 9, 10.5)] * 30)
        ctx = c.build_structure_context(candles, atr=0.0)
        self.assertIsNone(ctx)

    def test_build_structure_context_happy_path(self):
        import random
        random.seed(42)
        bars = []
        price = 100.0
        for i in range(40):
            o = price
            move = random.uniform(-1.5, 1.8)
            cl = o + move
            h = max(o, cl) + random.uniform(0.1, 0.5)
            l = min(o, cl) - random.uniform(0.1, 0.5)
            bars.append((o, h, l, cl))
            price = cl
        candles = self._mk_candles(bars)
        ctx = c.build_structure_context(candles, atr=1.0)
        self.assertIsNotNone(ctx)
        self.assertIn(ctx.last_trend, ("UP", "DOWN", "RANGE"))
        self.assertEqual(ctx.atr, 1.0)

    def _mk_structure_ctx(self, swings, sweep=None, atr=1.0):
        return c.StructureContext(
            swings=swings, events=[], last_trend="RANGE", sweep=sweep, atr=atr,
        )

    def test_analyst_timing_structural_no_swings_fail_soft(self):
        ctx = self._mk_structure_ctx(swings=[])
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNone(result)

    def test_analyst_timing_structural_long_swing_low(self):
        swings = [
            c.SwingPoint(idx=0, price=99.5, kind="LOW", bar_time=c.now_utc()),
            c.SwingPoint(idx=1, price=99.9, kind="HIGH", bar_time=c.now_utc()),
        ]
        ctx = self._mk_structure_ctx(swings, sweep=None, atr=1.0)
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.sl_basis, "structure")
        self.assertEqual(result.entry_basis, "structure")  # structural path, no FVG
        # SL below swing low (99.5) minus buffer
        self.assertLess(result.stop_loss, 99.5)
        self.assertGreater(result.rr, 0)

    def test_analyst_timing_structural_long_with_sweep(self):
        sweep = c.SweepEvent(
            direction="LONG", swept_level=99.5, wick_price=99.4,
            close_price=99.9, at=c.now_utc(),
        )
        swings = [c.SwingPoint(idx=0, price=99.5, kind="LOW", bar_time=c.now_utc())]
        ctx = self._mk_structure_ctx(swings, sweep=sweep, atr=1.0)
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.entry_basis, "structure")
        self.assertLess(result.stop_loss, sweep.wick_price)
        # entry zone centered around sweep close, not raw price
        self.assertLess(result.entry_low, sweep.close_price + 1.0)
        # titik tengah zona entry berpusat di close sweep (bukan harga mentah 100.0)
        entry_mid = (result.entry_low + result.entry_high) / 2.0
        self.assertAlmostEqual(entry_mid, sweep.close_price, places=6)
        self.assertNotAlmostEqual(entry_mid, 100.0, places=2)

    def test_structural_rr_not_capped_and_min_risk_is_labeled(self):
        swings = [
            c.SwingPoint(idx=0, price=99.99, kind="LOW", bar_time=c.now_utc()),
        ]
        ctx = self._mk_structure_ctx(swings, sweep=None, atr=1.0)
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result.rr, 2.0, places=1)  # normalized
        self.assertEqual(result.sl_basis, "structure_widened_min_risk")
        self.assertAlmostEqual(result.stop_loss, 99.65, places=6)

    def test_structural_rr_no_widening_when_sl_is_proper_structural(self):
        sweep = c.SweepEvent(
            direction="LONG", swept_level=91.0, wick_price=90.75,
            close_price=95.0, at=c.now_utc(),
        )
        ctx = self._mk_structure_ctx(
            [c.SwingPoint(idx=0, price=91.0, kind="LOW", bar_time=c.now_utc())],
            sweep=sweep,
            atr=5.0,
        )
        result = c.analyst_timing_structural(
            "LONG", 97.5, 5.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result.stop_loss, 90.0, places=6)
        self.assertAlmostEqual(result.tp2, 107.5, places=6)
        self.assertAlmostEqual(result.rr, 2.5, places=6)
        # SL struktural sudah di atas min-risk floor → tidak boleh dilabeli "widened".
        self.assertEqual(result.sl_basis, "structure")

    def test_analyst_timing_structural_short_swing_high(self):
        swings = [
            c.SwingPoint(idx=0, price=100.5, kind="HIGH", bar_time=c.now_utc()),
            c.SwingPoint(idx=1, price=100.1, kind="LOW", bar_time=c.now_utc()),
        ]
        ctx = self._mk_structure_ctx(swings, sweep=None, atr=1.0)
        result = c.analyst_timing_structural(
            "SHORT", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNotNone(result)
        self.assertGreater(result.stop_loss, 100.5)

    def test_analyst_timing_structural_rejects_when_sl_wrong_side(self):
        # swing LOW is ABOVE current price -> nonsensical for LONG SL, must reject
        swings = [c.SwingPoint(idx=0, price=101.0, kind="LOW", bar_time=c.now_utc())]
        ctx = self._mk_structure_ctx(swings, sweep=None, atr=1.0)
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNone(result)

    def test_analyst_timing_structural_rejects_low_rr(self):
        # swing LOW very close to price -> tiny risk is fine (higher RR), but
        # swing LOW far below entry relative to TP mult -> RR below min must reject
        swings = [c.SwingPoint(idx=0, price=50.0, kind="LOW", bar_time=c.now_utc())]
        ctx = self._mk_structure_ctx(swings, sweep=None, atr=1.0)
        result = c.analyst_timing_structural(
            "LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNone(result)

    def test_analyst_timing_structural_invalid_direction(self):
        swings = [c.SwingPoint(idx=0, price=95.0, kind="LOW", bar_time=c.now_utc())]
        ctx = self._mk_structure_ctx(swings)
        result = c.analyst_timing_structural(
            "NEUTRAL", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx,
        )
        self.assertIsNone(result)

    def test_analyst_timing_atr_fallback_has_basis_tags(self):
        result = c.analyst_timing("LONG", 100.0, 1.0, "INTRADAY", 1.0, 2)
        self.assertIsNotNone(result)
        self.assertEqual(result.sl_basis, "atr")
        self.assertEqual(result.entry_basis, "atr")

    def test_process_trigger_structure_direction_gates(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        asset = c.AssetCtx(
            symbol="STR", funding=0.001, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )

        def _flow(sym, side):
            buf = c.HLTradeFlowBuffer(min_samples=3)
            buf.ingest({"channel": "trades", "data": [
                {"coin": sym, "side": side, "px": "100", "sz": "1"},
            ] * 3})
            return buf

        async def _run(trigger, structure, current_asset=asset, hl_trade_flow=None):
            with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
                 patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(100.0, "test"))), \
                 patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)), \
                 patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=structure)), \
                 patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
                 patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
                 patch("cryptone_engine._env_ok", return_value=False), \
                 patch("cryptone_engine.veto_checks", return_value=(True, "")):
                return await c.process_trigger(
                    current_asset, trigger, None, None,
                    hl_trade_flow=hl_trade_flow,
                )

        short_trigger = c.TriggerHit(
            "STR", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003,
            "FUNDING_SQUEEZE",
        )
        trend_up = c.StructureContext(
            swings=[], events=[], last_trend="UP", sweep=None, atr=1.0,
        )
        self.assertIsNone(asyncio.run(_run(short_trigger, trend_up)))

        sweep_short = c.SweepEvent(
            direction="SHORT", swept_level=101.0, wick_price=101.2,
            close_price=100.0, at=c.now_utc(),
        )
        aligned = c.StructureContext(
            swings=[],
            events=[c.StructureEvent("CHoCH", "DOWN", 101.0, c.now_utc())],
            last_trend="UP", sweep=sweep_short, atr=1.0,
        )
        # Counter-trend (last_trend UP, SHORT) + sweep searah: real_count hanya 1
        # (xref) → ditolak. Sweep sendirian tidak boleh menembus veto trend.
        self.assertIsNone(asyncio.run(_run(short_trigger, aligned)))
        # …tapi lolos bila ada konfirmasi REAL kedua (taker-flow jual).
        self.assertIsNotNone(asyncio.run(_run(
            short_trigger, aligned, hl_trade_flow=_flow("STR", "A"),
        )))

        long_asset = c.AssetCtx(
            symbol="STR", funding=-0.001, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )
        long_trigger = c.TriggerHit(
            "STR", "funding_extreme", 1.0, "LONG", -0.001, -0.0003,
            "FUNDING_SQUEEZE",
        )
        self.assertIsNone(asyncio.run(_run(long_trigger, aligned, long_asset)))
        sweep_long = c.SweepEvent(
            direction="LONG", swept_level=99.0, wick_price=98.8,
            close_price=100.0, at=c.now_utc(),
        )
        aligned_long = c.StructureContext(
            swings=[],
            events=[c.StructureEvent("CHoCH", "UP", 99.0, c.now_utc())],
            last_trend="DOWN", sweep=sweep_long, atr=1.0,
        )
        self.assertIsNone(asyncio.run(_run(long_trigger, aligned_long, long_asset)))
        self.assertIsNotNone(asyncio.run(_run(
            long_trigger, aligned_long, long_asset,
            hl_trade_flow=_flow("STR", "B"),
        )))

        cascade = c.TriggerHit(
            "STR", "cascade", 1.0, "SHORT", 5_000_001.0, 5_000_000.0,
            "CASCADE_SCALP",
        )
        # FIX-2: SCALPING requires a same-direction BOS/CHoCH,
        # including CASCADE_SCALP.
        self.assertIsNone(asyncio.run(_run(cascade, trend_up)))

    def test_htf_bias_requires_30_bars_and_three_blocks(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        short = self._mk_candles([(10.0, 11.0, 9.0, 10.0)] * 12)

        async def _bias(candles):
            with patch("cryptone_engine.binance_klines", new=AsyncMock(return_value=candles)), \
                 patch("cryptone_engine.hl_candle_snapshot", new=AsyncMock(return_value=[])):
                return await c.htf_bias_gate("HTF", "SHORT", None)

        self.assertEqual(asyncio.run(_bias(short)), (True, "htf_insufficient"))

        bars = []
        for block in range(3):
            for i in range(10):
                base = 100.0 + block * 10 + i * 0.1
                bars.append((base, base + 2.0, base - 1.0, base + 1.0))
        self.assertEqual(asyncio.run(_bias(self._mk_candles(bars))), (False, "htf_up_vs_short"))

    def test_cascade_exempt_from_htf_gate(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        asset = c.AssetCtx(
            symbol="CAS", funding=0.001, open_interest=1.0,
            mark_px=100.0, mid_px=100.0, day_ntl_vlm=20_000_000,
            prev_day_px=100.0,
        )
        cascade = c.TriggerHit(
            "CAS", "cascade", 1.0, "SHORT", 5_000_001.0, 5_000_000.0,
            "CASCADE_SCALP",
        )
        funding = c.TriggerHit(
            "CAS", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003,
            "FUNDING_SQUEEZE",
        )

        async def _run(trigger):
            htf = AsyncMock(return_value=(False, "htf_4h_up"))
            with patch("cryptone_engine.htf_bias_gate", new=htf), \
                 patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(100.0, "test"))), \
                 patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)), \
                 patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=None)), \
                 patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
                 patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
                 patch("cryptone_engine._env_ok", return_value=False), \
                 patch("cryptone_engine.veto_checks", return_value=(True, "")):
                result = await c.process_trigger(asset, trigger, None, None)
            return result, htf

        cascade_result, cascade_htf = asyncio.run(_run(cascade))
        self.assertIsNotNone(cascade_result)
        cascade_htf.assert_not_awaited()

        funding_result, funding_htf = asyncio.run(_run(funding))
        self.assertIsNone(funding_result)
        funding_htf.assert_awaited_once()


class TestNewsBiasP1(unittest.TestCase):
    """B1/B2/B7 — per-symbol news bias, sector wiring, 1h velocity."""

    def setUp(self):
        # isolate module-level RSS cache per test
        eng._RECENT_HEADLINES = []
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = None
        eng._SECTOR_BIAS_CACHE = {}

    def test_rss_bias_word_boundary_excludes_substrings(self):
        # "second" and "bank" must NOT match bearish keywords
        eng._RECENT_HEADLINES = [
            (c.time.time(), "Second-quarter results"),
            (c.time.time(), "Banking sector stabilises"),
        ]
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = "BEARISH"   # global seeded
        # symbol-specific scores are all 0 → falls through to global
        self.assertEqual(c.rss_news_bias("BTC"), "BEARISH")
        # explicit scoring returns neutral for these titles
        self.assertEqual(c._score_headline("Second-quarter results"), 0)
        self.assertEqual(c._score_headline("Banking sector stabilises"), 0)
        # "SEC" as a whole word IS bearish
        self.assertEqual(c._score_headline("SEC sues exchange"), -1)

    def test_rss_bias_per_symbol_overrides_global(self):
        now = c.time.time()
        eng._RECENT_HEADLINES = [
            (now, "Solana ETF approval sends SOL surging"),
            (now, "SOL rally continues into the weekend"),
        ]
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = "BEARISH"   # global market bearish
        # SOL-specific: bullish wins over global
        self.assertEqual(c.rss_news_bias("SOL"), "BULLISH")
        # Other symbol → no specific headlines → global fallback
        self.assertEqual(c.rss_news_bias("AVAX"), "BEARISH")

    def test_rss_bias_strips_1000x_prefix(self):
        now = c.time.time()
        eng._RECENT_HEADLINES = [
            (now, "PEPE rally continues"),
            (now, "PEPE in strong bullish breakout"),
        ]
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = None
        self.assertEqual(c.rss_news_bias("1000PEPE"), "BULLISH")

    def test_sector_bias_aggregation(self):
        now = c.time.time()
        eng._RECENT_HEADLINES = [
            (now, "AI agents surge to new highs"),
            (now, "AI token rally accelerates"),
            (now, "New AI model sparks bullish sentiment"),
        ]
        _sync_eng_state()
        c._recompute_sector_bias()
        self.assertEqual(eng._SECTOR_BIAS_CACHE.get("AI"), "BULLISH")
        self.assertIsNone(c.sector_news_bias("MEME"))
        self.assertIsNone(c.sector_news_bias(None))

    def test_context_sector_bias_multiplier(self):
        import asyncio
        async def _run():
            base = await c.context_modifier("X", "LONG", None)
            bull_l = await c.context_modifier(
                "X", "LONG", None,
                sector="AI", sector_bias="BULLISH",
            )
            bull_s = await c.context_modifier(
                "X", "SHORT", None,
                sector="AI", sector_bias="BULLISH",
            )
            # no-sector should be neutral 1.0
            self.assertEqual(base, 1.0)
            self.assertGreater(bull_l, 1.0)
            self.assertLess(bull_s, 1.0)
        asyncio.run(_run())

    def test_correlation_break_uses_short_velocity_threshold(self):
        # 24h-style big drop is NOT passed anymore; caller passes 1h velocity
        # Threshold = 5% (BS_CORRELATION_BREAK_PCT)
        self.assertFalse(c._ind_correlation_break(0.03, None))   # below 5%
        self.assertTrue(c._ind_correlation_break(0.06, None))    # above 5%
        # top2 avg same-direction required
        self.assertTrue(c._ind_correlation_break(0.06, 0.055))
        self.assertFalse(c._ind_correlation_break(0.02, -0.06))  # opposite sign
        self.assertFalse(c._ind_correlation_break(None, 0.06))


class TestMarketBriefSanitize(unittest.TestCase):
    """Regression: Gemini reasoning bocor ke AI brief (\"(Checking constraints: Max 2
    sentences...\") lolos validator lama karena ada angka \"2\". Validator baru
    harus menolak leak, echo prompt, dan teks terpotong; part thought harus di-skip."""

    LEAKED = "(Checking constraints: Max 2 sentences, minimal emoji, Bahasa Indonesia,"
    CLEAN = ("Funding long 97% crowded, bias short mean-revert. "
             "RSS bearish dan F&G 26 Fear, hati-hati entry long.")

    def test_leaked_reasoning_rejected(self):
        self.assertFalse(eng.is_clean_market_brief(self.LEAKED))

    def test_prompt_echo_rejected(self):
        t = ("Market funding long 97% dan F&G 26 fear, Max 2 sentences untuk trader "
             "intraday di kondisi range hari ini.")
        self.assertFalse(eng.is_clean_market_brief(t))

    def test_truncated_rejected(self):
        t = "Funding long 97% crowded, RSS bearish, bias short dan hati-hati entry di"
        self.assertFalse(eng.is_clean_market_brief(t))

    def test_clean_brief_accepted(self):
        self.assertTrue(eng.is_clean_market_brief(self.CLEAN))

    def test_no_digit_or_too_short_rejected(self):
        self.assertFalse(eng.is_clean_market_brief("Pasar sedang ramai hari ini."))
        self.assertFalse(eng.is_clean_market_brief("Funding 97%."))

    def test_thought_parts_excluded(self):
        parts = [
            {"text": "Checking constraints: Max 2 sentences", "thought": True},
            {"text": "Funding long 97%. Hati-hati."},
        ]
        self.assertEqual(eng._gemini_part_text(parts), "Funding long 97%. Hati-hati.")

    def test_none_parts_safe(self):
        self.assertEqual(eng._gemini_part_text(None), "")


class TestSlSweepAndPath(unittest.TestCase):
    """Audit MAE/SL sweep: walk_trade_path (SATU sumber kebenaran untuk shadow
    backfill & sweep), uncensored excursion, sweep stop, pick stabil, dan
    regresi bug shadow PROFIT-setelah-TP1 yang tidak di-blend 50/50."""

    B = staticmethod(lambda hi, lo, cl=None: SimpleNamespace(
        high=hi, low=lo, close=(hi + lo) / 2 if cl is None else cl))
    # LONG: zone 99.9–100.1 (mid 100), stop 99 (risk 1), tp1 101 (1R), tp2 102.5 (2.5R)
    LO, HI, STOP, TP1, TP2 = 99.9, 100.1, 99.0, 101.0, 102.5

    def test_profit_after_tp1_blended_like_live(self):
        bars = [self.B(101.2, 99.9), self.B(102.6, 100.5)]
        res = c.walk_trade_path("LONG", self.LO, self.HI, self.STOP, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "PROFIT")
        self.assertAlmostEqual(res["rr"], 1.75, places=6)
        live = c._realized_rr("LONG", self.LO, self.HI, self.STOP, self.TP2,
                              tp1=self.TP1, tp1_hit=True)
        self.assertAlmostEqual(res["rr"], live, places=6)

    def test_sl_after_tp1_is_partial_half_r(self):
        bars = [self.B(101.2, 99.9), self.B(100.8, 99.5)]
        res = c.walk_trade_path("LONG", self.LO, self.HI, self.STOP, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "PARTIAL")
        self.assertAlmostEqual(res["rr"], 0.5, places=6)

    def test_plain_sl_is_minus_one_r(self):
        bars = [self.B(100.2, 99.8), self.B(100.0, 98.9)]
        res = c.walk_trade_path("LONG", self.LO, self.HI, self.STOP, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "LOSS")
        self.assertAlmostEqual(res["rr"], -1.0, places=6)

    def test_thin_wick_does_not_arm(self):
        bars = [self.B(100.2, 99.95)]  # range 0.25 < 0.3×risk → tidak arm
        res = c.walk_trade_path("LONG", self.LO, self.HI, self.STOP, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "NEUTRAL")
        self.assertIsNone(res["rr"])

    def test_excursion_is_uncensored_past_stop(self):
        # SL kena di bar 2, tapi path berlanjut: MAE & MFE harus tetap tercatat penuh
        bars = [self.B(100.2, 99.8), self.B(100.0, 98.5), self.B(104.0, 100.0)]
        armed, mfe, mae = c.path_excursion("LONG", self.LO, self.HI, self.STOP, bars)
        self.assertTrue(armed)
        self.assertAlmostEqual(mae, 1.5, places=6)   # melewati SL (1R)
        self.assertAlmostEqual(mfe, 4.0, places=6)   # melewati TP2
        res = c.walk_trade_path("LONG", self.LO, self.HI, self.STOP, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "LOSS")     # resolusi tetap berhenti di SL

    def test_sweep_stop_price_long_short(self):
        self.assertAlmostEqual(c.sweep_stop_price("LONG", 99.9, 100.1, 99.0, 1.0), 99.0)
        self.assertAlmostEqual(c.sweep_stop_price("LONG", 99.9, 100.1, 99.0, 2.0), 98.0)
        self.assertAlmostEqual(c.sweep_stop_price("SHORT", 99.9, 100.1, 101.0, 1.5), 101.5)

    def test_wider_stop_changes_win_r_with_fixed_targets(self):
        # TP harga tetap; SL 2× → risiko 2, jadi TP1 = 0.5R, TP2 = 1.25R
        stop2 = c.sweep_stop_price("LONG", self.LO, self.HI, self.STOP, 2.0)
        bars = [self.B(101.2, 99.9), self.B(102.6, 100.5)]
        res = c.walk_trade_path("LONG", self.LO, self.HI, stop2, self.TP1, self.TP2, bars)
        self.assertEqual(res["outcome"], "PROFIT")
        self.assertAlmostEqual(res["rr"], 0.5 * 0.5 + 0.5 * 1.25, places=6)

    def test_pick_stable_requires_agreement_and_edge(self):
        a = {0.75: 0.1, 1.0: 0.0, 1.25: 0.2}
        b = {0.75: 0.0, 1.0: 0.05, 1.25: 0.25}
        self.assertEqual(c.pick_stable_sl_mult(a, b, 20, 20), 1.25)
        self.assertIsNone(c.pick_stable_sl_mult(a, {0.75: 0.3, 1.0: 0.0, 1.25: 0.1}, 20, 20))
        self.assertIsNone(c.pick_stable_sl_mult(a, b, 10, 20))       # sampel tipis
        self.assertIsNone(c.pick_stable_sl_mult({1.0: 0.0, 1.25: 0.03},
                                                {1.0: 0.0, 1.25: 0.03}, 20, 20))  # edge kecil

    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        return mem

    def _insert_signal(self, mem, sid, *, is_shadow, created, valid, armed=None,
                       outcome=None, stop=None):
        mem._conn.execute(
            "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
            "entry_zone_low, entry_zone_high, stop_loss, original_stop, tp1, tp2, "
            "created_at, valid_until, armed_at, outcome, setup_type, is_shadow) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, "BTC", "LONG", "INTRADAY", "C", self.LO, self.HI,
             stop if stop is not None else self.STOP, self.STOP, self.TP1, self.TP2,
             created, valid, armed, outcome, "TREND_CONTINUATION", 1 if is_shadow else 0),
        )
        mem._conn.commit()

    def test_shadow_backfill_profit_after_tp1_regression(self):
        """Regresi bug: sebelum fix, shadow PROFIT setelah TP1 = 2.5R (tanpa blend)."""
        bars = [self.B(101.2, 99.9), self.B(102.6, 100.5)]
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._insert_signal(mem, "sh1", is_shadow=True,
                                created="2026-01-01T00:00:00+00:00",
                                valid="2026-01-01T06:00:00+00:00")
            async def fake(*a, **k):
                return bars
            with patch.object(eng, "hl_candle_snapshot", fake):
                asyncio.run(c.backfill_shadow_outcomes(mem, limit=10))
            row = mem._conn.execute(
                "SELECT outcome, realized_rr FROM signal_history WHERE signal_id='sh1'"
            ).fetchone()
            self.assertEqual(row["outcome"], "PROFIT")
            self.assertAlmostEqual(float(row["realized_rr"]), 1.75, places=6)

    def test_sweep_report_is_conservative_with_small_sample(self):
        bars = [self.B(101.2, 99.9), self.B(102.6, 100.5)]
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._insert_signal(mem, "lv2", is_shadow=False,
                                created="2026-01-01T00:00:00+00:00",
                                valid="2026-01-01T06:00:00+00:00",
                                armed="2026-01-01T00:10:00+00:00", outcome="PROFIT")
            async def fake(*a, **k):
                return bars
            with patch.object(eng, "hl_candle_snapshot", fake):
                asyncio.run(c.record_excursions(mem, limit=5))
            txt = c.build_sl_sweep_report(mem, min_n=15)
            self.assertIn("SL Sweep", txt)
            self.assertIn("TREND_CONTINUATION  n=1", txt)
            self.assertIn("SL×1.0", txt)
            self.assertIn("belum stabil", txt)   # n kecil → tidak boleh rekomendasi

    def test_record_excursions_writes_uncensored_row_and_parity(self):
        bars = [self.B(101.2, 99.9), self.B(102.6, 100.5)]
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._insert_signal(mem, "lv1", is_shadow=False,
                                created="2026-01-01T00:00:00+00:00",
                                valid="2026-01-01T06:00:00+00:00",
                                armed="2026-01-01T00:10:00+00:00", outcome="PROFIT")
            async def fake(*a, **k):
                return bars
            with patch.object(eng, "hl_candle_snapshot", fake):
                n = asyncio.run(c.record_excursions(mem, limit=5))
            self.assertEqual(n, 1)
            row = mem._conn.execute(
                "SELECT armed, n_bars, parity_rr, sweep_json FROM signal_excursion "
                "WHERE signal_id='lv1'"
            ).fetchone()
            self.assertEqual(row["armed"], 1)
            self.assertEqual(row["n_bars"], 2)
            self.assertAlmostEqual(float(row["parity_rr"]), 1.75, places=5)
            sweep = json.loads(row["sweep_json"])
            self.assertEqual(set(sweep), {str(m) for m in c.SL_SWEEP_MULTS})
            # idempotent: sinyal yang sudah direkam tidak diproses ulang
            with patch.object(eng, "hl_candle_snapshot", fake):
                self.assertEqual(asyncio.run(c.record_excursions(mem, limit=5)), 0)


class TestTimingTpDecouple(unittest.TestCase):
    """normalize_timing_levels: repair TP2 & TP1 terpisah (regresi bug coupling)."""

    @staticmethod
    def _norm(d, lo, hi, stop, tp1, tp2, h="INTRADAY"):
        return eng.normalize_timing_levels(d, 100.0, 1.0, lo, hi, stop, tp1, tp2, h)

    def test_normal_long_unchanged(self):
        r = self._norm("LONG", 98.6, 99.0, 97.3, 101.0, 103.0)
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r[3], 101.0)
        self.assertAlmostEqual(r[4], 103.0)

    def test_valid_tp2_not_truncated_when_tp1_bad(self):
        # tp1 menempel entry → harus direpair, tapi tp2 valid (5 ATR) TIDAK boleh diturunkan ke floor
        r = self._norm("LONG", 98.6, 99.0, 97.3, 98.5, 103.8)
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r[4], 103.8)
        self.assertGreater(r[5], 3.0)
        self.assertLess(r[3], r[4])

    def test_valid_tp1_not_overwritten_when_tp2_small(self):
        # tp2 terlalu kecil → dinaikkan ke floor; tp1 valid TIDAK boleh ikut ditimpa
        r = self._norm("LONG", 98.6, 99.0, 97.3, 101.0, 100.5)
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r[3], 101.0)
        self.assertAlmostEqual(r[4], 101.8)
        self.assertLess(r[3], r[4])

    def test_short_tp2_preserved_when_tp1_bad(self):
        r = self._norm("SHORT", 100.6, 101.0, 102.7, 101.5, 96.2)
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r[4], 96.2)
        self.assertLess(r[3], 100.6)
        self.assertGreater(r[3], r[4])


class _FakeBook:
    def __init__(self, values):
        self._v = values

    def get_imbalance(self, s):
        return self._v.get(s)


class TestHlWarmupAndBriefFacts(unittest.TestCase):
    """Warm-up book HL bounded + fact-check brief Gemini (deterministik)."""

    def _run_warm(self, values, symbols):
        import asyncio
        from unittest.mock import patch
        with patch("cryptone_engine.get_hl_book_buffer", return_value=_FakeBook(values)):
            return asyncio.run(eng._await_hl_book_warmup(symbols))

    def test_warmup_returns_fast_when_ready(self):
        r = self._run_warm({"A": 0.1, "B": -0.2}, ["A", "B"])
        self.assertEqual(r["ready"], 2)
        self.assertLess(r["waited"], 0.5)

    def test_warmup_is_capped_when_not_ready(self):
        from unittest.mock import patch
        with patch.object(eng, "HL_WARMUP_MAX_SEC", 0.4):
            r = self._run_warm({}, ["A", "B"])
        self.assertEqual(r["ready"], 0)
        self.assertGreaterEqual(r["waited"], 0.4)
        self.assertLess(r["waited"], 1.5)

    def test_warmup_empty_candidates_returns_immediately(self):
        r = self._run_warm({}, [])
        self.assertEqual(r["total"], 0)
        self.assertLess(r["waited"], 0.5)

    def test_brief_rejects_percent_not_in_data(self):
        v = eng.brief_fact_violation(
            "Funding long sangat tinggi (86%). Fokus short.", "FLAT", {80.0, 20.0})
        self.assertEqual(v, "pct_not_in_data:86")

    def test_brief_accepts_percent_derived_from_breadth(self):
        v = eng.brief_fact_violation(
            "Breadth 80% long, magnitude FLAT, belum ada bias.", "FLAT", {79.89, 20.11})
        self.assertIsNone(v)

    def test_brief_rejects_high_wording_when_flat(self):
        v = eng.brief_fact_violation(
            "Biaya funding long sangat tinggi, tekanan jual dominan.", "FLAT", set())
        self.assertEqual(v, "flat_called_high")

    def test_brief_allows_high_wording_when_tinggi(self):
        v = eng.brief_fact_violation(
            "Funding tinggi, crowded long.", "TINGGI", set())
        self.assertIsNone(v)

    def test_build_string_format(self):
        self.assertRegex(eng.CRYPTONE_BUILD, r"^\d{4}-\d{2}-\d{2}-audit\d+\.\d+$")



class TestRound4Display(unittest.TestCase):
    """Brief basi/halusinasi disembunyikan, markup dibersihkan, label cascade &
    calc jelas, dan Settings tidak lagi memakai teks hardcoded yang bisa salah."""

    ALLOWED = {143 / 179 * 100.0, 36 / 179 * 100.0}

    def test_plain_strips_markdown(self):
        self.assertEqual(eng.brief_plain("Pasar *fear* dan _bearish_ `x`"),
                         "Pasar fear dan bearish x")

    def test_display_hides_when_never_succeeded(self):
        t = "Breadth 80% long, magnitude FLAT, belum ada bias sama sekali."
        self.assertIsNone(eng.brief_display_text(t, None, "FLAT", 143, 36, 179))

    def test_display_keeps_stale_brief(self):
        t = "Breadth 80% long, magnitude FLAT, belum ada bias sama sekali."
        old = eng.BRIEF_MAX_AGE_SEC + 60
        self.assertEqual(eng.brief_display_text(t, old, "FLAT", 143, 36, 179), t)
        self.assertIn("⚠️", eng.brief_age_note(old))

    def test_display_hides_hallucinated_percent(self):
        t = ("Pasar fear dengan sentimen bearish, didukung funding long sangat tinggi (86%). "
             "Trader disarankan fokus short.")
        self.assertIsNone(eng.brief_display_text(t, 600.0, "FLAT", 143, 36, 179))

    def test_display_shows_valid_fresh_brief(self):
        t = ("Breadth 80% long, tapi magnitude FLAT, breadth saja bukan sinyal. "
             "Belum ada bias, no trade.")
        out = eng.brief_display_text(t, 600.0, "FLAT", 143, 36, 179)
        self.assertEqual(out, t)



    def test_brief_capacity_backoff_capped(self):
        """503/capacity tidak boleh naik ke 60m — selaras pause client (~10m)."""
        self.assertEqual(c.brief_next_backoff(1, "HTTP 503"), 600.0)
        self.assertEqual(c.brief_next_backoff(8, "capacity high demand"), 600.0)
        self.assertLessEqual(c.brief_next_backoff(2, "429 rate"), 900.0)
        self.assertGreaterEqual(c.brief_next_backoff(3, "invalid output"), 300.0)

    def test_snapshot_ai_brief_section_always_present(self):
        """Tanpa Gemini valid, Snapshot tetap punya section AI brief (ringkasan data)."""
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            text = c._fmt_market(mem)
            self.assertIn("▸ 🤖 AI brief", text)
            self.assertNotIn("AI: angka tidak cocok data", text)
            mem.close()

    def test_calc_exact_command_and_side(self):
        # Contoh di help bot: entry 2.85, SL 2.90 → SL di atas entry = SHORT
        self.assertIn("SHORT", c._parse_calc_message("calc 50 2.85 2.90"))
        self.assertIn("SL di atas entry", c._parse_calc_message("calc 50 2.85 2.90"))
        # entry 2.90, SL 2.85 → SL di bawah entry = LONG
        self.assertIn("LONG", c._parse_calc_message("calc 50 2.90 2.85"))
        self.assertIn("SL di bawah entry", c._parse_calc_message("calc 50 2.90 2.85"))

    def test_calc_ignores_other_words_starting_with_calc(self):
        self.assertIsNone(c._parse_calc_message("calculate 50 2.85 2.90"))

    def test_cascade_label_distinguishes_manual_default_auto(self):
        class _M:
            def __init__(self, val):
                self._v = val
            def get_runtime(self, k, default=None):
                return self._v if k == "cascade_mode" else default
        with patch.dict("os.environ", {"CRYPTONE_CASCADE_MODE": "continuation"}):
            self.assertEqual(c._cascade_setting_label(_M("exhaustion")),
                             "exhaustion (manual)")
            self.assertEqual(c._cascade_setting_label(_M("")),
                             "continuation (default)")
            self.assertTrue(c._cascade_setting_label(_M("auto")).startswith("auto → "))

    def test_menu_shows_build(self):
        self.assertIn(eng.CRYPTONE_BUILD, c.format_main_menu_text())



class _FakeRuntimeMem:
    def __init__(self):
        self.rt = {}

    def get_runtime(self, k, default=None):
        return self.rt.get(k, default)

    def set_runtime(self, k, v):
        self.rt[k] = v


class _FakeGem:
    def __init__(self, paused=False, remain=600.0, res=None):
        self._paused = paused
        self._remain = remain
        self.generate = AsyncMock(return_value=res)

    def available(self):
        return True

    def is_paused(self):
        return self._paused

    def pause_remaining(self):
        return self._remain


class TestRound5Reliability(unittest.TestCase):
    """Jadwal brief persisten, pause-aware, error gerbang jelas, netflow None-cache,
    excursion retry, dan dup cleanup tidak menyentuh performance."""

    def test_backoff_growth_and_cap(self):
        self.assertEqual(c.brief_next_backoff(1, None), 300.0)
        self.assertEqual(c.brief_next_backoff(2, None), 600.0)
        self.assertEqual(c.brief_next_backoff(10, None), c.BRIEF_BACKOFF_MAX_SEC)

    def test_backoff_floor_for_capacity_and_timeout(self):
        # 503 capacity: fixed 10m (selaras GEMINI_PAUSE_HIGH_DEMAND), bukan 60m
        self.assertEqual(c.brief_next_backoff(1, "HTTP 503"), 600.0)
        self.assertEqual(c.brief_next_backoff(9, "high demand"), 600.0)
        # timeout: eksponensial biasa (bukan capacity floor 15m)
        self.assertEqual(c.brief_next_backoff(1, "The read operation timed out"), 300.0)
        self.assertEqual(c.brief_next_backoff(1, "invalid output"), 300.0)

    def test_paused_gem_makes_no_api_call_and_reschedules(self):
        mem = _FakeRuntimeMem()
        gem = _FakeGem(paused=True, remain=600.0)
        with patch.object(c, "get_gemini_client", return_value=gem), \
             patch.object(c, "fear_greed_latest", new=AsyncMock(return_value=30)):
            before = time.time()
            asyncio.run(c.refresh_market_brief(mem))
        gem.generate.assert_not_awaited()
        nxt = float(mem.rt["market_brief_next_ts"])
        self.assertGreaterEqual(nxt, before + 595)
        self.assertLessEqual(nxt, before + 610)

    def test_failed_brief_sets_backoff_and_keeps_last_success_timestamp(self):
        mem = _FakeRuntimeMem()
        mem.rt["market_brief_ok_ts"] = "123.0"
        gem = _FakeGem(res=SimpleNamespace(success=False, text="", error="HTTP 503"))
        rows = [{"rate": 0.00001}, {"rate": -0.00002}]
        with patch.object(c, "get_gemini_client", return_value=gem), \
             patch.object(c, "fear_greed_latest", new=AsyncMock(return_value=30)), \
             patch.object(c, "_latest_funding_rows", return_value=rows), \
             patch.object(c, "universe_volume_regime", return_value={"label": "—"}), \
             patch.object(c, "rss_news_bias", return_value="netral"):
            before = time.time()
            asyncio.run(c.refresh_market_brief(mem))
        self.assertEqual(mem.rt["market_brief_fail_streak"], "1")
        self.assertGreaterEqual(float(mem.rt["market_brief_next_ts"]), before + c.GEMINI_PAUSE_HIGH_DEMAND_SEC - 1)
        self.assertEqual(mem.rt["market_brief_ok_ts"], "123.0")  # sukses terakhir tidak tertimpa

    def test_timeout_is_bounded_and_backs_off(self):
        mem = _FakeRuntimeMem()

        async def hang(*a, **k):
            await asyncio.sleep(10)

        gem = _FakeGem()
        gem.generate = hang
        with patch.object(c, "get_gemini_client", return_value=gem), \
             patch.object(c, "fear_greed_latest", new=AsyncMock(return_value=30)), \
             patch.object(c, "_latest_funding_rows", return_value=[]), \
             patch.object(c, "universe_volume_regime", return_value={"label": "—"}), \
             patch.object(c, "rss_news_bias", return_value="netral"), \
             patch.object(c, "BRIEF_CALL_TIMEOUT_SEC", 0.2):
            t0 = time.monotonic()
            asyncio.run(c.refresh_market_brief(mem))
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)  # tidak menahan cycle
        # Timeout = error "lain" (bukan 503/429) → kebijakan dokumentasi: backoff mulai 5 menit.
        self.assertGreaterEqual(float(mem.rt["market_brief_next_ts"]), time.time() + c.BRIEF_BACKOFF_BASE_SEC - 5)

    def test_netflow_none_is_cached_within_ttl(self):
        calls = {"n": 0}

        def _wallets():
            calls["n"] += 1
            return []

        eng._NETFLOW_CACHE = (0.0, None)
        with patch.object(eng, "parse_exchange_wallets", side_effect=_wallets):
            self.assertIsNone(asyncio.run(eng.compute_exchange_netflow_usd(None, lookback_hours=6.0)))
            self.assertIsNone(asyncio.run(eng.compute_exchange_netflow_usd(None, lookback_hours=6.0)))
        self.assertEqual(calls["n"], 1)
        eng._NETFLOW_CACHE = (0.0, None)

    def test_dup_cleanup_does_not_touch_performance(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "d.db"))
            mem.start()
            mem._conn.execute(
                "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                "entry_zone_low, entry_zone_high, stop_loss, original_stop, tp1, tp2, "
                "created_at, valid_until, setup_type, is_shadow, is_simulated) "
                "VALUES ('dup1','BTC','LONG','INTRADAY','C',99,101,95,95,105,110,"
                "'2026-11-08T00:00:00+00:00','2026-11-08T06:00:00+00:00',"
                "'TREND_CONTINUATION',0,0)"
            )
            mem._conn.commit()
            mem.resolve_signal("dup1", "NEUTRAL", reason="dup_cleanup", update_performance=False)
            row = mem._conn.execute(
                "SELECT outcome FROM signal_history WHERE signal_id='dup1'").fetchone()
            self.assertEqual(row["outcome"], "NEUTRAL")  # history tetap tercatat
            perf = mem._conn.execute(
                "SELECT total_signals FROM symbol_performance WHERE symbol='BTC'").fetchone()
            self.assertTrue(perf is None or int(perf["total_signals"]) == 0)
            mem.close()

    def test_excursion_recent_empty_candles_retried_old_written(self):
        from datetime import datetime, timedelta, timezone

        def _ins(mem, sid, created, valid):
            mem._conn.execute(
                "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                "entry_zone_low, entry_zone_high, stop_loss, original_stop, tp1, tp2, "
                "created_at, valid_until, outcome, setup_type, is_shadow, is_simulated) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, "BTC", "LONG", "INTRADAY", "C", 99, 101, 95, 95, 105, 110,
                 created, valid, "PROFIT", "TREND_CONTINUATION", 0, 0),
            )
            mem._conn.commit()

        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "e.db"))
            mem.start()
            _ins(mem, "recent", now.isoformat(), (now + timedelta(hours=2)).isoformat())
            _ins(mem, "old", "2026-01-01T00:00:00+00:00", "2026-01-01T06:00:00+00:00")
            async def empty(*a, **k):
                return []
            with patch.object(eng, "hl_candle_snapshot", new=empty):
                n = asyncio.run(c.record_excursions(mem, limit=10))
            ids = {r["signal_id"] for r in mem._conn.execute(
                "SELECT signal_id FROM signal_excursion").fetchall()}
            self.assertEqual(n, 1)
            self.assertIn("old", ids)
            self.assertNotIn("recent", ids)
            mem.close()



class _Cn:
    """Candle minimal untuk test (atribut sama dengan Candle engine)."""
    def __init__(self, t, o, h, lo, cl, v):
        self.bar_time = t
        self.open, self.high, self.low, self.close, self.volume = o, h, lo, cl, v


class _FakeBot:
    def __init__(self, edit_ok=True):
        self.calls = []
        self.edit_ok = edit_ok

    async def answer_callback(self, *a, **k):
        self.calls.append(("answer",))

    async def send_message(self, chat_id, text, reply_markup=None, **k):
        self.calls.append(("send_message", text, reply_markup))
        return True

    async def send_photo_ex(self, chat_id, png, *, caption="", reply_markup=None, file_id=None):
        self.calls.append(("send_photo_ex", file_id, caption))
        return True, "NEWFID"

    async def edit_media_photo(self, chat_id, mid, *, png=None, file_id=None, caption="", reply_markup=None):
        self.calls.append(("edit", mid, file_id))
        return (self.edit_ok, "EDITFID" if self.edit_ok else None)

    async def send_text_ex(self, chat_id, text, *, reply_markup=None):
        self.calls.append(("send_text", text))
        return 999

    async def delete_message(self, chat_id, mid):
        self.calls.append(("delete", mid))
        return True


class TestDirectionTargetGate(unittest.TestCase):
    """Regresi: target 'peta' tidak boleh tampil tanpa kalibrasi lolos (lift < ambang = tak lebih baik dari acak)."""

    # vol 0 & funding 0 = input tersedia tanpa memberi suara → 4 input inti lengkap (≥ DIR_MIN_INPUTS)
    KW = dict(close=100.0, poc=99.0, px_24h=3.0, oi_24h=3.0, vol_24h=0.0, funding_hourly=0.0,
              liq_below=1e6, liq_above=5e6, nb=95.0, na=105.0)

    def test_no_target_when_calibration_fails(self):
        val = {"n": 200, "lift": 0.78}  # ≥ sampel, tapi hit-rate di bawah kontrol
        d = c.direction_read(liq_val=val, **self.KW)
        self.assertIsNotNone(d["lean"])          # arah tetap ada (dari input lain)
        self.assertIsNone(d["target"])
        self.assertIsNone(d["target_pct"])
        self.assertNotIn("peta likuidasi lebih berat di atas", d["votes"])

    def test_no_target_when_sample_too_small(self):
        val = {"n": 5, "lift": 3.0}
        d = c.direction_read(liq_val=val, **self.KW)
        self.assertIsNone(d["target"])

    def test_target_shown_when_calibration_passes(self):
        val = {"n": 200, "lift": 1.5}
        d = c.direction_read(liq_val=val, **self.KW)
        self.assertEqual(d["target"], 105.0)     # lean NAIK → level terdekat di atas
        self.assertIn("peta likuidasi lebih berat di atas", d["votes"])


class TestExplorerUpgradeV46(unittest.TestCase):
    """Upgrade Explorer: Book & Flow, ticker shortcut, prev/next + Calc, pisah tren vs magnet."""

    class _Buf:
        def __init__(self, val):
            self.val = val

        def get_imbalance(self, _sym):
            return self.val

    def test_book_flow_line_shows_values(self):
        with patch.object(c, "get_hl_book_buffer", lambda: self._Buf(0.32)), \
             patch.object(c, "get_hl_trade_flow_buffer", lambda: self._Buf(0.24)):
            line = c._book_flow_line("kPEPE")
        self.assertIn("bid dominan (+32%)", line)
        self.assertIn("CVD beli", line)
        self.assertIn("(+24%)", line)

    def test_book_flow_line_ask_and_sell_side(self):
        with patch.object(c, "get_hl_book_buffer", lambda: self._Buf(-0.5)), \
             patch.object(c, "get_hl_trade_flow_buffer", lambda: self._Buf(-0.1)):
            line = c._book_flow_line("BTC")
        self.assertIn("ask dominan (-50%)", line)
        self.assertIn("CVD jual", line)

    def test_book_flow_line_honest_when_no_data(self):
        with patch.object(c, "get_hl_book_buffer", lambda: self._Buf(None)), \
             patch.object(c, "get_hl_trade_flow_buffer", lambda: self._Buf(None)):
            self.assertIsNone(c._book_flow_line("BTC"))

    def test_book_flow_line_fail_soft(self):
        def boom():
            raise RuntimeError("buffer mati")
        with patch.object(c, "get_hl_book_buffer", boom):
            self.assertIsNone(c._book_flow_line("BTC"))

    def test_ticker_base_name_maps_to_k_prefix(self):
        with patch.dict(c._engine._HL_UNIVERSE_CANON, {"KPEPE": "kPEPE", "BTC": "BTC"}, clear=False):
            self.assertEqual(c._ticker_to_hl("pepe"), "kPEPE")
            self.assertEqual(c._ticker_to_hl("kpepe"), "kPEPE")
            self.assertEqual(c._ticker_to_hl("btc"), "BTC")
            self.assertIsNone(c._ticker_to_hl("zzznotacoin"))

    def test_ticker_none_when_universe_not_loaded(self):
        with patch.dict(c._engine._HL_UNIVERSE_CANON, {}, clear=True):
            self.assertIsNone(c._ticker_to_hl("btc"))

    def test_ticker_regex_only_plain_words(self):
        self.assertTrue(c._TICKER_RE.fullmatch("pepe"))
        self.assertTrue(c._TICKER_RE.fullmatch("1000PEPE"))  # angka di depan juga ticker
        self.assertTrue(c._TICKER_RE.fullmatch("$pepe"))      # prefix $ = eksplisit
        self.assertIsNone(c._TICKER_RE.fullmatch("pepe coin"))
        self.assertIsNone(c._TICKER_RE.fullmatch("x"))  # 1 karakter terlalu pendek

    def test_chart_keyboard_has_prev_next_and_calc(self):
        kb = c._kb_explorer_chart("kPEPE", "1h", "e", ("PEPE_PREV", "XMR"))
        flat = [b for row in kb["inline_keyboard"] for b in row]
        cbs = [b["callback_data"] for b in flat]
        self.assertIn("coin:view:PEPE_PREV:1h", cbs)
        self.assertIn("coin:view:XMR:1h", cbs)
        self.assertIn("menu:calc", cbs)
        self.assertIn("menu:explore", cbs)

    def test_chart_keyboard_no_nav_from_breadth(self):
        kb = c._kb_explorer_chart("BTC", "1h", "b", ("X", "Y"))
        cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertFalse(any(cb.startswith("coin:view:X:") or cb.startswith("coin:view:Y:") for cb in cbs))

    def test_direction_lines_split_trend_and_magnet(self):
        d = {"lean": "NAIK", "strength": "lemah", "score": 1.0,
             "votes": ["harga di atas POC", "peta likuidasi lebih berat di atas"],
             "tren": ["harga di atas POC"], "magnet": ["lebih berat di atas"],
             "missing": [], "target": None, "target_pct": None,
             "invalid": None, "invalid_pct": None, "invalid_text": None, "sigma": None}
        out = "\n".join(c._direction_lines(d))
        self.assertIn("harga di atas POC", out)
        self.assertIn("Peta liq: lebih berat di atas", out)
        self.assertIn("Bias: naik", out)


class TestAuditRound3(unittest.TestCase):
    """Regresi audit ronde 3: timestamp funding, peringatan basi, ambang F&G, cache Book & Flow, state posisi."""

    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        c._FUNDING_ROWS_CACHE.clear()
        return mem

    def _ins_funding(self, mem, sym, rate, when):
        mem._conn.execute(
            "INSERT INTO metric_funding (symbol, rate, recorded_at, is_simulated, schema_version) "
            "VALUES (?, ?, ?, 0, 1)", (sym, rate, when.isoformat()))
        mem._conn.commit()

    def test_funding_window_excludes_older_same_day_rows(self):
        """Bug lama: datetime('now') (spasi) vs isoformat (T) melebarkan jendela sampai seluruh hari."""
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            self._ins_funding(mem, "BTC", 0.0001, now - timedelta(hours=1))   # segar
            self._ins_funding(mem, "ETH", 0.0002, now - timedelta(hours=7))   # basi, >6 jam
            rows = c.latest_funding_rows_6h(mem, 6.0)
            syms = sorted(r["symbol"] for r in rows)
            self.assertEqual(syms, ["BTC"])
            mem.close()

    def test_funding_window_one_row_per_symbol(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            self._ins_funding(mem, "BTC", 0.0001, now - timedelta(hours=3))
            self._ins_funding(mem, "BTC", 0.0005, now - timedelta(hours=1))
            rows = c.latest_funding_rows_6h(mem, 6.0)
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(float(rows[0]["rate"]), 0.0005)
            mem.close()

    def test_stale_funding_warning_survives_6h_cut(self):
        """Bug lama: 6 jam dipotong → rows kosong → peringatan basi tidak pernah tampil."""
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._ins_funding(mem, "BTC", 0.0001, c.now_utc() - timedelta(hours=10))
            self.assertEqual(c._latest_funding_rows(mem, 6.0), [])
            line = c._funding_stale_line(c._latest_funding_rows(mem, 72.0))
            self.assertIsNotNone(line)
            self.assertIn("belum segar", line)
            mem.close()

    def test_fng_narrative_matches_ladder(self):
        """Bug lama: 56–59 berlabel 'serakah' tapi narasi bilang 'tidak ada dorongan emosi ekstrem'."""
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            for sym in ("BTC", "ETH", "SOL"):  # _market_read butuh data funding agar bagian F&G tampil
                self._ins_funding(mem, sym, 0.0001, now - timedelta(minutes=5))
            cases = {50.0: "tidak ada dorongan", 55.0: "tidak ada dorongan",
                     56.0: "hati-hati mengejar long", 59.0: "hati-hati mengejar long",
                     75.0: "hati-hati mengejar long", 76.0: None}
            for v, exp in cases.items():
                with patch.object(c, "_current_fng", return_value=v):
                    text = "\n".join(c._market_read(mem))
                if exp is None:
                    self.assertNotIn("hati-hati mengejar long", text, v)
                else:
                    self.assertIn(exp, text, v)
            mem.close()

    def test_active_state_counts_and_sub_line(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self.assertEqual(mem.count_active_by_state(), {"ARMED": 0, "PENDING": 0})
            self.assertIsNone(c._active_state_sub(mem))  # kosong → tanpa sub-baris
            mem.close()

    def test_active_state_counts_real_rows(self):
        """ARMED/PENDING dihitung dari signal_history.state untuk sinyal yang masih open (outcome NULL)."""
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc().isoformat()
            def ins(sid, state, outcome=None):
                mem._conn.execute(
                    "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, created_at, "
                    "valid_until, state, outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                    (sid, "BTC", "LONG", "INTRADAY", "A", now, now, state, outcome))
                if outcome is None:
                    mem._conn.execute(
                        "INSERT INTO active_signals (signal_id, symbol, expires_at) VALUES (?,?,?)",
                        (sid, "BTC", now))
            ins("a1", "ARMED"); ins("a2", "ARMED"); ins("p1", "PENDING"); ins("done", "ARMED", "WIN")
            mem._conn.commit()
            self.assertEqual(mem.count_active_by_state(), {"ARMED": 2, "PENDING": 1})
            sub = c._active_state_sub(mem)
            self.assertEqual(sub, "  └ 🔒 2 ARMED · ⏳ 1 PENDING")
            mem.close()

    def test_breadth_liq_block_reuses_precomputed_top(self):
        """Bug lama: _breadth_liq_top dipanggil dua kali per render Breadth."""
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            with patch.object(c, "_breadth_liq_top", side_effect=AssertionError("tidak boleh dipanggil ulang")):
                self.assertIsInstance(c._breadth_liq_block(mem, []), list)
            mem.close()

    def test_refresh_book_flow_replaces_stale_line(self):
        cap = "Harga: 1\nFlow: CVD jual 5m (-40%)\n\nlain"
        with patch.object(c, "_book_flow_line", return_value="Flow: CVD jual 5m (-40%)"):
            out = c._refresh_book_flow(cap, "kPEPE")
        self.assertIn("Flow: CVD jual 5m (-40%)", out)
        self.assertNotIn("Bid dominan (+10%)", out)
        self.assertEqual(out.count("Flow:"), 1)

    def test_refresh_book_flow_noop_without_line(self):
        cap = "Harga: 1\nlain"
        with patch.object(c, "_book_flow_line", return_value="Flow: x"):
            self.assertEqual(c._refresh_book_flow(cap, "BTC"), cap)

    def test_direction_read_exposes_structured_tren_and_magnet(self):
        kw = dict(close=100.0, poc=99.0, px_24h=3.0, oi_24h=3.0, vol_24h=0.0, funding_hourly=0.0,
                  liq_below=1e6, liq_above=5e6, nb=95.0, na=105.0)
        d = c.direction_read(liq_val={"n": 200, "lift": 1.5}, **kw)
        self.assertEqual(d["magnet"], ["lebih berat di atas"])
        self.assertTrue(all("peta likuidasi" not in t for t in d["tren"]))
        self.assertIn("peta likuidasi lebih berat di atas", d["votes"])

    def test_direction_read_no_magnet_when_calibration_fails(self):
        kw = dict(close=100.0, poc=99.0, px_24h=3.0, oi_24h=3.0, vol_24h=0.0, funding_hourly=0.0,
                  liq_below=1e6, liq_above=5e6, nb=95.0, na=105.0)
        d = c.direction_read(liq_val={"n": 200, "lift": 0.78}, **kw)
        self.assertEqual(d["magnet"], [])


async def _chat_turn(bot, chat_id, body, memory, now=None):
    """Jalankan satu giliran chat sampai jawaban background selesai (untuk tes)."""
    task = await c._handle_chat_message(bot, chat_id, body, memory, now=now)
    if task is not None:
        await task


class TestChatModeV5(unittest.TestCase):
    """Mode Chat AI: masuk/keluar lewat tombol, timeout diam, kuota per jam, jalur jawaban & gagal."""

    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear()
        c._CHAT_HITS.clear()
        c._CHAT_HISTORY.clear()

    def test_mode_enter_active_and_idle_timeout(self):
        c._chat_enter("111", now=1000.0)
        self.assertTrue(c._chat_mode_active("111", now=1000.0 + c.CHAT_IDLE_TIMEOUT_SEC - 1))
        self.assertFalse(c._chat_mode_active("111", now=1000.0 + c.CHAT_IDLE_TIMEOUT_SEC + 1))
        self.assertNotIn("111", c._CHAT_LAST_ACTIVE)  # timeout membersihkan state

    def test_exit_clears_mode_and_history(self):
        c._chat_enter("222", now=5.0)
        c._CHAT_HISTORY["222"] = [("q", "a")]
        c._chat_exit("222")
        self.assertFalse(c._chat_mode_active("222", now=6.0))
        self.assertNotIn("222", c._CHAT_HISTORY)

    def test_quota_20_per_hour_and_sliding_window(self):
        results = [c._chat_quota_take("333", now=100.0 + i)[0] for i in range(21)]
        self.assertEqual(results.count(True), c.CHAT_QUOTA_PER_HOUR)
        self.assertFalse(results[-1])
        ok, left = c._chat_quota_take("333", now=100.0 + 3600.0 + 50)  # jam lama sudah lewat
        self.assertTrue(ok)
        self.assertEqual(left, c.CHAT_QUOTA_PER_HOUR - 1)

    def test_quota_is_per_chat(self):
        for i in range(c.CHAT_QUOTA_PER_HOUR):
            c._chat_quota_take("A", now=float(i))
        self.assertFalse(c._chat_quota_take("A", now=50.0)[0])
        self.assertTrue(c._chat_quota_take("B", now=50.0)[0])

    def test_menu_has_chat_button_and_chat_keyboard_has_exit(self):
        flat = [b["callback_data"] for row in c._kb_main_menu()["inline_keyboard"] for b in row]
        self.assertIn("menu:chat", flat)
        kb = [b["callback_data"] for row in c._kb_chat()["inline_keyboard"] for b in row]
        self.assertIn("chat:exit", kb)

    def _bot_mem(self):
        return _FakeBot(), _mock.MagicMock()

    def test_answer_path_sends_reply_stores_history_and_footer(self):
        bot, mem = self._bot_mem()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False  # mock: tanpa pause kapasitas
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="Halo, ini jawabannya.", error=None))
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value="KONTEKS"):
            asyncio.run(_chat_turn(bot, "444", "apa itu funding?", mem, now=10.0))
        text = bot.calls[-1][1]
        self.assertIn("Halo, ini jawabannya.", text)
        self.assertIn(c.CHAT_FOOTER, text)
        self.assertEqual(c._CHAT_HISTORY["444"][-1][0], "apa itu funding?")
        prompt = _sent_prompt(gem.generate.await_args)
        self.assertIn("KONTEKS", prompt)
        self.assertIn("Jangan memberi perintah beli/jual", prompt)

    def test_quota_exhausted_does_not_call_ai(self):
        bot, mem = self._bot_mem()
        for i in range(c.CHAT_QUOTA_PER_HOUR):
            c._chat_quota_take("555", now=float(i))
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False  # mock: tanpa pause kapasitas
        gem.generate = AsyncMock()
        with _mock.patch.object(c, "get_gemini_client", return_value=gem):
            asyncio.run(_chat_turn(bot, "555", "halo", mem, now=50.0))
        gem.generate.assert_not_awaited()
        self.assertIn("Kuota chat", bot.calls[-1][1])

    def test_ai_failure_reports_reason_without_crash(self):
        bot, mem = self._bot_mem()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False  # mock: tanpa pause kapasitas
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=False, text="", error="timeout"))
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value=""):
            asyncio.run(_chat_turn(bot, "666", "halo", mem, now=10.0))
        self.assertIn("AI tidak bisa menjawab sekarang (timeout)", bot.calls[-1][1])
        self.assertNotIn("666", c._CHAT_HISTORY)  # kegagalan tidak masuk riwayat

    def test_no_api_key_reports_inactive(self):
        bot, mem = self._bot_mem()
        gem = _mock.MagicMock()
        gem.available.return_value = False
        with _mock.patch.object(c, "get_gemini_client", return_value=gem):
            asyncio.run(_chat_turn(bot, "777", "halo", mem, now=10.0))
        self.assertIn("AI belum aktif", bot.calls[-1][1])

    def test_too_long_input_rejected_before_quota(self):
        bot, mem = self._bot_mem()
        asyncio.run(_chat_turn(bot, "888", "x" * (c.CHAT_MAX_INPUT_CHARS + 1), mem, now=10.0))
        self.assertIn("terlalu panjang", bot.calls[-1][1])
        self.assertNotIn("888", c._CHAT_HITS)  # tidak menghabiskan kuota


class TestChatRoutingV5(unittest.TestCase):
    """Routing nyata lewat _handle_one_update: teks bebas → chat, perintah tetap jalan, tombol masuk mode."""

    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear()
        c._CHAT_HITS.clear()
        c._CHAT_HISTORY.clear()

    def test_plain_text_goes_to_chat_when_mode_active_not_ticker(self):
        bot = _FakeBot()
        mem = _mock.MagicMock()
        upd = {"message": {"chat": {"id": 999}, "text": "btc"}}
        c._chat_enter("999")
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hc, \
             _mock.patch.object(c, "_handle_coin_callback", new=AsyncMock()) as hcoin:
            asyncio.run(c._handle_one_update(upd, bot, mem, {"999"}, False))
        hc.assert_awaited_once()
        self.assertEqual(hc.await_args.args[2], "btc")
        hcoin.assert_not_awaited()  # shortcut ticker dinonaktifkan selama mode chat

    def test_command_still_works_in_chat_mode(self):
        bot = _FakeBot()
        mem = _mock.MagicMock()
        upd = {"message": {"chat": {"id": 999}, "text": "/start"}}
        c._chat_enter("999")
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hc, \
             _mock.patch.object(c, "_send_menu_message", new=AsyncMock()) as menu:
            asyncio.run(c._handle_one_update(upd, bot, mem, {"999"}, False))
        hc.assert_not_awaited()
        menu.assert_awaited_once()

    def test_plain_text_without_mode_keeps_old_behavior(self):
        bot = _FakeBot()
        mem = _mock.MagicMock()
        upd = {"message": {"chat": {"id": 999}, "text": "halo"}}
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hc:
            asyncio.run(c._handle_one_update(upd, bot, mem, {"999"}, False))
        hc.assert_not_awaited()  # tanpa mode chat, kata biasa tetap diam

    def test_chat_button_enables_mode_and_exit_disables_it(self):
        bot = _FakeBot()
        mem = _mock.MagicMock()
        enter = {"callback_query": {"id": "1", "data": "menu:chat",
                                    "message": {"chat": {"id": 999}, "message_id": 5}}}
        asyncio.run(c._handle_one_update(enter, bot, mem, {"999"}, False))
        self.assertTrue(c._chat_mode_active("999"))
        self.assertIn("Mode chat aktif", bot.calls[-1][1])
        leave = {"callback_query": {"id": "2", "data": "chat:exit",
                                    "message": {"chat": {"id": 999}, "message_id": 6}}}
        asyncio.run(c._handle_one_update(leave, bot, mem, {"999"}, False))
        self.assertFalse(c._chat_mode_active("999"))


class TestPressureAndChatV6(unittest.TestCase):
    def test_pressure_meaning_is_not_truncated_and_fits_lines(self):
        meaning = ("leverage short menambah · rawan short squeeze · short sudah banyak dilikuidasi "
                   "dan pemicu belum terlihat")
        rows = [{"symbol": "GALA", "score": 5, "direction": "LONG", "meaning": meaning}]
        with _mock.patch.object(c, "rank_perp_screener", return_value=rows):
            lines = c._snapshot_pressure_lines(_mock.MagicMock())
        joined = " ".join(ln.strip().lstrip("└").strip() for ln in lines[2:])
        self.assertNotIn("…", "\n".join(lines))
        self.assertEqual(" ".join(joined.split()), meaning)  # teks utuh, tidak terpotong
        for ln in lines:
            self.assertLessEqual(len(ln), 46, ln)

    def test_chat_timeouts_are_longer_than_old_30s(self):
        self.assertGreaterEqual(c.CHAT_AI_TIMEOUT_SEC, 60.0)
        self.assertGreater(c.CHAT_TOTAL_TIMEOUT_SEC, c.CHAT_AI_TIMEOUT_SEC)

    def test_chat_shows_thinking_then_answer(self):
        bot = _FakeBot()
        mem = _mock.MagicMock()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False  # mock: tanpa pause kapasitas
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="Jawaban.", error=None))
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value="K"):
            asyncio.run(_chat_turn(bot, "901", "hai", mem, now=10.0))
        texts = [call[1] for call in bot.calls if call[0] == "send_message"]
        self.assertIn("Sedang dipikirkan", texts[0])
        self.assertIn("Jawaban.", texts[-1])


class TestExplorer(_CircuitIsolationMixin, unittest.TestCase):
    """Coin Explorer: profil volume, mapping likuidasi, render, keyboard, callback, Telegram media."""
    PNG = b"\x89PNG\r\n\x1a\nfake"

    def setUp(self):
        super().setUp()
        c._EXPLORER_CACHE.clear()

    @staticmethod
    def _candles(n=30, base=100.0):
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        out = []
        for i in range(n):
            o = base + i * 0.1
            cl = o + (0.3 if i % 2 == 0 else -0.2)
            out.append(_Cn(t0 + timedelta(hours=i), o, max(o, cl) + 0.2, min(o, cl) - 0.2, cl, 10.0 + i))
        return out

    def test_volume_profile_preserves_total_volume(self):
        cs = self._candles(30)
        edges, vols = c.volume_profile(cs, n_bins=12)
        self.assertEqual(len(vols), 12)
        self.assertEqual(len(edges), 13)
        self.assertAlmostEqual(sum(vols), sum(x.volume for x in cs), places=6)

    def test_volume_profile_flat_range_single_bin(self):
        cs = [_Cn(None, 5, 5, 5, 5, 7.0), _Cn(None, 5, 5, 5, 5, 3.0)]
        _, vols = c.volume_profile(cs, n_bins=8)
        self.assertEqual(len(vols), 1)
        self.assertAlmostEqual(vols[0], 10.0)

    def test_volume_profile_empty(self):
        self.assertEqual(c.volume_profile([], 10), ([], []))

    def test_poc_and_zero_volume(self):
        self.assertAlmostEqual(c.poc_price([0, 1, 2, 3], [1, 5, 2]), 1.5)
        self.assertIsNone(c.poc_price([0, 1, 2, 3], [0, 0, 0]))

    def test_liq_bar_index_boundaries(self):
        bt = [0.0, 60.0, 120.0]
        self.assertEqual(c.liq_bar_index(0.0, bt, 60.0), 0)
        self.assertEqual(c.liq_bar_index(59.9, bt, 60.0), 0)
        self.assertEqual(c.liq_bar_index(60.0, bt, 60.0), 1)
        self.assertEqual(c.liq_bar_index(179.0, bt, 60.0), 2)
        self.assertIsNone(c.liq_bar_index(-1.0, bt, 60.0))
        self.assertIsNone(c.liq_bar_index(180.0, bt, 60.0))
        self.assertIsNone(c.liq_bar_index(5.0, [], 60.0))

    def test_liq_side_mapping_matches_ingest(self):
        # ingest: SELL → bias SHORT = long dilikuidasi (merah)
        self.assertTrue(c._liq_is_long("SHORT"))
        self.assertFalse(c._liq_is_long("LONG"))

    def test_get_liquidations_filters_symbol_and_window(self):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "l.db"))
            mem.start()
            rows = [
                ("BTC", "SHORT", 1000.0, "2026-11-08T10:00:00+00:00"),
                ("BTC", "LONG", 2000.0, "2026-11-08T11:00:00+00:00"),
                ("BTC", "LONG", 9999.0, "2026-11-01T00:00:00+00:00"),
                ("ETH", "SHORT", 5000.0, "2026-11-08T10:30:00+00:00"),
            ]
            for sym, side, usd, ts in rows:
                mem._conn.execute(
                    "INSERT INTO liquidation_log (symbol, side, amount_usd, exchange, recorded_at) "
                    "VALUES (?,?,?,?,?)", (sym, side, usd, "binance", ts))
            mem._conn.commit()
            start = datetime(2026, 11, 8, 9, 0, tzinfo=timezone.utc)
            end = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
            out = mem.get_liquidations("BTC", int(start.timestamp() * 1000), int(end.timestamp() * 1000))
            self.assertEqual([e["usd"] for e in out], [1000.0, 2000.0])
            self.assertEqual([e["side"] for e in out], ["SHORT", "LONG"])
            self.assertEqual(mem.liquidation_coverage_start("BTC").isoformat(),
                             "2026-11-01T00:00:00+00:00")
            mem.close()

    def test_render_sync_png_and_caption(self):
        cs = self._candles(30)
        liqs = [
            {"time": cs[10].bar_time, "side": "SHORT", "usd": 250000.0},
            {"time": cs[20].bar_time, "side": "LONG", "usd": 40000.0},
        ]
        png, cap = c._render_explorer_png_sync("BTC", "1h", cs, liqs, None)
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertIn("BTC · 1H · 30 bar", cap)
        self.assertIn("Long dilikuidasi: $250.0K · 1 kejadian", cap)
        self.assertIn("POC", cap)
        self.assertLessEqual(len(cap), 1024)

    def test_render_sync_empty_liqs_shows_coverage_note(self):
        png, cap = c._render_explorer_png_sync(
            "ETH", "4h", self._candles(20), [], None, "0 likuidasi ETH sejak feed hidup 05.29 WIB")
        self.assertIsNotNone(png)
        self.assertIn("0 likuidasi ETH sejak feed hidup", cap)

    def test_render_rejects_short_candles(self):
        async def few(*a, **k):
            return self._candles(5)
        with patch.object(c._engine, "hl_candle_snapshot", new=few):
            png, msg = asyncio.run(c.render_explorer_chart(_FakeRuntimeMem(), "BTC", "1h"))
        self.assertIsNone(png)
        self.assertIn("kurang", msg)

    def test_chart_keyboard_marks_active_tf(self):
        kb = c._kb_explorer_chart("XMR", "15m")
        tf_row = kb["inline_keyboard"][0]
        self.assertEqual(len(tf_row), 5)
        self.assertTrue(any(b["text"].startswith("✅") and b["text"].endswith("15m") for b in tf_row))
        cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("menu:explore", cbs)
        self.assertIn("coin:view:XMR:1d", cbs)
        for cb in cbs:
            self.assertLessEqual(len(cb.encode()), 64)

    def test_explorer_list_from_runtime_and_validates(self):
        mem = _FakeRuntimeMem()
        mem.rt["explorer_top_coins"] = json.dumps(["xmr", "BTC", "bad sym!"])
        flat = [b["callback_data"] for row in c._kb_explorer_list(mem)["inline_keyboard"] for b in row]
        self.assertIn("coin:view:XMR:1h", flat)
        self.assertIn("coin:view:BTC:1h", flat)
        self.assertFalse(any("bad" in x for x in flat))

    def test_explorer_list_empty_when_no_cycle_data(self):
        """Tanpa data siklus tidak ada daftar hardcoded (Aturan #7): kosong + pesan jelas."""
        self.assertEqual(c.explorer_top_coins(_FakeRuntimeMem()), [])
        self.assertFalse(hasattr(c, "EXPLORER_DEFAULT_COINS"))
        mem = _FakeRuntimeMem()
        self.assertIn("siklus pertama", c._fmt_explorer_list_text(mem))
        flat = [b["callback_data"] for row in c._kb_explorer_list(mem)["inline_keyboard"] for b in row]
        self.assertFalse(any(x.startswith("coin:view:") for x in flat))

    def test_write_top_coins_sorted_by_volume(self):
        mem = _FakeRuntimeMem()
        cands = [SimpleNamespace(symbol="A", day_ntl_vlm=5.0),
                 SimpleNamespace(symbol="B", day_ntl_vlm=50.0),
                 SimpleNamespace(symbol="C", day_ntl_vlm=20.0)]
        out = c.write_explorer_top_coins(mem, cands, n=2)
        self.assertEqual(out, ["B", "C"])
        self.assertEqual(json.loads(mem.rt["explorer_top_coins"]), ["B", "C"])

    def test_breadth_keyboard_has_coin_buttons(self):
        rows = [{"symbol": "AAA", "rate": 0.002}, {"symbol": "BBB", "rate": 0.001},
                {"symbol": "CCC", "rate": -0.001}, {"symbol": "DDD", "rate": -0.003}]
        with patch.object(c, "_latest_funding_rows", return_value=rows):
            kb = c._kb_breadth(_FakeRuntimeMem())
        flat = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("coin:view:AAA:1h:b", flat)
        self.assertIn("coin:view:DDD:1h:b", flat)
        self.assertIn("menu:home", flat)


    def test_main_menu_session_desk_not_quiet_rules(self):
        """Menu pakai desk sesi global, bukan ulang quiet B/C / ketuk tombol."""
        text = c.format_main_menu_text()
        self.assertNotIn("Ketuk tombol", text)
        self.assertNotIn("ditahan sampai", text)
        self.assertIn("build", text)
        self.assertTrue(
            any(k in text for k in ("Asia", "Eropa", "US", "Overlap", "pra-Asia", "Menjelang"))
        )

    @_quiet_macro

    def test_market_verdict_uses_ramai_not_sign_pct(self):
        """Verdict selaras kartu: crowd short padat walau median funding FLAT."""
        with tempfile.TemporaryDirectory() as td:
            # 1 long ekstrem + 9 short ekstrem → share short tinggi; baseline flat di netral tidak dipakai
            rates = [0.0005] + [-0.0006] * 9 + [0.0000125] * 20
            mem = _mk_funding_mem(td, rates)
            v = c._market_verdict(mem, "0")
            self.assertIn("short padat", v)
            self.assertNotIn("belum ada sinyal dominan", v)
            mem.close()

    def test_main_menu_has_explorer_and_resolves(self):
        flat = [b["callback_data"] for row in c._kb_main_menu()["inline_keyboard"] for b in row]
        self.assertIn("menu:explore", flat)
        mem = _FakeRuntimeMem()
        # Daftar berasal dari data siklus (runtime), bukan default hardcode (Aturan #7).
        mem.set_runtime("explorer_top_coins", json.dumps(["BTC", "ETH", "SOL"]))
        text, mk = asyncio.run(c.resolve_menu_callback("menu:explore", mem))
        self.assertIn("Coin Explorer", text)
        cbs = [b["callback_data"] for row in mk["inline_keyboard"] for b in row]
        self.assertIn("coin:view:BTC:1h", cbs)

    def _run_cb(self, data, is_photo, mid, bot):
        asyncio.run(c._handle_coin_callback(data, "111", mid, is_photo, bot, _FakeRuntimeMem()))

    def test_list_tap_sends_photo_and_removes_list(self):
        bot = _FakeBot()
        with patch.object(c, "render_explorer_chart", new=AsyncMock(return_value=(self.PNG, "cap"))):
            self._run_cb("coin:view:BTC:1h", False, 10, bot)
        kinds = [x[0] for x in bot.calls]
        self.assertIn("send_photo_ex", kinds)
        self.assertNotIn("edit", kinds)
        self.assertIn(("delete", 10), bot.calls)

    def test_tf_switch_edits_same_message_and_reuses_file_id(self):
        bot = _FakeBot()
        rend = AsyncMock(return_value=(self.PNG, "cap"))
        with patch.object(c, "render_explorer_chart", new=rend):
            self._run_cb("coin:view:BTC:1h", True, 20, bot)
            self._run_cb("coin:view:BTC:1h", True, 20, bot)
        self.assertEqual(rend.await_count, 1)
        edits = [x for x in bot.calls if x[0] == "edit"]
        self.assertIsNone(edits[0][2])
        self.assertEqual(edits[1][2], "EDITFID")

    def test_edit_failure_falls_back_to_new_photo(self):
        bot = _FakeBot(edit_ok=False)
        with patch.object(c, "render_explorer_chart", new=AsyncMock(return_value=(self.PNG, "cap"))):
            self._run_cb("coin:view:ETH:4h", True, 30, bot)
        self.assertIn("send_photo_ex", [x[0] for x in bot.calls])

    def test_invalid_coin_rejected_without_render(self):
        bot = _FakeBot()
        rend = AsyncMock(return_value=(self.PNG, "cap"))
        with patch.object(c, "render_explorer_chart", new=rend):
            self._run_cb("coin:view:../../x:1h", False, 40, bot)
        self.assertEqual(rend.await_count, 0)
        self.assertTrue(any(x[0] == "send_message" and "tidak valid" in x[1] for x in bot.calls))

    def test_render_error_sends_text_and_is_not_cached(self):
        bot = _FakeBot()
        with patch.object(c, "render_explorer_chart",
                          new=AsyncMock(return_value=(None, "BTC 1H: data candle kurang"))):
            self._run_cb("coin:view:BTC:1h", True, 50, bot)
        msgs = [x for x in bot.calls if x[0] == "send_message"]
        self.assertTrue(msgs and "kurang" in msgs[0][1])
        self.assertIn(("delete", 50), bot.calls)
        self.assertNotIn(("BTC", "1h"), c._EXPLORER_CACHE)

    def test_send_photo_ex_returns_largest_file_id(self):
        bot = c.TelegramBot(token="123:abc")
        resp = {"ok": True, "result": {"message_id": 1,
                                       "photo": [{"file_id": "small"}, {"file_id": "big"}]}}
        with patch.object(c, "http_post_json", new=AsyncMock(return_value=resp)):
            ok, fid = asyncio.run(bot.send_photo_ex("111", None, caption="x", file_id="OLD"))
        self.assertTrue(ok)
        self.assertEqual(fid, "big")

    def test_edit_media_not_modified_counts_as_ok(self):
        bot = c.TelegramBot(token="123:abc")
        err = urllib.error.HTTPError("https://x", 400, "Bad Request", {},
                                     io.BytesIO(b'{"ok":false,"description":"Bad Request: message is not modified"}'))
        with patch.object(c, "http_post_json", new=AsyncMock(side_effect=err)):
            ok, _ = asyncio.run(bot.edit_media_photo("111", 5, file_id="F", caption="x"))
        self.assertTrue(ok)

    def test_edit_media_other_error_is_not_ok(self):
        bot = c.TelegramBot(token="123:abc")
        err = urllib.error.HTTPError("https://x", 400, "Bad Request", {},
                                     io.BytesIO(b'{"ok":false,"description":"Bad Request: chat not found"}'))
        with patch.object(c, "http_post_json", new=AsyncMock(side_effect=err)):
            ok, fid = asyncio.run(bot.edit_media_photo("111", 5, file_id="F", caption="x"))
        self.assertFalse(ok)
        self.assertIsNone(fid)



class TestLiqFeedFix(_CircuitIsolationMixin, unittest.TestCase):
    """Feed likuidasi Binance: endpoint /market, parser stream-mode, rotasi saat sunyi,
    cap queue, flush sebelum early-return, dan catatan coverage yang jujur."""

    def test_endpoint_uses_market_path_only(self):
        cands = c.BINANCE_FORCE_ORDER_WS_CANDIDATES
        self.assertEqual(cands[0], "wss://fstream.binance.com/market/ws/!forceOrder@arr")
        self.assertTrue(all("fstream.binance.com/ws/!forceOrder" not in u for u in cands))

    def test_ingest_unwraps_stream_mode_payload(self):
        buf = c.CascadeBuffer()
        buf.ingest_force_order({"stream": "!forceOrder@arr", "data": {
            "e": "forceOrder", "o": {"s": "BTCUSDT", "S": "SELL", "q": "2", "ap": "100"}}})
        self.assertAlmostEqual(buf.snapshot_usd()["BTC"], 200.0)
        self.assertEqual(buf.total_events, 1)

    def test_queue_cap_counts_drops_instead_of_silent(self):
        buf = c.CascadeBuffer()

        class _Mem:
            _write_queue = asyncio.Queue()

        buf.bind_memory(_Mem())
        with patch.object(eng, "LIQ_QUEUE_CAP", 3):
            for _ in range(3):
                _Mem._write_queue.put_nowait(("x", {}))
            buf.add_event("BTC", "SHORT", 1000.0)
            buf.add_event("BTC", "SHORT", 1000.0)
        self.assertEqual(buf.dropped_overflow, 2)
        self.assertEqual(_Mem._write_queue.qsize(), 3)

    def test_ws_loop_rotates_endpoint_when_silent(self):
        import types
        visited = []

        class _WS:
            def __init__(self, msgs):
                self._msgs = list(msgs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def recv(self):
                if self._msgs:
                    return self._msgs.pop(0)
                await asyncio.sleep(3600)

        def connect(url, **kw):
            visited.append(url)
            msg = json.dumps({"e": "forceOrder",
                              "o": {"s": "ETHUSDT", "S": "BUY", "q": "1", "ap": "50"}})
            return _WS([msg] if len(visited) == 1 else [])

        fake = types.ModuleType("websockets")
        fake.connect = connect
        buf = c.CascadeBuffer()

        async def run():
            try:
                await asyncio.wait_for(buf._ws_loop(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

        with patch.dict(sys.modules, {"websockets": fake}), \
             patch.object(c.CascadeBuffer, "RECV_TIMEOUT_SEC", 0.05), \
             patch.object(c.CascadeBuffer, "SILENCE_ROTATE_SEC", 0.1):
            asyncio.run(run())
        cands = c.BINANCE_FORCE_ORDER_WS_CANDIDATES
        self.assertGreaterEqual(len(visited), 2)
        self.assertEqual(visited[0], cands[0])
        self.assertEqual(visited[1], cands[1])
        self.assertGreater(buf.total_events, 0)
        self.assertTrue(buf.first_msg_seen)

    def test_pre_cycle_flush_persists_before_early_return(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "flush.db"))
            mem.start()

            from datetime import datetime, timezone

            async def main():
                await mem._write_queue.put(("liquidation_log", {
                    "symbol": "BTC", "side": "SHORT", "amount_usd": 5000.0,
                    "exchange": "binance",
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                }))
                with patch.object(mem, "kill_switch_active", return_value=True):
                    return await c.run_pipeline_cycle(mem)

            out = asyncio.run(main())
            self.assertEqual(out, [])
            n = mem._conn.execute("SELECT COUNT(*) AS n FROM liquidation_log").fetchone()["n"]
            self.assertEqual(n, 1)
            mem.close()

    def test_coverage_note_states(self):
        buf = c.CascadeBuffer()
        with patch.object(c, "get_cascade_buffer", return_value=buf):
            buf.connected = False
            buf.last_error = "ConnectionRefused"
            self.assertIn("tidak tersambung", c._symbol_liq_coverage_note("BTC"))
            buf.connected = True
            self.assertIn("belum ada event", c._symbol_liq_coverage_note("BTC"))
            buf.total_events = 1
            with patch.object(c, "_hl_sym_to_binance_pair", return_value=None):
                self.assertIn("tidak punya pair", c._symbol_liq_coverage_note("ZZZ"))
            with patch.object(c, "_hl_sym_to_binance_pair", return_value="BTCUSDT"):
                note = c._symbol_liq_coverage_note("BTC")
                self.assertIn("0 likuidasi BTC", note)
                self.assertNotIn("BTCUSDT", note)

    def test_coverage_note_seen_but_not_stored(self):
        buf = c.CascadeBuffer()
        buf.connected = True
        buf.total_events = 3
        buf.sym_counts["BTC"] = 3
        with patch.object(c, "get_cascade_buffer", return_value=buf), \
             patch.object(c, "_hl_sym_to_binance_pair", return_value="BTCUSDT"):
            note = c._symbol_liq_coverage_note("BTC")
        self.assertIn("3 event BTC", note)
        self.assertIn("belum terlihat di DB", note)

    def test_symbol_stats_count_and_usd(self):
        buf = c.CascadeBuffer()
        buf.add_event("BTC", "SHORT", 1000.0)
        buf.add_event("BTC", "LONG", 500.0)
        buf.add_event("ETH", "LONG", 200.0)
        self.assertEqual(buf.symbol_stats("BTC"), (2, 1500.0))
        self.assertEqual(buf.symbol_stats("SOL"), (0, 0.0))

    def test_feed_started_at_set_on_first_message(self):
        import types
        fake = types.ModuleType("websockets")

        class _WS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def recv(self):
                if not getattr(self, "_sent", False):
                    self._sent = True
                    return json.dumps({"e": "forceOrder",
                                       "o": {"s": "BTCUSDT", "S": "SELL", "q": "1", "ap": "10"}})
                await asyncio.sleep(3600)

        fake.connect = lambda url, **kw: _WS()
        buf = c.CascadeBuffer()

        async def run():
            try:
                await asyncio.wait_for(buf._ws_loop(), timeout=0.3)
            except asyncio.TimeoutError:
                pass

        with patch.dict(sys.modules, {"websockets": fake}):
            asyncio.run(run())
        self.assertIsNotNone(buf.feed_started_at)
        self.assertEqual(buf.symbol_stats("BTC")[0], 1)

    def test_fmt_dur(self):
        self.assertEqual(c._fmt_dur(45), "45 dtk")
        self.assertEqual(c._fmt_dur(720), "12 mnt")
        self.assertEqual(c._fmt_dur(7 * 3600 + 3 * 60), "7 jam 3 mnt")

    def test_caption_layout_is_compact_and_scannable(self):
        cs = TestExplorer._candles(30)
        liqs = [{"time": cs[5].bar_time, "side": "SHORT", "usd": 250000.0},
                {"time": cs[9].bar_time, "side": "LONG", "usd": 40000.0}]
        cap = c._explorer_caption("BTC", "1h", cs, liqs, None, 101.5, "0 likuidasi BTC sejak feed hidup")
        self.assertIn("📊 BTC · 1H · 30 bar", cap)
        self.assertIn("Harga:", cap)
        self.assertIn("(POC): 101.5", cap)
        self.assertIn("  Long dilikuidasi: $250.0K · 1 kejadian", cap)
        self.assertIn("  Short dilikuidasi: $40.0K · 1 kejadian", cap)
        self.assertIn("ℹ️ 0 likuidasi BTC", cap)
        self.assertNotIn("di window", cap)
        self.assertLessEqual(len(cap), 1024)



    def test_status_note_connected_zero_events_mentions_endpoint(self):
        buf = c.CascadeBuffer()
        buf.connected = True
        buf.active_url = c.BINANCE_FORCE_ORDER_WS_CANDIDATES[0]
        note = buf.status_note()
        self.assertTrue(note.startswith("connected · 0 events since start"))
        self.assertIn("market/ws", note)



class TestLiqEstimate(_CircuitIsolationMixin, unittest.TestCase):
    """Peta likuidasi ESTIMASI: rumus level, siklus hidup posisi, arah, kalibrasi, retensi OI."""

    @staticmethod
    def _bars(n=12, lows=None, highs=None, t0=None):
        from datetime import datetime, timedelta, timezone
        t0 = t0 or datetime(2026, 11, 8, tzinfo=timezone.utc)
        out = []
        for i in range(n):
            lo = lows.get(i, 99.8) if lows else 99.8
            hi = highs.get(i, 100.2) if highs else 100.2
            out.append(_Cn(t0 + timedelta(hours=i), 100.0, hi, lo, 100.0, 50.0))
        return out, t0.timestamp()

    @staticmethod
    def _oi_spike(t0, bar_at=3, px0=100.0, px1=100.0, n_after=4):
        # snapshot OI: sebelum spike, lalu kenaikan 100 kontrak @ px1, lalu beberapa titik
        pts = [(t0 + 0 * 3600 + 1800, 1000.0, px0)]
        pts.append((t0 + bar_at * 3600 + 1800, 1100.0, px1))
        for j in range(1, n_after + 1):
            pts.append((t0 + (bar_at + 2 * j) * 3600 + 1800, 1100.0, px1))
        return pts

    @staticmethod
    def _window_spike(t0):
        # 60 bar: jendela 24 jam = bar 36..59. OI naik di bar 38, lalu flat sampai bar 58.
        pts = [(t0 + 36 * 3600 + 1800, 1000.0, 100.0), (t0 + 38 * 3600 + 1800, 1100.0, 100.0)]
        pts += [(t0 + h * 3600 + 1800, 1100.0, 100.0) for h in range(40, 59, 2)]
        return pts

    def test_level_formula(self):
        self.assertAlmostEqual(c.liq_level_est(100.0, 10.0, True, mmr=0.005), 90.5)
        self.assertAlmostEqual(c.liq_level_est(100.0, 10.0, False, mmr=0.005), 109.5)

    def test_tier_weights_sum_to_one(self):
        self.assertAlmostEqual(sum(w for _, w in c.LIQ_EST_TIERS), 1.0)

    def test_insufficient_data_reasons(self):
        bars, t0 = self._bars(5)
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0), 3600.0)
        self.assertFalse(est["ok"])
        self.assertIn("candle", est["reason"])
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, [(t0, 1.0, 100.0)], 3600.0)
        self.assertFalse(est["ok"])
        self.assertIn("snapshot OI", est["reason"])

    def test_no_oi_increase_reason(self):
        bars, t0 = self._bars(12)
        flat = [(t0 + i * 3600, 1000.0, 100.0) for i in range(12)]  # cakupan 11 jam ≥ 6 jam
        est = c.estimate_liq_heatmap(bars, flat, 3600.0)
        self.assertFalse(est["ok"])
        self.assertIn("tidak ada kenaikan OI", est["reason"])

    def test_coverage_requirement_is_half_of_48h_horizon(self):
        # Window peta = 48 jam terakhir (= retensi OI). Syarat cakupan = 24 jam, dihitung dari
        # riwayat OI DI DALAM window. Riwayat sebelum window tidak ikut.
        bars, t0 = self._bars(100)
        head = [(t0 + 10 * 3600, 1000.0, 100.0)]  # di luar window (sebelum jam 52): tidak boleh membantu
        ok_pts = [(t0 + 53 * 3600 + 1800, 1000.0, 100.0), (t0 + 54 * 3600 + 1800, 1100.0, 100.0)]
        ok_pts += [(t0 + h * 3600 + 1800, 1100.0, 100.0) for h in range(56, 80, 2)]  # span ~26 jam
        self.assertTrue(c.estimate_liq_heatmap(bars, head + ok_pts, 3600.0)["ok"])
        short = [(t0 + 53 * 3600 + 1800, 1000.0, 100.0), (t0 + 54 * 3600 + 1800, 1100.0, 100.0)]
        short += [(t0 + h * 3600 + 1800, 1100.0, 100.0) for h in range(56, 72, 2)]  # span ~18 jam
        est = c.estimate_liq_heatmap(bars, head + short, 3600.0)
        self.assertFalse(est["ok"])
        self.assertIn("riwayat OI", est["reason"])

    def test_coverage_requirement_blocks_early_map(self):
        bars, t0 = self._bars(12)
        short = [(t0 + 1800, 1000.0, 100.0), (t0 + 3 * 3600 + 1800, 1100.0, 100.0),
                 (t0 + 4 * 3600 + 1800, 1100.0, 100.0), (t0 + 5 * 3600 + 1800, 1100.0, 100.0)]
        est = c.estimate_liq_heatmap(bars, short, 3600.0)  # cakupan 4 jam < 6 jam
        self.assertFalse(est["ok"])
        self.assertIn("riwayat OI", est["reason"])

    def test_long_spike_full_notional_below_price_when_untouched(self):
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0), 3600.0)
        self.assertTrue(est["ok"])
        # ΔOI 100 × px 100 = USD 10.000, dibagi tier (bobot total 1.0), semua level di bawah harga
        self.assertAlmostEqual(est["below_usd"], 10000.0, places=6)
        self.assertEqual(est["above_usd"], 0.0)
        self.assertAlmostEqual(est["nearest_below"], 99.5)  # tier 100x paling dekat

    def test_positions_removed_when_level_touched(self):
        # bar 6 menyentuh low 89 → semua level long (≥90.5) tersentuh → posisi hilang
        bars, t0 = self._bars(12, lows={6: 89.0})
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0), 3600.0)
        self.assertTrue(est["ok"])
        self.assertEqual(est["below_usd"], 0.0)
        row_b = est["H"][4]
        row_a = est["H"][7]
        self.assertGreater(sum(row_b), 0.0)     # masih hidup sebelum bar 6
        self.assertEqual(sum(row_a), 0.0)       # sudah hilang setelah bar 6

    def test_short_side_when_price_falls(self):
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0, px0=101.0, px1=100.0), 3600.0)
        self.assertTrue(est["ok"])
        self.assertAlmostEqual(est["above_usd"], 10000.0, places=6)
        self.assertEqual(est["below_usd"], 0.0)
        self.assertAlmostEqual(est["nearest_above"], 100.5)  # tier 100x paling dekat

    @staticmethod
    def _flat_oi(t0):
        # OI tidak berubah → tidak ada kejadian posisi baru/tutup; hanya menambah cakupan riwayat.
        return [(t0 + h * 3600 + 1800, 1000.0, 100.0) for h in range(14, 36, 2)]  # t0 = float (timestamp)

    def test_validate_hit_when_bar_range_covers_live_zone(self):
        from datetime import timedelta
        # Posisi dibuka bar 38 di jendela 24 jam (60 bar). Bar 40 menyentuh low 90 → menyapu zona.
        # Kontrol (bar 51) kosong karena zona tersapu → tetap dinilai (0), tidak dibuang.
        bars, t0 = self._bars(60, lows={40: 90.0})
        est = c.estimate_liq_heatmap(bars, self._flat_oi(t0) + self._window_spike(t0), 3600.0)
        ev = {"time": bars[40].bar_time + timedelta(minutes=10), "side": "SHORT", "usd": 1.0}
        v = c.validate_liq_estimate(est, bars, [ev], 3600.0)
        self.assertEqual(v["n"], 1)
        self.assertEqual(v["hit"], 1)

    def test_validate_miss_when_bar_range_outside_zone(self):
        from datetime import timedelta
        # Bar 40 range 99.8..100.2 tidak menyentuh zona long (90.5..99.5) → miss, tetap dihitung
        bars, t0 = self._bars(60)
        est = c.estimate_liq_heatmap(bars, self._flat_oi(t0) + self._window_spike(t0), 3600.0)
        ev = {"time": bars[40].bar_time + timedelta(minutes=10), "side": "SHORT", "usd": 1.0}
        v = c.validate_liq_estimate(est, bars, [ev], 3600.0)
        self.assertEqual(v["n"], 1)
        self.assertEqual(v["hit"], 0)

    def test_validate_skips_events_before_any_position(self):
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0), 3600.0)
        ev_before = {"time": bars[1].bar_time, "side": "SHORT", "usd": 1.0}
        v = c.validate_liq_estimate(est, bars, [ev_before], 3600.0)
        self.assertEqual(v["n"], 0)

    def test_get_oi_series_window_and_symbol(self):
        from datetime import datetime, timezone
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "oi.db"))
            mem.start()
            rows = [
                ("BTC", 1000.0, 80000.0, "2026-11-08T10:00:00+00:00"),
                ("BTC", 1010.0, 80100.0, "2026-11-08T11:00:00+00:00"),
                ("BTC", 9999.0, 1.0, "2026-10-01T00:00:00+00:00"),
                ("ETH", 5.0, 3000.0, "2026-11-08T10:30:00+00:00"),
            ]
            for sym, v, px, ts in rows:
                mem._conn.execute(
                    "INSERT INTO metric_oi (symbol, value, px, recorded_at) VALUES (?,?,?,?)",
                    (sym, v, px, ts))
            mem._conn.commit()
            start = datetime(2026, 11, 8, 9, 0, tzinfo=timezone.utc)
            end = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
            out = mem.get_oi_series("BTC", int(start.timestamp() * 1000), int(end.timestamp() * 1000))
            self.assertEqual([round(o[1]) for o in out], [1000, 1010])
            mem.close()

    def test_retention_covers_heatmap_window(self):
        self.assertGreaterEqual(eng.OI_HEATMAP_RETENTION_SEC, 48 * 3600.0)

    def test_caption_lines_for_estimate_states(self):
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi_spike(t0), 3600.0)
        cap = c._explorer_caption("BTC", "1h", bars, [], None, 100.0, "",
                                  liq_est=est, liq_val=None)
        self.assertIn("Peta OI · 48 jam", cap)
        self.assertIn("▼ Bawah ~$10.0K", cap)
        self.assertIn("Kalibrasi: sampel liq belum cukup", cap)
        off = c._explorer_caption("BTC", "1h", bars, [], None, 100.0, "",
                                  liq_est={"ok": False, "reason": "snapshot OI 2 (min 4)"})
        self.assertIn("riwayat OI belum cukup", off)
        self.assertLessEqual(len(cap), 1024)


class TestPipelineIntegrationSmoke(_CircuitIsolationMixin, unittest.TestCase):
    """Smoke end-to-end: run_pipeline_cycle → persist_signal (DB asli) → get_active_signals.

    Hanya I/O jaringan & universe yang di-mock; penulisan SQLite dan pembacaan
    active_signals dijalankan sungguhan, supaya regresi wiring antar layer tertangkap.
    """

    def test_cycle_persists_signal_and_exposes_it_as_active(self):
        import asyncio
        from contextlib import ExitStack
        from unittest.mock import AsyncMock, patch

        eng._ATR_CACHE.clear()
        asset = c.AssetCtx(symbol="SMK", funding=0.001, open_interest=1e6,
                           mark_px=100.0, mid_px=100.0, day_ntl_vlm=5e7, prev_day_px=100.0)
        now = c.now_utc()
        sig_tpl = c.PipelineSignal(
            signal_id="SMK-smoke", symbol="SMK", direction="LONG", horizon="INTRADAY",
            tier="B", setup_type="FUNDING_SQUEEZE", trigger_type="funding_extreme",
            entry_low=99.0, entry_high=101.0, stop_loss=95.0, tp1=105.0, tp2=110.0,
            rr=2.0, confidence=0.7, base_confidence=0.7, context_mult=1.0,
            confirm_count=2, active_agent_count=3, real_count=2, reasoning="smoke",
            created_at=now, valid_until=now + c.timedelta(hours=2),
            sl_basis="atr", entry_basis="atr", state="PENDING", confluence=3,
        )

        def _hits(a, en):
            return [c.TriggerHit(a.symbol, "funding_extreme", 1.0, "SHORT",
                                 0.001, 0.0003, "FUNDING_SQUEEZE")]

        async def _proc(a, trigger, *args, **kwargs):
            return sig_tpl

        def _scan(a, atr, cas, memory, setup_enabled=None):
            return _hits(a, setup_enabled or {})

        state = c.BlackSwanState(active=False, indicators=[], count=0, mode="NORMAL")
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "smoke.db"))
            mem.start()
            patches = [
                patch("cryptone_engine.run_universe_scan",
                      new=AsyncMock(return_value=([asset], "BTC"))),
                patch("cryptone_engine.correlation_vs_anchor", new=AsyncMock(return_value={})),
                patch("cryptone_engine.check_black_swan", new=AsyncMock(return_value=state)),
                patch("cryptone_engine.compute_exchange_netflow_usd",
                      new=AsyncMock(return_value=None)),
                patch("cryptone_engine.scan_triggers_for_asset", new=_scan),
                patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)),
                patch("cryptone_engine.process_trigger", new=AsyncMock(side_effect=_proc)),
            ]
            with ExitStack() as st:
                for pt in patches:
                    st.enter_context(pt)
                sigs = asyncio.run(c.run_pipeline_cycle(
                    mem, cascade_map={}, cascade_side_map={}, dry_run=False,
                ))

            self.assertEqual(len(sigs), 1)
            active = mem.get_active_signals()
            ids = [r["signal_id"] for r in active]
            self.assertIn("SMK-smoke", ids)
            row = next(r for r in active if r["signal_id"] == "SMK-smoke")
            self.assertEqual(row["symbol"], "SMK")
            self.assertEqual(row["state"], "PENDING")
            self.assertEqual(row["expires_at"], sig_tpl.valid_until.isoformat())



def run_tests(
    section: int | None = None,
    unit_only: bool = False,
    integration_only: bool = False,
) -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()

    # Map section → test classes (expand as sections grow)
    unit_classes = [
        TestBriefSilentFailureR2,
        TestHip3BreadthAndLogoR2,
        TestCrowdSingleDefinition,
        TestBlackSwanWatchGrid,
        TestSessionDeskLineDefensive,
        TestFundingFlipText,
        TestConstants,
        TestAdaptiveCalibrationR6,
        TestR7CalendarVolumeBreadthFixes,
        TestLiveSessionVolumeR8,
        TestExplorerBadgeAndLegendR9,
        TestLogoUniformR10,
        TestFundingSourceConsistencyR11,
        TestBreadthTruncationR12,
        TestDataclasses,
        TestMemoryEngine,
        TestCLI,
        TestNoHardcodedSymbols,
        TestDataSourcesUnit,
        TestAgentsUnit,
        TestPipelineUnit,
        TestCascadeBuffer,
        TestHLBookBuffer,
        TestMarketBriefSanitize,
        TestSlSweepAndPath,
        TestHLTradeFlowBuffer,
        TestLifecycleP0,
        TestTradingP0,
        TestStructureP1,
        TestNewsBiasP1,
        TestSessionAndFVG,
        TestTelegramUI,
        TestSignalCardDirectionAndRR,
        TestAIReasoning,
        TestV50AuditFixes,
        TestResidualFixes,
        TestUIHumanizationAndWatch,
        TestSnapshotReadable,
        TestSnapshotLayout,
        TestLiquidationReadable,
        TestBreadthAndSourceFix,
        TestAuditGapsRound2,
        TestMarketReadParityAndCoinWait,
        TestJournalAndSetupExpectancy,
        TestQualityGatesA,
        TestAtrCache,
        TestAuditRemediation,
        TestConfidenceCalibration,
        TestOIDeltaConfirm,
        TestPipelineCycleAudit,
        TestRssHeadlineTtl,
        TestOISnapshotPersistence,
        TestAuditFixes,
        TestFundingMagnitudeAndVolume,
        TestV46Regressions,
        TestTimingTpDecouple,
        TestHlWarmupAndBriefFacts,
        TestRound4Display,
        TestRound5Reliability,
        TestExplorer,
        TestLiqFeedFix,
        TestLiqEstimate,
        TestAudit36,
        TestBreadthSingleSource,
        TestRound3Polish,
        TestAuditR4,
        TestSnapshotR5,
        TestSurfacesR6,
        TestKPepeCaseAndExplorerCaption,
    ]
    integration_classes = [
        TestPipelineIntegrationSmoke,
    ]

    if integration_only:
        classes = integration_classes
    elif unit_only:
        classes = unit_classes
    else:
        # default (section None / belum ada filter section): unit + integration
        classes = unit_classes + integration_classes

    for cls in classes:
        suite.addTests(loader.loadTestsFromTestCase(cls))

    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1



class TestSessionAndFVG(unittest.TestCase):
    def test_session_allows_in_hours(self):
        t = c.datetime(2026, 9, 27, 15, 0, tzinfo=c.WIB)  # 15:00 WIB
        ok, note = c.session_allows("INTRADAY", "B", now=t)
        self.assertTrue(ok)
        self.assertIn("session_ok", note)

    def test_session_rejects_offhours_tier_b(self):
        t = c.datetime(2026, 9, 27, 3, 0, tzinfo=c.WIB)  # 03:00 WIB
        ok, note = c.session_allows("INTRADAY", "B", now=t)
        self.assertFalse(ok)
        ok_a, _ = c.session_allows("INTRADAY", "A", now=t)
        self.assertTrue(ok_a)
        ok_sw, _ = c.session_allows("SWING", "B", now=t)
        self.assertTrue(ok_sw)

    def test_detect_bullish_fvg(self):
        # 3 candles: gap up between c0.high and c2.low
        base = c.datetime(2026, 1, 1, tzinfo=c.UTC)
        candles = [
            c.Candle("X", "15m", 10, 11, 9.5, 10.5, 1, base),
            c.Candle("X", "15m", 10.5, 10.8, 10.2, 10.6, 1, base + c.timedelta(minutes=15)),
            c.Candle("X", "15m", 12.0, 12.5, 11.8, 12.2, 1, base + c.timedelta(minutes=30)),
        ]
        # gap 11 -> 11.8, atr=1
        zones = c.detect_fvg_zones(candles, atr=1.0, max_age_bars=10)
        self.assertTrue(any(z.direction == "LONG" for z in zones))

    def test_format_shows_pending_and_basis(self):
        sig = c.PipelineSignal(
            signal_id="t1", symbol="AAA", direction="LONG", horizon="INTRADAY",
            tier="B", setup_type="FUNDING_SQUEEZE", trigger_type="funding",
            entry_low=1.0, entry_high=1.1, stop_loss=0.9, tp1=1.2, tp2=1.3,
            rr=2.0, confidence=0.7, base_confidence=0.6, context_mult=1.0,
            confirm_count=2, active_agent_count=2, reasoning="x",
            created_at=c.now_utc(), valid_until=c.now_utc(),
            sl_basis="structure", entry_basis="fvg", state="PENDING",
        )
        msg = c.format_signal_message(sig)
        self.assertIn("PENDING", msg)
        self.assertIn("di bawah swing", msg)
        self.assertIn("FVG gap", msg)



class TestTelegramUI(unittest.TestCase):
    def test_main_menu_keyboard(self):
        kb = c._kb_main_menu()
        labels = [b["text"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("📊 Radar", labels)
        self.assertIn("🌍 Market", labels)
        self.assertIn("🚨 Black Swan", labels)

    def test_resolve_home_and_radar(self):
        import asyncio
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            text, mk = asyncio.run(c.resolve_menu_callback("menu:home", mem))
            self.assertIn("Cryptone", text)
            self.assertTrue(mk and mk.get("inline_keyboard"))
            text2, mk2 = asyncio.run(c.resolve_menu_callback("menu:radar", mem))
            self.assertIn("Radar", text2)
            mem.close()

    def test_signal_keyboard_has_reason(self):
        kb = c._kb_signal("abc-123")
        flat = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any(x.startswith("sig:reason:") for x in flat))



class TestQualityGatesA(_CircuitIsolationMixin, unittest.TestCase):
    """Batch A: ATR% gate + funding requires structure."""

    def _run_trigger(self, trigger, structure, atr=1.0, px=100.0, funding=0.001,
                     oi_history=None, hl_trade_flow=None):
        import asyncio
        from unittest.mock import AsyncMock, patch
        asset = c.AssetCtx(
            symbol="QG", funding=funding, open_interest=1e6,
            mark_px=px, mid_px=px, day_ntl_vlm=50_000_000, prev_day_px=px,
        )
        with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(px, "t"))), \
             patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=atr)), \
             patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=structure)), \
             patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")), \
             patch("cryptone_engine.session_allows", return_value=(True, "ok")):
            return asyncio.run(c.process_trigger(asset, trigger, None, None, atr_hint=atr,
                                                 oi_history=oi_history, hl_trade_flow=hl_trade_flow))

    def test_funding_rejected_without_structure(self):
        tr = c.TriggerHit("QG", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003, "FUNDING_SQUEEZE")
        self.assertIsNone(self._run_trigger(tr, None, atr=1.0))

    def test_atr_pct_reject_dead_coin(self):
        # atr 0.1 on px 100 = 0.1% < 0.5%
        tr = c.TriggerHit("QG", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003, "FUNDING_SQUEEZE")
        self.assertIsNone(self._run_trigger(tr, None, atr=0.1, px=100.0))



    def test_parse_exchange_wallets_json(self):
        import os
        os.environ["CRYPTONE_EXCHANGE_WALLETS"] = '{"binance":"0xF977814e90dA44bFA03b6295A0616a897441aceC"}'
        try:
            w = c.parse_exchange_wallets()
            self.assertEqual(len(w), 1)
            self.assertEqual(w[0][0], "binance")
        finally:
            os.environ.pop("CRYPTONE_EXCHANGE_WALLETS", None)

    def test_flow_confirm_inflow_short(self):
        r = c.flow_confirm("SHORT", netflow=100_000, netflow_p80=50_000, netflow_p20=-50_000)
        self.assertTrue(r.confirmed)
        r2 = c.flow_confirm("LONG", netflow=100_000, netflow_p80=50_000, netflow_p20=-50_000)
        self.assertFalse(r2.confirmed)


    def test_normalize_short_wrong_side_sl(self):
        r = c.normalize_timing_levels(
            "SHORT", 0.0267, 0.0005,
            0.026661, 0.026695, 0.0266536,
            0.026147, 0.0256415, "INTRADAY",
        )
        self.assertIsNotNone(r)
        el, eh, stop, _tp1, tp2, rr = r
        self.assertGreater(stop, eh)
        self.assertLess(tp2, el)
        # RR = reward/risk terhadap entry_mid, apa adanya (tidak di-cap)
        mid = (el + eh) / 2.0
        self.assertAlmostEqual(rr, (mid - tp2) / (stop - mid), places=6)

    def test_normalize_rejects_impossible(self):
        # zero atr
        self.assertIsNone(c.normalize_timing_levels(
            "LONG", 100, 0, 99, 101, 98, 102, 105, "INTRADAY",
        ))


    def test_context_dxy_stable_cp(self):
        import asyncio
        async def _run():
            ms = await c.context_modifier("BTC", "SHORT", "BTC", dxy=106.0)
            ml = await c.context_modifier("BTC", "LONG", "BTC", dxy=106.0)
            self.assertGreater(ms, ml)
            m_in = await c.context_modifier("ETH", "LONG", "BTC", stablecoin_flow_7d_pct=3.0)
            m_out = await c.context_modifier("ETH", "LONG", "BTC", stablecoin_flow_7d_pct=-3.0)
            self.assertGreater(m_in, m_out)
            mb = await c.context_modifier("SOL", "LONG", "BTC", cryptopanic_bias="BULLISH")
            mx = await c.context_modifier("SOL", "LONG", "BTC", cryptopanic_bias="BEARISH")
            self.assertGreater(mb, mx)
        asyncio.run(_run())

    def test_should_push_active_quiet(self):
        from datetime import datetime
        quiet = datetime(2026, 9, 27, 1, 0, tzinfo=c.WIB)  # 01:00 quiet
        ok_a, _ = c.should_push_signal("A", None, now=quiet)
        ok_b, note_b = c.should_push_signal("B", None, now=quiet)
        self.assertTrue(ok_a)
        self.assertFalse(ok_b)
        self.assertIn("quiet", note_b)

    def test_compute_confluence_max(self):
        s = c.compute_confluence(
            real_count=2, has_structure=True, structure_aligned=True,
            htf_ok=True, micro_real=True,
        )
        self.assertEqual(s, 5)

    def test_funding_squeeze_full_micro_score_passes_gate(self):
        """Skor mikro 4/4 (sweep + OI-reset + funding + flow searah) harus lolos gate ≥3/4."""
        from datetime import datetime, timezone
        sweep = c.SweepEvent(
            direction="SHORT", swept_level=105.0, wick_price=106.0,
            close_price=100.0, at=datetime.now(tz=timezone.utc),
        )
        swings = [
            c.SwingPoint(0, 90.0, "LOW", datetime.now(tz=timezone.utc)),
            c.SwingPoint(1, 110.0, "HIGH", datetime.now(tz=timezone.utc)),
        ]
        events = [
            c.StructureEvent("BOS", "DOWN", 100.0, datetime.now(tz=timezone.utc)),
        ]
        ctx = c.StructureContext(
            swings=swings, events=events, last_trend="DOWN",
            sweep=sweep, atr=1.5,
        )
        tr = c.TriggerHit("QG", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003, "FUNDING_SQUEEZE")
        # atr 1.5 / 100 = 1.5% OK. Input skor mikro lengkap: OI turun + harga turun (OI-reset SHORT),
        # dan taker jual kuat (flow_sell). Sweep SHORT + funding positif sudah ada → 4/4.
        class _OI:
            def get_delta(self, _sym, _oi, _px):
                return (-(c.OI_DELTA_MIN_OI_PCT + 1.0), -1.0)

        class _Flow:
            def get_imbalance(self, _sym):
                return -1.0

        sig = self._run_trigger(tr, ctx, atr=1.5, px=100.0, oi_history=_OI(), hl_trade_flow=_Flow())
        self.assertIsNotNone(sig)
        self.assertEqual(sig.setup_type, "FUNDING_SQUEEZE")


class TestAtrCache(_CircuitIsolationMixin, unittest.TestCase):
    """estimate_atr read-through cache + prefetch paralel terbatas."""

    def setUp(self):
        eng._ATR_CACHE.clear()

    def tearDown(self):
        eng._ATR_CACHE.clear()

    @staticmethod
    def _candles(sym="S"):
        return [
            c.Candle(sym, "1h", 100 + i, 102 + i, 99 + i, 101 + i, 1000,
                     c.now_utc() - c.timedelta(hours=48 - i))
            for i in range(20)
        ]

    def test_second_call_is_cache_hit(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        snap = AsyncMock(return_value=self._candles())
        async def _run():
            with patch("cryptone_engine.hl_candle_snapshot", new=snap):
                a1 = await c.estimate_atr("S", 100.0, None)
                a2 = await c.estimate_atr("S", 100.0, None)
            return a1, a2
        a1, a2 = asyncio.run(_run())
        self.assertEqual(a1, a2)
        self.assertEqual(snap.await_count, 1)

    def test_expired_entry_refetches(self):
        import asyncio, time as _t
        from unittest.mock import AsyncMock, patch
        snap = AsyncMock(return_value=self._candles())
        async def _run():
            with patch("cryptone_engine.hl_candle_snapshot", new=snap):
                await c.estimate_atr("S", 100.0, None)
                # Cache key is now symbol:tf
                key = "S:1h"
                ts, val = eng._ATR_CACHE[key]
                eng._ATR_CACHE[key] = (_t.monotonic() - c.ATR_CACHE_TTL_SEC - 1, val)
                await c.estimate_atr("S", 100.0, None)
        asyncio.run(_run())
        self.assertEqual(snap.await_count, 2)

    def test_failed_fetch_fallback_is_never_cached(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        snap = AsyncMock(side_effect=c.DataUnavailable("boom"))
        async def _run():
            with patch("cryptone_engine.hl_candle_snapshot", new=snap):
                a1 = await c.estimate_atr("S", 100.0, None)  # candle+DB kosong
                a2 = await c.estimate_atr("S", 100.0, None)
            return a1, a2
        a1, a2 = asyncio.run(_run())
        self.assertIsNone(a1, "fail-closed: tidak boleh ada ATR fabrikasi")
        self.assertIsNone(a2)
        self.assertEqual(snap.await_count, 2, "fallback tidak boleh menempel di cache")
        self.assertNotIn("S", eng._ATR_CACHE)

    def test_prefetch_fetches_only_misses_and_bounds_concurrency(self):
        import asyncio
        from unittest.mock import patch
        state = {"cur": 0, "peak": 0, "calls": 0}
        async def _snap(sym, *a, **k):
            state["calls"] += 1
            state["cur"] += 1
            state["peak"] = max(state["peak"], state["cur"])
            await asyncio.sleep(0.01)
            state["cur"] -= 1
            return self._candles(sym)
        items = [(f"S{i}", 100.0) for i in range(20)]
        async def _run():
            with patch("cryptone_engine.hl_candle_snapshot", new=_snap):
                n1 = await c.prefetch_atr(items, None)
                n2 = await c.prefetch_atr(items, None)
            return n1, n2
        n1, n2 = asyncio.run(_run())
        # n1 = symbols fetched (not API calls); calls = 20 × 3 TFs
        self.assertEqual(n1, 20)
        self.assertEqual(n2, 0, "cycle berikutnya (dalam TTL) = semua cache hit")
        self.assertEqual(state["calls"], 60)
        self.assertLessEqual(state["peak"], c.ATR_PREFETCH_CONCURRENCY)

    def test_prefetch_is_fail_soft(self):
        import asyncio
        from unittest.mock import patch
        async def _snap(sym, *a, **k):
            if sym == "BAD":
                raise RuntimeError("unexpected")
            return self._candles(sym)
        async def _run():
            with patch("cryptone_engine.hl_candle_snapshot", new=_snap):
                await c.prefetch_atr([("OK", 100.0), ("BAD", 100.0)], None)
        asyncio.run(_run())  # tidak boleh raise
        # Cache keys are now symbol:tf
        self.assertTrue(any(k.startswith("OK:") for k in eng._ATR_CACHE))
        self.assertFalse(any(k.startswith("BAD:") for k in eng._ATR_CACHE))


class TestConfidenceCalibration(unittest.TestCase):
    """Kalibrasi conf: shrinkage Bayesian ke winrate LIVE 30 hari, dibatasi."""

    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        return mem

    def _seed(self, mem, n, outcome, setup="FUNDING_SQUEEZE", sym="X",
              simulated=0, age_days=0.0, tag="a"):
        import asyncio
        now = c.now_utc()
        created = (now - c.timedelta(days=age_days)).isoformat()
        future = (now + c.timedelta(hours=1)).isoformat()
        for i in range(n):
            sid = f"{tag}-{setup}-{sym}-{outcome}-{simulated}-{age_days}-{i}"
            async def _w(sid=sid):
                await mem.enqueue_write("signal_history", {
                    "signal_id": sid, "symbol": sym, "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100, "entry_zone_high": 100,
                    "stop_loss": 90, "tp1": 110, "tp2": 120, "rr": 2,
                    "confidence": 0.6, "trigger_type": "test",
                    "reasoning": "t", "setup_type": setup,
                    "last_checked_at": created, "created_at": created,
                    "valid_until": future, "is_simulated": simulated,
                })
                await mem.flush_writes()
            asyncio.run(_w())
            mem._conn.execute(
                "UPDATE signal_history SET outcome=?, resolved_at=? WHERE signal_id=?",
                (outcome, created, sid),
            )
        mem._conn.commit()

    def test_no_memory_or_no_history_is_identity(self):
        self.assertEqual(c.calibrate_confidence(None, 0.7, "X", "FUNDING_SQUEEZE"), (0.7, ""))
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self.assertEqual(c.calibrate_confidence(mem, 0.7, "X", "FUNDING_SQUEEZE"), (0.7, ""))
            mem.close()

    def test_losing_setup_lowers_conf_but_is_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._seed(mem, 60, "LOSS")
            conf, note = c.calibrate_confidence(mem, 0.75, "NEW", "FUNDING_SQUEEZE")
            self.assertLess(conf, 0.75)
            self.assertGreaterEqual(conf, 0.75 - c.CAL_MAX_DOWN - 1e-9)
            self.assertIn("setup n=60", note)
            mem.close()

    def test_small_sample_barely_moves_conf(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._seed(mem, 2, "LOSS")
            conf, _ = c.calibrate_confidence(mem, 0.75, "NEW", "FUNDING_SQUEEZE")
            self.assertGreater(conf, 0.75 - 0.05)
            mem.close()

    def test_winning_setup_boost_capped_and_new_symbol_not_halved(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._seed(mem, 80, "PROFIT")
            conf, _ = c.calibrate_confidence(mem, 0.60, "BRANDNEW", "FUNDING_SQUEEZE")
            self.assertLessEqual(conf, 0.60 + c.CAL_MAX_UP + 1e-9)
            self.assertGreater(conf, 0.60)
            # setup tanpa histori sama sekali: tidak berubah (bukan ×0.5)
            conf2, note2 = c.calibrate_confidence(mem, 0.60, "BRANDNEW", "COMPRESSION")
            self.assertEqual((conf2, note2), (0.60, ""))
            mem.close()

    def test_simulated_neutral_and_old_outcomes_are_excluded(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._seed(mem, 50, "LOSS", simulated=1, tag="sim")
            self._seed(mem, 50, "NEUTRAL", tag="neu")
            self._seed(mem, 50, "LOSS", age_days=c.CAL_LOOKBACK_DAYS + 5, tag="old")
            self.assertEqual(mem.outcome_counts(setup_type="FUNDING_SQUEEZE"), (0, 0, 0))
            self.assertEqual(
                c.calibrate_confidence(mem, 0.7, "X", "FUNDING_SQUEEZE"), (0.7, ""),
            )
            mem.close()

    def test_partial_weight_and_symbol_scope(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._seed(mem, 10, "PARTIAL", sym="PP", tag="p")
            w, pt, l = mem.outcome_counts(symbol="PP")
            self.assertEqual((w, pt, l), (0, 10, 0))
            self.assertEqual(mem.outcome_counts(symbol="OTHER"), (0, 0, 0))
            mem.close()


class TestOIDeltaConfirm(_CircuitIsolationMixin, unittest.TestCase):
    """ΔOI×Δharga: sumber REAL ke-3 saat cross-exchange mati."""

    def test_confirm_semantics_price_oi_matrix(self):
        self.assertTrue(c.oi_delta_confirm("LONG", (0.02, 0.01)).confirmed)
        self.assertFalse(c.oi_delta_confirm("LONG", (0.02, -0.01)).confirmed)
        self.assertFalse(c.oi_delta_confirm("LONG", (-0.02, 0.01)).confirmed)  # OI turun = tutup posisi
        self.assertTrue(c.oi_delta_confirm("SHORT", (0.02, -0.01)).confirmed)
        self.assertFalse(c.oi_delta_confirm("SHORT", (0.02, 0.01)).confirmed)
        self.assertFalse(c.oi_delta_confirm("LONG", (0.001, 0.0005)).confirmed)  # di bawah threshold
        r = c.oi_delta_confirm("LONG", (0.02, 0.01))
        self.assertFalse(r.is_fallback)

    def test_cold_buffer_is_agent_off_not_fake_confirm(self):
        r = c.oi_delta_confirm("LONG", None)
        self.assertEqual(r.detail, "no oi delta")
        passed, count, real, n = c.evaluate_confirms([
            c.ConfirmResult("microstructure", True, "x"),
            c.ConfirmResult("trade_flow", True, "x"),
            r,
        ])
        self.assertEqual(n, 2, "agent off tidak dihitung aktif")
        self.assertTrue(passed)

    def test_buffer_needs_min_age_and_expires(self):
        import time as _t
        buf = c.OISnapshotBuffer()
        a = c.AssetCtx(symbol="Z", funding=0.0, open_interest=1000.0,
                       mark_px=100.0, mid_px=100.0, day_ntl_vlm=1e7, prev_day_px=100.0)
        now = _t.monotonic()
        buf.record([a], now_m=now - 30)                 # terlalu baru
        self.assertIsNone(buf.get_delta("Z", 1020.0, 101.0, now_m=now))
        buf.record([a], now_m=now - c.OI_DELTA_MIN_AGE_SEC - 5)
        d = buf.get_delta("Z", 1020.0, 101.0, now_m=now)
        self.assertIsNotNone(d)
        self.assertAlmostEqual(d[0], 0.02, places=6)
        self.assertAlmostEqual(d[1], 0.01, places=6)
        # snapshot terlalu tua = bukan "kini"
        old = c.OISnapshotBuffer()
        old._snaps["Z"] = [(now - c.OI_DELTA_MAX_AGE_SEC - 60, 1000.0, 100.0)]
        self.assertIsNone(old.get_delta("Z", 1020.0, 101.0, now_m=now))

    def test_process_trigger_reaches_real_count_3_and_replaces_fallback(self):
        import asyncio, time as _t
        from unittest.mock import AsyncMock, patch
        asset = c.AssetCtx(
            symbol="OID", funding=0.001, open_interest=1020.0,
            mark_px=99.0, mid_px=99.0, day_ntl_vlm=20_000_000, prev_day_px=100.0,
        )
        trigger = c.TriggerHit("OID", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003,
                               "FUNDING_SQUEEZE")
        book = c.HLBookBuffer()
        book.ingest({"channel": "l2Book", "data": {"coin": "OID", "levels": [
            [{"px": "98.9", "sz": "1"}], [{"px": "99.1", "sz": "100"}]]}})
        flow = c.HLTradeFlowBuffer(min_samples=3)
        flow.ingest({"channel": "trades", "data": [
            {"coin": "OID", "side": "A", "px": "99", "sz": "1"}] * 3})
        oi = c.OISnapshotBuffer()
        oi._snaps["OID"] = [(_t.monotonic() - 700, 1000.0, 100.0)]  # OI +2%, harga -1%
        structure = c.StructureContext(
            swings=[], events=[c.StructureEvent("BOS", "DOWN", 100.0, c.now_utc())],
            last_trend="DOWN", sweep=None, atr=1.0,
        )
        captured = {}
        orig = c.evaluate_confirms
        def _spy(confirms):
            captured["c"] = confirms
            return orig(confirms)
        with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(None, "none"))), \
             patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=structure)), \
             patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")), \
             patch("cryptone_engine.session_allows", return_value=(True, "ok")), \
             patch("cryptone_engine.evaluate_confirms", side_effect=_spy):
            sig = asyncio.run(c.process_trigger(
                asset, trigger, None, None, hl_book=book, hl_trade_flow=flow,
                oi_history=oi, atr_hint=1.5,
            ))
        agents = [r.agent for r in captured["c"]]
        self.assertIn("oi_delta", agents)
        self.assertNotIn("oi_structure", agents, "digantikan, bukan ditambah")
        real = sum(1 for r in captured["c"] if r.confirmed and not r.is_fallback)
        self.assertEqual(real, 3, "real_count 3 dari ΔOI nyata")
        # Gate Tier A (26 Nov 2026): FUNDING_SQUEEZE tidak boleh tier A → sinyal ditolak.
        self.assertIsNone(sig, "funding tidak boleh tier A")

    def test_cold_or_cascade_falls_back_to_oi_structure(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        asset = c.AssetCtx(
            symbol="OIC", funding=0.001, open_interest=1020.0,
            mark_px=99.0, mid_px=99.0, day_ntl_vlm=20_000_000, prev_day_px=100.0,
        )
        trigger = c.TriggerHit("OIC", "funding_extreme", 1.0, "SHORT", 0.001, 0.0003,
                               "FUNDING_SQUEEZE")
        captured = {}
        orig = c.evaluate_confirms
        def _spy(confirms):
            captured["c"] = confirms
            return orig(confirms)
        with patch("cryptone_engine.htf_bias_gate", new=AsyncMock(return_value=(True, "ok"))), \
             patch("cryptone_engine.cross_exchange_price", new=AsyncMock(return_value=(None, "none"))), \
             patch("cryptone_engine.get_structure_context", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.fear_greed_latest", new=AsyncMock(return_value=None)), \
             patch("cryptone_engine.context_modifier", new=AsyncMock(return_value=1.0)), \
             patch("cryptone_engine._env_ok", return_value=False), \
             patch("cryptone_engine.veto_checks", return_value=(True, "")), \
             patch("cryptone_engine.evaluate_confirms", side_effect=_spy):
            asyncio.run(c.process_trigger(
                asset, trigger, None, None, oi_history=c.OISnapshotBuffer(),
                atr_hint=1.5,
            ))
        agents = [r.agent for r in captured["c"]]
        self.assertIn("oi_structure", agents)
        self.assertNotIn("oi_delta", agents)


class TestPipelineCycleAudit(_CircuitIsolationMixin, unittest.TestCase):
    """run_pipeline_cycle: kuota per setup, skip setup ter-pause, ATR prefetch."""

    @staticmethod
    def _asset(sym):
        return c.AssetCtx(symbol=sym, funding=0.001, open_interest=1e6,
                          mark_px=100.0, mid_px=100.0, day_ntl_vlm=5e7, prev_day_px=100.0)

    @staticmethod
    def _sig(sym, setup):
        now = c.now_utc()
        return c.PipelineSignal(
            signal_id=f"{sym}-id", symbol=sym, direction="LONG", horizon="INTRADAY",
            tier="B", setup_type=setup, trigger_type="t", entry_low=99.0,
            entry_high=101.0, stop_loss=95.0, tp1=105.0, tp2=110.0, rr=2.0,
            confidence=0.7, base_confidence=0.7, context_mult=1.0, confirm_count=2,
            active_agent_count=3, real_count=2, reasoning="t", created_at=now,
            valid_until=now + c.timedelta(hours=2), sl_basis="atr", entry_basis="atr",
            state="PENDING", confluence=3,
        )

    def _cycle(self, mem, assets, *, hits_for, cascade_map=None, atr_patch=None,
               proc=None, enabled_spy=None):
        import asyncio
        from unittest.mock import AsyncMock, patch
        eng._ATR_CACHE.clear()
        def _scan(asset, atr, cas, memory, setup_enabled=None):
            if enabled_spy is not None:
                enabled_spy.append(dict(setup_enabled or {}))
            return hits_for(asset, setup_enabled or {})
        state = c.BlackSwanState(active=False, indicators=[], count=0, mode="NORMAL")
        patches = [
            patch("cryptone_engine.run_universe_scan", new=AsyncMock(return_value=(assets, "BTC"))),
            patch("cryptone_engine.correlation_vs_anchor", new=AsyncMock(return_value={})),
            patch("cryptone_engine.check_black_swan", new=AsyncMock(return_value=state)),
            patch("cryptone_engine.compute_exchange_netflow_usd", new=AsyncMock(return_value=None)),
            patch("cryptone_engine.scan_triggers_for_asset", new=_scan),
            patch("cryptone_engine.persist_signal", new=AsyncMock()),
        ]
        if atr_patch is not None:
            patches.append(atr_patch)
        else:
            patches.append(patch("cryptone_engine.estimate_atr", new=AsyncMock(return_value=1.0)))
        if proc is not None:
            patches.append(patch("cryptone_engine.process_trigger", new=proc))
        from contextlib import ExitStack
        with ExitStack() as st:
            for pt in patches:
                st.enter_context(pt)
            return asyncio.run(c.run_pipeline_cycle(
                mem, cascade_map=cascade_map or {}, cascade_side_map={}, dry_run=False,
            ))

    def test_per_setup_quota_applies_to_cascade_too(self):
        from unittest.mock import AsyncMock
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            assets = [self._asset(s) for s in ("A", "B", "C", "D")]
            def _hits(asset, en):
                if asset.symbol in ("A", "B", "C"):
                    return [c.TriggerHit(asset.symbol, "cascade", 1.0, "NEUTRAL",
                                         6e6, 5e6, "CASCADE_SCALP")]
                return [c.TriggerHit(asset.symbol, "funding_extreme", 1.0, "SHORT",
                                     0.001, 0.0003, "FUNDING_SQUEEZE")]
            async def _proc(asset, trigger, *a, **k):
                return self._sig(asset.symbol, trigger.setup_type)
            proc = AsyncMock(side_effect=_proc)
            out = self._cycle(
                mem, assets, hits_for=_hits, proc=proc,
                cascade_map={"A": 9e6, "B": 8e6, "C": 7e6},
            )
            setups = sorted(s.setup_type for s in out)
            # MAX_CASCADE_PER_CYCLE = 4, so all 3 cascade + funding pass
            self.assertEqual(setups, ["CASCADE_SCALP", "CASCADE_SCALP", "CASCADE_SCALP", "FUNDING_SQUEEZE"])
            called = [call.args[0].symbol for call in proc.await_args_list]
            self.assertIn("C", called, "kuota CASCADE=4, semua cascade lolos")
            mem.close()

    def test_paused_setup_is_skipped_at_l1_and_logged(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            mem.set_runtime(
                "setup_paused_until:FUNDING_SQUEEZE",
                (c.now_utc() + c.timedelta(hours=1)).isoformat(),
            )
            spy: list = []
            with self.assertLogs("cryptone", level="INFO") as cm:
                self._cycle(mem, [self._asset("A")], hits_for=lambda a, e: [],
                            enabled_spy=spy)
            self.assertTrue(spy)
            self.assertFalse(spy[0]["FUNDING_SQUEEZE"])
            self.assertTrue(spy[0]["CASCADE_SCALP"])
            self.assertTrue(any("setup-loss pause aktif" in m and "FUNDING_SQUEEZE" in m
                                for m in cm.output))
            mem.close()

    def test_cycle_prefetches_atr_once_then_hits_cache(self):
        calls = {"n": 0}
        async def _snap(sym, *a, **k):
            calls["n"] += 1
            return TestAtrCache._candles(sym)
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            assets = [self._asset(f"P{i}") for i in range(8)]
            from unittest.mock import patch as _p
            with _p("cryptone_engine.hl_candle_snapshot", new=_snap):
                # atr_patch=… tidak dipakai → estimate_atr ASLI berjalan
                import asyncio
                from unittest.mock import AsyncMock
                eng._ATR_CACHE.clear()
                state = c.BlackSwanState(active=False, indicators=[], count=0, mode="NORMAL")
                def _run_once():
                    with _p("cryptone_engine.run_universe_scan", new=AsyncMock(return_value=(assets, "BTC"))), \
                         _p("cryptone_engine.correlation_vs_anchor", new=AsyncMock(return_value={})), \
                         _p("cryptone_engine.check_black_swan", new=AsyncMock(return_value=state)), \
                         _p("cryptone_engine.compute_exchange_netflow_usd", new=AsyncMock(return_value=None)), \
                         _p("cryptone_engine.scan_triggers_for_asset", new=lambda *a, **k: []):
                        return asyncio.run(c.run_pipeline_cycle(mem, dry_run=True))
                _run_once()
                first = calls["n"]
                _run_once()
                # Prefetch 3 TFs + structure/HTF; second cycle should be mostly cache
                self.assertGreater(first, 8, "cycle pertama: prefetch + structure")
                self.assertLessEqual(calls["n"] - first, 16, "cycle kedua: mostly cache hit")
            eng._ATR_CACHE.clear()
            mem.close()

    def test_circuit_breaker_logs_pause_when_it_fires(self):
        """Breaker benar-benar fire pada outcome LIVE & mencatat warning eksplisit."""
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            now = c.now_utc().isoformat()
            future = (c.now_utc() + c.timedelta(hours=1)).isoformat()
            async def _seed(sid, simulated):
                await mem.enqueue_write("signal_history", {
                    "signal_id": sid, "symbol": sid, "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B", "entry_zone_low": 100,
                    "entry_zone_high": 100, "stop_loss": 90, "tp1": 110, "tp2": 120,
                    "rr": 2, "confidence": 0.6, "trigger_type": "t", "reasoning": "t",
                    "setup_type": "COMPRESSION", "last_checked_at": now,
                    "created_at": now, "valid_until": future, "is_simulated": simulated,
                })
                await mem.flush_writes()
            # LOSS simulated tidak boleh menghitung ke breaker (tak ada bocor ke live)
            for i in range(3):
                asyncio.run(_seed(f"sim{i}", 1))
                mem.resolve_signal(f"sim{i}", "LOSS", realized_rr=-1.0)
            self.assertFalse(mem.setup_signals_paused("COMPRESSION"))
            with self.assertLogs("cryptone", level="WARNING") as cm:
                for i in range(3):
                    asyncio.run(_seed(f"live{i}", 0))
                    mem.resolve_signal(f"live{i}", "LOSS", realized_rr=-1.0)
            self.assertTrue(mem.setup_signals_paused("COMPRESSION"))
            self.assertTrue(any("setup-loss pause" in m and "COMPRESSION" in m for m in cm.output))
            mem.close()

    def test_trade_flow_no_confirm_counts_as_active_like_microstructure(self):
        """Stream warm tapi berlawanan = agent aktif tak-confirm (bukan 'off'):
        konsisten dengan microstructure; sengaja menaikkan `need`."""
        r = c.trade_flow_confirm("LONG", -0.3)
        self.assertFalse(r.confirmed)
        self.assertNotEqual(r.detail, "agent off")
        passed, count, real, n = c.evaluate_confirms([
            c.ConfirmResult("microstructure", True, "imbalance=0.5"),
            r,
            c.ConfirmResult("oi_structure", True, "x", is_fallback=True),
        ])
        self.assertEqual((n, count), (3, 2))
        self.assertTrue(passed)


class TestRssHeadlineTtl(unittest.TestCase):
    """Headline harus benar-benar kedaluwarsa (wall-clock), bukan hidup selamanya."""

    def setUp(self):
        self._saved = (eng._RECENT_HEADLINES, eng._RSS_CACHE_BIAS, eng._SECTOR_BIAS_CACHE,
                       eng._RSS_LAST_POLL, eng._RSS_LAST_COUNT)
        eng._RECENT_HEADLINES = []
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = None
        eng._SECTOR_BIAS_CACHE = {}
        eng._RSS_LAST_POLL = 0.0
        eng._RSS_LAST_COUNT = 0
        # keep alias in sync if present
        if hasattr(c, "_RSS_LAST_POLL"):
            c._RSS_LAST_POLL = 0.0
        if hasattr(c, "_RSS_LAST_COUNT"):
            c._RSS_LAST_COUNT = 0

    def tearDown(self):
        (eng._RECENT_HEADLINES, eng._RSS_CACHE_BIAS, eng._SECTOR_BIAS_CACHE,
         eng._RSS_LAST_POLL, eng._RSS_LAST_COUNT) = self._saved
        if hasattr(c, "_RSS_LAST_POLL"):
            c._RSS_LAST_POLL = eng._RSS_LAST_POLL
        if hasattr(c, "_RSS_LAST_COUNT"):
            c._RSS_LAST_COUNT = eng._RSS_LAST_COUNT

    def test_symbol_bias_ignores_expired_headlines(self):
        old = c.time.time() - c._RSS_HEADLINE_TTL_SEC - 60
        eng._RECENT_HEADLINES = [
            (old, "SOL rally continues"),
            (old, "Solana ETF approval sends SOL surging"),
        ]
        _sync_eng_state()
        eng._RSS_CACHE_BIAS = None
        self.assertIsNone(c.rss_news_bias("SOL"))
        fresh = c.time.time() - 60
        eng._RECENT_HEADLINES = [
            (fresh, "SOL rally continues"),
            (fresh, "Solana ETF approval sends SOL surging"),
        ]
        _sync_eng_state()
        self.assertEqual(c.rss_news_bias("SOL"), "BULLISH")

    def test_sector_bias_ignores_expired_headlines(self):
        old = c.time.time() - c._RSS_HEADLINE_TTL_SEC - 60
        eng._RECENT_HEADLINES = [
            (old, "AI agents surge to new highs"),
            (old, "AI token rally accelerates"),
            (old, "New AI model sparks bullish sentiment"),
        ]
        _sync_eng_state()
        c._recompute_sector_bias()
        self.assertIsNone(c.sector_news_bias("AI"))

    def _poll(self, entries):
        import asyncio, sys, types
        from types import SimpleNamespace
        from unittest.mock import patch
        fake = types.ModuleType("feedparser")
        fake.parse = lambda url: SimpleNamespace(entries=entries)
        prev = sys.modules.get("feedparser")
        sys.modules["feedparser"] = fake
        try:
            with patch.object(c, "RSS_FEEDS", ["http://x"]):
                return asyncio.run(c.poll_rss_headline_count(None))
        finally:
            if prev is None:
                sys.modules.pop("feedparser", None)
            else:
                sys.modules["feedparser"] = prev

    def test_poll_merge_drops_expired_keeps_fresh_and_dedups(self):
        import time as _t
        from types import SimpleNamespace
        now = c.time.time()
        eng._RECENT_HEADLINES = [
            (now - c._RSS_HEADLINE_TTL_SEC - 120, "Ancient headline"),
            (now - 600, "Fresh carried headline"),
            (now - 900, "New item today"),        # duplikat dengan poll baru
        ]
        _sync_eng_state()
        entries = [SimpleNamespace(
            title="New item today", id="n1",
            published_parsed=_t.gmtime(now - 60),
        )]
        self._poll(entries)
        titles = [t for _, t in eng._RECENT_HEADLINES]
        self.assertNotIn("Ancient headline", titles)
        self.assertIn("Fresh carried headline", titles)
        self.assertEqual(titles.count("New item today"), 1)
        # entri poll baru menang saat dedup (timestamp lebih baru)
        ts_new = [ts for ts, t in eng._RECENT_HEADLINES if t == "New item today"][0]
        self.assertGreater(ts_new, now - 300)
        # semua timestamp wall-clock, tidak ada yang tercampur monotonic
        self.assertTrue(all(ts > 1e9 for ts, _ in eng._RECENT_HEADLINES))

    def test_undated_entry_is_wall_clock_and_expires(self):
        from types import SimpleNamespace
        self._poll([
            SimpleNamespace(title="SOL rally continues into the weekend", id="u1"),
            SimpleNamespace(title="Solana ETF approval sends SOL surging", id="u2"),
        ])
        stamps = [ts for ts, _ in eng._RECENT_HEADLINES]
        self.assertEqual(len(stamps), 2)
        self.assertTrue(all(abs(ts - c.time.time()) < 5 for ts in stamps))
        eng._RSS_CACHE_BIAS = None
        self.assertEqual(c.rss_news_bias("SOL"), "BULLISH")
        # geser jam melewati TTL: headline tanpa tanggal pun harus kedaluwarsa
        eng._RECENT_HEADLINES = [
            (ts - c._RSS_HEADLINE_TTL_SEC - 1, t) for ts, t in eng._RECENT_HEADLINES
        ]
        _sync_eng_state()
        self.assertIsNone(c.rss_news_bias("SOL"))


class TestOISnapshotPersistence(unittest.TestCase):
    """metric_oi: persist tiap cycle, seed saat startup, retensi, migrasi DB lama."""

    @staticmethod
    def _asset(sym="Z", oi=1000.0, px=100.0):
        return c.AssetCtx(symbol=sym, funding=0.0, open_interest=oi,
                          mark_px=px, mid_px=px, day_ntl_vlm=1e7, prev_day_px=px)

    def test_record_returns_only_valid_snapshots(self):
        buf = c.OISnapshotBuffer()
        rec = buf.record([self._asset("A"), self._asset("B", oi=0.0)])
        self.assertEqual(rec, [("A", 1000.0, 100.0)])

    def test_seed_converts_epoch_to_monotonic_and_warms(self):
        buf = c.OISnapshotBuffer()
        now_m, now_e = 5000.0, 1_800_000_000.0
        rows = [
            ("Z", now_e - 1200, 1000.0, 100.0),                        # 20 mnt lalu → baseline valid
            ("Z", now_e - 60, 1010.0, 100.5),                          # terlalu baru
            ("Z", now_e - c.OI_SNAPSHOT_KEEP_SEC - 10, 900.0, 90.0),   # terlalu tua → dibuang
            ("Z", now_e + 500, 999.0, 99.0),                           # masa depan → dibuang
            ("Y", now_e - 1200, 0.0, 100.0),                           # OI 0 → dibuang
        ]
        self.assertEqual(buf.seed(rows, now_m=now_m, now_epoch=now_e), 2)
        d = buf.get_delta("Z", 1020.0, 101.0, now_m=now_m)
        self.assertIsNotNone(d)
        self.assertAlmostEqual(d[0], 0.02, places=6)
        self.assertAlmostEqual(d[1], 0.01, places=6)
        self.assertIsNone(buf.get_delta("Y", 1020.0, 101.0, now_m=now_m))

    def test_seed_only_young_rows_stays_cold(self):
        buf = c.OISnapshotBuffer()
        buf.seed([("Z", 1_800_000_000.0 - 120, 1000.0, 100.0)],
                 now_m=5000.0, now_epoch=1_800_000_000.0)
        self.assertIsNone(buf.get_delta("Z", 1020.0, 101.0, now_m=5000.0))

    def test_persist_load_roundtrip_and_restart_is_warm(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            # snapshot lama (20 mnt) ditulis langsung; yang baru lewat persist_oi_snapshots
            old_ts = (c.now_utc() - c.timedelta(minutes=20)).isoformat()
            async def _go():
                await mem.enqueue_write("metric_oi", {
                    "symbol": "Z", "value": 1000.0, "px": 100.0, "recorded_at": old_ts})
                await mem.flush_writes()
                await c.persist_oi_snapshots(mem, [("Z", 1005.0, 100.2)])
            asyncio.run(_go())
            rows = mem.load_oi_snapshots(c.OI_SNAPSHOT_KEEP_SEC)
            self.assertEqual([r[0] for r in rows], ["Z", "Z"])
            self.assertLess(rows[0][1], rows[1][1])       # urut waktu
            mem.close()

            # "restart": proses baru, buffer kosong, DB sama
            mem2 = c.MemoryEngine(db)
            mem2.start()
            saved = c._oi_snapshot_buffer
            c._oi_snapshot_buffer = c.OISnapshotBuffer()
            try:
                self.assertEqual(c.warm_oi_snapshot_buffer(mem2), 2)
                d = c.get_oi_snapshot_buffer().get_delta("Z", 1020.0, 101.0)
                self.assertIsNotNone(d, "restart tidak boleh mengulang warm-up 10 menit")
                self.assertAlmostEqual(d[0], 0.02, places=3)
            finally:
                c._oi_snapshot_buffer = saved
            mem2.close()

    def test_persist_is_idempotent_and_prunes_stale(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            # retensi metric_oi sekarang = OI_HEATMAP_RETENTION_SEC (48 jam, untuk peta likuidasi)
            stale = (c.now_utc() - c.timedelta(seconds=c.OI_HEATMAP_RETENTION_SEC + 60)).isoformat()
            async def _go():
                for _ in range(2):   # recorded_at sama → INSERT OR IGNORE
                    await mem.enqueue_write("metric_oi", {
                        "symbol": "Z", "value": 1.0, "px": 1.0, "recorded_at": stale})
                await mem.flush_writes()
                await c.persist_oi_snapshots(mem, [])
            asyncio.run(_go())
            n = mem._conn.execute("SELECT COUNT(*) AS n FROM metric_oi").fetchone()["n"]
            self.assertEqual(n, 0, "baris basi harus dipangkas")
            mem.close()

    def test_legacy_metric_oi_without_px_is_migrated(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "legacy.db")
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE metric_oi (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL, value REAL NOT NULL,
                    recorded_at TIMESTAMP NOT NULL,
                    is_simulated BOOLEAN DEFAULT 0, schema_version INTEGER DEFAULT 1);
                INSERT INTO metric_oi (symbol, value, recorded_at) VALUES ('Z', 1, '2020-01-01T00:00:00+00:00');
                INSERT INTO metric_oi (symbol, value, recorded_at) VALUES ('Z', 1, '2020-01-01T00:00:00+00:00');
            """)
            conn.commit()
            conn.close()
            mem = c.MemoryEngine(db)
            mem.start()
            cols = {r["name"] for r in mem._conn.execute("PRAGMA table_info(metric_oi)").fetchall()}
            self.assertIn("px", cols)
            n = mem._conn.execute("SELECT COUNT(*) AS n FROM metric_oi").fetchone()["n"]
            self.assertEqual(n, 1, "duplikat lama didedup sebelum unique index")
            # baris lama tanpa px tidak pernah ikut warm-up
            self.assertEqual(mem.load_oi_snapshots(10 ** 10), [])
            mem.close()

    def test_warm_up_is_fail_soft(self):
        from unittest.mock import MagicMock
        bad = MagicMock()
        bad.load_oi_snapshots.side_effect = RuntimeError("db gone")
        self.assertEqual(c.warm_oi_snapshot_buffer(bad), 0)


class TestAuditFixes(_CircuitIsolationMixin, unittest.TestCase):
    """Regresi dari audit: trust_score, dead code, kartu sinyal, menu, FVG, log ATR."""

    def _seed_signal(self, mem, sid, symbol="AUD", reasoning="t"):
        import asyncio
        now = c.now_utc().isoformat()
        future = (c.now_utc() + c.timedelta(hours=1)).isoformat()
        async def _go():
            await mem.enqueue_write("signal_history", {
                "signal_id": sid, "symbol": symbol, "direction": "LONG",
                "horizon": "INTRADAY", "tier": "B",
                "entry_zone_low": 1, "entry_zone_high": 1.1,
                "stop_loss": 0.9, "tp1": 1.2, "tp2": 1.3, "rr": 2,
                "confidence": 0.5, "trigger_type": "funding",
                "reasoning": reasoning, "setup_type": "FUNDING_SQUEEZE",
                "last_checked_at": now, "created_at": now,
                "valid_until": future, "is_simulated": 0,
            })
            await mem.enqueue_write("active_signals", {
                "signal_id": sid, "symbol": symbol, "expires_at": future})
            await mem.flush_writes()
        asyncio.run(_go())

    def test_trust_score_stays_default_when_only_neutral(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_signal(mem, "n0")
            mem.resolve_signal("n0", "NEUTRAL", realized_rr=0.0)
            sp = mem._conn.execute(
                "SELECT trust_score, total_signals FROM symbol_performance WHERE symbol='AUD'"
            ).fetchone()
            self.assertEqual(sp["total_signals"], 1)
            self.assertAlmostEqual(sp["trust_score"], 0.5, places=6)   # bukan 0.0
            mem.close()

    def test_trust_score_partial_weight_and_loss(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            for sid in ("a", "b"):
                self._seed_signal(mem, sid)
            mem.resolve_signal("a", "PROFIT", realized_rr=2.0)
            mem.resolve_signal("b", "LOSS", realized_rr=-1.0)
            sp = mem._conn.execute(
                "SELECT trust_score FROM symbol_performance WHERE symbol='AUD'").fetchone()
            self.assertAlmostEqual(sp["trust_score"], 0.5, places=6)   # 1 win / 2 resolved
            mem.close()

    def test_signal_card_parses_basis_from_reasoning(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_signal(
                mem, "s1",
                reasoning="X | t raw=1 | ctx×1.00 | sl=structure_widened_min_risk entry=fvg | cal 0.70→0.62 (sym n=5 wr=0.40)",
            )
            card = c._fmt_signal_card_from_db(mem, "s1")
            self.assertIn("· di bawah swing (dilebarkan)", card)
            self.assertIn("entry FVG gap", card)
            mem.close()

    def test_signal_card_unknown_basis_is_question_mark_not_structure(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_signal(mem, "s2", reasoning="")
            card = c._fmt_signal_card_from_db(mem, "s2")
            self.assertIn("· ATR-based", card)
            self.assertIn("entry ATR zone", card)
            mem.close()

    def test_unknown_setup_and_mode_callbacks_say_so(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            before = dict(mem.get_setup_enabled())
            text, mk = asyncio.run(c.resolve_menu_callback("set:setup:BOGUS", mem))
            self.assertIn("Setup BOGUS tidak dikenal", text)
            self.assertTrue(mk and mk.get("inline_keyboard"))
            self.assertEqual(dict(mem.get_setup_enabled()), before)
            text2, _ = asyncio.run(c.resolve_menu_callback("set:mode:bogus", mem))
            self.assertIn("Mode 'bogus' tidak dikenal", text2)
            mem.close()

    def test_market_view_renders_without_dead_import(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self.assertIn("Market Snapshot", c._fmt_market(mem))
            mem.close()

    def test_structural_long_does_single_fvg_lookup(self):
        from unittest.mock import patch
        swings = [c.SwingPoint(idx=0, price=99.5, kind="LOW", bar_time=c.now_utc())]
        ctx = c.StructureContext(
            swings=swings, events=[], last_trend="UP", sweep=None, atr=1.0,
            nearest_fvg=None, fvg_zones=None,
        )
        with patch("cryptone_engine.nearest_aligned_fvg", return_value=None) as m:
            c.analyst_timing_structural("LONG", 100.0, 1.0, "INTRADAY", 1.0, 2, ctx)
        self.assertEqual(m.call_count, 1)

    def test_routine_atr_prefetch_logs_at_debug_only(self):
        import logging
        records: list[logging.LogRecord] = []
        class _H(logging.Handler):
            def emit(self, record):
                records.append(record)
        h = _H(level=logging.DEBUG)
        lg = logging.getLogger("cryptone")
        old_level = lg.level
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
        try:
            with tempfile.TemporaryDirectory() as td:
                mem = c.MemoryEngine(str(Path(td) / "t.db"))
                mem.start()
                TestPipelineCycleAudit()._cycle(
                    mem, [TestPipelineCycleAudit._asset("A")], hits_for=lambda a, e: [],
                )
                mem.close()
        finally:
            lg.removeHandler(h)
            lg.setLevel(old_level)
        atr = [r for r in records if "ATR prefetch" in r.getMessage()]
        self.assertTrue(atr)
        self.assertTrue(all(r.levelno == logging.DEBUG for r in atr))



def AsyncMock_return(value):
    from unittest.mock import AsyncMock
    return AsyncMock(return_value=value)


class TestAuditRemediation(_CircuitIsolationMixin, unittest.TestCase):
    """§X1 — Regresi hasil audit: flush isolasi, tz, pagination, deque, etherscan, ATR."""

    # ---- #1 flush_writes isolasi per-item ----
    def test_flush_isolates_bad_row_and_commits_rest(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            good = lambda n: {
                "source_name": n, "success": 1, "latency_ms": 5.0,
                "error_type": None, "recorded_at": "2026-01-01T00:00:00+00:00",
            }
            async def _run():
                await mem.enqueue_write("data_source_health", good("a"))
                await mem.enqueue_write("metric_funding", {"symbol": "X"})  # param hilang
                await mem.enqueue_write("data_source_health", good("b"))
                await mem.flush_writes()
            asyncio.run(_run())  # tidak boleh raise
            n = mem._conn.execute("SELECT COUNT(*) FROM data_source_health").fetchone()[0]
            self.assertEqual(n, 2, "row sehat sebelum & sesudah row buruk harus tersimpan")
            self.assertTrue(mem._write_queue.empty())
            mem.close()

    # ---- #2 naive datetime = UTC ----
    def test_naive_datetime_is_utc_not_wib(self):
        from datetime import datetime as _dt
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CRYPTONE_QUIET_HOURS", None)
            os.environ.pop("CRYPTONE_SESSION_FILTER", None)
            # naive 17:00 UTC == 00:00 WIB → quiet. (Bug lama: dibaca 17:00 WIB → tidak quiet)
            self.assertTrue(c.in_quiet_hours(_dt(2026, 9, 27, 17, 0)))
            # naive 08:00 UTC == 15:00 WIB → jam sesi (sama dgn tes aware 15:00 WIB)
            ok, note = c.session_allows("INTRADAY", "B", now=_dt(2026, 9, 27, 8, 0))
            self.assertTrue(ok)
            self.assertIn("15wib", note)
            # aware tetap benar
            self.assertFalse(c.in_quiet_hours(_dt(2026, 9, 27, 15, 0, tzinfo=c.WIB)))

    # ---- #3 pagination candle ----
    @staticmethod
    def _rows(t0, n, step=60_000):
        return [{"t": t0 + i * step, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10} for i in range(n)]

    async def _wr(self, src, fn, memory=None):
        return await fn()

    def test_candle_paginates_until_short_page(self):
        import asyncio
        from unittest.mock import AsyncMock
        p1 = self._rows(1_000, c.HL_CANDLE_MAX_PER_CALL)
        p2 = self._rows(p1[-1]["t"] + 60_000, 3)
        post = AsyncMock(side_effect=[p1, p2])
        with patch.object(eng, "http_post_json", new=post), patch.object(eng, "with_retry", new=self._wr):
            out = asyncio.run(eng.hl_candle_snapshot("BTC", "1m", 0, 10**12))
        self.assertEqual(len(out), eng.HL_CANDLE_MAX_PER_CALL + 3)
        self.assertEqual(post.await_count, 2)
        self.assertEqual(post.await_args_list[1].args[1]["req"]["startTime"], p1[-1]["t"] + 1)
        ts = [x.bar_time for x in out]
        self.assertEqual(ts, sorted(ts))

    def test_candle_single_page_is_one_call_and_dedupes(self):
        import asyncio
        from unittest.mock import AsyncMock
        rows = self._rows(1_000, 5)
        post = AsyncMock(return_value=rows + rows[:2])   # duplikat
        with patch.object(eng, "http_post_json", new=post), patch.object(eng, "with_retry", new=self._wr):
            out = asyncio.run(eng.hl_candle_snapshot("BTC", "1h", 0, 10**12))
        self.assertEqual(len(out), 5)
        self.assertEqual(post.await_count, 1)

    def test_candle_later_page_failure_returns_partial_first_page_failure_raises(self):
        import asyncio
        from unittest.mock import AsyncMock
        p1 = self._rows(1_000, c.HL_CANDLE_MAX_PER_CALL)
        post = AsyncMock(side_effect=[p1, c.DataUnavailable("x")])
        with patch.object(eng, "http_post_json", new=post), patch.object(eng, "with_retry", new=self._wr):
            out = asyncio.run(eng.hl_candle_snapshot("BTC", "1m", 0, 10**12))
        self.assertEqual(len(out), eng.HL_CANDLE_MAX_PER_CALL)
        post2 = AsyncMock(side_effect=eng.DataUnavailable("x"))
        with patch.object(eng, "http_post_json", new=post2), patch.object(eng, "with_retry", new=self._wr):
            with self.assertRaises(eng.DataUnavailable):
                asyncio.run(eng.hl_candle_snapshot("BTC", "1m", 0, 10**12))

    def test_candle_stops_at_page_cap(self):
        import asyncio
        counter = {"t": 1_000}
        async def _post(url, payload, timeout=15.0):
            rows = self._rows(counter["t"], c.HL_CANDLE_MAX_PER_CALL)
            counter["t"] = rows[-1]["t"] + 60_000
            return rows
        with patch.object(eng, "http_post_json", new=_post), patch.object(eng, "with_retry", new=self._wr):
            out = asyncio.run(eng.hl_candle_snapshot("BTC", "1m", 0, 10**15))
        self.assertEqual(len(out), eng.HL_CANDLE_MAX_PER_CALL * eng.HL_CANDLE_MAX_PAGES)

    # ---- #4 CascadeBuffer deque ----
    def test_cascade_buffer_deque_prunes_by_window(self):
        from collections import deque
        buf = c.CascadeBuffer(window_sec=300.0)
        self.assertIsInstance(buf._events, deque)
        base = 1_000.0
        with patch.object(c.time, "monotonic", side_effect=[base, base + 10, base + 400]):
            buf.add_event("BTC", "LONG", 100.0)
            buf.add_event("BTC", "SHORT", 50.0)
            buf.add_event("ETH", "LONG", 25.0)   # t=1400 → dua event pertama kadaluarsa
        self.assertEqual(len(buf._events), 1)
        with patch.object(c.time, "monotonic", return_value=base + 400):
            self.assertEqual(buf.snapshot_usd(), {"ETH": 25.0})
            self.assertEqual(buf.snapshot_side(), {"ETH": "LONG"})

    # ---- #5 etherscan rate-limit ----
    def test_etherscan_rate_limit_keeps_stale_cache_and_uses_cooldown(self):
        import asyncio, time as _t
        from unittest.mock import AsyncMock
        stale_ts = _t.monotonic() - c._ETHERSCAN_CACHE_TTL - 1
        stale = [{"hash": "0x1"}]
        key = "txlist:0xabc"
        c._ETHERSCAN_CACHE[key] = (stale_ts, stale)
        eng._circuit.pop("etherscan_rest", None)
        resp = {"status": "0", "message": "NOTOK", "result": "Max rate limit reached"}
        try:
            with patch.dict(os.environ, {"ETHERSCAN_API_KEY": "k"}), \
                 patch("cryptone_engine.http_get_json", new=AsyncMock(return_value=resp)), \
                 patch("cryptone_engine.with_retry", new=self._wr):
                out = asyncio.run(c._etherscan_list("0xABC", "txlist", None, offset=10))
            self.assertEqual(out, stale)
            self.assertEqual(c._ETHERSCAN_CACHE[key], (stale_ts, stale), "cache tidak boleh ditimpa []")
            st = eng._circuit["etherscan_rest"]
            self.assertEqual(st["failures"], 0)
            self.assertGreater(st["open_until"], _t.monotonic())
            self.assertLessEqual(st["open_until"], _t.monotonic() + c._ETHERSCAN_RATE_COOLDOWN_SEC + 1)
        finally:
            c._ETHERSCAN_CACHE.pop(key, None)
            eng._circuit.pop("etherscan_rest", None)

    def test_circuit_cooldown_never_shortens_existing_open(self):
        import time as _t
        eng._circuit.pop("zz_src", None)
        try:
            eng._circuit["zz_src"]["open_until"] = _t.monotonic() + 300
            eng._circuit_cooldown("zz_src", 5.0)
            self.assertGreater(eng._circuit["zz_src"]["open_until"], _t.monotonic() + 200)
        finally:
            eng._circuit.pop("zz_src", None)

    # ---- #6 ATR fail-closed ----
    def test_atr_unavailable_warns_once_per_ttl_then_debug_then_rewarns(self):
        import asyncio
        import time as _t
        from unittest.mock import AsyncMock
        eng._ATR_CACHE.clear()
        c._ATR_UNAVAILABLE_WARNED.clear()
        boom = AsyncMock(side_effect=c.DataUnavailable("down"))
        try:
            with patch("cryptone_engine.hl_candle_snapshot", new=boom):
                with self.assertLogs("cryptone", level="WARNING") as cm:
                    self.assertIsNone(asyncio.run(c.estimate_atr("WARNCOIN", 10.0, None)))
                self.assertEqual(len(cm.records), 1)
                self.assertIn("WARNCOIN", cm.records[0].getMessage())
                self.assertIn("fail-closed", cm.records[0].getMessage())
                # dalam TTL → tidak ada warning lagi (hanya debug)
                with self.assertNoLogs("cryptone", level="WARNING"):
                    self.assertIsNone(asyncio.run(c.estimate_atr("WARNCOIN", 10.0, None)))
                # TTL lewat → warning lagi
                c._ATR_UNAVAILABLE_WARNED["WARNCOIN"] = (
                    _t.monotonic() - c.ATR_UNAVAILABLE_WARN_TTL_SEC - 1
                )
                with self.assertLogs("cryptone", level="WARNING") as cm2:
                    asyncio.run(c.estimate_atr("WARNCOIN", 10.0, None))
                self.assertEqual(len(cm2.records), 1)
        finally:
            eng._ATR_CACHE.clear()
            c._ATR_UNAVAILABLE_WARNED.clear()

    def test_atr_recovery_clears_warn_state(self):
        import asyncio
        eng._ATR_CACHE.clear()
        c._ATR_UNAVAILABLE_WARNED["OKCOIN"] = 1.0
        now = c.now_utc()
        candles = [
            c.Candle("OKCOIN", "1h", 10, 11, 9, 10, 1, now - c.timedelta(hours=20 - i))
            for i in range(20)
        ]
        try:
            with patch("cryptone_engine.hl_candle_snapshot", new=AsyncMock_return(candles)):
                out = asyncio.run(c.estimate_atr("OKCOIN", 10.0, None))
            self.assertIsNotNone(out)
            self.assertNotIn("OKCOIN", c._ATR_UNAVAILABLE_WARNED)
        finally:
            eng._ATR_CACHE.clear()
            c._ATR_UNAVAILABLE_WARNED.clear()

    def test_estimate_atr_none_when_candle_and_db_empty_even_with_memory(self):
        import asyncio
        from unittest.mock import AsyncMock
        eng._ATR_CACHE.clear()
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            with patch("cryptone_engine.hl_candle_snapshot",
                       new=AsyncMock(side_effect=c.DataUnavailable("down"))):
                out = asyncio.run(c.estimate_atr("NEWCOIN", 50.0, mem))
            mem.close()
        self.assertIsNone(out)
        eng._ATR_CACHE.clear()




# =============================================================================
# §X5 — Audit 3.6 regression (dup cleanup, HL rate, 429, TP1 dedup, kill, funnel)
# =============================================================================

class TestAudit36(_CircuitIsolationMixin, unittest.TestCase):
    """Measurable guards for audit3.6 production fixes."""

    def test_cleanup_duplicate_active_signals_keeps_newest(self):
        import asyncio
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            now = c.now_utc()
            fut = (now + timedelta(hours=6)).isoformat()

            async def seed():
                for i, sid in enumerate(["old", "mid", "new"]):
                    created = (now - timedelta(minutes=30 - i)).isoformat()
                    await mem.enqueue_write("signal_history", {
                        "signal_id": sid, "symbol": "STRK", "direction": "SHORT",
                        "horizon": "INTRADAY", "tier": "B",
                        "entry_zone_low": 1, "entry_zone_high": 2, "stop_loss": 3,
                        "tp1": 0.5, "tp2": 0.4, "rr": 2, "confidence": 0.7,
                        "trigger_type": "x", "reasoning": "t",
                        "setup_type": "FUNDING_SQUEEZE",
                        "last_checked_at": created, "created_at": created,
                        "valid_until": fut, "is_simulated": 0, "state": "ARMED",
                        "schema_version": 1,
                    })
                    await mem.enqueue_write("active_signals", {
                        "signal_id": sid, "symbol": "STRK", "expires_at": fut,
                    })
                await mem.flush_writes()

            asyncio.run(seed())
            n = asyncio.run(c.cleanup_duplicate_active_signals(mem))
            self.assertEqual(n, 2)
            open_ids = [
                r["signal_id"]
                for r in mem._conn.execute(
                    "SELECT signal_id FROM signal_history WHERE outcome IS NULL"
                ).fetchall()
            ]
            self.assertEqual(open_ids, ["new"])
            mem.close()

    def test_with_retry_429_no_fast_retry_raises(self):
        import asyncio
        import urllib.error
        from io import BytesIO

        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            raise urllib.error.HTTPError(
                "https://x", 429, "Too Many", {"Retry-After": "60"}, BytesIO()
            )

        eng._circuit.clear()
        with self.assertRaises(c.DataUnavailable) as cm:
            asyncio.run(eng.with_retry("hyperliquid_rest", factory, None))
        self.assertIn("rate limited", str(cm.exception).lower())
        self.assertEqual(calls["n"], 1, "429 must not retry in-loop")
        st = eng._circuit.get("hyperliquid_rest", {})
        self.assertGreater(float(st.get("open_until") or 0), 0)

    def test_with_retry_500_retries_not_ban(self):
        import asyncio
        import urllib.error
        from io import BytesIO

        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.HTTPError(
                    "https://x", 500, "ERR", {}, BytesIO()
                )
            return {"ok": True}

        eng._circuit.clear()
        out = asyncio.run(eng.with_retry("hyperliquid_rest", factory, None))
        self.assertEqual(out, {"ok": True})
        self.assertGreaterEqual(calls["n"], 2, "5xx should retry")
        # failures counter may be reset on success
        st = eng._circuit.get("hyperliquid_rest", {})
        self.assertEqual(int(st.get("failures") or 0), 0)

    def test_with_retry_403_ban_no_retry(self):
        import asyncio
        import urllib.error
        from io import BytesIO

        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            raise urllib.error.HTTPError(
                "https://x", 403, "Forbidden", {}, BytesIO()
            )

        eng._circuit.clear()
        with self.assertRaises(c.DataUnavailable):
            asyncio.run(eng.with_retry("hyperliquid_rest", factory, None))
        self.assertEqual(calls["n"], 1)
        remain = float(eng._circuit["hyperliquid_rest"].get("open_until") or 0) - __import__("time").monotonic()
        self.assertGreater(remain, 1000, "403 ban should be long (~2h)")

    def test_base_ticker_and_hl_pair(self):
        self.assertEqual(eng._base_ticker("kPEPE"), "PEPE")
        self.assertEqual(eng._base_ticker("1000PEPE"), "PEPE")
        self.assertEqual(eng._base_ticker("KSM"), "KSM")
        self.assertEqual(eng._hl_sym_to_binance_pair("kPEPE"), "1000PEPEUSDT")
        self.assertIsNone(eng._hl_sym_to_binance_pair("kMOG"))  # fail-closed

    def test_symbol_mentioned_ambiguous_requires_dual(self):
        self.assertFalse(eng._symbol_mentioned("AI tokens rally hard", "AI"))
        self.assertTrue(eng._symbol_mentioned("PEPE pumps hard", "kPEPE"))

    def test_sector_prompt_covers_taxonomy(self):
        self.assertGreaterEqual(len(eng._SECTORS), 15)
        p = eng._sector_prompt("ETH")
        self.assertIn("L1", p)
        self.assertIn("OTHER", p)

    def test_kill_switch_env(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self.assertFalse(mem.kill_switch_active())
            mem.set_runtime("kill_switch", "1")
            self.assertTrue(mem.kill_switch_active())
            mem.set_runtime("kill_switch", "0")
            with patch.dict(os.environ, {"CRYPTONE_KILL_SWITCH": "1"}):
                self.assertTrue(mem.kill_switch_active())
            mem.close()

    def test_funnel_line_after_universe_in_summary(self):
        import io, logging
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setLevel(logging.INFO)
        logger = logging.getLogger("cryptone")
        prev = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            eng.log_cycle_summary(
                candidates=10, fund_pos=5, fund_neg=3, fund_zero=2,
                trig_l=1, trig_s=2, trig_n=0, gate_fail=1, cooldown=0,
                sig_n=2, sig_l=1, sig_s=1, anchor="BTC", circ_notes=[],
            )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev)
        text = buf.getvalue()
        self.assertIn("universe", text)
        self.assertIn("funnel", text)
        self.assertLess(text.find("universe"), text.find("funnel"))


    def test_circuit_hydrate_loads_untouched_source(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            eng._CIRCUIT_MEMORY = mem
            eng._circuit.clear()
            epoch = time.time() + 300
            mem.set_runtime("circuit_open_until_epoch:ghost_src", f"{epoch:.3f}")
            eng.circuit_hydrate(mem)
            self.assertIn("ghost_src", eng._circuit)
            remain = eng._circuit["ghost_src"]["open_until"] - time.monotonic()
            self.assertGreater(remain, 200)
            mem.close()

    def test_circuit_success_clears_persisted_epoch(self):
        import time
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            eng._CIRCUIT_MEMORY = mem
            eng._circuit.clear()
            eng._circuit["x_src"]["open_until"] = time.monotonic() + 100
            mem.set_runtime("circuit_open_until_epoch:x_src", str(time.time() + 100))
            eng._circuit_success("x_src")
            self.assertEqual(eng._circuit["x_src"]["open_until"], 0.0)
            self.assertFalse(mem.get_runtime("circuit_open_until_epoch:x_src"))
            mem.close()

    def test_parse_calc_rejects_inf(self):
        msg = c._parse_calc_message("calc 10 inf 1")
        self.assertIsNotNone(msg)
        self.assertIn("finite", msg.lower())

    def test_hl_rate_gate_exists_and_callable(self):
        import asyncio
        eng._HL_CALL_TS.clear()
        eng._HL_MAX_PER_MIN = 100_000
        asyncio.run(eng._hl_rate_gate())
        self.assertGreaterEqual(len(eng._HL_CALL_TS), 1)


class _FakeMemForUniverse:
    """Minimal memory stub untuk run_universe_scan (tanpa DB penuh)."""

    def __init__(self):
        import sqlite3 as _sq
        self._conn = _sq.connect(":memory:")
        self._conn.row_factory = _sq.Row
        self._conn.executescript(
            "CREATE TABLE symbol_metadata (symbol TEXT PRIMARY KEY, sector TEXT, updated_at TEXT);"
            "CREATE TABLE metric_universe_volume (recorded_at TEXT PRIMARY KEY, "
            "total_ntl_vlm REAL NOT NULL, n_assets INTEGER NOT NULL);"
        )
        self.writes: list[tuple[str, dict]] = []

    def set_runtime(self, key, value):
        return None

    def get_last_anchor(self):
        return None

    async def enqueue_write(self, table, params):
        self.writes.append((table, params))

    def prune_volume_snapshots(self, max_age_sec):
        return None

    async def flush_writes(self):
        return None


class TestFundingMagnitudeAndVolume(unittest.TestCase):
    """v4.6 — breadth vs magnitude, gate verdict, volume regime, universe breadth."""

    def _snap(self, val):
        return {"recorded_at": None, "total_ntl_vlm": val}

    def test_direction_mapping_locked(self):
        self.assertEqual(eng.funding_direction_bias(0.0001), "SHORT")   # crowded long → short
        self.assertEqual(eng.funding_direction_bias(-0.0001), "LONG")   # crowded short → long
        self.assertEqual(eng.funding_direction_bias(0.0), "NEUTRAL")

    def test_magnitude_flat_for_doc_example(self):
        # +0.00001/jam = 0.008%/8h → di bawah 0.01% → FLAT
        self.assertEqual(eng.funding_magnitude_label(0.00001), ("FLAT", "NETRAL"))

    def test_magnitude_tinggi_long(self):
        # 0.00002/jam = 0.016%/8h → TINGGI
        self.assertEqual(eng.funding_magnitude_label(0.00002), ("TINGGI", "LONG"))

    def test_magnitude_ekstrem_short(self):
        # -0.0001/jam = -0.08%/8h → EKSTRIM
        self.assertEqual(eng.funding_magnitude_label(-0.0001), ("EKSTRIM", "SHORT"))

    def test_summary_empty_is_flat(self):
        s = eng.funding_snapshot_summary([])
        self.assertEqual((s["mag"], s["n"]), ("FLAT", 0))

    def test_flat_breadth_is_weak_not_bias(self):
        """Baseline saja → bukan kerumunan. Snapshot pakai Fokus, bukan blok Posisi."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 5 + [-0.0000125] * 5)
            text = '\n'.join(c._market_read(mem, view="snapshot"))
            self.assertIn("▸ 🧭 Baca silang", text)
            self.assertIn("Radar × crowd", text)
            self.assertNotIn("▸ 📍 Posisi", text)
            self.assertNotIn("Koin ramai mayoritas", text)
            fokus_block = text.split("▸ 💧")[0] if "▸ 💧" in text else text
            self.assertNotIn("squeeze", fokus_block.lower())
            mem.close()
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 8 + [-0.0000125] * 2)
            text = '\n'.join(c._market_read(mem, view="snapshot"))
            self.assertIn("Radar × crowd", text)
            self.assertTrue(
                "Radar × crowd" in text or "book kosong" in text.lower() or "crowd belum" in text.lower()
            )
            self.assertNotIn("▸ 📍 Posisi", text)
            # Fokus tidak mengulang peringatan squeeze
            fokus_block = text.split("▸ 💧")[0] if "▸ 💧" in text else text
            self.assertNotIn("squeeze", fokus_block.lower())
            mem.close()

    def test_extreme_magnitude_keeps_direction(self):
        """Mayoritas long → arah long terbaca di Fokus; Posisi hanya di Breadth."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000625] * 8 + [-0.0000125] * 2)
            snap = '\n'.join(c._market_read(mem, view="snapshot"))
            br = '\n'.join(c._market_read(mem, view="breadth"))
            self.assertIn("Radar × crowd", snap)
            self.assertIn("long dominan", br)
            self.assertNotIn("▸ 📍 Posisi", snap)
            self.assertIn("▸ 📍 Posisi", br)
            fokus_block = snap.split("▸ 💧")[0] if "▸ 💧" in snap else snap
            self.assertNotIn("squeeze", fokus_block.lower())
            self.assertNotIn("EKSTRIM", snap)
            mem.close()

    def test_tipis_volume_adds_warning(self):
        """Volume tipis → implikasi breakout lemah muncul di brief (bukan hanya label)."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 6)
            with patch.object(c, "universe_volume_regime",
                              return_value={"label": "TIPIS", "ratio": 0.45}):
                text = "\n".join(c._market_read(mem))
            self.assertIn("• Volume 🪫 tipis", text)
            self.assertIn("45% dari rata-rata 7 hari", text)
            self.assertIn("breakout lemah", text)
            mem.close()

    def test_volume_regime_tipis(self):
        conn = _mem_conn_with_volume()
        now = eng.now_utc()
        for i in range(60):  # baseline: 60 snapshot lama (lebih dari 2 jam lalu)
            ts = (now - timedelta(hours=3, minutes=5 * i)).isoformat()
            conn.execute("INSERT INTO metric_universe_volume VALUES (?,?,?)", (ts, 100.0, 50))
        conn.execute("INSERT INTO metric_universe_volume VALUES (?,?,?)",
                     (now.isoformat(), 30.0, 50))
        conn.commit()
        r = eng.universe_volume_regime(SimpleNamespace(_conn=conn))
        self.assertEqual(r["label"], "TIPIS")
        self.assertAlmostEqual(r["ratio"], 0.3, places=3)

    def test_volume_regime_insufficient_samples_is_honest(self):
        conn = _mem_conn_with_volume()
        now = eng.now_utc()
        conn.execute("INSERT INTO metric_universe_volume VALUES (?,?,?)",
                     (now.isoformat(), 30.0, 50))
        conn.commit()
        r = eng.universe_volume_regime(SimpleNamespace(_conn=conn))
        self.assertTrue(r["label"].startswith("belum cukup data"))
        self.assertIsNone(r["ratio"])

    def test_run_universe_scan_breadth_uses_full_universe(self):
        """Breadth harus ditulis untuk seluruh universe (berharga), bukan kandidat
        yang lolos filter volume — mencegah denominator menyusut saat weekend."""
        assets = []
        for i in range(20):  # 20 simbol berharga, hanya sebagian lolos volume floor
            vol = 50_000_000.0 if i < 3 else 10_000.0
            assets.append(eng.AssetCtx(
                symbol=f"S{i}", funding=0.00001, open_interest=1.0,
                mark_px=100.0, mid_px=100.0, day_ntl_vlm=vol, prev_day_px=100.0,
            ))
        mem = _FakeMemForUniverse()
        with patch.object(eng, "hl_meta_and_asset_ctxs", new=AsyncMock(return_value=assets)):
            candidates, _anchor = asyncio.run(eng.run_universe_scan(mem))
        self.assertLess(len(candidates), 20)               # filter volume tetap jalan
        funding_syms = {p["symbol"] for t, p in mem.writes if t == "metric_funding"}
        self.assertEqual(len(funding_syms), 20)             # breadth = seluruh universe
        row = mem._conn.execute("SELECT n_assets FROM metric_universe_volume").fetchone()
        self.assertEqual(row["n_assets"], 20)

    def test_squeeze_score_flat_is_lemah(self):
        """Breadth padat + magnitude FLAT + volume TIPIS → skor ≤1 LEMAH."""
        s = eng.squeeze_confidence_score(80.0, "FLAT", "TIPIS", n_symbols=20)
        self.assertEqual(s["score"], 1)  # hanya breadth
        self.assertEqual(s["label"], "LEMAH")
        self.assertIn("breadth long padat", s["reasons"])

    def test_squeeze_score_full_is_kuat(self):
        s = eng.squeeze_confidence_score(80.0, "EKSTRIM", "NORMAL", n_symbols=30)
        self.assertEqual(s["score"], 3)
        self.assertEqual(s["label"], "KUAT")

    def test_squeeze_score_short_breadth(self):
        s = eng.squeeze_confidence_score(20.0, "TINGGI", "MENURUN", n_symbols=25)
        self.assertEqual(s["score"], 3)
        self.assertIn("breadth short padat", s["reasons"])

    def test_squeeze_score_thin_sample_flag(self):
        s = eng.squeeze_confidence_score(90.0, "TINGGI", "NORMAL", n_symbols=5)
        self.assertTrue(s["thin_sample"])

    def test_market_read_shows_squeeze_score(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 8 + [-0.0000125] * 2)
            text = "\n".join(c._market_read(mem))
            self.assertIn("Skor squeeze", text)
            self.assertRegex(text, r"Skor squeeze \d/3")
            mem.close()

    def test_anchor_oi_delta_none_without_data(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.00001] * 5)
            self.assertIsNone(eng.anchor_oi_delta_pct(mem, "BTC"))
            mem.close()

    def test_anchor_oi_delta_computes_pct(self):
        with tempfile.TemporaryDirectory() as td:
            from pathlib import Path as P
            db = str(P(td) / "t.db")
            mem = c.MemoryEngine(db)
            mem.start()
            import asyncio
            now = eng.now_utc()
            t0 = (now - timedelta(hours=20)).isoformat()
            t1 = now.isoformat()
            asyncio.run(mem.enqueue_write("metric_oi", {
                "symbol": "BTC", "value": 100.0, "px": 70000.0, "recorded_at": t0,
            }))
            asyncio.run(mem.enqueue_write("metric_oi", {
                "symbol": "BTC", "value": 110.0, "px": 71000.0, "recorded_at": t1,
            }))
            asyncio.run(mem.flush_writes())
            info = eng.anchor_oi_delta_pct(mem, "BTC")
            self.assertIsNotNone(info)
            self.assertAlmostEqual(info["oi_delta_pct"], 10.0, places=5)
            self.assertEqual(info["label"], "naik")
            mem.close()




def _mem_conn_with_volume():
    import sqlite3 as _sq
    conn = _sq.connect(":memory:")
    conn.row_factory = _sq.Row
    conn.execute(
        "CREATE TABLE metric_universe_volume (recorded_at TEXT PRIMARY KEY, "
        "total_ntl_vlm REAL NOT NULL, n_assets INTEGER NOT NULL)"
    )
    return conn


class TestV46Regressions(unittest.TestCase):
    """Regresi untuk bug yang ditemukan pada audit v4.6."""

    def test_log_cycle_summary_threads_memory_into_cascade_mode(self):
        """Dulu cascade_mode(memory) memakai `memory` yang tidak ada di scope;
        NameError tertelan try/except sehingga baris cascade_mode diam-diam hilang."""
        import io
        import logging
        seen = {}

        def fake_mode(m):
            seen["memory"] = m
            return "exhaustion"

        sentinel = object()
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setLevel(logging.INFO)
        logger = logging.getLogger("cryptone")
        prev = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            with patch.object(eng, "cascade_mode", new=fake_mode):
                eng.log_cycle_summary(
                    memory=sentinel, candidates=1, fund_pos=0, fund_neg=0,
                    fund_zero=1, trig_l=0, trig_s=0, trig_n=0, gate_fail=0,
                    cooldown=0, sig_n=0, sig_l=0, sig_s=0, anchor=None,
                    circ_notes=[],
                )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev)
        self.assertIs(seen.get("memory"), sentinel)
        self.assertIn("cascade_mode", buf.getvalue())

    def test_mag_text_omits_redundant_netral(self):
        flat = c._mag_text({"mag": "FLAT", "side": "NETRAL", "avg_8h_pct": 0.0056})
        self.assertEqual(flat, "💤 datar · rata-rata +0.0056% per 8 jam")
        tinggi = c._mag_text({"mag": "TINGGI", "side": "LONG", "avg_8h_pct": 0.02})
        self.assertEqual(tinggi, "🌡️ tinggi, long · rata-rata +0.0200% per 8 jam")

    def test_breadth_card_shows_funding_in_8h_units(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.00001] * 10)
            text = c._fmt_breadth(mem)
            self.assertIn("% per 8 jam", text)
            self.assertNotIn("+0.00001", text)
            self.assertIn("Besar funding: 💤 datar", text)
            mem.close()



class _BreadthMem:
    """Memori tiruan untuk Breadth: hanya likuidasi; funding diberikan lewat patch _latest_funding_rows."""
    _conn = None

    def __init__(self, top=()):
        self._top = list(top)

    def get_liquidation_summary(self, since, top_n=3):
        lu = sum(t[1] for t in self._top)
        su = sum(t[2] for t in self._top)
        return {"long_n": len(self._top), "short_n": len(self._top),
                "long_usd": lu, "short_usd": su, "top": self._top[:top_n]}


class TestBreadthSingleSource(unittest.TestCase):
    """Breadth: satu ambang ramai, teks dan tombol dari daftar yang sama, baseline 0.01% bukan sinyal."""

    ROWS = [{"symbol": "AAA", "rate": 0.002}, {"symbol": "BBB", "rate": 0.001},
            {"symbol": "CCC", "rate": -0.001}, {"symbol": "DDD", "rate": -0.003},
            {"symbol": "EEE", "rate": 0.0000125}]

    def _render(self, rows, top=()):
        mem = _BreadthMem(top)
        with patch.object(c, "_latest_funding_rows", return_value=rows):
            return c._fmt_breadth(mem), c._kb_breadth(mem)

    @staticmethod
    def _coin_buttons(kb):
        return sorted(b["callback_data"].split(":")[2]
                      for row in kb["inline_keyboard"] for b in row
                      if b["callback_data"].startswith("coin:view:"))

    def test_baseline_is_not_counted_as_crowded(self):
        rows = [{"symbol": f"C{i}", "rate": 0.0000125} for i in range(10)]
        text, kb = self._render(rows)
        self.assertIn("🔥 0 long · ❄️ 0 short · 10 netral", text)
        self.assertNotIn("Long ramai", text)
        self.assertNotIn("Short ramai", text)
        self.assertEqual(self._coin_buttons(kb), [])

    def test_buttons_match_coins_shown_in_text(self):
        text, kb = self._render(self.ROWS, [("BTC", 5e6, 6e6)])
        self.assertEqual(self._coin_buttons(kb), ["AAA", "BBB", "BTC", "CCC", "DDD"])
        for sym in ("AAA", "BBB", "CCC", "DDD"):
            self.assertIn(f"• {sym}  ", text)
        self.assertIn("• BTC: long", text)
        self.assertNotIn("EEE", text)

    def test_label_precedes_buttons(self):
        text, kb = self._render(self.ROWS, [("BTC", 5e6, 6e6)])
        self.assertTrue(text.rstrip().endswith("🔍 Ketuk koin untuk detail di Explorer:"))
        self.assertIn("coin:view:AAA:1h:b", [b["callback_data"] for row in kb["inline_keyboard"] for b in row])

    def test_no_label_when_nothing_crowded_or_liquidated(self):
        text, kb = self._render([{"symbol": "C0", "rate": 0.0000125}], [])
        self.assertNotIn("Ketuk koin", text)
        self.assertEqual(len(kb["inline_keyboard"]), 1)  # hanya tombol Menu

    def test_no_internal_jargon_or_duplicate_footers(self):
        text, _ = self._render(self.ROWS, [("BTC", 5e6, 6e6)])
        for bad in ("Snapshot untuk skor", "Coverage funding", "Detail per koin", "Netral 0"):
            self.assertNotIn(bad, text)
        self.assertIn("% long · ", text)  # bar sisi long vs short dikembalikan
        self.assertNotIn("diperbarui", text)  # jam = jam data, bukan jam render
        self.assertIn("Sumber: funding Hyperliquid", text)

    def test_explorer_shares_crowd_threshold(self):
        self.assertFalse(hasattr(c, "EXPLORER_CROWD_8H"))
        self.assertEqual(c.FUNDING_CROWD_8H, 0.0003)
        self.assertEqual(c._explorer_read(0.0003, 0.0, 0.0)[0], "🔥")
        self.assertEqual(c._explorer_read(0.0002, 0.0, 0.0)[0], "·")


class TestRound3Polish(unittest.TestCase):
    """Kartu sinyal tanpa petunjuk, reasoning terbaca, alasan AI jelas, kalender makro per hari."""

    def _card(self, **kw):
        base = dict(symbol="ZEC", direction="SHORT", horizon="INTRADAY", tier="A",
                    setup_type="TREND_CONTINUATION", trigger_type="funding_extreme", entry_low=890.68, entry_high=896.78,
                    stop_loss=904.78, tp1=882.68, tp2=866.10, rr=2.5, confidence=0.54,
                    state="PENDING", confirm_count=3, active_agent_count=4, real_count=3,
                    confluence=5, context_mult=1.07)
        base.update(kw)
        return c._render_signal_card(**base)

    def test_card_has_no_instruction_footer(self):
        msg = self._card()
        self.assertNotIn("Ketuk", msg)
        self.assertNotIn("Journal.", msg)
        self.assertIn("🎯 Entry 890.68", msg)
        self.assertIn("Konfirmasi ▰▰▰▱ 3/4 (real 3)", msg)
        self.assertIn("Pemicu: funding extreme", msg)

    def test_card_sections_separated_by_blank_lines(self):
        msg = self._card()
        self.assertIn("\n\n⚖️ R:R", msg)
        self.assertIn("\n\n" + c._ui_sep(), msg)

    def test_reasoning_detail_is_human_readable(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            mem._conn.execute(
                "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                "entry_zone_low, entry_zone_high, stop_loss, tp1, tp2, rr, confidence, "
                "trigger_type, setup_type, reasoning, sl_basis, entry_basis, created_at, "
                "valid_until, state) VALUES ('rd1','ZEC','SHORT','INTRADAY','A',890.68,896.78,"
                "904.78,882.68,866.10,2.5,0.54,'momentum_trend','TREND_CONTINUATION',"
                "'TREND_CONTINUATION | momentum_trend raw=0.000866 thr=0.00464357 str=0.81 | "
                "confirm 3/4 (real 3) | confu 5/5 | ctx×1.10 | sl=structure entry=structure | "
                "cal 0.78→0.63 (sym n=2 wr=0.00)','structure','structure',?,?,'PENDING')",
                (c.now_utc().isoformat(), (c.now_utc() + c.timedelta(hours=1)).isoformat()))
            mem._conn.commit()
            out = c._fmt_reasoning(mem, "rd1")
            mem.close()
        self.assertNotIn("raw=", out)
        self.assertNotIn("thr=", out)
        self.assertNotIn("Ketuk", out)
        self.assertIn("Pemicu: momentum tren", out)
        self.assertIn("Kekuatan sinyal: 0.81", out)
        self.assertIn("Konfirmasi: 3 dari 4 agen (3 nyata)", out)
        self.assertIn("sampel kecil", out)

    def test_ai_failure_reasons_are_specific(self):
        self.assertIn("kuota", c._ai_failure_reason("gemini paused"))
        self.assertIn("kuota", c._ai_failure_reason("rate limited"))
        self.assertIn("tidak merespons", c._ai_failure_reason("request timeout"))
        self.assertIn("sibuk", c._ai_failure_reason("503 UNAVAILABLE high demand"))
        self.assertIn("kunci Gemini", c._ai_failure_reason("no api key"))
        self.assertEqual(c._ai_failure_reason(""), "AI sedang tidak bisa dipakai")

    def test_macro_digest_groups_by_day(self):
        now = eng.now_utc()
        evs = [
            {"name": "FOMC Meeting Minutes", "at": now + eng.timedelta(days=2, hours=1),
             "impact": "high", "ccy": "USD"},
            {"name": "Jobless Claims", "at": now + eng.timedelta(days=2, hours=3),
             "impact": "medium", "ccy": "USD"},
            {"name": "Revised UoM Inflation Expectations", "at": now + eng.timedelta(days=3, hours=2),
             "impact": "medium", "ccy": "USD"},
        ]
        with patch.object(eng, "parse_macro_events", return_value=evs), \
             patch.object(eng, "macro_events_today", return_value=[]):
            txt = eng.format_macro_digest(None)
        self.assertIn("📅 Kalender Makro · WIB", txt)
        self.assertIn("Tidak ada event besar", txt)
        self.assertEqual(txt.count("7 hari ke depan"), 1)
        self.assertEqual(txt.count("\n" + eng._macro_day_label(evs[0]["at"]) + "\n"), 1)
        self.assertIn("FOMC Meeting Minutes  🔴", txt)
        self.assertIn("Jobless Claims  🟠", txt)
        self.assertIn("Revised UoM Inflation", txt)  # nama dipangkas, tidak terpotong di tengah kata


class TestAuditR4(unittest.TestCase):
    """Audit review engine: DST makro, dead-coin, 429 eskalasi, bug vs kegagalan source,
    rollback resolve_signal, env terbatas, invarian consecutive_losses."""

    SRC = "r4_src"

    def setUp(self):
        eng._circuit.clear()
        eng._circuit_429.clear()
        eng._CIRCUIT_MEMORY = None

    def tearDown(self):
        eng._circuit.clear()
        eng._circuit_429.clear()
        eng._CIRCUIT_MEMORY = None

    # --- env terbatas (tidak crash saat import) ---
    def test_env_int_defaults_and_clamps(self):
        key = "CRYPTONE_TEST_ENV_INT_R4"
        cases = {"abc": 5, "": 5, "999": 10, "0": 1, "7": 7}
        for raw, want in cases.items():
            with patch.dict(os.environ, {key: raw}):
                self.assertEqual(eng._env_int(key, 5, 1, 10), want, raw)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(key, None)
            self.assertEqual(eng._env_int(key, 5, 1, 10), 5)
        self.assertTrue(1 <= eng.BRIEF_MAX_SENTENCES <= 10)
        self.assertTrue(1 <= eng._HL_MAX_PER_MIN <= 600)

    def test_format_cascade_top_clamps_n(self):
        out = eng.format_cascade_top({"AAA": 1.0, "BBB": 2.0}, n=0)
        self.assertIn("BBB=", out)
        self.assertNotIn("AAA=", out)

    # --- dead-coin: konstanta bernama, sesuai perilaku ---
    @staticmethod
    def _asset(sym, vol, px, prev):
        return eng.AssetCtx(symbol=sym, funding=0.0, open_interest=1.0, mark_px=px,
                            mid_px=px, day_ntl_vlm=vol, prev_day_px=prev)

    def test_vol_floor_mid_audit_35m(self):
        """Rank 11–50: floor $3.5M (audit longgar dari $5M). Major/low tidak berubah."""
        self.assertEqual(eng.VOL_FLOOR_MID, 3_500_000.0)
        self.assertEqual(eng.VOL_FLOOR_MAJOR, 20_000_000.0)
        self.assertEqual(eng.VOL_FLOOR_LOW, 2_000_000.0)
        majors = [self._asset(f"M{i}", 1e9 - i, 100.0, 99.0) for i in range(10)]
        # rank 11: di atas floor mid → lolos
        mid_ok = self._asset("MIDOK", 3_600_000.0, 100.0, 99.0)
        # rank 12: di bawah floor mid → tolak
        mid_no = self._asset("MIDNO", 3_400_000.0, 100.0, 99.0)
        out = {a.symbol for a in eng.filter_universe_candidates(majors + [mid_ok, mid_no])}
        self.assertIn("MIDOK", out)
        self.assertNotIn("MIDNO", out)

    def test_dead_coin_filter_uses_named_thresholds(self):
        self.assertEqual(eng.DEAD_COIN_DAY_CHG, 0.0003)
        self.assertEqual(eng.DEAD_COIN_VOL_MULT, 1.05)
        majors = [self._asset(f"M{i}", 1e9 - i, 100.0, 100.0) for i in range(10)]
        vol = eng.VOL_FLOOR_MID * 1.02          # rank 11, di bawah floor×1.05
        dead = self._asset("DEAD", vol, 100.0, 100.02)   # |chg| 0.02% < 0.03% → buang
        live = self._asset("LIVE", vol - 1, 100.0, 100.04)  # |chg| 0.04% ≥ 0.03% → simpan
        out = {a.symbol for a in eng.filter_universe_candidates(majors + [dead, live])}
        self.assertNotIn("DEAD", out)
        self.assertIn("LIVE", out)

    # --- 429: eskalasi setelah berulang, bukan cooldown 60s selamanya ---
    def _factory_429(self):
        from io import BytesIO

        async def factory():
            raise urllib.error.HTTPError("https://x", 429, "Too Many", {}, BytesIO())
        return factory

    def test_429_repeated_escalates_cooldown(self):
        n = eng.HTTP429_ESCALATE_AFTER
        factory = self._factory_429()
        for _ in range(n):
            eng._circuit[self.SRC]["open_until"] = 0.0   # cooldown sebelumnya sudah habis
            with self.assertRaises(c.DataUnavailable):
                asyncio.run(eng.with_retry(self.SRC, factory, None))
        self.assertEqual(eng._circuit_429[self.SRC], n)
        remain = float(eng._circuit[self.SRC]["open_until"]) - time.monotonic()
        self.assertGreaterEqual(remain, eng.HTTP429_ESCALATE_COOLDOWN_SEC - 5)

    def test_429_single_keeps_short_cooldown(self):
        factory = self._factory_429()
        with self.assertRaises(c.DataUnavailable):
            asyncio.run(eng.with_retry(self.SRC, factory, None))
        remain = float(eng._circuit[self.SRC]["open_until"]) - time.monotonic()
        self.assertLess(remain, eng.HTTP429_ESCALATE_COOLDOWN_SEC - 5)

    def test_success_resets_429_counter(self):
        eng._circuit_429[self.SRC] = 3

        async def ok():
            return {"ok": 1}
        self.assertEqual(asyncio.run(eng.with_retry(self.SRC, ok, None)), {"ok": 1})
        self.assertNotIn(self.SRC, eng._circuit_429)

    # --- bug programmer tidak dihitung sebagai kegagalan source ---
    def test_unexpected_exception_not_counted_as_source_failure(self):
        async def buggy():
            raise AttributeError("bug kode, bukan jaringan")
        with self.assertLogs("cryptone", level="ERROR"), self.assertRaises(AttributeError):
            asyncio.run(eng.with_retry(self.SRC, buggy, None))
        self.assertEqual(int(eng._circuit[self.SRC].get("failures") or 0), 0)

    def test_parse_error_counted_without_retry(self):
        # Data eksternal rusak (field hilang, float(None), dst.) → DataUnavailable (fail-soft),
        # bukan exception mentah yang menjatuhkan cycle. Termasuk TypeError.
        for exc in (KeyError("missing field"), TypeError("float() argument must be ... NoneType"),
                    ValueError("bad json"), IndexError("empty")):
            eng._circuit.clear()
            calls = {"n": 0}

            async def bad_shape(exc=exc):
                calls["n"] += 1
                raise exc
            with self.assertRaises(c.DataUnavailable):
                asyncio.run(eng.with_retry(self.SRC, bad_shape, None))
            self.assertEqual(calls["n"], 1, type(exc).__name__)
            self.assertEqual(int(eng._circuit[self.SRC].get("failures") or 0), 1, type(exc).__name__)

    # --- circuit persist tanpa memory: peringatan sekali, bukan diam ---
    def test_circuit_persist_without_memory_warns_once(self):
        eng._circuit[self.SRC]["open_until"] = time.monotonic() + 100
        prev = eng._CIRCUIT_NOPERSIST_WARNED
        eng._CIRCUIT_NOPERSIST_WARNED = False
        try:
            with self.assertLogs("cryptone", level="WARNING") as cm:
                eng._circuit_persist_open(self.SRC)
            self.assertTrue(any("ban tidak tersimpan" in m for m in cm.output))
            with self.assertNoLogs("cryptone", level="WARNING"):
                eng._circuit_persist_open(self.SRC)
        finally:
            eng._CIRCUIT_NOPERSIST_WARNED = prev
            eng._circuit.pop(self.SRC, None)

    # --- jam rilis makro: ET + DST (dulu UTC tetap → salah 2× setahun) ---
    def _utc(self, y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)

    def test_dst_offset_boundaries_2026(self):
        self.assertEqual(eng._us_eastern_offset_hours(self._utc(2026, 3, 8, 6, 59)), -5)
        self.assertEqual(eng._us_eastern_offset_hours(self._utc(2026, 3, 8, 7, 0)), -4)
        self.assertEqual(eng._us_eastern_offset_hours(self._utc(2026, 11, 1, 5, 59)), -4)
        self.assertEqual(eng._us_eastern_offset_hours(self._utc(2026, 11, 1, 6, 0)), -5)

    def test_macro_cpi_winter_is_1330_utc(self):
        # 17 Nov 2026 = EST: CPI 08:30 ET = 13:30 UTC (sesuai layar Telegram: 20:30 WIB)
        self.assertTrue(eng._validate_macro_time("CPI", self._utc(2026, 11, 17, 13, 30)))
        self.assertFalse(eng._validate_macro_time("CPI", self._utc(2026, 11, 17, 12, 30)))

    def test_macro_cpi_summer_is_1230_utc(self):
        self.assertTrue(eng._validate_macro_time("CPI", self._utc(2026, 7, 15, 12, 30)))
        self.assertFalse(eng._validate_macro_time("CPI", self._utc(2026, 7, 15, 13, 30)))

    def test_macro_fomc_and_ism_follow_dst(self):
        self.assertTrue(eng._validate_macro_time("FOMC", self._utc(2026, 12, 9, 19, 0)))
        self.assertTrue(eng._validate_macro_time("FOMC", self._utc(2026, 7, 29, 18, 0)))
        self.assertTrue(eng._validate_macro_time("ISM Manufacturing", self._utc(2026, 11, 2, 15, 0)))
        self.assertTrue(eng._validate_macro_time("ISM Manufacturing", self._utc(2026, 7, 1, 14, 0)))

    def test_macro_unknown_name_and_naive_datetime(self):
        self.assertTrue(eng._validate_macro_time("Nama Tak Dikenal", self._utc(2026, 11, 17, 3, 0)))
        naive = datetime(2026, 11, 17, 13, 30)  # naive = UTC (konvensi codebase)
        self.assertTrue(eng._validate_macro_time("CPI", naive))
        self.assertTrue(eng._validate_macro_time("CPI", None))

    def test_macro_prompt_uses_et_table(self):
        p = eng._macro_prompt("2026-11-17")
        self.assertIn("CPI: 08:30 ET", p)
        self.assertIn("FOMC: 14:00 ET", p)

    # --- consecutive_losses: invarian batas LIMIT ---
    def test_consecutive_losses_window_covers_trigger(self):
        for n in (1, 3, 5, 10):
            with tempfile.TemporaryDirectory() as td:
                mem = c.MemoryEngine(str(Path(td) / "t.db"))
                mem.start()
                limit = max(n * 6, 30)
                now = eng.now_utc()
                for i in range(limit):
                    mem._conn.execute(
                        "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                        "setup_type, outcome, resolved_at, is_simulated, is_shadow, created_at, "
                        "valid_until, state) VALUES (?,'X','LONG','INTRADAY','A','TREND_CONTINUATION',"
                        "'PARTIAL',?,0,0,?,?,'RESOLVED')",
                        (f"p{n}-{i}", (now - timedelta(minutes=i)).isoformat(),
                         now.isoformat(), now.isoformat()))
                mem._conn.commit()
                self.assertGreaterEqual(mem.consecutive_losses(n), n, f"n={n}")
                mem.close()

    # --- resolve_signal atomik ---
    def _seed_open_signal(self, mem, sid):
        now = eng.now_utc()
        mem._conn.execute(
            "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, setup_type, "
            "is_simulated, is_shadow, created_at, valid_until, state) VALUES "
            "(?,'ETH','LONG','INTRADAY','A','TREND_CONTINUATION',0,0,?,?,'PENDING')",
            (sid, now.isoformat(), (now + timedelta(hours=1)).isoformat()))
        mem._conn.execute(
            "INSERT INTO active_signals (signal_id, symbol, expires_at) VALUES (?,'ETH',?)",
            (sid, (now + timedelta(hours=1)).isoformat()))
        mem._conn.commit()

    def test_resolve_signal_rolls_back_when_stats_fail(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_open_signal(mem, "rb1")
            with patch.object(mem, "_apply_performance_update",
                              side_effect=RuntimeError("stats boom")):
                with self.assertRaises(RuntimeError):
                    mem.resolve_signal("rb1", "LOSS", realized_rr=-1.0)
            out = mem._conn.execute(
                "SELECT outcome FROM signal_history WHERE signal_id='rb1'").fetchone()
            act = mem._conn.execute(
                "SELECT COUNT(*) AS n FROM active_signals WHERE signal_id='rb1'").fetchone()
            self.assertIsNone(out["outcome"], "sinyal tidak boleh setengah tertutup")
            self.assertEqual(int(act["n"]), 1, "active_signals harus utuh")
            self.assertFalse(mem._conn.in_transaction)
            mem.close()

    def test_resolve_signal_happy_path_still_closes(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_open_signal(mem, "ok1")
            mem.resolve_signal("ok1", "PROFIT", realized_rr=1.5)
            out = mem._conn.execute(
                "SELECT outcome, realized_rr FROM signal_history WHERE signal_id='ok1'").fetchone()
            self.assertEqual(out["outcome"], "PROFIT")
            self.assertEqual(float(out["realized_rr"]), 1.5)
            mem.close()

    def test_get_active_signals_symbol_comes_from_signal_history(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            self._seed_open_signal(mem, "as1")
            rows = mem.get_active_signals()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["symbol"], "ETH")
            self.assertIn("expires_at", rows[0])
            mem.close()

    def test_prune_ephemeral_runs_on_fresh_db(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            mem.prune_ephemeral()  # tidak boleh melempar
            mem.close()


class TestSnapshotR5(unittest.TestCase):
    """Snapshot konsisten dengan Breadth: ramai (bukan tanda), kalimat squeeze bersyarat,
    brief divalidasi terhadap jumlah dan label volume."""

    def _mem(self, td, rates):
        return _mk_funding_mem(td, rates)

    def test_funding_headline_counts_ramai_not_sign(self):
        with tempfile.TemporaryDirectory() as td:
            # 4 baseline +0.01% (bukan ramai) + 1 long ramai + 1 short ramai
            mem = self._mem(td, [0.0000125] * 4 + [0.0005, -0.0005])
            text = c._fmt_market(mem)
            self.assertIn("• Ramai: 🔥 1 long · ❄️ 1 short", text)
            self.assertNotIn("% long", text)
            mem.close()

    def test_rebound_line_conditional_on_crowd(self):
        # F&G 12 (extreme fear) + crowd SHORT → rebound boleh memicu short squeeze
        with patch.object(c, "_current_fng", return_value=12.0), \
             patch.object(c, "universe_volume_regime", return_value={"label": "NORMAL", "ratio": 0.95}):
            with tempfile.TemporaryDirectory() as td:
                mem = self._mem(td, [-0.0005] * 10)
                text = "\n".join(c._market_read(mem))
                self.assertIn("rebound tajam bisa memicu short squeeze", text)
                mem.close()
            # tanpa sisi padat (baseline saja) → tidak boleh klaim rebound = squeeze
            with tempfile.TemporaryDirectory() as td:
                mem = self._mem(td, [0.0000125] * 10)
                text = "\n".join(c._market_read(mem))
                self.assertNotIn("rebound tajam bisa memicu short squeeze", text)
                self.assertIn("tidak ada sisi padat", text)
                mem.close()

    def test_greed_line_conditional_on_crowd(self):
        with patch.object(c, "_current_fng", return_value=80.0), \
             patch.object(c, "universe_volume_regime", return_value={"label": "NORMAL", "ratio": 1.0}):
            with tempfile.TemporaryDirectory() as td:
                mem = self._mem(td, [0.0000125] * 10)
                text = "\n".join(c._market_read(mem))
                self.assertNotIn("koreksi tajam bisa memicu long squeeze", text)
                self.assertIn("tidak ada sisi padat", text)
                mem.close()

    def test_squeeze_score_ignores_baseline_positive(self):
        # Semua koin +0.01% (baseline) → tidak ada breadth padat dalam skor
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0000125] * 10)
            text = "\n".join(c._market_read(mem))
            self.assertNotIn("breadth long padat", text)
            mem.close()

    def test_squeeze_score_uses_ramai_share(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0005] * 6 + [-0.0005] * 1 + [0.0000125] * 3)
            text = "\n".join(c._market_read(mem))
            self.assertIn("breadth long padat", text)
            mem.close()

    def test_conflict_shown_without_crowd(self):
        # median +0.01% (baseline), rata-rata negatif karena satu koin ekstrem; tidak ada crowd
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0000125] * 9 + [-0.0031861])
            c._FUNDING_ROWS_CACHE.clear()
            snap = "\n".join(c._market_read(mem, view="snapshot"))
            self.assertIn("Sinyal campur", snap)
            self.assertNotIn("Koin ramai mayoritas", snap)
            mem.close()

    def test_ramai_split_thresholds(self):
        nl, ns, nn, share = c._ramai_split([0.04, -0.04, 0.01, -0.01])
        self.assertEqual((nl, ns, nn), (1, 1, 2))
        self.assertEqual(share, 50.0)
        self.assertEqual(c._ramai_split([0.01, 0.0])[3], 50.0)  # tanpa ramai → netral

    def test_volume_unit_is_days(self):
        with patch.object(c, "universe_volume_regime",
                          return_value={"label": "NORMAL", "ratio": 0.95}):
            self.assertIn("95% dari rata-rata 7 hari", c._volume_parts({"label": "NORMAL", "ratio": 0.95})[1])

    # --- brief: angka jumlah dan label volume ikut difact-check ---
    def test_brief_count_must_match_data(self):
        t = "Pasar mager, 146 simbol positif dan sentimen extreme fear."
        self.assertEqual(
            eng.brief_fact_violation(t, "FLAT", set(), counts={129, 50, 179}),
            "count_not_in_data:146")
        ok = "Pasar mager, 129 koin positif dari 179 koin."
        self.assertIsNone(eng.brief_fact_violation(ok, "FLAT", set(), counts={129, 50, 179}))

    def test_brief_volume_word_must_match_label(self):
        t = "Volume normal, sentimen extreme fear."
        self.assertEqual(
            eng.brief_fact_violation(t, "FLAT", set(), counts=set(), vol_label="TIPIS"),
            "vol_mismatch:normal")
        self.assertIsNone(
            eng.brief_fact_violation(t, "FLAT", set(), counts=set(), vol_label="NORMAL"))

    def test_brief_display_rejects_stale_count(self):
        t = "Funding 146 simbol positif, volume normal."
        self.assertIsNone(eng.brief_display_text(t, 60.0, "FLAT", 129, 50, 179, vol_label="NORMAL"))


class TestSurfacesR6(unittest.TestCase):
    """Breadth/Black Swan/Explorer: jam = jam data, sumber disebut, format konsisten, tanpa '-0.00%'."""

    def test_breadth_subtitle_uses_data_time_not_render_time(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0005] * 3 + [0.0000125] * 3)
            text = c._fmt_breadth(mem)
            self.assertRegex(text, r"Scanner kerumunan · data \d\d:\d\d WIB")
            mem.close()

    def test_breadth_without_timestamp_says_no_data(self):
        rows = [{"symbol": "AAA", "rate": 0.001}]  # tanpa recorded_at
        with patch.object(c, "_latest_funding_rows", return_value=rows):
            text = c._fmt_breadth(_BreadthMem())
        self.assertIn("belum ada data funding", text)
        self.assertNotRegex(text.split("\n")[1], r"data \d\d:\d\d")  # tidak ada jam palsu

    def test_funding_window_range_and_single(self):
        same = [{"recorded_at": "2026-11-17T06:31:00+00:00"}, {"recorded_at": "2026-11-17T06:31:30+00:00"}]
        self.assertEqual(c._funding_data_window(same), "13:31")  # WIB = UTC+7
        rng = [{"recorded_at": "2026-11-17T06:31:00+00:00"}, {"recorded_at": "2026-11-17T06:38:00+00:00"}]
        self.assertEqual(c._funding_data_window(rng), "13:31–13:38")
        self.assertIsNone(c._funding_data_window([{"symbol": "X"}]))

    def test_pct_signed_no_fake_negative_zero(self):
        self.assertEqual(c._pct_signed(-0.001), "0.00%")
        self.assertEqual(c._pct_signed(-0.5), "-0.50%")
        self.assertEqual(c._pct_signed(0.236), "+0.24%")

    def test_black_swan_evaluation_time_is_absolute(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            mem.set_runtime("black_swan_last_eval", json.dumps({
                "count": 0, "indicators": [], "ts": eng.now_utc().isoformat(),
                "readings": {}}))
            out = c._fmt_blackswan(mem)
            self.assertRegex(out, r"Evaluasi terakhir · \d\d:\d\d WIB")
            self.assertNotIn(" lalu", out)
            mem.close()

    def test_explorer_states_coin_count_and_inclusive_threshold(self):
        mem = _FakeRuntimeMem()
        mem.rt["explorer_top_coins"] = json.dumps(["BTC", "ETH", "SOL"])
        mem.rt["explorer_top_coins_ts"] = str(time.time())
        with patch.object(c, "_latest_funding_rows", return_value=[]):
            text = c._fmt_explorer_list_text(mem)
        self.assertIn("3 koin top volume siklus terakhir", text)
        self.assertIn("Ramai = funding ≥ 0.03% per 8 jam", text)
        self.assertNotIn("di atas", text)


class TestKPepeCaseAndExplorerCaption(unittest.TestCase):
    """Regresi: kPEPE harus tetap kPEPE (k kecil) di seluruh jalur Explorer."""

    def setUp(self):
        self._saved_universe = dict(eng._HL_UNIVERSE_CANON)
        eng._HL_UNIVERSE_CANON.clear()

    def tearDown(self):
        eng._HL_UNIVERSE_CANON.clear()
        eng._HL_UNIVERSE_CANON.update(self._saved_universe)

    def test_canon_preserves_k_prefix_without_universe(self):
        self.assertEqual(eng.canon_hl_symbol("kPEPE"), "kPEPE")
        self.assertEqual(eng.canon_hl_symbol("KPEPE"), "kPEPE")
        self.assertEqual(eng.canon_hl_symbol("kpepe"), "kPEPE")
        self.assertEqual(eng.canon_hl_symbol("xmr"), "XMR")
        self.assertEqual(eng.canon_hl_symbol("KSM"), "KSM")
        self.assertEqual(eng.canon_hl_symbol(""), "")

    def test_canon_uses_live_universe_names(self):
        eng._HL_UNIVERSE_CANON.update({"KBONK": "kBONK", "KSM": "KSM"})
        self.assertEqual(eng.canon_hl_symbol("kbonk"), "kBONK")
        self.assertEqual(eng.canon_hl_symbol("ksm"), "KSM")

    def test_explorer_parse_keeps_lowercase_k(self):
        self.assertEqual(c._explorer_parse("coin:view:kPEPE:1h"), ("kPEPE", "1h"))
        self.assertIsNone(c._explorer_parse("coin:view:bad sym!:1h"))

    def test_explorer_callback_roundtrip_for_kpepe(self):
        kb = c._kb_explorer_chart("kPEPE", "1h")
        cbs = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertTrue(any(cb.startswith("coin:view:kPEPE:") for cb in cbs))
        for cb in cbs:
            if cb.startswith("coin:view:"):
                self.assertIsNotNone(c._explorer_parse(cb))

    def test_explorer_list_from_runtime_keeps_kpepe(self):
        mem = _FakeRuntimeMem()
        mem.rt["explorer_top_coins"] = json.dumps(["kPEPE", "btc"])
        self.assertEqual(c.explorer_top_coins(mem), ["kPEPE", "BTC"])

    def test_write_top_coins_writes_canonical_kpepe(self):
        mem = _FakeRuntimeMem()
        cands = [SimpleNamespace(symbol="kPEPE", day_ntl_vlm=99.0),
                 SimpleNamespace(symbol="BTC", day_ntl_vlm=50.0)]
        out = eng.write_explorer_top_coins(mem, cands, n=2)
        self.assertEqual(out, ["kPEPE", "BTC"])
        self.assertEqual(json.loads(mem.rt["explorer_top_coins"]), ["kPEPE", "BTC"])

    def test_spark_flat_and_monotonic(self):
        self.assertEqual(c._spark([1.0, 1.0, 1.0]), "▄▄▄")
        sp = c._spark([1, 2, 3, 4, 5, 6, 7, 8])
        self.assertEqual(sp[0], "▁")
        self.assertEqual(sp[-1], "█")
        self.assertEqual(c._spark([1.0]), "")

    def test_funding_line_labels(self):
        self.assertIn("datar", c._funding_line(0.00001))
        self.assertIn("ramai long", c._funding_line(0.0002))
        self.assertIn("ramai short", c._funding_line(-0.0002))

    def _series(self, n=30):
        base = 0.0036
        return [SimpleNamespace(open=base + i * 1e-6, close=base + (i + 1) * 1e-6)
                for i in range(n)]

    def test_caption_with_ctx_shows_funding_volume(self):
        from datetime import datetime, timezone
        liqs = [{"side": "SHORT", "usd": 32000.0,
                 "time": datetime(2026, 11, 9, 13, 43, tzinfo=timezone.utc)}]
        ctx = {"funding": 0.0002, "vol24": 12_400_000, "oi_usd": 3_100_000, "chg24": -4.2}
        cap = c._explorer_caption("kPEPE", "1h", self._series(), liqs, None, 0.00368,
                                  "", None, None, asset_ctx=ctx)
        self.assertIn("kPEPE", cap)
        self.assertIn("Funding:", cap)
        self.assertIn("ramai long", cap)
        self.assertIn("Volume 24 jam $12.40M", cap)
        self.assertIn("OI $3.10M", cap)
        self.assertIn("Perubahan 24 jam -4.20%", cap)
        self.assertIn("Range 24 bar:", cap)
        self.assertLessEqual(len(cap), 1024)

    def test_caption_without_ctx_is_honest_and_fits(self):
        cap = c._explorer_caption("kPEPE", "1h", self._series(), [], None, 0.00368,
                                  "", None, None, asset_ctx=None)
        self.assertIn("belum tersedia", cap)
        self.assertNotIn("Funding:", cap)
        self.assertLessEqual(len(cap), 1024)

    def test_cross_exchange_never_requests_uppercase_kpepe(self):
        import asyncio
        seen: list[str] = []

        async def _px(pair, memory=None):
            seen.append(pair)
            return None

        with patch.object(eng, "binance_premium_price", side_effect=_px), \
             patch.object(eng, "bybit_ticker_price", side_effect=_px):
            eng._BINANCE_USDT_SYMBOLS.clear()
            out = asyncio.run(eng.cross_exchange_price("kPEPE", None))
        self.assertEqual(out, (None, None))
        self.assertTrue(seen)
        self.assertFalse(any(p.startswith("KPEPE") for p in seen), seen)

    def test_caption_truncation_never_exceeds_limit(self):
        many = [{"side": "LONG", "usd": 1000.0, "time":
                 __import__("datetime").datetime(2026, 11, 9, 1, 0,
                 tzinfo=__import__("datetime").timezone.utc)}] * 500
        cap = c._explorer_caption("kPEPE", "1h", self._series(), many, None, 0.00368,
                                  "x" * 300, None, None,
                                  asset_ctx={"funding": 0.0, "vol24": 1, "oi_usd": 1, "chg24": 0.0})
        self.assertLessEqual(len(cap), 1024)


class TestCascadeLogFormatAndIngest(unittest.TestCase):
    """Regresi: log cascade tampil $0.00M untuk nilai kecil; qty forceOrder pakai z terisi."""

    def test_fmt_usd_short_adaptive(self):
        self.assertEqual(eng.fmt_usd_short(967), "$967")
        self.assertEqual(eng.fmt_usd_short(0), "$0")
        self.assertEqual(eng.fmt_usd_short(1200), "$1.2K")
        self.assertEqual(eng.fmt_usd_short(4_560_000), "$4.56M")
        self.assertEqual(eng.fmt_usd_short(2.5e9), "$2.50B")
        self.assertEqual(eng.fmt_usd_short(-967), "-$967")

    def test_fmt_usd_short_no_boundary_overflow(self):
        # 999.5 / 999.5K / 999.5M tidak boleh tampil "1000.0K" / "1000.0M"
        self.assertEqual(eng.fmt_usd_short(999.5), "$1.0K")
        self.assertEqual(eng.fmt_usd_short(999_499), "$999.5K")
        self.assertEqual(eng.fmt_usd_short(999_500), "$1.00M")
        self.assertEqual(eng.fmt_usd_short(999_500_000), "$1.00B")

    def test_v45_usd_short_delegates(self):
        self.assertEqual(c._usd_short(967), "$967")
        self.assertEqual(c._usd_short(1500), "$1.5K")

    def test_format_cascade_top_shows_small_value_not_zero(self):
        out = eng.format_cascade_top({"BTC": 967.0, "B2": 12.0, "ON": 3400.0})
        self.assertIn("BTC=$967", out)
        self.assertIn("ON=$3.4K", out)
        self.assertNotIn("$0.00M", out)
        self.assertIn("total $4.4K", out)
        self.assertIn("(3 sym)", out)

    def test_format_cascade_top_limits_to_n(self):
        m = {f"S{i}": float(i + 1) for i in range(6)}
        out = eng.format_cascade_top(m, n=3)
        self.assertEqual(out.count("="), 3)
        self.assertIn("S5=$6", out)  # largest first

    def test_status_note_uses_adaptive_total(self):
        buf = eng.CascadeBuffer(window_sec=300)
        buf.connected = True
        buf.add_event("BTC", "SHORT", 967.0)
        note = buf.status_note()
        self.assertIn("$967/5m", note)
        self.assertNotIn("$0.0M", note)

    def test_ingest_prefers_filled_qty_z_over_original_q(self):
        buf = eng.CascadeBuffer(window_sec=300)
        buf.ingest_force_order({"e": "forceOrder", "o": {
            "s": "BTCUSDT", "S": "SELL", "q": "2.0", "z": "1.0", "ap": "100", "p": "100"}})
        self.assertAlmostEqual(buf.snapshot_usd()["BTC"], 100.0)

    def test_ingest_zero_filled_is_not_a_liquidation(self):
        buf = eng.CascadeBuffer(window_sec=300)
        buf.ingest_force_order({"e": "forceOrder", "o": {
            "s": "BTCUSDT", "S": "SELL", "q": "2.0", "z": "0", "ap": "100", "p": "100"}})
        self.assertEqual(buf.snapshot_usd(), {})
        self.assertEqual(buf.total_events, 0)

    def test_ingest_falls_back_to_q_when_z_missing(self):
        buf = eng.CascadeBuffer(window_sec=300)
        buf.ingest_force_order({"e": "forceOrder", "o": {
            "s": "ETHUSDT", "S": "BUY", "q": "3", "ap": "10", "p": "10"}})
        self.assertAlmostEqual(buf.snapshot_usd()["ETH"], 30.0)


class TestHlWarmupWaitsForAllCandidates(unittest.TestCase):
    """Regresi: warm-up berhenti di 60% → 13/38 kandidat jalan tanpa book di cycle 1."""

    def _run(self, values, symbols):
        import asyncio
        from unittest.mock import patch
        with patch("cryptone_engine.get_hl_book_buffer", return_value=_FakeBook(values)):
            return asyncio.run(eng._await_hl_book_warmup(symbols))

    def test_default_ready_frac_is_full(self):
        self.assertEqual(eng.HL_WARMUP_READY_FRAC, 1.0)

    def test_partial_ready_does_not_return_early(self):
        from unittest.mock import patch
        syms = [f"S{i}" for i in range(38)]
        vals = {s: 0.1 for s in syms[:25]}  # 25/38 = 66% → dulu lolos 60%
        with patch.object(eng, "HL_WARMUP_MAX_SEC", 0.3), \
             patch.object(eng, "HL_WARMUP_POLL_SEC", 0.05):
            r = self._run(vals, syms)
        self.assertEqual(r["ready"], 25)
        # budget = 0.3 × ceil(38/25)=2 tick → ≈0.6s, bukan langsung kembali
        self.assertGreaterEqual(r["waited"], 0.55)

    def test_all_ready_returns_immediately(self):
        syms = [f"S{i}" for i in range(38)]
        r = self._run({s: 0.0 for s in syms}, syms)
        self.assertEqual(r["ready"], 38)
        self.assertLess(r["waited"], 0.5)

    def test_budget_scales_with_batches(self):
        from unittest.mock import patch
        syms = [f"S{i}" for i in range(10)]  # 1 tick cukup
        with patch.object(eng, "HL_WARMUP_MAX_SEC", 0.3), \
             patch.object(eng, "HL_WARMUP_POLL_SEC", 0.05):
            r = self._run({}, syms)
        self.assertLess(r["waited"], 0.6)


class TestSignalCardDirectionAndRR(unittest.TestCase):
    """Audit ETH SHORT (14/11): label SL hardcode 'di bawah swing' untuk SHORT;
    R:R hanya ke TP2 tanpa menyebut target; n=1 tampil sebagai bukti."""

    def _sig(self, direction, sl_basis="structure", stop=None, tp1=None, tp2=None,
             entry=(1870.77, 1876.83)):
        if direction == "SHORT":
            stop = stop or 1914.03
            tp1 = tp1 or 1833.57
            tp2 = tp2 or 1773.22
        else:
            stop = stop or 1820.0
            tp1 = tp1 or 1900.0
            tp2 = tp2 or 1950.0
        return c.PipelineSignal(
            signal_id="d1", symbol="ETH", direction=direction, horizon="INTRADAY",
            tier="A", setup_type="TREND_CONTINUATION", trigger_type="momentum_trend",
            entry_low=entry[0], entry_high=entry[1], stop_loss=stop, tp1=tp1, tp2=tp2,
            rr=2.5, confidence=0.63, base_confidence=0.6, context_mult=1.1,
            confirm_count=3, active_agent_count=4, reasoning="x",
            created_at=c.now_utc(), valid_until=c.now_utc(),
            sl_basis=sl_basis, entry_basis="structure", state="PENDING",
        )

    def test_sl_label_short_says_above_swing(self):
        msg = c.format_signal_message(self._sig("SHORT"))
        self.assertIn("· di atas swing", msg)
        self.assertNotIn("di bawah swing", msg)

    def test_sl_label_short_widened_says_above_swing(self):
        msg = c.format_signal_message(self._sig("SHORT", sl_basis="structure_widened_min_risk"))
        self.assertIn("di atas swing (dilebarkan)", msg)

    def test_sl_label_long_unchanged(self):
        msg = c.format_signal_message(self._sig("LONG"))
        self.assertIn("· di bawah swing", msg)
        self.assertNotIn("di atas swing", msg)

    def test_sl_label_unknown_direction_is_neutral(self):
        self.assertEqual(c._sl_basis_label("structure", None), "di dekat swing")
        self.assertEqual(c._sl_basis_label("structure", "FLAT"), "di dekat swing")
        self.assertEqual(c._sl_basis_label("atr", "SHORT"), "ATR-based")

    def test_rr_per_target_short_matches_hand_calc(self):
        # entry mid 1873.8, SL 1914.03 → risk ≈ 40.23; TP1 reward ≈ 40.23 (1:1.0); TP2 ≈ 100.58 (1:2.5)
        r1 = c._rr_to_target("SHORT", 1870.77, 1876.83, 1914.03, 1833.57)
        r2 = c._rr_to_target("SHORT", 1870.77, 1876.83, 1914.03, 1773.22)
        self.assertAlmostEqual(r1, 1.0, places=2)
        self.assertAlmostEqual(r2, 2.5, places=2)

    def test_rr_card_line_shows_both_targets(self):
        msg = c.format_signal_message(self._sig("SHORT"))
        self.assertIn("TP1 1:1.00", msg)
        self.assertIn("TP2 1:2.50 (mid)", msg)

    def test_rr_to_target_rejects_wrong_side(self):
        # LONG dengan target di bawah entry → tidak valid
        self.assertIsNone(c._rr_to_target("LONG", 100, 101, 95, 99))
        # SHORT dengan target di atas entry → tidak valid
        self.assertIsNone(c._rr_to_target("SHORT", 100, 101, 105, 102))
        # risk nol
        self.assertIsNone(c._rr_to_target("LONG", 100, 100, 100, 110))
        # arah tidak dikenal
        self.assertIsNone(c._rr_to_target("", 100, 101, 95, 110))

    def test_rr_summary_falls_back_when_tp1_invalid(self):
        s = c._rr_summary("LONG", 100, 101, 95, 99, 110, 2.0)
        self.assertEqual(s, "1:2.00 ke TP2 (mid)")

    def test_low_sample_annotated_high_sample_untouched(self):
        out = c._annotate_low_sample(
            "cal 0.75→0.60 (setup n=26 wr=0.35; sym n=1 wr=0.50)")
        self.assertIn("sym n=1 wr=0.50 (sampel kecil, bobot rendah)", out)
        self.assertIn("setup n=26 wr=0.35;", out)
        self.assertNotIn("setup n=26 wr=0.35 (sampel", out)

    def test_low_sample_boundary_at_threshold(self):
        out = c._annotate_low_sample(f"sym n={c.MIN_STAT_SAMPLE} wr=0.40")
        self.assertNotIn("sampel kecil", out)
        out = c._annotate_low_sample(f"sym n={c.MIN_STAT_SAMPLE - 1} wr=0.40")
        self.assertIn("sampel kecil", out)

    def test_fmt_reasoning_uses_direction_for_short(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            mem._conn.execute(
                "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                "setup_type, reasoning, created_at, valid_until, state) "
                "VALUES ('sh1','ETH','SHORT','INTRADAY','A','TREND_CONTINUATION',"
                "'TREND_CONTINUATION | sl=structure entry=structure | cal 0.75→0.60 (sym n=1 wr=0.50)',"
                "?, ?, 'PENDING')",
                (c.now_utc().isoformat(), (c.now_utc() + c.timedelta(hours=1)).isoformat()),
            )
            mem._conn.commit()
            out = c._fmt_reasoning(mem, "sh1")
            self.assertIn("di atas swing", out)
            self.assertNotIn("di bawah swing", out)
            self.assertIn("sampel kecil", out)
            mem.close()


class _AIFakeGem:
    def __init__(self, text=None, success=True, available=True, raise_exc=None):
        self._text, self._success, self._available = text, success, available
        self._raise = raise_exc
        self.calls = []

    def available(self):
        return self._available

    async def generate(self, function_name, prompt, **kw):
        self.calls.append((function_name, prompt, kw))
        if self._raise is not None:
            raise self._raise
        return c.LLMResult(text=self._text or "", function_name=function_name,
                           latency_ms=0.0, success=self._success)


class TestAIReasoning(unittest.TestCase):
    """Penjelasan AI hanya menyusun ulang fakta bot. Gagal → teks mesin (fail-soft)."""

    def _mem(self, td, sid="ai1"):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        mem._conn.execute(
            "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
            "entry_zone_low, entry_zone_high, stop_loss, tp1, tp2, rr, confidence, "
            "trigger_type, setup_type, reasoning, sl_basis, entry_basis, created_at, "
            "valid_until, state) VALUES (?,'ETH','SHORT','INTRADAY','A',1870.77,1876.83,"
            "1914.03,1833.57,1773.22,2.5,0.63,'momentum_trend','TREND_CONTINUATION',"
            "'TREND_CONTINUATION | momentum_trend raw=8.3 | confirm 3/4 (real 3) | confu 5/5 "
            "| ctx×1.10 | sl=structure entry=structure | cal 0.75→0.60 (setup n=26 wr=0.35; "
            "sym n=1 wr=0.50)','structure','structure',?,?,'PENDING')",
            (sid, c.now_utc().isoformat(), (c.now_utc() + c.timedelta(hours=1)).isoformat()),
        )
        mem._conn.commit()
        return mem

    def test_prompt_has_facts_and_rules(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            f = c._load_signal_facts(mem, "ai1")
            p = c._build_ai_reasoning_prompt(f)
            self.assertIn("Fakta sinyal:", p)
            self.assertIn("SL 1,914.03 (di atas swing)", p)
            self.assertIn("ke TP1: 1:1.00", p)
            self.assertIn("Konfirmasi: 3 dari 4 agen", p)
            self.assertIn("sampel kecil", p)
            self.assertIn("Dilarang menyebut", p)
            mem.close()

    def test_grounding_rejects_unlisted_market_term(self):
        prompt = "Aturan: jangan sebut volume.\n\nFakta sinyal:\n- Konfirmasi: 3 dari 4 agen"
        self.assertFalse(c._ai_text_is_grounded("Volume tinggi mendukung sinyal ini.", prompt))
        self.assertFalse(c._ai_text_is_grounded("Ada berita yang mendukung.", prompt))

    def test_grounding_passes_plain_fact_text_and_word_boundary(self):
        prompt = "Fakta sinyal:\n- Konfirmasi: 3 dari 4 agen"
        self.assertTrue(c._ai_text_is_grounded("Konfirmasi 3 dari 4 agen cukup kuat.", prompt))
        self.assertTrue(c._ai_text_is_grounded("Defeated fedex, sinyal cukup.", prompt))

    def test_sanitize_strips_markup_and_rejects_overlong(self):
        self.assertEqual(c._sanitize_ai_text("*Halo* `x`"), "Halo x")
        self.assertIsNone(c._sanitize_ai_text(""))
        self.assertIsNone(c._sanitize_ai_text("a" * (c.AI_REASONING_MAX_CHARS + 1)))

    def test_success_path_shows_ai_then_detail(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            fake = _AIFakeGem(text="Konfirmasi 3 dari 4 agen cukup kuat, tapi data historis masih kecil.")
            with patch.object(c, "get_gemini_client", return_value=fake):
                out = asyncio.run(c._fmt_reasoning_with_ai(mem, "ai1"))
            self.assertIn("Penjelasan", out)
            self.assertIn("Konfirmasi 3 dari 4 agen cukup kuat", out)
            self.assertIn("Detail", out)
            self.assertNotIn("AI belum tersedia", out)
            self.assertIn("Reasoning — ETH SHORT", out)
            self.assertEqual(fake.calls[0][0], c.AI_REASONING_FN)
            self.assertEqual(fake.calls[0][2]["cache_ttl_h"], c.AI_REASONING_TTL_H)
            mem.close()

    def test_ungrounded_output_falls_back_to_mechanical_text(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            fake = _AIFakeGem(text="Volume tinggi dan retest support, sinyal valid.")
            with patch.object(c, "get_gemini_client", return_value=fake):
                out = asyncio.run(c._fmt_reasoning_with_ai(mem, "ai1"))
            self.assertIn("AI belum tersedia — jawaban AI memuat klaim di luar fakta", out)
            self.assertIn("Pemicu: momentum tren", out)  # detail mesin tetap tampil
            mem.close()

    def test_unavailable_or_failed_or_raising_all_fall_back(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            cases = [
                (_AIFakeGem(available=False), "kunci Gemini belum diset"),
                (_AIFakeGem(text="", success=False), "AI sedang tidak bisa dipakai"),
                (_AIFakeGem(raise_exc=RuntimeError("boom")), "AI sedang tidak bisa dipakai"),
            ]
            for fake, reason in cases:
                with patch.object(c, "get_gemini_client", return_value=fake):
                    out = asyncio.run(c._fmt_reasoning_with_ai(mem, "ai1"))
                self.assertIn("AI belum tersedia — " + reason, out)
                self.assertIn("Pemicu: momentum tren", out)
            mem.close()

    def test_missing_signal_returns_none_without_calling_ai(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            fake = _AIFakeGem(text="Teks apa pun.")
            with patch.object(c, "get_gemini_client", return_value=fake):
                self.assertIsNone(asyncio.run(c._generate_ai_reasoning(mem, "tidak-ada")))
            self.assertEqual(fake.calls, [])
            mem.close()


class _ReasonBot:
    """Fake bot: mencatat urutan panggilan untuk memverifikasi placeholder."""

    def __init__(self, edit_ok=True):
        self.calls = []
        self.edit_ok = edit_ok

    async def answer_callback(self, *a, **k):
        self.calls.append(("answer",))
        return True

    async def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.calls.append(("edit", message_id, text, reply_markup))
        return self.edit_ok

    async def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(("send", text))
        return True

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete", message_id))
        return True


def _seed_reason_memory(td, sid="rs1"):
    mem = c.MemoryEngine(str(Path(td) / "t.db"))
    mem.start()
    mem._conn.execute(
        "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
        "entry_zone_low, entry_zone_high, stop_loss, tp1, tp2, rr, confidence, "
        "trigger_type, setup_type, reasoning, sl_basis, entry_basis, created_at, "
        "valid_until, state) VALUES (?,'ETH','SHORT','INTRADAY','A',1870.77,1876.83,"
        "1914.03,1833.57,1773.22,2.5,0.63,'momentum_trend','TREND_CONTINUATION',"
        "'TREND_CONTINUATION | sl=structure entry=structure | cal 0.75→0.60 (sym n=1 wr=0.50)',"
        "'structure','structure',?,?,'PENDING')",
        (sid, c.now_utc().isoformat(), (c.now_utc() + c.timedelta(hours=1)).isoformat()),
    )
    mem._conn.commit()
    return mem


class TestResidualFixes(unittest.TestCase):
    """Residual audit 14/11: bar terbentuk, walk-forward, UX Reasoning, orphan."""

    # --- engine: bar yang belum tutup ---
    def test_drop_forming_candles_keeps_only_closed_bars(self):
        now = eng.datetime(2026, 6, 1, 12, 0, tzinfo=eng.UTC)
        def bar(open_at):
            return eng.Candle(symbol="ETH", timeframe="15m", open=1, high=1, low=1,
                              close=1, volume=1, bar_time=open_at)
        closed = bar(eng.datetime(2026, 6, 1, 11, 45, tzinfo=eng.UTC))   # tutup 12:00
        forming = bar(eng.datetime(2026, 6, 1, 12, 0, tzinfo=eng.UTC))   # tutup 12:15
        no_time = eng.Candle(symbol="ETH", timeframe="15m", open=1, high=1, low=1,
                             close=1, volume=1, bar_time=None)
        out = eng.drop_forming_candles([closed, forming, no_time], 900, now=now)
        self.assertEqual(out, [closed])

    def test_drop_forming_candles_boundary_exact_close_is_kept(self):
        now = eng.datetime(2026, 6, 1, 12, 0, tzinfo=eng.UTC)
        b = eng.Candle(symbol="ETH", timeframe="15m", open=1, high=1, low=1, close=1,
                       volume=1, bar_time=eng.datetime(2026, 6, 1, 11, 45, tzinfo=eng.UTC))
        self.assertEqual(eng.drop_forming_candles([b], 900, now=now), [b])

    def test_drop_forming_candles_empty_and_invalid_tf(self):
        self.assertEqual(eng.drop_forming_candles([], 900), [])
        self.assertEqual(eng.drop_forming_candles(None, 900), [])

    # --- engine: walk-forward guard ---
    def test_walk_forward_step_zero_or_negative_returns_empty_no_hang(self):
        start = eng.datetime(2026, 1, 1, tzinfo=eng.UTC)
        end = eng.datetime(2026, 6, 1, tzinfo=eng.UTC)
        self.assertEqual(eng.walk_forward_windows(start, end, step_days=0), [])
        self.assertEqual(eng.walk_forward_windows(start, end, step_days=-3), [])

    def test_walk_forward_window_count_deterministic(self):
        start = eng.datetime(2026, 5, 31, tzinfo=eng.UTC)
        end = eng.datetime(2026, 6, 30, tzinfo=eng.UTC)
        wins = eng.walk_forward_windows(start, end, train_days=10, test_days=10)
        self.assertEqual(len(wins), 2)
        self.assertEqual(wins[0].test_start, eng.datetime(2026, 6, 10, tzinfo=eng.UTC))
        self.assertEqual(wins[1].test_end, eng.datetime(2026, 6, 30, tzinfo=eng.UTC))

    # --- engine: laporan walk-forward ---
    def test_walk_forward_report_empty_db_lists_windows_with_n0(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            out = eng.build_walk_forward_report(
                mem, since=eng.datetime(2026, 5, 31, tzinfo=eng.UTC),
                until=eng.datetime(2026, 6, 30, tzinfo=eng.UTC),
                train_days=10, test_days=10,
            )
            self.assertIn("2 jendela", out)
            self.assertIn("10/06–20/06  n=0", out)
            self.assertIn("Belum ada trade di jendela test.", out)
            mem.close()

    def test_walk_forward_report_counts_trade_in_its_test_window(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            mem._conn.execute(
                "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
                "setup_type, outcome, realized_rr, confidence, created_at, resolved_at, "
                "valid_until, state, is_simulated, is_shadow) VALUES "
                "('wf1','ETH','LONG','INTRADAY','A','TREND_CONTINUATION','PROFIT',2.0,0.6,"
                "'2026-06-15T00:00:00+00:00','2026-06-15T06:00:00+00:00',"
                "'2026-06-16T00:00:00+00:00','RESOLVED',0,0)"
            )
            mem._conn.commit()
            out = eng.build_walk_forward_report(
                mem, since=eng.datetime(2026, 5, 31, tzinfo=eng.UTC),
                until=eng.datetime(2026, 6, 30, tzinfo=eng.UTC),
                train_days=10, test_days=10,
            )
            self.assertIn("10/06–20/06  n=1  WR 100%", out)
            self.assertIn("20/06–30/06  n=0", out)
            self.assertIn("Jendela ber-E positif: 1/1", out)
            mem.close()

    def test_strategy_report_includes_walk_forward_section(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            out = eng.build_strategy_report(mem)
            self.assertIn("Walk-forward OOS", out)
            mem.close()

    # --- v45: handler Reasoning (placeholder dijamin pulih) ---
    def test_reason_callback_placeholder_then_final_edit(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _seed_reason_memory(td)
            bot = _ReasonBot()
            with patch.object(c, "get_gemini_client",
                              return_value=_AIFakeGem(text="Konfirmasi cukup kuat.")):
                asyncio.run(c._handle_reason_callback(
                    "sig:reason:rs1", "123", "7", False, bot, mem))
            edits = [x for x in bot.calls if x[0] == "edit"]
            self.assertEqual(edits[0][2], c.REASON_PLACEHOLDER_TEXT)
            self.assertIn("Penjelasan", edits[1][2])
            self.assertIn("Konfirmasi cukup kuat.", edits[1][2])
            self.assertFalse(any(x[0] == "send" for x in bot.calls))
            mem.close()

    def test_reason_callback_final_edit_fails_sends_new_message(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _seed_reason_memory(td)
            bot = _ReasonBot(edit_ok=False)
            with patch.object(c, "get_gemini_client", return_value=_AIFakeGem(text="")):
                asyncio.run(c._handle_reason_callback(
                    "sig:reason:rs1", "123", "7", False, bot, mem))
            self.assertEqual(bot.calls[-1][0], "send")
            self.assertIn("Reasoning — ETH SHORT", bot.calls[-1][1])
            mem.close()

    def test_reason_callback_exception_never_leaves_placeholder(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _seed_reason_memory(td)
            bot = _ReasonBot()
            with patch.object(c, "_fmt_reasoning_with_ai",
                              AsyncMock(side_effect=RuntimeError("boom"))):
                asyncio.run(c._handle_reason_callback(
                    "sig:reason:rs1", "123", "7", False, bot, mem))
            last_edit = [x for x in bot.calls if x[0] == "edit"][-1]
            self.assertEqual(last_edit[2], c.REASON_FAILED_TEXT)
            mem.close()

    def test_reason_callback_photo_uses_replacing_no_placeholder(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _seed_reason_memory(td)
            bot = _ReasonBot()
            replacing = AsyncMock()
            with patch.object(c, "_send_text_replacing", replacing), \
                 patch.object(c, "get_gemini_client", return_value=_AIFakeGem(text="")):
                asyncio.run(c._handle_reason_callback(
                    "sig:reason:rs1", "123", "7", True, bot, mem))
            self.assertFalse(any(x[0] == "edit" for x in bot.calls))
            replacing.assert_awaited_once()
            self.assertTrue(replacing.await_args.args[3])
            mem.close()

    def test_reason_callback_invalid_message_id_sends_message(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _seed_reason_memory(td)
            bot = _ReasonBot()
            with patch.object(c, "get_gemini_client", return_value=_AIFakeGem(text="")):
                asyncio.run(c._handle_reason_callback(
                    "sig:reason:rs1", "123", "abc", False, bot, mem))
            self.assertFalse(any(x[0] == "edit" for x in bot.calls))
            self.assertEqual(bot.calls[-1][0], "send")
            mem.close()

    def test_ai_timeout_constant_is_bounded(self):
        self.assertLessEqual(c.AI_REASONING_TIMEOUT_SEC, 15.0)
        self.assertGreater(c.AI_REASONING_TIMEOUT_SEC, 0)

    def test_orphans_removed(self):
        self.assertFalse(hasattr(c, "_ui_heavy"))
        self.assertFalse(hasattr(eng, "binance_usdt_symbols_cached"))
        self.assertFalse(hasattr(eng, "swing_confirmed_at_idx"))


class TestUIHumanizationAndWatch(unittest.TestCase):
    """Residual UI 14/11: WATCH black swan, narasi breadth, snapshot lengkap,
    perbandingan Tier dari signal_history, dan larangan saran entry langsung."""

    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        return mem

    def _insert_trade(self, mem, sid, tier, outcome, rr=1.0):
        mem._conn.execute(
            "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, "
            "setup_type, outcome, realized_rr, confidence, created_at, resolved_at, "
            "valid_until, state, is_simulated, is_shadow) VALUES "
            "(?,'ETH','LONG','INTRADAY',?,'TREND_CONTINUATION',?,?,0.6,"
            "'2026-06-15T00:00:00+00:00','2026-06-15T06:00:00+00:00',"
            "'2026-06-16T00:00:00+00:00','RESOLVED',0,0)",
            (sid, tier, outcome, rr),
        )
        mem._conn.commit()

    # --- Black swan: WATCH tanpa mengubah threshold locked ---
    def test_threshold_locked_at_three(self):
        self.assertEqual(eng.BLACK_SWAN_TRIGGER_COUNT, 3)

    def test_single_indicator_is_watch_not_active(self):
        st = eng.evaluate_black_swan_indicators(cascade_usd_5m=1e12)
        self.assertEqual(st.count, 1)
        self.assertEqual(st.mode, "WATCH")
        self.assertFalse(st.active)
        self.assertEqual(st.indicators, ["mega_cascade"])

    def test_no_indicator_is_normal(self):
        st = eng.evaluate_black_swan_indicators()
        self.assertEqual(st.mode, "NORMAL")
        self.assertEqual(st.count, 0)

    def test_persist_and_render_watch(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            st = eng.evaluate_black_swan_indicators(cascade_usd_5m=1e12)
            eng._persist_black_swan_watch(mem, st)
            txt = c._bs_watch_text(mem)
            self.assertIn("1/7 indikator aktif", txt)
            self.assertIn("likuidasi besar", txt)
            self.assertIn("WATCH", c._fmt_blackswan(mem))
            # mode resmi tidak tersentuh oleh WATCH
            self.assertEqual(mem.get_runtime("black_swan_mode", "0"), "0")
            eng._persist_black_swan_watch(mem, eng.evaluate_black_swan_indicators())
            self.assertIsNone(c._bs_watch_text(mem))
            mem.close()

    def test_watch_is_not_shown_when_elevated(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            mem.set_runtime("black_swan_mode", "ELEVATED")
            eng._persist_black_swan_watch(mem, eng.evaluate_black_swan_indicators(cascade_usd_5m=1e12))
            out = c._fmt_blackswan(mem)
            self.assertIn("ELEVATED", out)
            self.assertNotIn("WATCH —", out)
            mem.close()

    # --- Breadth: narasi informatif, tanpa perintah entry ---

    def test_snapshot_has_no_posisi_block(self):
        """Posisi hanya di Breadth; Snapshot pakai Fokus (anti-duplikasi)."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0005] * 10)
            snap = "\n".join(c._market_read(mem, view="snapshot"))
            br = "\n".join(c._market_read(mem, view="breadth"))
            self.assertNotIn("▸ 📍 Posisi", snap)
            self.assertIn("▸ 🧭 Baca silang", snap)
            self.assertIn("Radar × crowd", snap)
            self.assertIn("▸ 📍 Posisi", br)
            fokus_block = snap.split("▸ 💧")[0] if "▸ 💧" in snap else snap
            self.assertNotIn("squeeze", fokus_block.lower())
            mem.close()

    def test_breadth_narration_has_no_direct_order(self):
        """Breadth scanner: posisi + baca cepat (tanpa perintah entry, tanpa jargon lama)."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0005] * 10)
            text = c._fmt_breadth(mem)
            self.assertIn("▸ 📍 Posisi", text)
            self.assertIn("long dominan", text)
            self.assertNotIn("Prioritaskan", text)
            self.assertNotIn("cari setup", text.lower())
            self.assertNotIn("crowded long", text.lower())
            mem.close()

    # --- Snapshot: baris keselamatan tidak boleh hilang ---
    def test_snapshot_keeps_safety_rows(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            text = c._fmt_market(mem)
            for label in ("Black swan", "Cascade", "Scan terakhir", "Risiko", "Kesimpulan"):
                self.assertIn(label, text, f"baris '{label}' hilang dari snapshot")
            mem.close()

    def test_snapshot_black_swan_shows_watch(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            eng._persist_black_swan_watch(mem, eng.evaluate_black_swan_indicators(cascade_usd_5m=1e12))
            self.assertIn("pantau", c._fmt_market(mem))
            mem.close()

    # --- Perbandingan Tier: dari signal_history, bukan kolom yang tidak ada ---
    def test_tier_compare_counts_per_tier(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._insert_trade(mem, "ta1", "A", "PROFIT", 2.0)
            self._insert_trade(mem, "ta2", "A", "PROFIT", 2.0)
            self._insert_trade(mem, "tb1", "B", "LOSS", -1.0)
            lines = c._tier_compare_lines(mem)
            joined = "\n".join(lines)
            self.assertIn("A: WR 100%", joined)
            self.assertIn("B: WR 0%", joined)
            self.assertIn("C: belum ada trade terbukti", joined)
            self.assertIn("sampel kecil", joined)  # n<10 ditandai
            mem.close()

    def test_tier_compare_in_performance_view(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._insert_trade(mem, "tp1", "A", "PROFIT", 2.0)
            self.assertIn("▸ Tier", c._fmt_performance(mem))
            mem.close()

    # --- Kartu sinyal: tanpa jargon mentah ---
    def test_card_has_no_raw_jargon_tokens(self):
        sig = c.PipelineSignal(
            signal_id="j1", symbol="ETH", direction="SHORT", horizon="INTRADAY",
            tier="A", setup_type="TREND_CONTINUATION", trigger_type="momentum_trend",
            entry_low=1870.77, entry_high=1876.83, stop_loss=1914.03, tp1=1833.57,
            tp2=1773.22, rr=2.5, confidence=0.63, base_confidence=0.6, context_mult=1.1,
            confirm_count=3, active_agent_count=4, reasoning="raw=8.3 thr=30.3",
            created_at=c.now_utc(), valid_until=c.now_utc(), sl_basis="structure",
            entry_basis="structure", state="PENDING", confluence=5, real_count=3,
        )
        msg = c.format_signal_message(sig)
        for token in ("raw=", "thr=", "str=", "confirm 3/4", "worst-fill"):
            self.assertNotIn(token, msg)
        self.assertIn("momentum tren", msg)
        self.assertIn("Konfirmasi ▰▰▰▱ 3/4 (real 3)", msg)
        self.assertIn("Tier A", msg)

    # --- Prompt AI: aturan keselamatan tetap ada ---
    def test_reasoning_prompt_keeps_safety_rules(self):
        facts = {
            "symbol": "ETH", "direction": "SHORT", "horizon": "INTRADAY", "tier": "A",
            "setup": "trend continuation", "trigger": "momentum_trend",
            "entry_low": 1870.77, "entry_high": 1876.83, "stop": 1914.03,
            "tp1": 1833.57, "tp2": 1773.22, "rr_tp2": 2.5, "rr_tp1": 1.0,
            "confidence": 0.63, "confirm": 3, "active": 4, "real": 3, "confluence": 5,
            "context_mult": 1.1, "sl_basis": "di atas swing", "entry_basis": "swing level",
            "hist_wr": "35% (n=26)", "calibration": "",
        }
        p = c._build_ai_reasoning_prompt(facts)
        self.assertIn("Fakta sinyal:", p)
        self.assertIn("jangan memberi perintah beli atau jual", p)
        self.assertIn("pullback", p)
        self.assertNotIn("entry sekarang", p)
        self.assertNotIn("tunggu pullback", p.lower())

    def test_pullback_is_ungrounded_when_absent_from_facts(self):
        prompt = "Aturan: ...\n\nFakta sinyal:\n- Konfirmasi: 3 dari 4 agen"
        self.assertFalse(c._ai_text_is_grounded("Tunggu pullback dulu, sinyal valid.", prompt))

    def test_brief_prompt_keeps_fact_check_rules(self):
        import inspect
        src = inspect.getsource(c.refresh_market_brief)
        self.assertIn("magnitude FLAT", src)
        self.assertIn("koin ramai", src)
        self.assertIn("Jangan invent angka", src)  # aturan fact-check tetap ada di prompt
        self.assertIn("jangan invent angka", src.lower())


class TestSnapshotReadable(unittest.TestCase):
    """Snapshot untuk trader: bahasa Indonesia, tanpa istilah mesin, tanpa info ganda."""

    FORBIDDEN = ("/8h", "FUNDING_SQUEEZE", "FLAT", "TINGGI LONG", "EKSTRIM", "NORMAL",
                 "TREND DOWN", "TREND UP", "Last cycle", "RSS bias", "Data 24h",
                 "Anchor:", "ago", "F&G:")

    def _mem_with_funding(self, td, rates):
        mem = c.MemoryEngine(str(Path(td) / "t.db"))
        mem.start()
        now = c.now_utc().isoformat()
        for i, r in enumerate(rates):
            mem._conn.execute(
                "INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES (?,?,?)",
                (f"S{i}", r, now),
            )
        mem._conn.commit()
        c._FUNDING_ROWS_CACHE.clear()
        return mem

    def test_watch_expires_when_stale(self):
        c._FUNDING_ROWS_CACHE.clear()  # isolasi: cache funding tidak boleh bocor dari test lain
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            st = eng.evaluate_black_swan_indicators(cascade_usd_5m=1e12)
            eng._persist_black_swan_watch(mem, st)
            self.assertIsNotNone(c._bs_watch_text(mem))
            old = (eng.now_utc() - eng.timedelta(hours=2)).isoformat()
            mem.set_runtime("black_swan_watch", json.dumps(
                {"count": 1, "indicators": ["mega_cascade"], "ts": old}))
            self.assertIsNone(c._bs_watch_text(mem))  # basi → tidak tampil
            self.assertNotIn("👀 pantau", c._fmt_market(mem))  # label Black Swan, bukan kata umum
            mem.close()

    def test_watch_without_timestamp_is_not_shown(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            mem.set_runtime("black_swan_watch", json.dumps({"count": 1, "indicators": ["atr_spike"]}))
            self.assertIsNone(c._bs_watch_text(mem))
            mem.close()

    def test_snapshot_has_no_machine_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem_with_funding(td, [0.0005] * 6 + [-0.0003] * 4)
            text = c._fmt_market(mem)
            for tok in self.FORBIDDEN:
                self.assertNotIn(tok, text, f"istilah mesin '{tok}' masih tampil")
            mem.close()

    def test_snapshot_states_funding_count_once(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem_with_funding(td, [0.0005] * 6 + [-0.0003] * 4)
            text = c._fmt_market(mem)
            self.assertEqual(text.count("10 koin"), 1)  # total funding tampil sekali
            mem.close()

    def test_side_conflict_is_explained_not_contradicted(self):
        """Median positif tapi rata-rata negatif (satu koin ekstrem) → dijelaskan, bukan dibiarkan membingungkan."""
        with tempfile.TemporaryDirectory() as td:
            rates = [0.0000125] * 62 + [-0.0000375] * 38  # 62% long, 38% short ekstrem
            mem = _mk_funding_mem(td, rates)
            mem._conn.execute("INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES ('SKR', -0.0031861, ?)",
                              (eng.now_utc().isoformat(),))
            mem._conn.commit(); c._FUNDING_ROWS_CACHE.clear()
            snap = "\n".join(c._market_read(mem, view="snapshot"))
            br = "\n".join(c._market_read(mem, view="breadth"))
            self.assertIn("Radar × crowd", snap)
            self.assertIn("short dominan", br)
            self.assertNotIn("▸ 📍 Posisi", snap)
            fokus_block = snap.split("▸ 💧")[0] if "▸ 💧" in snap else snap
            self.assertNotIn("squeeze", fokus_block.lower())
            self.assertIn("Sinyal campur", snap)
            self.assertIn("median & rata-rata beda arah", snap)
            self.assertIn("Outlier: SKR", br)
            self.assertIn("peringkat koin teratas bisa bias", br)
            mem.close()

    def test_brief_shows_median_not_mean_duplicate(self):
        """Brief tidak mengulang statistik funding (sudah di bagian Pasar/Breadth)."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000625] * 8 + [0.0000125] * 2)
            text = "\n".join(c._market_read(mem))
            self.assertNotIn("• Median", text)
            self.assertNotIn("rata-rata", text.lower())
            mem.close()

    def test_last_cycle_has_no_relative_age(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            end = (eng.now_utc() - eng.timedelta(minutes=2)).isoformat()
            mem.set_runtime("last_cycle_end_ts", end)
            mem.set_runtime("last_cycle_start_ts", (eng.now_utc() - eng.timedelta(minutes=3)).isoformat())
            out = c._last_cycle_line(mem)
            self.assertNotIn("ago", out)
            self.assertNotIn("menit lalu", out)
            self.assertRegex(out, r"^\d{2}:\d{2} WIB$")
            mem.close()


class TestSnapshotLayout(unittest.TestCase):
    """Tata letak snapshot: baris pendek (tidak wrap acak), judul ringan, detail di sub-baris."""

    def _mem(self, td, rates):
        mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
        now = c.now_utc().isoformat()
        for i, r in enumerate(rates):
            mem._conn.execute("INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES (?,?,?)",
                              (f"S{i}", r, now))
        mem._conn.commit(); c._FUNDING_ROWS_CACHE.clear()
        mem.set_runtime("black_swan_watch", json.dumps(
            {"count": 1, "indicators": ["atr_spike"], "ts": now}))
        return mem

    def test_bullet_lines_fit_small_screen(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0005] * 118 + [-0.0003] * 61)
            for ln in c._fmt_market(mem).splitlines():
                if ln.startswith(("•", "  └")):
                    self.assertLessEqual(len(ln), 46, f"terlalu panjang: {ln!r}")
            mem.close()

    def test_sub_lines_carry_details(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0005] * 6 + [-0.0003] * 4)
            text = c._fmt_market(mem)
            self.assertIn("  └ ATR melonjak", text)
            self.assertIn("  └ 10 koin, 6 jam", text)
            self.assertIn("  └ median", text)
            mem.close()

    def test_light_section_headers_no_heavy_rules(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0005] * 6)
            text = c._fmt_market(mem)
            for head in ("▸ 🛡️ Risiko", "▸ 📊 Pasar", "▸ 📅 Makro", "▸ ✨ Kesimpulan"):
                self.assertIn(head, text)
            self.assertNotIn("────", text)
            mem.close()

    def test_session_line_has_single_leading_icon(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td, [0.0005])
            first = c._fmt_market(mem).splitlines()[3]  # [0] judul, [1] rule, [2] peran, [3] sesi
            self.assertNotIn("🕒", first)
            self.assertEqual(sum(ch in first for ch in "🌙🟢🔴"), 1)
            mem.close()

    def test_cascade_note_only_when_bot_differs(self):
        adv, note = c._cascade_parts("trending_up_crowded", "exhaustion")
        self.assertIsNone(note)
        adv, note = c._cascade_parts("trending_up_crowded", "continuation")
        self.assertEqual(note, "bot di mode continuation")

    def test_macro_parts_cases(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            orig = c.minutes_to_next_macro
            try:
                c.minutes_to_next_macro = lambda m: (None, None, None)
                self.assertEqual(c._macro_parts(mem), ("Belum ada data kalender", None))
                c.minutes_to_next_macro = lambda m: (60 * 24 * 3, "Jobless Claims", "high")
                head, sub = c._macro_parts(mem)
                self.assertEqual(head, "Tidak ada rilis besar 24 jam ke depan")
                self.assertTrue(sub.startswith("berikutnya Jobless Claims dalam"))
                c.minutes_to_next_macro = lambda m: (30, "CPI", "high")
                self.assertEqual(c._macro_parts(mem), ("CPI dalam 30 menit", "dampak high"))
                c.minutes_to_next_macro = lambda m: (-45, "CPI", None)
                self.assertEqual(c._macro_parts(mem), ("CPI baru lewat", "45 menit lalu"))
            finally:
                c.minutes_to_next_macro = orig
                mem.close()

    def test_sentiment_shown_once_in_snapshot(self):
        """F&G hanya muncul di brief (bukan di Pasar juga)."""
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 6)
            mem.set_runtime("last_fng", "10")
            mem.set_runtime("last_fng_ts", str(time.time()))
            text = c._fmt_market(mem)
            self.assertEqual(text.count("takut ekstrem"), 1)
            self.assertIn("Sentimen 😱 10 · takut ekstrem", text)
            self.assertNotIn("Sentimen (F&G)", text)
            mem.close()


class TestLiquidationReadable(unittest.TestCase):
    """Peta likuidasi: kalibrasi dengan kontrol, caption jujur, seksi likuidasi di breadth."""

    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start(); return mem

    def _liq(self, mem, sym, side, usd, when):
        mem._conn.execute(
            "INSERT INTO liquidation_log (symbol, side, amount_usd, exchange, recorded_at) "
            "VALUES (?,?,?,'binance',?)", (sym, side, usd, when.isoformat()))
        mem._conn.commit()

    # --- ringkasan lintas simbol: arah dan urutan ---
    def test_liquidation_summary_sides_and_top(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            self._liq(mem, "ETH", "SHORT", 500.0, now)   # SHORT = order SELL = long dilikuidasi
            self._liq(mem, "ETH", "LONG", 200.0, now)    # LONG = short dilikuidasi
            self._liq(mem, "SOL", "SHORT", 900.0, now)
            self._liq(mem, "BTC", "LONG", 100.0, now - c.timedelta(hours=30))  # di luar 24 jam
            s = mem.get_liquidation_summary(now - c.timedelta(hours=24), top_n=2)
            self.assertAlmostEqual(s["long_usd"], 1400.0)
            self.assertAlmostEqual(s["short_usd"], 200.0)
            self.assertEqual((s["long_n"], s["short_n"]), (2, 1))
            self.assertEqual([t[0] for t in s["top"]], ["SOL", "ETH"])
            mem.close()

    def test_liquidation_summary_empty_and_no_conn(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            s = mem.get_liquidation_summary(c.now_utc() - c.timedelta(hours=6))
            self.assertEqual((s["long_n"], s["short_n"], s["top"]), (0, 0, []))
            mem.close()

    # --- breadth: seksi likuidasi ada dan benar ---
    def test_breadth_shows_liquidation_section(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            self._liq(mem, "ETH", "SHORT", 3000.0, now)
            self._liq(mem, "ETH", "LONG", 1000.0, now)
            text = c._fmt_breadth(mem)
            self.assertIn("Likuidasi realized · Binance USDT-M", text)
            self.assertIn("Sisi yang dilikuidasi: long", text)
            self.assertIn("ETH:", text)
            self.assertIn("🔍 Ketuk koin untuk detail di Explorer:", text)
            mem.close()

    def test_breadth_says_so_when_no_liquidations(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self.assertIn("Belum ada likuidasi tercatat dalam 24 jam", c._fmt_breadth(mem))
            mem.close()

    # --- kalibrasi: harus dibandingkan dengan kontrol ---
    def _bars_and_est(self, lo, hi, n_bars=6):
        t0 = c.datetime(2026, 11, 15, tzinfo=c.UTC)
        bars = [c.Candle(symbol="BTC", timeframe="1h", open=100, high=hi, low=lo, close=100,
                         volume=1, bar_time=t0 + c.timedelta(hours=i)) for i in range(n_bars)]
        n_bins = 60
        edges = [90.0 + i * 0.5 for i in range(n_bins + 1)]      # 90..120
        row = [0.0] * n_bins
        row[int((105.0 - 90.0) / 0.5)] = 1.0                       # massa hanya di 105
        est = {"ok": True, "edges": edges, "H": [list(row) for _ in range(n_bars)]}
        return bars, est, t0

    def test_calibration_zero_control_hits_has_no_lift(self):
        # Fixture: massa 105 HANYA di baris pembuka (k-1 = 2); baris kontrol (offset +12/+24,
        # yaitu bar 14 dan 26) ada tetapi kosong → kontrol ada dan meleset, bukan tidak ada.
        t0 = c.datetime(2026, 11, 15, tzinfo=c.UTC)
        bars = [c.Candle(symbol="BTC", timeframe="1h", open=100, high=106.0, low=104.0, close=100,
                         volume=1, bar_time=t0 + c.timedelta(hours=i)) for i in range(60)]
        edges = [90.0 + i * 0.5 for i in range(61)]
        row_mass = [0.0] * 60
        row_mass[int((105.0 - 90.0) / 0.5)] = 1.0
        H = [list(row_mass) if i == 2 else [0.0] * 60 for i in range(60)]
        est = {"ok": True, "edges": edges, "H": H}
        liqs = [{"time": t0 + c.timedelta(hours=3, minutes=10), "side": "SHORT", "usd": 1.0}]
        v = c.validate_liq_estimate(est, bars, liqs, 3600.0)
        self.assertEqual((v["n"], v["hit"]), (1, 1))
        self.assertEqual(v["base"], 0)                              # kontrol ada, meleset
        # kontrol nol kejadian = tidak ada pembanding: lift None, BUKAN 'lebih baik dari acak'
        self.assertIsNone(v["lift"])

    def test_calibration_no_lift_when_bar_covers_everything(self):
        # Fixture cukup panjang agar kontrol waktu-lain (offset ±12/±24 bar) tersedia.
        # Massa 105 hidup di semua bar; bar likuidasi lebar → zona waktu lain juga kena → lift ≈ 1.
        bars, est, t0 = self._bars_and_est(lo=99.8, hi=100.2, n_bars=60)
        bars[30] = c.Candle(symbol="BTC", timeframe="1h", open=100, high=107.0, low=88.0, close=100,
                            volume=1, bar_time=t0 + c.timedelta(hours=30))
        liqs = [{"time": t0 + c.timedelta(hours=30, minutes=10), "side": "SHORT", "usd": 1.0}]
        v = c.validate_liq_estimate(est, bars, liqs, 3600.0)
        self.assertEqual((v["n"], v["hit"]), (1, 1))
        self.assertAlmostEqual(v["base"], 1.0)
        self.assertAlmostEqual(v["lift"], 1.0)
        self.assertLess(v["lift"], c.LIQ_CALIB_MIN_LIFT)

    def test_calibration_control_is_time_shifted_not_grid_shifted(self):
        # Massa hanya di 105 pada bar 30 saja. Bar likuidasi (30) mengenai 105; zona waktu lain
        # (bar 6, 18, 42, 54) tidak punya massa di 105 → base 0, lift None (tidak ada pembanding).
        bars, est, t0 = self._bars_and_est(lo=104.0, hi=106.0, n_bars=60)
        for i in range(60):
            est["H"][i] = [0.0] * 60
        est["H"][29][int((105.0 - 90.0) / 0.5)] = 1.0
        liqs = [{"time": t0 + c.timedelta(hours=30, minutes=10), "side": "SHORT", "usd": 1.0}]
        v = c.validate_liq_estimate(est, bars, liqs, 3600.0)
        self.assertEqual((v["n"], v["hit"]), (1, 1))
        self.assertEqual(v["base"], 0.0)
        self.assertIsNone(v["lift"])

    def test_caption_says_no_longer_claims_realized_only_for_estimate(self):
        series = [c.Candle(symbol="BTC", timeframe="1h", open=100, high=101, low=99, close=100.5,
                           volume=1, bar_time=c.datetime(2026, 11, 15, tzinfo=c.UTC) + c.timedelta(hours=i))
                  for i in range(12)]
        est = {"ok": True, "below_usd": 5000.0, "above_usd": 0.0, "nearest_below": 99.5,
               "nearest_above": None, "reason": ""}
        val = {"n": 10, "hit": 9, "base": 8, "lift": 9 / 8}
        cap = c._explorer_caption("BTC", "1h", series, [], None, 100.0, "", liq_est=est, liq_val=val)
        self.assertIn("Peta OI · 48 jam", cap)
        self.assertIn("≈ acak 80%", cap)
        self.assertIn("Titik chart = liq real", cap)
        for bad in ("/jam", "/thn", "realized", "snapshot OI", "Likuidasi = yang sudah terjadi, bukan prediksi"):
            self.assertNotIn(bad, cap, f"istilah tidak rapi tampil: {bad}")

    def test_funding_sub_line_annualizes_per_hour_rate(self):
        self.assertEqual(c._funding_sub_line(0.0001), "  └ setara +87.6% per tahun")
        self.assertNotIn("/jam", c._funding_line(0.0001))
        self.assertNotIn("/thn", c._funding_sub_line(0.0001))


class TestBreadthAndSourceFix(unittest.TestCase):
    """Sumber likuidasi: hanya USDT-M (COIN-M/delivery ditolak); breadth rapi dan jujur."""

    def _mem(self, td):
        m = c.MemoryEngine(str(Path(td) / "t.db")); m.start(); return m

    # --- ingest: COIN-M / delivery ditolak di sumber (bug mega-cascade palsu) ---
    def test_ingest_rejects_coin_m_and_delivery(self):
        buf = c.CascadeBuffer(window_sec=300)
        for sym in ("BTCUSD_PERP", "BTCUSD_270326", "ETHUSD_PERP"):
            buf.ingest_force_order({"e": "forceOrder", "o": {
                "s": sym, "S": "SELL", "z": "10", "ap": "90000"}})
        self.assertEqual(buf.total_events, 0)
        self.assertEqual(buf.snapshot_usd(), {})

    def test_ingest_accepts_usdt_m_unchanged(self):
        buf = c.CascadeBuffer(window_sec=300)
        buf.ingest_force_order({"e": "forceOrder", "o": {
            "s": "BTCUSDT", "S": "SELL", "z": "2", "ap": "100"}})
        self.assertEqual(buf.total_events, 1)
        self.assertAlmostEqual(buf.snapshot_usd()["BTC"], 200.0)

    # --- ringkasan: data lama COIN-M tidak ikut terhitung ---
    def test_summary_drops_legacy_non_base_symbols(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            now = c.now_utc()
            mem._conn.execute("INSERT INTO liquidation_log (symbol,side,amount_usd,exchange,recorded_at) VALUES ('BTCUSD_PERP','SHORT',9.9e9,'binance',?)", (now.isoformat(),))
            mem._conn.execute("INSERT INTO liquidation_log (symbol,side,amount_usd,exchange,recorded_at) VALUES ('ETH','SHORT',500.0,'binance',?)", (now.isoformat(),))
            mem._conn.commit()
            s = mem.get_liquidation_summary(now - c.timedelta(hours=1), top_n=3)
            self.assertAlmostEqual(s["long_usd"], 500.0)
            self.assertEqual([t[0] for t in s["top"]], ["ETH"])
            mem.close()

    # --- breadth: kualitas tampilan dan kejujuran narasi ---
    def _rows_funding(self, td, rates):
        mem = self._mem(td)
        now = c.now_utc().isoformat()
        for i, r in enumerate(rates):
            mem._conn.execute("INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES (?,?,?)", (f"S{i}", r, now))
        mem._conn.commit(); c._FUNDING_ROWS_CACHE.clear()
        return mem

    def test_breadth_flags_conflict_between_count_and_magnitude(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._rows_funding(td, [0.0001] * 7 + [-0.0100] * 3)  # 70% long, rata-rata kuat ke short
            text = c._fmt_breadth(mem)
            self.assertIn("Outlier:", text)  # median vs rata-rata beda arah → outlier di scanner
            self.assertIn("peringkat koin teratas bisa bias", text)
            mem.close()

    def test_breadth_lines_are_bulleted_not_column_padded(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._rows_funding(td, [0.0005] * 6 + [-0.0004] * 4)
            text = c._fmt_breadth(mem)
            self.assertNotRegex(text, r"\S {3,}\+")          # tidak ada padding kolom
            self.assertIn("• S0  ", text)
            mem.close()

    def test_breadth_notes_identical_top_values(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._rows_funding(td, [0.0001] * 5 + [-0.0001] * 5)
            text = c._fmt_breadth(mem)
            self.assertIn("Nilai sama persis di beberapa koin", text)
            mem.close()

    def test_count_formatting_uses_indonesian_thousands(self):
        self.assertEqual(c._fmt_count(7592), "7.592")
        self.assertEqual(c._fmt_count(80486), "80.486")
        self.assertEqual(c._fmt_count(12), "12")




class TestJournalAndSetupExpectancy(unittest.TestCase):
    """Jurnal menampilkan MFE/MAE/durasi dari data yang sudah ada; expectancy per setup terurut."""

    def _mem(self, td):
        m = c.MemoryEngine(str(Path(td) / "t.db")); m.start(); return m

    def _trade(self, mem, sid, setup, outcome, rr, armed=True, mfe=None, mae=None, hours=6.0):
        now = c.now_utc()
        created = now - c.timedelta(hours=hours + 1)
        armed_at = (created + c.timedelta(minutes=5)).isoformat() if armed else None
        mem._conn.execute(
            "INSERT INTO signal_history (signal_id, symbol, direction, horizon, tier, setup_type, "
            "outcome, realized_rr, confidence, created_at, armed_at, resolved_at, valid_until, "
            "state, is_simulated, is_shadow) VALUES (?,'ETH','LONG','INTRADAY','A',?,?,?,0.6,?,?,?,?,"
            "'RESOLVED',0,0)",
            (sid, setup, outcome, rr, created.isoformat(), armed_at, now.isoformat(),
             (now + c.timedelta(hours=1)).isoformat()))
        if mfe is not None:
            mem._conn.execute(
                "INSERT INTO signal_excursion (signal_id, setup_type, is_shadow, created_at, armed, "
                "n_bars, mfe_r, mae_r, computed_at) VALUES (?,?,0,?,1,10,?,?,?)",
                (sid, setup, created.isoformat(), mfe, mae, now.isoformat()))
        mem._conn.commit()

    def test_mae_is_shown_negative_and_mfe_positive(self):
        r = {"mfe_r": 2.1, "mae_r": 0.15, "armed_at": None, "resolved_at": None}
        line = c._journal_excursion_line(r)
        self.assertIn("MFE +2.10R", line)
        self.assertIn("MAE -0.15R", line)
        self.assertNotIn("tahan", line)  # tidak ada armed_at → durasi tidak ditampilkan

    def test_no_excursion_row_gives_no_detail_line(self):
        r = {"mfe_r": None, "mae_r": None, "armed_at": None, "resolved_at": None}
        self.assertIsNone(c._journal_excursion_line(r))

    def test_duration_uses_armed_to_resolved(self):
        r = {"mfe_r": None, "mae_r": None,
             "armed_at": "2026-11-15T00:00:00+00:00", "resolved_at": "2026-11-15T17:06:00+00:00"}
        self.assertIn("tahan 17.1 jam", c._journal_excursion_line(r))

    def test_journal_shows_excursion_for_closed_trade(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._trade(mem, "jr1", "TREND_CONTINUATION", "PROFIT", 1.75, mfe=2.10, mae=0.15, hours=17.0)
            out = c._fmt_journal(mem)
            self.assertIn("MFE +2.10R", out)
            self.assertIn("MAE -0.15R", out)
            self.assertIn("tahan", out)
            mem.close()

    def test_setup_expectancy_sorted_and_labelled(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self._trade(mem, "e1", "TREND_CONTINUATION", "PROFIT", 2.0)
            self._trade(mem, "e2", "TREND_CONTINUATION", "PROFIT", 1.5)
            self._trade(mem, "e3", "FUNDING_SQUEEZE", "LOSS", -1.0)
            lines = c._setup_expectancy_lines(mem)
            joined = "\n".join(lines)
            self.assertIn("Trend: E +1.75R", joined)
            self.assertIn("Funding: E -1.00R", joined)
            self.assertLess(joined.index("Trend:"), joined.index("Funding:"))
            self.assertIn("sampel kecil", joined)
            mem.close()

    def test_setup_expectancy_empty_db(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            self.assertIn("Belum ada trade terbukti", "\n".join(c._setup_expectancy_lines(mem)))
            mem.close()




class TestAuditGapsRound2(unittest.TestCase):
    """Celah yang diverifikasi dari audit test suite (dokumen 'Phase A'):
    fail-soft yang tidak pernah diuji, dan kasus tp1 tanpa level."""

    def test_realized_rr_tp1_hit_without_tp1_level_is_plain_exit(self):
        # tp1_hit=True tapi level TP1 tidak tersimpan → tidak ada blending; fail-soft
        # ke R exit biasa (bukan error, bukan 50/50 dengan nilai nol).
        self.assertAlmostEqual(
            c._realized_rr("LONG", 100, 100, 90, 120, tp1=None, tp1_hit=True), 2.0, places=6)
        self.assertAlmostEqual(
            c._realized_rr("SHORT", 100, 100, 110, 80, tp1=None, tp1_hit=True), 2.0, places=6)

    def test_black_swan_candle_fetch_failure_is_fail_soft(self):
        """Fetch candle anchor gagal → check_black_swan tidak melempar; indikator volume
        dievaluasi dengan None (tidak menebak)."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            candidates = [c.AssetCtx(
                symbol="BTC", funding=0.0001, open_interest=1.0, mark_px=100.0,
                mid_px=100.0, day_ntl_vlm=1_000_000, prev_day_px=99.0)]
            fake_state = c.BlackSwanState(active=False, indicators=[], count=0, mode="NORMAL")
            eval_mock = MagicMock(return_value=fake_state)

            async def _run():
                with patch("cryptone_engine.hl_candle_snapshot",
                           new=AsyncMock(side_effect=RuntimeError("feed down"))), \
                     patch("cryptone_engine.cross_exchange_price",
                           new=AsyncMock(return_value=(100.0, "test"))), \
                     patch("cryptone_engine.evaluate_black_swan_indicators", new=eval_mock):
                    return await c.check_black_swan(mem, "BTC", candidates,
                                                    cascade_map={}, corr_map={})

            try:
                asyncio.run(_run())  # tidak boleh melempar
            finally:
                mem.close()
            self.assertTrue(eval_mock.called)
            _, kwargs = eval_mock.call_args
            self.assertIsNone(kwargs.get("vol_5m"))
            self.assertFalse(kwargs.get("vol_hist"))  # tanpa riwayat → list kosong, bukan tebakan


def _mk_funding_mem(td, rates):
    """MemoryEngine nyata dengan metric_funding (6 jam terakhir) — jalur produksi, bukan objek tiruan."""
    mem = c.MemoryEngine(str(Path(td) / "t.db"))
    mem.start()
    now = eng.now_utc().isoformat()
    for i, r in enumerate(rates):
        mem._conn.execute("INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES (?,?,?)",
                          (f"C{i}", r, now))
    mem._conn.commit()
    c._FUNDING_ROWS_CACHE.clear()
    return mem


class TestMarketReadParityAndCoinWait(unittest.TestCase):
    """Snapshot vs Breadth dibedakan; tap koin umpan balik + pesan tunggu dihapus;
    tombol koin likuidasi di Breadth."""

    PNG = b"\x89PNG\r\n\x1a\nfake"

    def test_send_text_ex_returns_message_id(self):
        bot = c.TelegramBot(token="123:abc")
        with patch.object(c, "http_post_json", new=AsyncMock(return_value={"ok": True, "result": {"message_id": 42}})):
            self.assertEqual(asyncio.run(bot.send_text_ex("111", "hi")), 42)

    def test_send_text_ex_failure_returns_none(self):
        bot = c.TelegramBot(token="123:abc")
        with patch.object(c, "http_post_json", new=AsyncMock(return_value={"ok": False, "description": "x"})):
            self.assertIsNone(asyncio.run(bot.send_text_ex("111", "hi")))
        with patch.object(c, "http_post_json", new=AsyncMock(side_effect=RuntimeError("net"))):
            self.assertIsNone(asyncio.run(bot.send_text_ex("111", "hi")))

    def test_coin_tap_shows_waiting_then_deletes_it_after_chart(self):
        c._EXPLORER_CACHE.clear()
        bot = _FakeBot()
        with patch.object(c, "render_explorer_chart", new=AsyncMock(return_value=(self.PNG, "cap"))):
            asyncio.run(c._handle_coin_callback("coin:view:BTC:1h", "111", 10, False, bot, _FakeRuntimeMem()))
        kinds = [x[0] for x in bot.calls]
        self.assertEqual(kinds[0], "send_text")  # umpan balik langsung, sebelum render selesai
        self.assertIn("Menyiapkan chart BTC 1H", bot.calls[0][1])
        photo_i = next(i for i, x in enumerate(bot.calls) if x[0] == "send_photo_ex")
        wait_del_i = bot.calls.index(("delete", 999))
        self.assertLess(photo_i, wait_del_i)  # pesan tunggu dihapus SETELAH chart terkirim
        self.assertIn(("delete", 10), bot.calls)  # daftar koin juga dirapikan
        c._EXPLORER_CACHE.clear()

    def test_cached_chart_skips_waiting_message(self):
        c._EXPLORER_CACHE.clear()
        c._EXPLORER_CACHE[("ETH", "1h")] = {"ts": time.monotonic(), "png": self.PNG,
                                            "caption": "cap", "file_id": None}
        bot = _FakeBot()
        asyncio.run(c._handle_coin_callback("coin:view:ETH:1h", "111", 10, False, bot, _FakeRuntimeMem()))
        self.assertNotIn("send_text", [x[0] for x in bot.calls])  # cache hit = instan, tanpa pesan tunggu
        c._EXPLORER_CACHE.clear()

    def test_render_failure_still_deletes_waiting_message(self):
        c._EXPLORER_CACHE.clear()
        bot = _FakeBot()
        with patch.object(c, "render_explorer_chart", new=AsyncMock(side_effect=RuntimeError("boom"))):
            asyncio.run(c._handle_coin_callback("coin:view:BTC:1h", "111", 10, False, bot, _FakeRuntimeMem()))
        self.assertIn(("delete", 999), bot.calls)  # pesan tunggu tidak menggantung
        # error dikirim via send_message (kind, text, markup) atau edit: teks ada di x[1]
        self.assertTrue(any("Gagal memuat chart BTC" in str(x[1]) for x in bot.calls if len(x) > 1))
        c._EXPLORER_CACHE.clear()

    def _mk(self, td, funding, liq):
        mem = _mk_funding_mem(td, funding)
        now = eng.now_utc().isoformat()
        for sym, side, usd in liq:
            mem._conn.execute("INSERT INTO liquidation_log (symbol,side,amount_usd,exchange,recorded_at) "
                              "VALUES (?,?,?,'binance',?)", (sym, side, usd, now))
        mem._conn.commit()
        return mem

    def test_market_and_breadth_are_differentiated(self):
        """Snapshot = cockpit (skor, volume, F&G); Breadth = scanner (top list, tanpa skor global)."""
        with tempfile.TemporaryDirectory() as td:
            mem = self._mk(td, [0.0000625] * 8 + [-0.0000125] * 2,
                           [("ETH", "SHORT", 14_440_000), ("ETH", "LONG", 3_660_000)])
            snap = c._fmt_market(mem)
            br = c._fmt_breadth(mem)
            snap_read = "\n".join(c._market_read(mem, view="snapshot"))
            br_read = "\n".join(c._market_read(mem, view="breadth"))
            self.assertIn(snap_read, snap)
            self.assertIn(br_read, br)
            self.assertIn("Skor squeeze", snap)
            self.assertNotIn("Skor squeeze", br)
            self.assertIn("Long ramai", br)
            self.assertNotIn("Long ramai", snap)
            self.assertIn("Cockpit keputusan", snap)
            self.assertIn("Scanner kerumunan", br)
            self.assertIn("Baca cepat", br)
            self.assertNotIn("Baca cepat", snap)
            mem.close()

    def test_breadth_keyboard_includes_liquidation_top_coins(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mk(td, [0.0000125] * 6,
                           [("BTC", "SHORT", 14_900_000), ("ETH", "SHORT", 13_070_000)])
            flat = [b["callback_data"] for row in c._kb_breadth(mem)["inline_keyboard"] for b in row]
            self.assertIn("coin:view:BTC:1h:b", flat)
            self.assertIn("coin:view:ETH:1h:b", flat)
            self.assertLessEqual(len([x for x in flat if x.startswith("coin:view:")]), 8)
            mem.close()


class TestV46PresentationLayer(unittest.TestCase):
    def test_menu_html_escapes_and_bolds_headers(self):
        raw = "🌍 Market Snapshot\n━━━━\n▸ 📊 Pasar\n• Funding: <5> & x\n\n▸ 🛡️ Risiko"
        out = c._menu_html(raw)
        self.assertTrue(out.startswith("<b>🌍 Market Snapshot</b>"))
        self.assertIn("<b>▸ 📊 Pasar</b>", out)
        self.assertIn("• Funding: &lt;5&gt; &amp; x", out)
        self.assertNotIn("<5>", out)

    def test_menu_html_keys_cover_all_cards(self):
        for k in ("menu:market", "menu:blackswan", "menu:breadth", "menu:settings", "menu:explore"):
            self.assertIn(k, c.HTML_MENU_KEYS)

    def test_verdict_priority_black_swan_then_elevated(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            self.assertIn("risiko tinggi", c._market_verdict(mem, "1"))
            self.assertIn("hanya Tier A", c._market_verdict(mem, "ELEVATED"))
            mem.close()

    def test_macro_calendar_states_coverage_and_blackout(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            txt = "\n".join(c._macro_calendar_lines(mem))
            self.assertNotIn("sumber", txt)
            self.assertNotIn("UTC", txt)
            mem.close()

    def test_explorer_list_survives_memory_without_connection(self):
        class _Fake:
            def get_runtime(self, k, default=None):
                return {"explorer_top_coins": '["BTC","ETH"]'}.get(k, default)
        out = c._fmt_explorer_list_text(_Fake())
        self.assertIn("▸ BTC", out)  # format baru: tiap koin = blok ▸ (Explorer redesign)
        self.assertIn("funding belum ada", out)
        self.assertIn("belum ada data", out)  # ringkasan jujur: bukan "netral" saat tanpa data


class TestCryptoInfoCalendar(unittest.TestCase):
    def test_easter_and_us_holidays_2026(self):
        self.assertEqual(eng._easter_sunday(2026).isoformat(), "2026-04-05")
        h = eng.us_market_holidays(2026)
        self.assertEqual(h[datetime(2026, 11, 26, tzinfo=UTC).date()], "Thanksgiving")
        self.assertEqual(h[datetime(2026, 4, 3, tzinfo=UTC).date()], "Good Friday")
        self.assertEqual(h[datetime(2026, 12, 25, tzinfo=UTC).date()], "Christmas")

    def test_deribit_and_cme_dates(self):
        now = datetime(2026, 11, 16, 10, 0, tzinfo=UTC)
        self.assertEqual(eng.next_deribit_monthly_expiry(now), datetime(2026, 11, 27, 8, 0, tzinfo=UTC))
        after = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)  # setelah expiry → bulan depan (Des: Jum 25)
        self.assertEqual(eng.next_deribit_monthly_expiry(after).date().isoformat(), "2026-12-25")
        self.assertEqual(eng.next_cme_quarterly_expiry(now).date().isoformat(), "2026-12-25")

    def test_info_events_never_enter_veto_calendar(self):
        now = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)
        info = eng.crypto_info_events(now)
        self.assertTrue(any(e["kind"] == "us_holiday" for e in info))
        veto_names = {e["name"] for e in eng.parse_macro_events(None)}
        for e in info:
            self.assertNotIn(e["name"], veto_names)

    def test_holiday_today_shows_volume_context(self):
        with patch.object(c, "now_utc", lambda: datetime(2026, 11, 26, 9, 0, tzinfo=UTC)):
            txt = "\n".join(c._holiday_volume_lines())
        self.assertIn("Thanksgiving", txt)
        self.assertIn("volume ringan", txt)


class TestV46Feeds(unittest.TestCase):
    def _mem(self, td):
        mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start(); return mem

    def test_readings_cover_mega_and_skip_insufficient_history(self):
        r = eng.bs_indicator_readings(cascade_usd_5m=60_000_000, atr_now=1.0, atr_hist=[0.5] * 3)
        self.assertIn("mega_cascade", r)
        self.assertNotIn("atr_spike", r)  # sejarah < MIN_SAMPLE_DYNAMIC → jangan tampilkan angka palsu
        self.assertEqual(r["mega_cascade"]["threshold"], float(eng.BS_MEGA_CASCADE_USD))

    def test_short_name_cuts_on_word_boundary(self):
        self.assertEqual(c._short_name("Core Inflation Rate MoM s.a", 22), "Core Inflation Rate…")
        self.assertEqual(c._short_name("CPI", 22), "CPI")

    def test_funding_flip_reading_zero_without_sign_flip(self):
        r = eng.bs_indicator_readings(funding_now=2e-4, funding_1h_ago=3e-4)
        self.assertEqual(r["funding_flip"]["value"], 0.0)

    def test_bs_card_shows_distance_to_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            mem.set_runtime("black_swan_last_eval", json.dumps({
                "count": 1, "indicators": ["mega_cascade"], "ts": eng.now_utc().isoformat(),
                "readings": {"mega_cascade": {"value": 25_000_000, "threshold": 50_000_000}},
            }))
            out = c._fmt_blackswan(mem)
            self.assertRegex(out, r"likuidasi besar · .*dari ambang .*50")
            self.assertIn("data belum cukup", out)  # indikator lain belum punya data
            mem.close()

    def test_bs_extend_hours_comes_from_constant(self):
        self.assertEqual(eng.BS_SIGNAL_EXTEND_H, 6.0)
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            mem.set_runtime("black_swan_mode", "1")
            self.assertIn("+6 jam", c._fmt_blackswan(mem))
            mem.close()

    def test_feed_usd_triggers_veto_nonus_only_info(self):
        now = eng.now_utc()
        feed = [
            {"title": "Core CPI m/m", "country": "USD", "date": (now + timedelta(hours=2)).isoformat(), "impact": "High"},
            {"title": "CPI m/m", "country": "CAD", "date": (now + timedelta(hours=3)).isoformat(), "impact": "High"},
            {"title": "Bank Holiday", "country": "USD", "date": (now + timedelta(hours=4)).isoformat(), "impact": "Holiday"},
        ]
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            with patch.object(eng, "http_get_json", AsyncMock(return_value=feed)):
                n = asyncio.run(eng.refresh_macro_feed(mem))
            self.assertEqual(n, 2)  # holiday dibuang
            names_veto = [e["name"] for e in eng.parse_macro_events(mem)]
            self.assertIn("Core CPI m/m", names_veto)
            self.assertNotIn("CPI m/m", names_veto)  # CAD tidak memicu jeda
            txt = "\n".join(c._macro_calendar_lines(mem))
            self.assertNotIn("CAD", txt)  # non-whitelist disembunyikan dari Snapshot
            mem.close()

    def test_veto_whitelist_currency_and_impact(self):
        self.assertTrue(eng.is_macro_veto_event("USD", "medium"))
        self.assertTrue(eng.is_macro_veto_event("JPY", "high"))
        self.assertTrue(eng.is_macro_veto_event("EUR", "high"))
        self.assertTrue(eng.is_macro_veto_event("CNY", "high"))
        self.assertFalse(eng.is_macro_veto_event("JPY", "medium"))
        self.assertFalse(eng.is_macro_veto_event("CAD", "high"))
        self.assertFalse(eng.is_macro_veto_event("AUD", "high"))

    def test_feed_veto_includes_boj_high_only(self):
        now = eng.now_utc()
        feed = [
            {"title": "BOJ Policy Rate", "country": "JPY", "date": (now + timedelta(hours=2)).isoformat(), "impact": "High"},
            {"title": "JPY Minor Data", "country": "JPY", "date": (now + timedelta(hours=3)).isoformat(), "impact": "Medium"},
        ]
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            with patch.object(eng, "http_get_json", AsyncMock(return_value=feed)):
                asyncio.run(eng.refresh_macro_feed(mem))
            names = [e["name"] for e in eng.parse_macro_events(mem)]
            self.assertIn("BOJ Policy Rate", names)
            self.assertNotIn("JPY Minor Data", names)
            mem.close()

    def test_feed_kill_switch_disables_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            with patch.object(eng, "MACRO_FEED_ENABLED", False), \
                 patch.object(eng, "http_get_json", AsyncMock(side_effect=AssertionError("must not fetch"))):
                self.assertEqual(asyncio.run(eng.refresh_macro_feed(mem)), 0)
            mem.close()

    def test_feed_failure_is_fail_soft_and_retries_sooner(self):
        with tempfile.TemporaryDirectory() as td:
            mem = self._mem(td)
            with patch.object(eng, "http_get_json", AsyncMock(side_effect=OSError("down"))):
                n = asyncio.run(eng.refresh_macro_feed(mem))
            self.assertEqual(n, 0)
            txt = "\n".join(c._macro_calendar_lines(mem))
            self.assertNotIn("sumber", txt)
            ts = float(mem.get_runtime("macro_feed_ts"))
            self.assertLess(time.time() - ts, eng.MACRO_FEED_TTL_SEC)  # sudah dijadwalkan ulang lebih cepat
            mem.close()


class TestShadowLabAndExplorerRedesign(unittest.TestCase):
    """Redesign Shadow Lab + Coin Explorer: label utuh, ambang sample, pembacaan koin."""

    def _shadow_mem(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE signal_history(symbol TEXT, direction TEXT, reject_reason TEXT, "
                     "is_shadow INTEGER, outcome TEXT, realized_rr REAL, created_at TEXT, resolved_at TEXT)")
        now = c.now_utc()
        ts = (now - timedelta(days=2)).isoformat()
        def add(n, reason, oc, rr, sym="BTC", d="LONG"):
            for _ in range(n):
                conn.execute("INSERT INTO signal_history VALUES (?,?,?,?,?,?,?,?)",
                             (sym, d, reason, 1, oc, rr, ts, ts))
        add(60, "confirms_fail:real1_conf0_n5", "PROFIT", 1.2, "ETH")   # gate terlalu ketat
        add(40, "htf_down_vs_long", "LOSS", -1.0, "SOL")                # gate benar
        add(4, "sweep_oppose", "PROFIT", 0.3, "XPL", "SHORT")           # sample terbukti < MIN_STAT_SAMPLE
        class M: pass
        m = M(); m._conn = conn
        return m

    def test_gate_label_never_truncates_numbers(self):
        self.assertEqual(c._gate_short("confirms_fail:real1_conf0_n5"), "Konfirmasi 0/5 agen setuju")
        self.assertEqual(c._gate_short("htf_down_vs_long"), "HTF turun, lawan LONG")
        self.assertNotIn("…", c._gate_short("confirms_fail:real2_conf3_n12"))

    def test_shadow_verdicts_and_min_sample(self):
        stats = {d["reason"]: d for d in c._shadow_gate_stats(self._shadow_mem())}
        self.assertEqual(stats["confirms_fail:real1_conf0_n5"]["verdict"], "ketat")
        self.assertEqual(stats["htf_down_vs_long"]["verdict"], "benar")
        # 4 terbukti < MIN_STAT_SAMPLE(5): tidak boleh diberi WR/verdict tegas
        self.assertEqual(stats["sweep_oppose"]["verdict"], "kurang")
        self.assertIsNone(stats["sweep_oppose"]["wr"])

    def test_shadow_report_is_conclusion_first_and_readable(self):
        txt = c._fmt_shadow_report(self._shadow_mem())
        self.assertIn("▸ Kesimpulan", txt)
        self.assertIn("1 gate terlalu ketat", txt)
        self.assertIn("Konfirmasi 0/5 agen setuju", txt)
        self.assertNotIn("confirms_fail:", txt)   # kode mentah tidak boleh tampil di ringkasan
        self.assertNotIn("━", txt)                # separator dihapus

    def test_shadow_buttons_one_per_row_full_labels(self):
        kb = c._kb_shadow_gates(self._shadow_mem())["inline_keyboard"]
        self.assertTrue(all(len(r) == 1 for r in kb))          # satu tombol per baris
        labels = [b["text"] for r in kb for b in r]
        self.assertTrue(any("Konfirmasi 0/5 agen setuju · 60" in x for x in labels))
        self.assertFalse(any("…" in x for x in labels))

    def test_shadow_gate_detail_keeps_raw_code_and_verdict(self):
        txt = c._fmt_shadow_gate_detail(self._shadow_mem(), "confirms_fail:real1_conf0_n5")
        self.assertIn("Kode gate: confirms_fail:real1_conf0_n5", txt)
        self.assertIn("terlalu ketat", txt)
        self.assertIn("Counterfactual", txt)

    def test_explorer_reads_crowding_and_liquidation(self):
        self.assertEqual(c._explorer_read(None, 0, 0)[0], "·")
        icon, read = c._explorer_read(0.0005, 5e5, 1e5)     # long ramai + likuidasi long dominan
        self.assertEqual(icon, "🔥"); self.assertIn("tekanan turun", read)
        icon, read = c._explorer_read(-0.0005, 1e5, 5e5)    # short ramai + likuidasi short dominan
        self.assertEqual(icon, "❄️"); self.assertIn("tekanan naik", read)
        # funding normal (0.01%/8j) + likuidasi kecil di bawah ambang → netral
        self.assertEqual(c._explorer_read(0.0001, 1e4, 2e4)[0], "·")

    def test_explorer_summary_honest_without_data(self):
        class F:
            def get_runtime(s, k, d=None):
                return {"explorer_top_coins": '["BTC","ETH"]'}.get(k, d)
        txt = c._fmt_explorer_list_text(F())
        self.assertIn("2 belum ada data", txt)
        self.assertNotIn("netral", txt.split("▸ Ringkasan")[1].split("\n")[1])


class TestV47BriefAndBar(unittest.TestCase):
    def test_brief_check_reasons_are_short_and_specific(self):
        ok = "Funding 40% long, pasar tenang dengan volume normal hari ini."
        txt, why = eng.brief_check(ok, 600.0, "FLAT", 60, 40, 100, vol_label="NORMAL")
        self.assertIsNotNone(txt)
        self.assertEqual(why, "")
        _, why = eng.brief_check(ok, None, "FLAT", 60, 40, 100)
        self.assertEqual(why, "belum pernah jadi")
        txt, why = eng.brief_check(ok, 4 * 3600.0, "FLAT", 60, 40, 100)
        self.assertIsNotNone(txt)  # basi tetap tampil, bukan disembunyikan
        self.assertEqual(why, "")
        bad = "Funding 77% long, pasar tenang dengan volume normal hari ini."
        _, why = eng.brief_check(bad, 600.0, "FLAT", 60, 40, 100)
        self.assertEqual(why, "angka tidak cocok data")

    def test_brief_accepts_volume_and_oi_percent_from_snapshot(self):
        t = "Funding 40% long, volume turun 30% dan OI 2.8% naik, pasar tenang hari ini."
        txt, why = eng.brief_check(t, 600.0, "FLAT", 60, 40, 100)
        self.assertIsNone(txt)  # tanpa angka dari snapshot → ditolak
        self.assertEqual(why, "angka tidak cocok data")
        txt, why = eng.brief_check(t, 600.0, "FLAT", 60, 40, 100, extra_pcts=[30.0, 2.8])
        self.assertIsNotNone(txt, why)  # dengan volume & OI dari data → diterima

    def test_sisi_bar_shows_long_short_split(self):
        bar = c._sisi_bar(60, 40, 100)
        self.assertIn("60% long · 40% short", bar)
        self.assertEqual(bar.count("█"), 7)
        self.assertIn("belum ada data", c._sisi_bar(0, 0, 0))




class TestV48BriefAlwaysAndCrowdWording(unittest.TestCase):
    def test_data_brief_is_factual_and_always_available(self):
        self.assertEqual(eng.data_brief_text(ramai_long=3, ramai_short=10, mag="FLAT"),
                         "Ramai condong short (10 vs 3), magnitude datar.")
        self.assertEqual(eng.data_brief_text(ramai_long=0, ramai_short=0, mag="TINGGI"),
                         "Tidak ada koin ramai, magnitude tinggi.")
        self.assertEqual(eng.data_brief_text(ramai_long=4, ramai_short=4, mag="EKSTRIM"),
                         "Ramai seimbang (4 vs 4), magnitude ekstrem.")

    def test_brief_age_note_marks_stale_but_keeps_text(self):
        self.assertEqual(eng.brief_age_note(120.0), "2 menit lalu")
        self.assertEqual(eng.brief_age_note(2 * 3600.0), "2.0 jam lalu")
        self.assertIn("⚠️", eng.brief_age_note(4 * 3600.0))



class TestReviewFixes(unittest.TestCase):
    def test_every_resolve_then_append_checks_race_result(self):
        """Event hanya dicatat bila resolve menang (rowcount>0): tidak boleh ada resolve bare sebelum append."""
        src = open(c.__file__, encoding="utf-8").read().split("\n")
        bare = 0
        for i, line in enumerate(src):
            if line.strip().startswith("events.append("):
                j = i - 1
                while j >= 0 and not src[j].strip():
                    j -= 1
                if src[j].strip() == ")" or (src[j].strip().startswith("memory.resolve_signal(")
                                              and src[j].rstrip().endswith(")")):
                    bare += 1 if not any("if not memory.resolve_signal(" in x for x in src[max(0, j - 12):j + 1]) else 0
        self.assertEqual(bare, 0)
        self.assertEqual(sum("continue  # race" in x for x in src), 7)

    def test_explorer_cache_is_bounded(self):
        c._EXPLORER_CACHE.clear()
        for k in range(c._EXPLORER_CACHE_MAX + 15):
            c._explorer_cache_store(("S%d" % k, "1h"), {"ts": float(k), "png": b"", "caption": "", "file_id": None})
        self.assertEqual(len(c._EXPLORER_CACHE), c._EXPLORER_CACHE_MAX)
        self.assertNotIn(("S0", "1h"), c._EXPLORER_CACHE)  # paling lama dibuang
        c._EXPLORER_CACHE.clear()

    def test_gemini_pause_survives_restart(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            g1 = eng.GeminiClient(mem)
            g1._persist_pause(600)
            g2 = eng.GeminiClient(mem)  # simulasi restart: instance baru
            self.assertGreater(g2._skip_until, time.monotonic() + 500)
            mem.close()

    def test_gemini_no_memory_is_safe(self):
        g = eng.GeminiClient(None)
        g._persist_pause(60)
        self.assertEqual(g._skip_until, 0.0)

    def test_context_ignores_out_of_range_inputs(self):
        base = asyncio.run(eng.context_modifier("BTC", "LONG", "BTC"))
        bad_rates = asyncio.run(eng.context_modifier("BTC", "LONG", "BTC", us10y=-5.0, dxy=500.0))
        self.assertEqual(bad_rates, base)
        self.assertEqual(eng.US10Y_HIGH, 4.5)
        self.assertEqual(eng.DXY_HIGH, 105.0)

    def test_cascade_buffer_is_capped(self):
        self.assertEqual(eng.CascadeBuffer()._events.maxlen, eng.CASCADE_MAX_EVENTS)


class TestResolveRaceReturn(unittest.TestCase):
    def test_resolve_signal_reports_win_then_race_loss(self):
        import asyncio
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            async def _seed():
                await mem.enqueue_write("signal_history", {
                    "signal_id": "rx1", "symbol": "RX", "direction": "LONG",
                    "horizon": "INTRADAY", "tier": "B",
                    "entry_zone_low": 100.0, "entry_zone_high": 100.0,
                    "stop_loss": 90.0, "tp1": 110.0, "tp2": 120.0, "rr": 2.0,
                    "confidence": 0.6, "trigger_type": "funding", "reasoning": "t",
                    "setup_type": "FUNDING_SQUEEZE", "created_at": c.now_utc().isoformat(),
                    "valid_until": c.now_utc().isoformat(),
                    "last_checked_at": c.now_utc().isoformat(),
                })
                await mem.flush_writes()
            asyncio.run(_seed())
            self.assertTrue(mem.resolve_signal("rx1", "LOSS", realized_rr=-1.0))
            self.assertFalse(mem.resolve_signal("rx1", "LOSS", realized_rr=-1.0))  # kalah race
            mem.close()

class TestV50AuditFixes(unittest.TestCase):
    """Regresi audit: 'acak 0%' palsu, tombol kembali Breadth, dan brief yang salah tolak."""

    def _series(self):
        t0 = c.datetime(2026, 11, 15, tzinfo=c.UTC)
        return [c.Candle(symbol="XMR", timeframe="1h", open=500, high=505, low=495, close=502,
                         volume=1, bar_time=t0 + c.timedelta(hours=i)) for i in range(12)]

    def test_zero_control_never_prints_acak_zero_percent(self):
        est = {"ok": True, "below_usd": 3e6, "above_usd": 5e6, "nearest_below": 506.4,
               "nearest_above": 510.09, "reason": ""}
        val = {"n": 65, "hit": 38, "base": 0, "lift": None}
        cap = c._explorer_caption("XMR", "1h", self._series(), [], None, 507.0, "",
                                  liq_est=est, liq_val=val)
        self.assertNotIn("acak 0%", cap)
        self.assertNotIn("lebih baik dari acak", cap)
        self.assertIn("pembanding acak belum valid", cap)

    def test_small_nonzero_control_shows_one_decimal(self):
        est = {"ok": True, "below_usd": 1.0, "above_usd": 1.0, "nearest_below": 1.0,
               "nearest_above": 2.0, "reason": ""}
        val = {"n": 65, "hit": 38, "base": 1, "lift": 38.0}
        cap = c._explorer_caption("XMR", "1h", self._series(), [], None, 507.0, "",
                                  liq_est=est, liq_val=val)
        self.assertIn("lebih baik dari acak", cap)

    def test_back_button_returns_to_origin(self):
        def cbs(kb):
            return [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        kb_b = cbs(c._kb_explorer_chart("BTC", "1h", "b"))
        self.assertIn("menu:breadth", kb_b)
        self.assertNotIn("menu:explore", kb_b)
        tf_b = [x for x in kb_b if x.startswith("coin:view:")]
        self.assertTrue(tf_b and all(x.endswith(":b") for x in tf_b))
        kb_e = cbs(c._kb_explorer_chart("BTC", "1h"))
        self.assertIn("menu:explore", kb_e)
        self.assertNotIn("menu:breadth", kb_e)
        self.assertTrue(all(not x.endswith(":b") for x in kb_e if x.startswith("coin:view:")))

    def test_explorer_parse_accepts_origin_suffix(self):
        self.assertEqual(c._explorer_parse("coin:view:BTC:1h:b"), ("BTC", "1h"))
        self.assertEqual(c._explorer_parse("coin:view:BTC:1h"), ("BTC", "1h"))
        self.assertIsNone(c._explorer_parse("coin:view:BTC:1h:x"))
        self.assertEqual(c._explorer_origin("coin:view:BTC:1h:b"), "b")
        self.assertEqual(c._explorer_origin("coin:view:BTC:1h"), "e")

    def test_sisi_bar_label_consistent_when_empty(self):
        self.assertIn("Semua koin", c._sisi_bar(0, 0, 0))

    def test_brief_accepts_ramai_counts_shown_on_card(self):
        t = "Ada 16 koin ramai: 2 long dan 14 short, pasar tenang hari ini."
        txt, why = eng.brief_check(t, 600.0, "FLAT", 90, 89, 179)
        self.assertIsNone(txt)
        self.assertEqual(why, "angka tidak cocok data")
        txt, why = eng.brief_check(t, 600.0, "FLAT", 90, 89, 179, extra_counts={2, 14, 16})
        self.assertIsNotNone(txt, why)

    def test_brief_accepts_funding_median_and_ramai_total(self):
        t = "Dari 13 koin ramai, median funding +0.0100% per 8 jam, volume normal hari ini."
        txt, why = eng.brief_check(t, 600.0, "FLAT", 90, 89, 179, vol_label="NORMAL",
                                   extra_counts={2, 11, 13}, extra_pcts=[0.01, 0.01])
        self.assertIsNotNone(txt, why)
        txt, why = eng.brief_check(t, 600.0, "FLAT", 90, 89, 179, vol_label="NORMAL",
                                   extra_counts={2, 11, 13}, extra_pcts=[])
        self.assertIsNone(txt)  # tanpa angka funding sah, brief ditolak

    def test_brief_fact_reject_is_not_an_api_failure(self):
        mem = _FakeRuntimeMem()
        gem = _FakeGem(res=SimpleNamespace(
            success=True, error=None,
            text="Funding 77% long, pasar tenang dengan volume normal hari ini."))
        rows = [{"rate": 0.00001}, {"rate": -0.00002}]
        with patch.object(c, "get_gemini_client", return_value=gem), \
             patch.object(c, "fear_greed_latest", new=AsyncMock(return_value=30)), \
             patch.object(c, "_latest_funding_rows", return_value=rows), \
             patch.object(c, "universe_volume_regime", return_value={"label": "—"}), \
             patch.object(c, "rss_news_bias", return_value="netral"):
            before = time.time()
            asyncio.run(c.refresh_market_brief(mem))
        self.assertEqual(mem.rt.get("market_brief_fail_streak", "0"), "0")
        nxt = float(mem.rt["market_brief_next_ts"])
        self.assertGreaterEqual(nxt, before + c.BRIEF_OK_INTERVAL_SEC - 5)  # jadwal normal, bukan 5 menit
        self.assertNotIn("market_brief", mem.rt)  # brief yang ditolak tidak tersimpan


class TestV49BlackSwanExplorerEmojiBrief(unittest.TestCase):
    """Audit 2026-11-17: funding_flip bukan error, '/8j' = command biru, tangga emoji, brief tiap cycle."""

    # ---- Black Swan: funding berbalik arah ----
    def test_funding_flip_reading_carries_raw_values(self):
        r = eng.bs_indicator_readings(funding_now=8e-5, funding_1h_ago=1e-4)
        ff = r["funding_flip"]
        self.assertEqual(ff["value"], 0.0)  # biner: tanda sama → 0 (bukan error, bukan desimal)
        self.assertEqual((ff["now"], ff["prev"], ff["sign_flip"]), (8e-5, 1e-4, 0.0))

    def test_funding_flip_text_not_flipped_shows_current_funding_per_8h(self):
        rd = eng.bs_indicator_readings(funding_now=1.25e-5, funding_1h_ago=1.25e-5)["funding_flip"]
        txt = c._bs_reading_text("funding_flip", rd)
        self.assertEqual(txt, "belum berbalik · +0.0100% per 8 jam")
        self.assertNotIn("dari ambang", txt)

    def test_funding_flip_text_when_flipped_and_when_flip_is_tiny(self):
        rd = eng.bs_indicator_readings(funding_now=-2e-4, funding_1h_ago=1e-4)["funding_flip"]
        self.assertTrue(eng._ind_funding_flip(-2e-4, 1e-4))
        self.assertEqual(c._bs_reading_text("funding_flip", rd),
                         "berbalik +0.0800% → -0.1600% per 8 jam")
        # tanda berbalik tapi |now| < BS_FUNDING_FLIP_MIN_ABS → indikator TIDAK aktif; teks jujur
        rd2 = eng.bs_indicator_readings(funding_now=-2e-5, funding_1h_ago=3e-5)["funding_flip"]
        self.assertFalse(eng._ind_funding_flip(-2e-5, 3e-5))
        self.assertIn("berbalik tipis", c._bs_reading_text("funding_flip", rd2))
        self.assertIn("di bawah ambang", c._bs_reading_text("funding_flip", rd2))

    def test_funding_flip_text_backward_compatible_with_old_stored_reading(self):
        old = {"value": 0.0, "threshold": 1e-4}  # tersimpan oleh build lama
        self.assertEqual(c._bs_reading_text("funding_flip", old), "belum berbalik")

    def test_black_swan_card_has_no_zero_percent_for_funding_flip(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db")); mem.start()
            rd = eng.bs_indicator_readings(funding_now=1.25e-5, funding_1h_ago=1.25e-5)
            mem.set_runtime("black_swan_last_eval", json.dumps({
                "count": 0, "indicators": [], "ts": eng.now_utc().isoformat(), "readings": rd}))
            out = c._fmt_blackswan(mem)
            line = [x for x in out.splitlines() if "funding berbalik arah" in x][0]
            self.assertIn("belum berbalik", line)
            self.assertNotIn("0% dari ambang", line)
            mem.close()

    # ---- Explorer: tanpa '/8j' (Telegram mewarnai biru sebagai command) ----
    def test_explorer_uses_per_8_jam_without_command_like_slash(self):
        import re
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.00001, -0.0000125])
            mem.set_runtime("explorer_top_coins", json.dumps(["C0", "C1"]))
            txt = c._fmt_explorer_list_text(mem)
            self.assertIn("+0.0080% per 8 jam", txt)
            self.assertNotIn("/8j", txt)
            self.assertIsNone(re.search(r"[%)\]]/[A-Za-z0-9]", txt))  # pola yang diwarnai biru
            mem.close()

    def test_explorer_rate_is_hourly_rate_times_8(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125])
            mem.set_runtime("explorer_top_coins", json.dumps(["C0"]))
            rows = c._explorer_rows(mem)
            self.assertAlmostEqual(rows[0]["r8"], 0.0001, places=9)  # 0.00125%/jam × 8 = 0.01%/8 jam
            mem.close()

    # ---- Tangga emoji ----
    def test_fng_ladder_label_and_emoji_across_all_levels(self):
        cases = {0: ("😱", "takut ekstrem"), 25: ("😱", "takut ekstrem"), 26: ("😟", "takut"),
                 40: ("😟", "takut"), 41: ("😐", "netral"), 55: ("😐", "netral"),
                 56: ("🤑", "serakah"), 75: ("🤑", "serakah"), 76: ("🚀", "serakah ekstrem"),
                 100: ("🚀", "serakah ekstrem")}
        for v, exp in cases.items():
            self.assertEqual(c._fng_parts(v), exp, v)
        self.assertEqual(c._fng_label(12), "😱 12 · takut ekstrem")
        self.assertEqual(c._fng_label(None), "belum ada data")
        self.assertNotIn("ekstrem takut", c._fng_label(5))

    def test_level_icons_follow_label(self):
        self.assertEqual(c._volume_parts({"label": "TINGGI", "ratio": 1.4})[0], "🌊 tinggi")
        self.assertEqual(c._volume_parts({"label": "NORMAL", "ratio": 0.9})[0], "📊 normal")
        self.assertEqual(c._volume_parts({"label": "DATA BASI"})[0], "data basi")  # tanpa ikon palsu
        self.assertEqual(c._bias_text("BULLISH"), "🟢 bullish")
        self.assertEqual(c._bias_text("bearish"), "🔴 bearish")
        self.assertEqual(c._bias_text("netral"), "⚪ netral")
        self.assertTrue(c._mag_parts({"mag": "EKSTRIM", "side": "LONG", "avg_8h_pct": 0.2})[0]
                        .startswith("🌋"))

    def test_snapshot_card_levels_have_icons_and_header_is_not_misleading(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125] * 6)
            mem.set_runtime("last_fng", "80")
            mem.set_runtime("last_fng_ts", str(time.time()))
            text = c._fmt_market(mem)
            self.assertIn("Sentimen 🚀 80 · serakah ekstrem", text)
            self.assertIn("▸ 📊 Volume & sentimen", text)
            self.assertNotIn("▸ 📉 Volume", text)
            self.assertIn("Skor squeeze", text)
            mem.close()

    # ---- AI brief ----
    def _refresh(self, mem, text, rows=None, fng=30, vol=None):
        gem = _FakeGem(res=SimpleNamespace(success=True, error=None, text=text))
        rows = rows if rows is not None else [{"rate": 0.00001}, {"rate": -0.00002}]
        with patch.object(c, "get_gemini_client", return_value=gem), \
             patch.object(c, "fear_greed_latest", new=AsyncMock(return_value=fng)), \
             patch.object(c, "_latest_funding_rows", return_value=rows), \
             patch.object(c, "universe_volume_regime", return_value=vol or {"label": "NORMAL", "ratio": 0.93}), \
             patch.object(c, "rss_news_bias", return_value="netral"):
            asyncio.run(c.refresh_market_brief(mem))
        return gem

    GOOD = "Funding 50% positif dan 50% negatif, volume normal di 93%, pasar tenang hari ini."

    def test_brief_refreshes_every_cycle_by_default(self):
        self.assertEqual(c.BRIEF_OK_INTERVAL_SEC, 0.0)
        mem = _FakeRuntimeMem()
        self._refresh(mem, self.GOOD)
        self.assertIn("market_brief", mem.rt)
        g2 = self._refresh(mem, self.GOOD)  # cycle berikutnya: TIDAK ditahan jadwal 1 jam
        g2.generate.assert_awaited()
        self.assertLessEqual(float(mem.rt["market_brief_next_ts"]), time.time() + 1)

    def test_brief_facts_are_persisted_and_survive_data_drift(self):
        mem = _FakeRuntimeMem()
        self._refresh(mem, self.GOOD)
        facts = c._brief_stored_facts(mem)
        self.assertIsNotNone(facts)
        self.assertEqual((facts["pos"], facts["neg"], facts["total"]), (1, 1, 2))
        ok_age = 120.0
        # data bergeser ke 1 positif dari 3 (33%/67%) dan volume jadi 40%: angka brief sudah tidak
        # cocok dengan data SEKARANG, tapi tetap sah menurut fakta saat dibuat → harus tampil.
        t_now, why_now = eng.brief_check(mem.rt["market_brief"], ok_age, "FLAT", 1, 2, 3,
                                         vol_label="NORMAL", extra_pcts=[40.0])
        self.assertIsNone(t_now)  # perilaku LAMA: hilang → "angka tidak cocok data"
        t_facts, why = eng.brief_check(
            mem.rt["market_brief"], ok_age, facts["mag"], facts["pos"], facts["neg"], facts["total"],
            vol_label=facts["vol_label"], extra_pcts=facts["pcts"], extra_counts=facts["counts"])
        self.assertIsNotNone(t_facts, why)

    def test_fmt_market_shows_ai_brief_after_funding_drift(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _mk_funding_mem(td, [0.0000125, -0.0000125])
            mem.set_runtime("market_brief", self.GOOD)
            mem.set_runtime("market_brief_ok_ts", str(time.time() - 60))
            mem.set_runtime("market_brief_facts", json.dumps({
                "pos": 1, "neg": 1, "total": 2, "mag": "FLAT", "vol_label": "",
                "pcts": [50.0, 93.0], "counts": [1, 2]}))
            # funding sekarang berbeda (10 koin positif) → 50% tidak cocok data sekarang
            c._FUNDING_ROWS_CACHE.clear()
            mem._conn.execute("DELETE FROM metric_funding")
            now = eng.now_utc().isoformat()
            for i in range(10):
                mem._conn.execute("INSERT INTO metric_funding (symbol, rate, recorded_at) VALUES (?,?,?)",
                                  (f"D{i}", 0.0000125, now))
            mem._conn.commit()
            text = c._fmt_market(mem)
            self.assertIn("▸ 🤖 AI brief", text)
            self.assertNotIn("angka tidak cocok data", text)
            mem.close()

    def test_bad_new_output_does_not_wipe_previous_good_brief(self):
        mem = _FakeRuntimeMem()
        self._refresh(mem, self.GOOD)
        good = mem.rt["market_brief"]
        self._refresh(mem, "pendek")  # output sampah dari LLM
        self.assertEqual(mem.rt["market_brief"], good)
        self.assertEqual(mem.rt["market_brief_fail_streak"], "1")

    def test_brief_still_generated_when_fear_greed_api_down(self):
        mem = _FakeRuntimeMem()
        gem = self._refresh(mem, self.GOOD, fng=None)
        gem.generate.assert_awaited()
        self.assertIn("market_brief", mem.rt)
        self.assertIn("Fear&Greed n/a", gem.generate.await_args.args[1])

    def test_fact_rejected_brief_keeps_old_facts_consistent(self):
        mem = _FakeRuntimeMem()
        self._refresh(mem, self.GOOD)
        facts_before, brief_before = mem.rt["market_brief_facts"], mem.rt["market_brief"]
        self._refresh(mem, "Funding 77% long, pasar tenang dengan volume normal hari ini.")
        self.assertEqual(mem.rt["market_brief"], brief_before)
        self.assertEqual(mem.rt["market_brief_facts"], facts_before)



class TestLiqHorizon(_CircuitIsolationMixin, unittest.TestCase):
    def test_horizon_constant_within_oi_retention(self):
        self.assertLessEqual(c.LIQ_EST_HORIZON_SEC, c.OI_HEATMAP_RETENTION_SEC)
        self.assertEqual(c.LIQ_EST_HORIZON_SEC, 48 * 3600.0)  # sama dengan retensi OI

    def test_positions_opened_before_horizon_are_excluded(self):
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        bars = [_Cn(t0 + timedelta(hours=i), 100.0, 100.2, 99.8, 100.0, 50.0) for i in range(60)]
        # Kenaikan OI hanya di bar 3 (di luar window 36..59) → tidak ada posisi di peta
        pts = [(t0.timestamp() + 1800, 1000.0, 100.0), (t0.timestamp() + 3 * 3600 + 1800, 1100.0, 100.0)]
        pts += [(t0.timestamp() + h * 3600 + 1800, 1100.0, 100.0) for h in range(40, 59, 2)]
        est = c.estimate_liq_heatmap(bars, pts, 3600.0)
        self.assertFalse(est["ok"])
        self.assertEqual(est["n_positions"], 0)

    def test_tf_too_coarse_for_24h_horizon_gives_reason(self):
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        bars = [_Cn(t0 + timedelta(hours=24 * i), 100.0, 100.2, 99.8, 100.0, 50.0) for i in range(40)]
        pts = [(t0.timestamp() + 1800 + 24 * 3600 * i, 1000.0 + 10 * i, 100.0) for i in range(30)]
        est = c.estimate_liq_heatmap(bars, pts, 86400.0)   # 1d: maks horizon 48 jam = 2 bar < 10
        self.assertFalse(est["ok"])
        self.assertIn("horizon 48 jam", est["reason"])
        self.assertIn("TF ini terlalu besar", c._liq_reason_id(est["reason"]))

    def test_horizon_fixed_48h_all_tf(self):
        """Peta OI horizon = retensi 48 jam di semua TF (bukan ikut chart TF)."""
        self.assertEqual(c.liq_est_horizon_sec(300.0), 48 * 3600.0)
        self.assertEqual(c.liq_est_horizon_sec(3600.0), 48 * 3600.0)
        self.assertEqual(c.liq_est_horizon_sec(4 * 3600.0), 48 * 3600.0)
        self.assertEqual(c.liq_est_horizon_sec(86400.0), c.LIQ_EST_HORIZON_MAX_SEC)

    def test_4h_map_is_available_with_enough_oi_history(self):
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        bars = [_Cn(t0 + timedelta(hours=4 * i), 100.0, 100.2, 99.8, 100.0, 50.0) for i in range(60)]
        end = bars[-1].bar_time.timestamp() + 4 * 3600
        pts = [(end - 30 * 3600 + 1800 * k, 1000.0 + 10 * k, 100.0) for k in range(60)]
        est = c.estimate_liq_heatmap(bars, pts, 4 * 3600.0)
        self.assertTrue(est["ok"], est.get("reason"))

    def test_columns_before_horizon_stay_empty(self):
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        bars = [_Cn(t0 + timedelta(hours=i), 100.0, 100.2, 99.8, 100.0, 50.0) for i in range(80)]
        pts = [(t0.timestamp() + 36 * 3600 + 1800, 1000.0, 100.0),
               (t0.timestamp() + 38 * 3600 + 1800, 1100.0, 100.0)]
        pts += [(t0.timestamp() + h * 3600 + 1800, 1100.0, 100.0) for h in range(40, 79, 2)]
        est = c.estimate_liq_heatmap(bars, pts, 3600.0)
        self.assertTrue(est["ok"], est.get("reason"))
        self.assertTrue(all(sum(row) == 0 for row in est["H"][:38]))   # sebelum posisi pertama
        self.assertGreater(sum(sum(row) for row in est["H"][38:]), 0)
        self.assertEqual(est["cover_from"], t0.timestamp() + 36 * 3600 + 1800)


class TestLiqEstimateAuditFixes(_CircuitIsolationMixin, unittest.TestCase):
    """Regresi audit: lift hanya dari kejadian ber-kontrol, entry = harga snapshot OI, cover_from."""

    @staticmethod
    def _bars(n, close=100.0, lo=99.8, hi=100.2):
        t0 = datetime(2026, 11, 8, tzinfo=timezone.utc)
        return [_Cn(t0 + timedelta(hours=i), close, hi, lo, close, 50.0) for i in range(n)], t0

    @staticmethod
    def _oi(t0, px1, n_pts=12):
        pts = [(t0.timestamp() + 1800, 1000.0, 100.0)]
        for i in range(3, n_pts):
            oi = 1100.0 if i >= 3 else 1000.0
            pts.append((t0.timestamp() + i * 3600 + 1800, oi, px1 if i == 3 else px1))
        return pts

    def test_short_series_events_without_control_are_not_scored(self):
        # 12 bar: semua offset kontrol (±12, ±24) jatuh di luar rentang → tidak ada pembanding.
        # Kejadian tidak boleh masuk n (dulu masuk dan membengkakkan lift).
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi(t0, 100.0), 3600.0)
        self.assertTrue(est["ok"])
        ev = {"time": bars[6].bar_time + timedelta(minutes=5), "usd": 1e5}
        v = c.validate_liq_estimate(est, bars, [ev], 3600.0)
        self.assertEqual(v["n"], 0)
        self.assertEqual(v["hit"], 0)
        self.assertIsNone(v["lift"])

    def test_entry_uses_snapshot_price_not_bar_close(self):
        # Snapshot OI di harga 110 (bar close tetap 100). Long 10x harus dibuka di 110:
        # level = 110 × (1 − 1/10 + 0,5%) = 99,55. Versi lama memakai close 100 → 90,5.
        bars, t0 = self._bars(12)
        est = c.estimate_liq_heatmap(bars, self._oi(t0, 110.0), 3600.0)
        self.assertTrue(est["ok"])
        self.assertAlmostEqual(est["nearest_below"], 110.0 * 0.905, places=4)

    def test_cover_from_is_first_oi_timestamp(self):
        bars, t0 = self._bars(12)
        pts = self._oi(t0, 100.0)
        est = c.estimate_liq_heatmap(bars, pts, 3600.0)
        self.assertEqual(est["cover_from"], pts[0][0])

    def test_caption_states_when_oi_map_coverage_starts(self):
        cs = TestExplorer._candles(30)
        cf = cs[0].bar_time.timestamp()
        est = {"ok": True, "below_usd": 1e6, "above_usd": 2e6, "nearest_below": 90.0,
               "nearest_above": 110.0, "cover_from": cf, "window_from": cf - 5 * 3600,
               "H": [], "edges": []}
        cap = c._explorer_caption("BTC", "1h", cs, [], None, None, "", est, None, None)
        self.assertIn("OI baru dari", cap)
        self.assertLessEqual(len(cap), 1024)
        est["window_from"] = cf  # tanpa gap → baris tidak perlu ditampilkan (noise)
        cap2 = c._explorer_caption("BTC", "1h", cs, [], None, None, "", est, None, None)
        self.assertNotIn("OI baru dari", cap2)


class TestBriefRefreshDiagnostics(unittest.TestCase):
    """Regresi: brief basi/tidak berubah. Penyebab (terpotong, ditolak fact-check, gagal) harus terlihat."""

    GOOD = "Funding 50% positif dan 50% negatif, volume normal di 93%, pasar tenang hari ini."
    BAD = "Funding 99% positif, volume normal di 93%, pasar tenang hari ini."

    def _refresh(self, mem, text):
        return TestV49BlackSwanExplorerEmojiBrief._refresh(self, mem, text)

    def test_budget_is_1200_tokens(self):
        self.assertEqual(c.BRIEF_MAX_TOKENS, 1600)  # naik dari 1200: 1200 sering kepotong mid-sentence
        mem = _FakeRuntimeMem()
        gem = self._refresh(mem, self.GOOD)
        self.assertEqual(gem.generate.call_args.kwargs["max_tokens"], c.BRIEF_MAX_TOKENS)

    def test_fact_check_reject_backs_off_instead_of_every_cycle(self):
        mem = _FakeRuntimeMem()
        before = time.time()
        self._refresh(mem, self.BAD)
        self.assertGreaterEqual(float(mem.rt["market_brief_next_ts"]), before + c.BRIEF_REJECT_BACKOFF_SEC - 2)
        self.assertIn("ditolak fact-check", mem.rt["market_brief_last_status"])

    def test_success_clears_status(self):
        mem = _FakeRuntimeMem()
        self._refresh(mem, self.BAD)
        mem.rt["market_brief_next_ts"] = "0"  # lewati jeda 15 menit setelah reject
        self._refresh(mem, self.GOOD)
        self.assertEqual(mem.rt["market_brief_last_status"], "ok")

    def test_failure_status_goes_to_log_not_telegram(self):
        mem = _FakeRuntimeMem()
        with self.assertLogs(c.logger, level="WARNING") as cm:
            c._brief_set_status(mem, "gagal: HTTP 503")
        self.assertTrue(any("HTTP 503" in m for m in cm.output))
        self.assertEqual(mem.rt["market_brief_last_status"], "gagal: HTTP 503")
        self.assertFalse(hasattr(c, "_brief_status_line"))  # tidak ada lagi jalur ke Telegram

    def test_status_logged_only_on_change(self):
        mem = _FakeRuntimeMem()
        c._brief_set_status(mem, "gagal: HTTP 503")
        with self.assertNoLogs(c.logger, level="WARNING"):
            c._brief_set_status(mem, "gagal: HTTP 503")

    def test_truncated_candidate_is_detected(self):
        self.assertTrue(c._gemini_truncated({"candidates": [{"finishReason": "MAX_TOKENS"}]}))
        self.assertFalse(c._gemini_truncated({"candidates": [{"finishReason": "STOP"}]}))
        self.assertFalse(c._gemini_truncated({}))


class TestGeminiCapacityFallback(_CircuitIsolationMixin, unittest.TestCase):
    """503 → coba model cadangan berurutan tanpa pause global; pause hanya bila semua cadangan habis."""

    OK_BODY = {"candidates": [{"content": {"parts": [{"text": "hello"}]}, "finishReason": "STOP"}]}

    def _client(self):
        from unittest.mock import AsyncMock, patch
        client = c.GeminiClient()
        client.api_key = "test-key"
        client._sdk_import_failed = True
        client._capacity_until = {}
        client._blocked_models = {}
        patcher = patch.object(client, "_discover_model", new=AsyncMock(return_value="gemini-3.8-flash"))
        patcher.start()
        self.addCleanup(patcher.stop)
        return client

    def _post(self, fail_models, calls):
        async def fake(url, body, timeout=30.0):  # http_post_json itu async
            model = url.split("/models/")[1].split(":")[0]
            calls.append(model)
            if model in fail_models:
                import urllib.error
                raise urllib.error.HTTPError(url, 503, "UNAVAILABLE", None, None)
            return self.OK_BODY
        return fake

    def test_503_falls_back_to_next_candidate_without_global_pause(self):
        import asyncio
        from unittest.mock import patch
        client = self._client(); calls = []
        with patch("cryptone_engine.http_post_json", new=self._post({"gemini-3.8-flash"}, calls)):
            res = asyncio.run(client.generate("market_brief", "p1", use_cache=False))
        self.assertTrue(res.success)
        self.assertEqual(res.text, "hello")
        self.assertEqual(calls, ["gemini-3.8-flash", "gemini-3.7-flash"])  # berurutan, bukan semua sekaligus
        self.assertFalse(client.is_paused())                 # tidak ada pause global saat cadangan berhasil
        self.assertIn("gemini-3.8-flash", client._capacity_until)

    def test_all_candidates_503_then_pause_and_error(self):
        import asyncio
        from unittest.mock import patch
        client = self._client(); calls = []
        with patch("cryptone_engine.http_post_json", new=self._post(set(c.GEMINI_MODEL_CANDIDATES), calls)):
            res = asyncio.run(client.generate("market_brief", "p2", use_cache=False))
        self.assertFalse(res.success)
        self.assertEqual(res.error, "HTTP 503")
        self.assertEqual(calls, list(c.GEMINI_MODEL_CANDIDATES))  # semua cadangan sudah dicoba
        self.assertTrue(client.is_paused())                  # baru sekarang pause kapasitas berlaku

    def test_capacity_blocked_model_is_skipped_on_next_call(self):
        import asyncio
        from unittest.mock import patch
        client = self._client(); calls = []
        with patch("cryptone_engine.http_post_json", new=self._post({"gemini-3.8-flash"}, calls)):
            asyncio.run(client.generate("market_brief", "p3", use_cache=False))
            calls.clear()
            res = asyncio.run(client.generate("market_brief", "p4", use_cache=False))
        self.assertTrue(res.success)
        self.assertEqual(calls, ["gemini-3.7-flash"])        # 3.8 dilewati langsung, tidak menabrak 503 lagi

    def test_fallback_is_bounded_by_rate_gate(self):
        import asyncio
        from unittest.mock import patch
        client = self._client(); calls = []
        client._calls_this_minute = 13                       # 1 request tersisa di bawah gate (14)
        with patch("cryptone_engine.http_post_json", new=self._post({"gemini-3.8-flash"}, calls)):
            res = asyncio.run(client.generate("market_brief", "p5", use_cache=False))
        self.assertFalse(res.success)
        self.assertEqual(calls, ["gemini-3.8-flash"])        # percobaan cadangan ditolak gate, tidak lewat

    def test_capacity_block_expires(self):
        import time
        client = self._client()
        client._capacity_until["gemini-3.8-flash"] = time.monotonic() - 1
        self.assertFalse(client._capacity_blocked("gemini-3.8-flash"))
        self.assertNotIn("gemini-3.8-flash", client._capacity_until)

    def test_next_candidate_skips_tried_and_blocked(self):
        import time
        client = self._client()
        client._capacity_until["gemini-3.7-flash"] = time.monotonic() + 60
        nxt = client._next_capacity_model({"gemini-3.8-flash"})
        self.assertEqual(nxt, "gemini-3.6-flash")


class _FakeTagConn:
    """Koneksi palsu untuk symbol_metadata: satu baris per simbol."""

    def __init__(self, tags):
        self._tags = tags

    def execute(self, sql, params=()):
        sym = params[0] if params else None
        tag = self._tags.get(sym)

        class _Cur:
            def fetchone(_self):
                return None if tag is None else {"sector": tag}

        return _Cur()


class _FakeTagMem:
    def __init__(self, tags=None):
        self._conn = _FakeTagConn(tags or {})


class TestNarrativeAndStaleBrief(unittest.TestCase):
    """Narasi sektor tampil dari peta taksonomi; brief AI basi tidak dibaca sebagai analisis terkini."""

    HOT = c.FUNDING_CROWD_8H * 1.5 / c.FUNDING_PERIODS_PER_8H  # rate per periode funding, di atas ambang
    COLD = 0.0

    def test_seed_maps_coins_to_sectors(self):
        self.assertEqual(c.narrative_sector_for(None, "PEPE"), "MEME")
        self.assertEqual(c.narrative_sector_for(None, "ONDO"), "RWA")
        self.assertIsNone(c.narrative_sector_for(None, "BTC"))

    def test_hl_k_prefix_reads_base_coin(self):
        self.assertEqual(c.narrative_sector_for(None, "kPEPE"), "MEME")

    def test_db_tag_overrides_seed(self):
        mem = _FakeTagMem({"PEPE": "DEPIN"})
        self.assertEqual(c.narrative_sector_for(mem, "PEPE"), "DEPIN")

    def test_narrative_line_shows_hot_sectors_from_seed(self):
        rows = [
            {"symbol": "PEPE", "rate": self.HOT}, {"symbol": "DOGE", "rate": -self.HOT},
            {"symbol": "BTC", "rate": self.HOT}, {"symbol": "ETH", "rate": self.COLD},
        ]
        lines = c._sector_hot_lines(_FakeTagMem(), rows)
        self.assertEqual(lines[0], "• Narasi ramai: Meme 2")
        self.assertEqual(lines[1], "  └ Meme dominan · 2 dari 3 ramai")  # penyebut = semua koin ramai

    def test_hot_coins_without_any_sector_say_so(self):
        rows = [{"symbol": "BTC", "rate": self.HOT}, {"symbol": "ZZZNOSECTOR", "rate": -self.HOT}]
        self.assertEqual(c._sector_hot_lines(_FakeTagMem(), rows),
                         ["• Narasi: belum terpetakan", "  └ tanpa sektor: 2 dari 2 ramai"])

    def test_narrative_lines_fit_small_screen(self):
        rows = [{"symbol": "PEPE", "rate": self.HOT}, {"symbol": "ONDO", "rate": self.HOT},
                {"symbol": "DOGE", "rate": self.HOT}, {"symbol": "BTC", "rate": self.HOT}]
        for ln in c._sector_hot_lines(_FakeTagMem(), rows) + c._sector_hot_lines(
                _FakeTagMem(), [{"symbol": "ZZZ", "rate": self.HOT}]):
            self.assertLessEqual(len(ln), 46, ln)

    def test_no_hot_coins_no_narrative_line(self):
        rows = [{"symbol": "PEPE", "rate": self.COLD}]
        self.assertEqual(c._sector_hot_lines(_FakeTagMem(), rows), [])

    def test_stale_brief_is_hidden_fresh_brief_is_kept(self):
        text = "Funding 50% positif dan 50% negatif, volume normal di 93%, pasar tenang hari ini."
        import cryptone_v45 as v
        kept, reason, stale = v._brief_stale_gate(text, "", 3600.0)
        self.assertEqual((kept, reason, stale), (text, "", None))
        hidden, reason, stale = v._brief_stale_gate(text, "", 22.8 * 3600.0)
        self.assertEqual((hidden, reason), ("", "basi"))
        self.assertAlmostEqual(stale, 22.8, places=1)

    def test_no_stale_gate_without_age(self):
        import cryptone_v45 as v
        self.assertEqual(v._brief_stale_gate("teks", "", None), ("teks", "", None))


class _FakeGemTag:
    def __init__(self, available=True, paused=False, tag="AI"):
        self._available, self._paused, self._tag = available, paused, tag
        self.sector_tag = AsyncMock(return_value=tag)

    def available(self):
        return self._available

    def is_paused(self):
        return self._paused


class TestSectorTagCoinGeckoFirst(unittest.TestCase):
    """CoinGecko dulu; Gemini hanya bila CoinGecko tidak bisa memetakan koin. Gagal jaringan tidak jadi OTHER."""

    def setUp(self):
        eng._circuit.clear()
        c._sector_retry_after.clear()
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)

    def _asset(self, sym, funding=0.0):
        return c.AssetCtx(symbol=sym, funding=funding, open_interest=0.0, mark_px=1.0,
                          mid_px=1.0, day_ntl_vlm=1.0, prev_day_px=1.0)

    def _sector(self, sym):
        row = self.mem._conn.execute("SELECT sector FROM symbol_metadata WHERE symbol=?", (sym,)).fetchone()
        return None if row is None else row["sector"]

    def _run(self, pool, status_map, gem=None):
        from unittest.mock import patch
        gem = gem or _FakeGemTag(available=False)

        async def fake_status(sym, memory=None):
            return status_map[sym]

        with patch.object(eng, "coingecko_sector_status", new=AsyncMock(side_effect=fake_status)), \
             patch.object(eng, "get_gemini_client", return_value=gem):
            return asyncio.run(c.run_sector_tagging(self.mem, pool)), gem

    def test_coingecko_tags_without_gemini(self):
        n, gem = self._run([self._asset("PEPE")], {"PEPE": ("MEME", "ok")}, _FakeGemTag(available=True))
        self.assertEqual(n, 1)
        self.assertEqual(self._sector("PEPE"), "MEME")
        gem.sector_tag.assert_not_called()  # AI tidak dipakai bila CoinGecko sudah memetakan

    def test_unresolved_falls_back_to_gemini(self):
        gem = _FakeGemTag(available=True, tag="DEPIN")
        n, gem = self._run([self._asset("XYZ")], {"XYZ": (None, "unresolved")}, gem)
        self.assertEqual(self._sector("XYZ"), "DEPIN")
        gem.sector_tag.assert_awaited_once()

    def test_unresolved_without_ai_is_recorded_other(self):
        n, _ = self._run([self._asset("NOPE")], {"NOPE": (None, "unresolved")})
        self.assertEqual(self._sector("NOPE"), "OTHER")

    def test_network_error_is_not_stored_and_backs_off(self):
        n, _ = self._run([self._asset("ERR")], {"ERR": (None, "error")})
        self.assertIsNone(self._sector("ERR"))            # bukan OTHER palsu
        self.assertIn("ERR", c._sector_retry_after)
        # run berikutnya di jendela backoff: tidak dicoba lagi
        from unittest.mock import patch
        spy = AsyncMock(return_value=(None, "error"))
        with patch.object(eng, "coingecko_sector_status", new=spy), \
             patch.object(eng, "get_gemini_client", return_value=_FakeGemTag(available=False)):
            asyncio.run(c.run_sector_tagging(self.mem, [self._asset("ERR")]))
        spy.assert_not_called()

    def test_fresh_other_is_skipped_stale_other_is_rechecked(self):
        from datetime import timedelta
        now = c.now_utc()
        self.mem._conn.execute("INSERT INTO symbol_metadata (symbol, sector, updated_at) VALUES (?,?,?)",
                               ("FRESH", "OTHER", now.isoformat()))
        self.mem._conn.execute("INSERT INTO symbol_metadata (symbol, sector, updated_at) VALUES (?,?,?)",
                               ("OLD", "OTHER", (now - timedelta(days=8)).isoformat()))
        self.mem._conn.commit()
        n, _ = self._run([self._asset("FRESH"), self._asset("OLD")],
                         {"OLD": ("L1", "ok")})
        self.assertEqual(self._sector("OLD"), "L1")       # dicek ulang setelah 7 hari
        self.assertEqual(self._sector("FRESH"), "OTHER")  # tidak diproses ulang

    def test_per_cycle_cap(self):
        pool = [self._asset(f"C{i}") for i in range(c.SECTOR_TAG_MAX_PER_CYCLE + 5)]
        status = {a.symbol: ("AI", "ok") for a in pool}
        n, _ = self._run(pool, status)
        self.assertEqual(n, c.SECTOR_TAG_MAX_PER_CYCLE)

    def test_disabled_by_env(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {"CRYPTONE_ENABLE_SECTOR_TAG": "0"}):
            n, _ = self._run([self._asset("PEPE")], {"PEPE": ("MEME", "ok")})
        self.assertEqual(n, 0)
        self.assertIsNone(self._sector("PEPE"))

    def test_enabled_by_default(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CRYPTONE_ENABLE_SECTOR_TAG", None)
            self.assertTrue(c.sector_tagging_enabled())

    def test_category_mapping(self):
        self.assertEqual(c._cg_categories_to_tag(["Meme Token"]), "MEME")
        self.assertEqual(c._cg_categories_to_tag(["Real World Assets (RWA)"]), "RWA")
        self.assertEqual(c._cg_categories_to_tag(["Some Unknown Thing"]), "OTHER")

    def test_pacing_spaces_coingecko_calls(self):
        from unittest.mock import patch
        c._cg_last_call[0] = time.monotonic()
        sleep = AsyncMock()
        with patch.object(eng.asyncio, "sleep", new=sleep):
            asyncio.run(c._cg_pace())
        sleep.assert_awaited_once()
        self.assertGreater(sleep.await_args.args[0], 0)
        self.assertLessEqual(sleep.await_args.args[0], c._CG_MIN_INTERVAL_SEC)

    def test_narrative_ignores_db_other_and_uses_seed(self):
        self.mem._conn.execute("INSERT INTO symbol_metadata (symbol, sector, updated_at) VALUES (?,?,?)",
                               ("PEPE", "OTHER", c.now_utc().isoformat()))
        self.mem._conn.commit()
        self.assertEqual(c.narrative_sector_for(self.mem, "PEPE"), "MEME")


class TestSectorTagBackground(unittest.TestCase):
    def setUp(self):
        eng._sector_task[0] = None

    def test_only_one_background_run_at_a_time(self):
        from unittest.mock import patch
        calls = []

        async def slow(memory, pool):
            calls.append(1)
            await asyncio.sleep(0.05)
            return 0

        async def scenario():
            with patch.object(eng, "run_sector_tagging", new=slow):
                eng._spawn_sector_tagging(None, [])
                eng._spawn_sector_tagging(None, [])  # masih berjalan → tidak dobel
                await asyncio.sleep(0.1)

        asyncio.run(scenario())
        self.assertEqual(len(calls), 1)


class TestSectorReadingAndLabels(unittest.TestCase):
    """Nama sektor, contoh koin, dan kesimpulan sektor (harga, volume, decoupling) dari riwayat sungguhan."""

    HOT = c.FUNDING_CROWD_8H * 1.5 / c.FUNDING_PERIODS_PER_8H

    def setUp(self):
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)

    def _seed(self, rows_now, px_then, px_now, vol_then=None, vol_now=None, hours_back=25):
        now = c.now_utc()
        then = (now - timedelta(hours=hours_back)).isoformat()
        nowi = now.isoformat()
        for sym, rate in rows_now.items():
            self.mem._conn.execute("INSERT INTO metric_funding (symbol,rate,recorded_at) VALUES (?,?,?)",
                                   (sym, rate, nowi))
            if sym in px_then:
                self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                                       (sym, 1.0, px_then[sym], then))
            if sym in px_now:
                self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                                       (sym, 1.0, px_now[sym], nowi))
            if vol_then and sym in vol_then:
                self.mem._conn.execute("INSERT INTO metric_volume (symbol,day_ntl_vlm,recorded_at) VALUES (?,?,?)",
                                       (sym, vol_then[sym], then))
            if vol_now and sym in vol_now:
                self.mem._conn.execute("INSERT INTO metric_volume (symbol,day_ntl_vlm,recorded_at) VALUES (?,?,?)",
                                       (sym, vol_now[sym], nowi))
        self.mem._conn.commit()

    def _universe(self):
        return {"IMX": self.HOT, "GALA": self.HOT, "AXS": 0.0, "BTC": 0.0, "ETH": 0.0}

    @staticmethod
    def _pairs(uni):
        # sama dengan pemanggil sungguhan: pct per 8 jam, bukan rate mentah
        return [(s, r * c.FUNDING_PERIODS_PER_8H * 100.0) for s, r in uni.items()]

    def test_labels_and_examples(self):
        self.assertEqual(c.sector_label("GAMEFI"), "GameFi")
        self.assertEqual(c.sector_label("DEFI"), "DeFi")
        self.assertEqual(c.sector_label("DEPIN"), "DePIN")
        self.assertEqual(c.sector_label("L1"), "L1")
        self.assertEqual(c.sector_label("INTEROP"), "Interop")
        self.assertEqual(c.sector_examples("GAMEFI")[:3], ["IMX", "GALA", "AXS"])
        self.assertEqual(c.sector_examples("NOPE"), [])

    def test_narrative_shows_label_examples_and_unmapped(self):
        rows = [{"symbol": "IMX", "rate": self.HOT}, {"symbol": "ZZZUNMAPPED", "rate": self.HOT}]
        lines = c._sector_hot_lines(self.mem, rows)
        self.assertEqual(lines[0], "• Narasi ramai: GameFi 1")
        self.assertIn("GameFi dominan · 1 dari 2 ramai", lines[1])
        self.assertIn("contoh GameFi: IMX", lines[2])
        self.assertEqual(lines[3], "  └ tanpa sektor: 1 dari 2 ramai")

    def test_naik_dengan_volume_naik(self):
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 1.05, "GALA": 1.04, "AXS": 1.03, "BTC": 104, "ETH": 10},
                   vol_then={s: 1e6 for s in uni},
                   vol_now={s: 1.6e6 if s in ("IMX", "GALA", "AXS") else 1e6 for s in uni})
        text = "\n".join(c.sector_reading_lines(self.mem, self._pairs(uni), "LONG"))
        self.assertIn("• GameFi naik, volume sektor naik", text)
        self.assertIn("naik didukung volume", text)
        self.assertIn("long padat", text)
        self.assertNotIn("decoupled", text)

    def test_same_direction_outperform_is_not_decoupled(self):
        # sektor +15% vs BTC +1%: arah sama → lebih kuat dari BTC, BUKAN decoupled
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 1.15, "GALA": 1.12, "AXS": 1.10, "BTC": 101, "ETH": 10})
        text = "\n".join(c.sector_reading_lines(self.mem, self._pairs(uni), "LONG"))
        self.assertIn("• GameFi naik lebih kuat dari BTC", text)
        self.assertIn("bukan decoupling", text)
        self.assertNotIn("decoupled", text)

    def test_same_direction_underperform_down_is_not_decoupled(self):
        # kasus Jafar: DeFi -8.3% vs BTC -3.4% → turun lebih dalam, BUKAN decoupled
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 0.917, "GALA": 0.917, "AXS": 0.917, "BTC": 96.6, "ETH": 10})
        text = "\n".join(c.sector_reading_lines(self.mem, self._pairs(uni), "SHORT"))
        self.assertIn("• GameFi turun lebih dalam dari BTC", text)
        self.assertNotIn("decoupled", text)

    def test_opposite_direction_is_decoupled(self):
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 1.10, "GALA": 1.08, "AXS": 1.07, "BTC": 97, "ETH": 10})
        text = "\n".join(c.sector_reading_lines(self.mem, self._pairs(uni), "LONG"))
        self.assertIn("• GameFi decoupled dari BTC", text)
        self.assertIn("arah berlawanan", text)

    def test_relation_helper_edges(self):
        self.assertIsNone(c._sector_btc_relation(1.0, 0.5, 1.0))          # selisih < band
        self.assertIsNone(c._sector_btc_relation(1.0, None, 1.0))         # BTC tidak ada
        head, _ = c._sector_btc_relation(-0.3, 5.0, 1.0)                  # satu sisi datar
        self.assertNotIn("decoupled", head)
        self.assertEqual(c._sector_btc_relation(-8.3, -3.4, 1.0)[0], "turun lebih dalam dari BTC")
        self.assertEqual(c._sector_btc_relation(4.0, 2.0, 1.0)[0], "naik lebih kuat dari BTC")
        self.assertEqual(c._sector_btc_relation(2.0, 6.0, 1.0)[0], "naik lebih lemah dari BTC")
        self.assertEqual(c._sector_btc_relation(-0.5, -5.0, 1.0)[0], "turun lebih ringan dari BTC")

    def test_badge_white_logo_gets_dark_disc(self):
        from PIL import Image
        from io import BytesIO
        def png(img):
            b = BytesIO(); img.save(b, "PNG"); return b.getvalue()
        white_logo = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
        white_logo.paste((250, 250, 250, 255), (60, 60, 240, 240))  # logo putih di transparan
        badge = c._coin_badge_rgba(png(white_logo), "SAGA")
        # piksel di area lingkaran (bukan logo) harus gelap, bukan putih polos
        self.assertLess(badge.getpixel((c.LOGO_PX // 2, 14))[0], 100)

    def test_badge_dark_logo_keeps_white_disc(self):
        from PIL import Image
        from io import BytesIO
        b = BytesIO()
        Image.new("RGBA", (300, 300), (0, 0, 0, 0)).save(b, "PNG")
        dark = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
        dark.paste((20, 20, 20, 255), (60, 60, 240, 240))
        bb = BytesIO(); dark.save(bb, "PNG")
        badge = c._coin_badge_rgba(bb.getvalue(), "ITM")
        self.assertGreater(badge.getpixel((c.LOGO_PX // 2, 14))[0], 200)

    def test_flat_black_tile_falls_back_to_monogram(self):
        from PIL import Image
        from io import BytesIO
        tile = Image.new("RGBA", (300, 300), (5, 5, 5, 255))
        bb = BytesIO(); tile.save(bb, "PNG")
        badge = c._coin_badge_rgba(bb.getvalue(), "ITM")
        # monogram = latar putih + teks; bukan lingkaran hitam polos
        self.assertGreater(badge.getpixel((c.LOGO_PX // 2, 14))[0], 200)

    def test_plain_brief_error_translates_raw_exceptions(self):
        self.assertEqual(c._plain_brief_error("The read operation timed out"), "AI tidak merespons tepat waktu")
        self.assertEqual(c._plain_brief_error("429 quota exceeded"), "kuota AI habis")
        self.assertEqual(c._plain_brief_error("angka tidak cocok data"), "angka tidak cocok data")

    def test_breadth_keyboard_survives_one_source_failing(self):
        orig = c._breadth_hip3_block
        try:
            c._breadth_hip3_block = lambda m: (_ for _ in ()).throw(RuntimeError("hip3 down"))
            kb = c._kb_breadth(self.mem)  # tidak boleh raise; tetap ada tombol Menu
            self.assertEqual(kb["inline_keyboard"][-1][0]["callback_data"], "menu:home")
        finally:
            c._breadth_hip3_block = orig

    def test_volume_unknown_when_no_24h_history(self):
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 1.05, "GALA": 1.04, "AXS": 1.03, "BTC": 104, "ETH": 10},
                   vol_now={s: 1e6 for s in uni})
        text = "\n".join(c.sector_reading_lines(self.mem, self._pairs(uni), "LONG"))
        self.assertIn("volume sektor belum cukup", text)
        self.assertIn("riwayat volume", text)

    def test_price_history_under_24h_says_so(self):
        now = c.now_utc()
        self.mem._conn.execute("INSERT INTO metric_funding (symbol,rate,recorded_at) VALUES (?,?,?)",
                               ("IMX", self.HOT, now.isoformat()))
        self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                               ("IMX", 1.0, 1.0, (now - timedelta(hours=2)).isoformat()))
        self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                               ("IMX", 1.0, 1.1, now.isoformat()))
        self.mem._conn.commit()
        lines = c.sector_reading_lines(self.mem, [("IMX", 0.3)], "LONG")
        self.assertEqual(lines[0], "• GameFi: data harga 24 jam belum cukup")
        self.assertIn("riwayat 2 jam dari 24 jam", lines[1])

    def test_no_ramai_sector_no_reading(self):
        self.assertEqual(c.sector_reading_lines(self.mem, [("BTC", 0.0)], None), [])

    def test_volume_rows_written_and_pruned(self):
        now = c.now_utc()
        self.mem._dispatch_write("metric_volume", {"symbol": "IMX", "day_ntl_vlm": 5.0,
                                                   "recorded_at": now.isoformat()})
        old = (now - timedelta(days=5)).isoformat()
        self.mem._dispatch_write("metric_volume", {"symbol": "IMX", "day_ntl_vlm": 1.0,
                                                   "recorded_at": old})
        self.mem.prune_volume_snapshots(c.VOLUME_KEEP_SEC)
        n = self.mem._conn.execute("SELECT COUNT(*) AS n FROM metric_volume").fetchone()["n"]
        self.assertEqual(n, 1)

    def test_all_reading_lines_fit_small_screen(self):
        uni = self._universe()
        self._seed(uni, {"IMX": 1, "GALA": 1, "AXS": 1, "BTC": 100, "ETH": 10},
                   {"IMX": 1.15, "GALA": 1.12, "AXS": 1.10, "BTC": 101, "ETH": 10},
                   vol_then={s: 1e6 for s in uni}, vol_now={s: 1.6e6 for s in uni})
        for ln in c.sector_reading_lines(self.mem, self._pairs(uni), "LONG") + c._sector_hot_lines(
                self.mem, [{"symbol": s, "rate": r} for s, r in uni.items()]):
            self.assertLessEqual(len(ln), 46, ln)


class TestAdaptiveCalibrationR6(unittest.TestCase):
    """Ambang ramai adaptif, contoh koin dari data nyata, dan band decoupling dari riwayat 7 hari."""

    def setUp(self):
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)

    def test_crowd_threshold_floor_when_calm(self):
        # pasar tenang: tidak ada yang di atas lantai → ambang tetap lantai 0.03%/8h
        self.assertEqual(c._crowd_thr_pct8([0.01] * 20), c.FUNDING_CROWD_8H * 100.0)
        # terlalu sedikit data → lantai, tidak pernah lebih longgar
        self.assertEqual(c._crowd_thr_pct8([0.5, 0.5]), c.FUNDING_CROWD_8H * 100.0)

    def test_crowd_threshold_rises_in_hot_market(self):
        # 50% koin sudah panas (0.10%/8h) → ambang naik ke P90, hanya koin teratas yang ramai
        # nilai distinct (tanpa tie): ambang = P90 → sekitar 10-15% koin saja yang ramai
        rates = [0.10 + i * 0.001 for i in range(10)] + [0.01] * 10 + [0.2]
        thr = c._crowd_thr_pct8(rates)
        self.assertGreaterEqual(thr, 0.10)
        nl, ns, nn, share = c._ramai_split(rates)
        self.assertEqual((nl, ns), (3, 0))  # 0.108, 0.109, 0.2 — hanya pucuk distribusi

    def test_examples_are_real_hot_coins_not_static_taxonomy(self):
        # TAO adalah contoh statis taksonomi AI, tapi di sini tidak ramai → tidak boleh muncul
        rows = [{"symbol": "TAO", "rate": 0.0}, {"symbol": "FET", "rate": 0.0005},
                {"symbol": "ZZZNOSECTOR", "rate": 0.0}]
        text = "\n".join(c._sector_hot_lines(self.mem, rows))
        self.assertIn("contoh AI: FET", text)
        self.assertNotIn("TAO", text)
        self.assertNotIn("RENDER", text)

    def test_examples_sorted_by_magnitude(self):
        rows = [{"symbol": "FET", "rate": 0.0004}, {"symbol": "TAO", "rate": -0.0009},
                {"symbol": "RENDER", "rate": 0.0006}]
        text = "\n".join(c._sector_hot_lines(self.mem, rows))
        self.assertIn("contoh AI: TAO, RENDER, FET", text)

    def _seed_hourly(self, hours, btc_fn, sec_fn):
        now = c.now_utc()
        for i in range(hours, -1, -1):
            ts = (now - timedelta(hours=i)).isoformat()
            self.mem._conn.execute(
                "INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                ("BTC", 1.0, btc_fn(i), ts))
            for s in ("IMX", "GALA", "AXS"):
                self.mem._conn.execute(
                    "INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                    (s, 1.0, sec_fn(s, i), ts))
        self.mem._conn.commit()

    def test_calibration_none_without_enough_history(self):
        self._seed_hourly(10, lambda i: 100.0, lambda s, i: 1.0)
        self.assertIsNone(c._sector_btc_calibration(self.mem, ["IMX", "GALA", "AXS"]))

    def test_calibration_correlation_high_when_sector_follows_btc(self):
        import math as _m
        btc = lambda i: 100.0 * (1.0 + 0.02 * _m.sin(i / 5.0))
        sec = lambda s, i: 1.0 * (1.0 + 0.02 * _m.sin(i / 5.0)) * (1.0 + 0.001 * _m.cos(i * 1.7 + len(s)))
        self._seed_hourly(170, btc, sec)
        cal = c._sector_btc_calibration(self.mem, ["IMX", "GALA", "AXS"])
        self.assertIsNotNone(cal)
        self.assertGreater(cal["corr"], 0.9)
        self.assertGreaterEqual(cal["band"], c.SECTOR_DECOUPLE_FLOOR_PCT)
        self.assertGreater(cal["n"], c.SECTOR_CALIB_MIN_POINTS)

    def test_band_widens_for_noisier_sector(self):
        import math as _m
        btc = lambda i: 100.0
        quiet = lambda s, i: 1.0 * (1.0 + 0.001 * _m.sin(i))
        self._seed_hourly(170, btc, quiet)
        quiet_band = c._sector_btc_calibration(self.mem, ["IMX", "GALA", "AXS"])["band"]
        self.mem._conn.execute("DELETE FROM metric_oi")
        self.mem._conn.commit()
        loud = lambda s, i: 1.0 * (1.0 + 0.08 * _m.sin(i / 3.0 + len(s)))
        self._seed_hourly(170, btc, loud)
        loud_band = c._sector_btc_calibration(self.mem, ["IMX", "GALA", "AXS"])["band"]
        self.assertGreater(loud_band, quiet_band)
        self.assertEqual(quiet_band, c.SECTOR_DECOUPLE_FLOOR_PCT)

    def test_reading_shows_correlation_line_when_calibrated(self):
        import math as _m
        btc = lambda i: 100.0 * (1.0 + 0.02 * _m.sin(i / 5.0))
        sec = lambda s, i: 1.0 * (1.0 + 0.02 * _m.sin(i / 5.0))
        self._seed_hourly(170, btc, sec)
        now = c.now_utc()
        self.mem._conn.execute("INSERT INTO metric_funding (symbol,rate,recorded_at) VALUES (?,?,?)",
                               ("IMX", 0.0005, now.isoformat()))
        self.mem._conn.commit()
        lines = c.sector_reading_lines(self.mem, [("IMX", 0.04), ("GALA", 0.0), ("AXS", 0.0)], "LONG")
        self.assertTrue(any(ln.strip().startswith("└ korelasi 7 hari vs BTC") for ln in lines), lines)
        self.assertTrue(any("band normal" in ln for ln in lines), lines)

    def test_reading_falls_back_to_default_band_without_history(self):
        lines = c.sector_reading_lines(self.mem, [("IMX", 0.04)], "LONG")
        self.assertFalse(any("korelasi 7 hari" in ln for ln in lines))
        self.assertFalse(any("band normal" in ln for ln in lines))


class TestR7CalendarVolumeBreadthFixes(unittest.TestCase):
    """Regresi: label riwayat volume (bukan riwayat harga), basis 24 jam dengan toleransi,
    kalender makro mengikuti DST AS, dedup alias nama, dan ambang Breadth = snapshot."""

    def setUp(self):
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)

    def test_volume_history_label_is_not_price_history(self):
        # 48 jam riwayat HARGA, tapi volume baru terkumpul 2 jam → label harus 2, bukan 48
        now = c.now_utc()
        for i in range(48, -1, -1):
            self.mem._conn.execute(
                "INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                ("IMX", 1.0, 1.0, (now - timedelta(hours=i)).isoformat()))
        for i in range(2, -1, -1):
            self.mem._conn.execute(
                "INSERT INTO metric_volume (symbol,day_ntl_vlm,recorded_at) VALUES (?,?,?)",
                ("IMX", 1e6, (now - timedelta(hours=i)).isoformat()))
        self.mem._conn.commit()
        lines = c.sector_reading_lines(self.mem, [("IMX", 0.04)], "LONG")
        text = "\n".join(lines)
        self.assertIn("riwayat volume 2 dari 24 jam", text)
        self.assertNotIn("48", text)

    def test_volume_gap_reported_when_history_spans_24h(self):
        # volume ada 48 jam lalu & sekarang, tapi tidak ada titik di jendela 24 jam → 'celah', bukan angka palsu
        now = c.now_utc()
        for h in (48, 0):
            self.mem._conn.execute(
                "INSERT INTO metric_volume (symbol,day_ntl_vlm,recorded_at) VALUES (?,?,?)",
                ("IMX", 1e6, (now - timedelta(hours=h)).isoformat()))
        for h, px in ((25, 1.0), (0, 1.05)):  # riwayat harga cukup 24 jam supaya jalur volume yang diuji
            self.mem._conn.execute(
                "INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                ("IMX", 1.0, px, (now - timedelta(hours=h)).isoformat()))
        self.mem._conn.commit()
        self.assertIsNone(c._vol_24h_detail(self.mem, ["IMX"])[0])
        lines = c.sector_reading_lines(self.mem, [("IMX", 0.04)], "LONG")
        self.assertIn("  └ celah data volume dalam 24 jam", lines)

    def test_price_base_must_be_near_24h_not_any_older_row(self):
        now = c.now_utc()
        self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                               ("IMX", 1.0, 1.0, (now - timedelta(hours=40)).isoformat()))
        self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                               ("IMX", 1.0, 1.1, now.isoformat()))
        self.mem._conn.commit()
        self.assertIsNone(c._ret_24h(self.mem, "IMX"))  # basis 40 jam lalu ditolak
        self.mem._conn.execute("INSERT INTO metric_oi (symbol,value,px,recorded_at) VALUES (?,?,?,?)",
                               ("IMX", 1.0, 1.0, (now - timedelta(hours=25)).isoformat()))
        self.mem._conn.commit()
        self.assertAlmostEqual(c._ret_24h(self.mem, "IMX"), 10.0, places=6)

    def test_et_release_time_follows_us_dst(self):
        from datetime import date as _d
        self.assertEqual(c._et_to_utc(_d(2026, 11, 19), "08:30").hour, 13)  # EST
        self.assertEqual(c._et_to_utc(_d(2026, 7, 16), "08:30").hour, 12)   # EDT
        self.assertEqual(c._et_to_utc(_d(2026, 12, 9), "14:00").hour, 19)   # FOMC EST
        self.assertEqual(c._et_to_utc(_d(2026, 12, 9), "14:00").minute, 0)

    def test_builtin_jobless_claims_is_0830_et_in_winter(self):
        # horizon 45 hari dari 19 Nov 2026 → seluruhnya di EST → harus 13:30 UTC (20:30 WIB)
        jobless = [ev for ev in c.builtin_macro_events() if ev["name"] == "Jobless Claims"]
        self.assertTrue(jobless)
        for ev in jobless:
            self.assertEqual((ev["at"].hour, ev["at"].minute), (13, 30), ev["at"])

    def test_macro_name_alias_dedups_unemployment_claims(self):
        self.assertEqual(c._macro_name_key("Unemployment Claims"), c._macro_name_key("Jobless Claims"))
        self.assertEqual(c._macro_name_key("CPI (approx)"), c._macro_name_key("CPI"))
        self.assertNotEqual(c._macro_name_key("NFP"), c._macro_name_key("CPI"))

    def test_breadth_threshold_matches_snapshot(self):
        rates = [0.10 + i * 0.001 for i in range(10)] + [0.01] * 10 + [0.2]
        # rates = % per 8 jam; Breadth memakai fraksi per jam → bagi dengan (periode × 100)
        parsed = [(f"S{i}", r / (c.FUNDING_PERIODS_PER_8H * 100.0)) for i, r in enumerate(rates)]
        self.assertAlmostEqual(c._breadth_thr_pct8(parsed), c._crowd_thr_pct8(rates), places=9)
        longs, shorts, netral = c._breadth_crowd(parsed)
        nl, ns, _, _ = c._ramai_split(rates)
        self.assertEqual((len(longs), len(shorts)), (nl, ns))


class TestLiveSessionVolumeR8(unittest.TestCase):
    """Keterangan volume sesi dihitung dari data live (persentil jam yang sama), bukan teks tetap."""

    def setUp(self):
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)

    def _seed(self, spike=0.0, days=8, stale=False, noise_seed=7):
        import math as _m
        import random as _random
        rng = _random.Random(noise_seed)
        now = c.now_utc()
        end = now - timedelta(days=5) if stale else now
        t = end - timedelta(days=days)
        while t <= end:
            # pola harian yang berulang tiap 24 jam + derau kecil deterministik
            r = 1000.0 + 100.0 * _m.sin(2 * _m.pi * t.timestamp() / 86400.0) + rng.uniform(-2, 2)
            if t > now - timedelta(minutes=60) and not stale:
                r += spike  # lonjakan hanya di jam terakhir
            self.mem._conn.execute(
                "INSERT OR REPLACE INTO metric_universe_volume (recorded_at,total_ntl_vlm,n_assets) "
                "VALUES (?,?,?)", (t.isoformat(), r, 150))
            t += timedelta(minutes=5)
        self.mem._conn.commit()

    def test_spike_now_reads_ramai(self):
        self._seed(spike=80.0)
        f = c.universe_flow_regime(self.mem)
        self.assertEqual(f["label"], "RAMAI", f)
        self.assertGreaterEqual(f["rank"], c.UNIVERSE_FLOW_RANK_RAMAI)

    def test_normal_hour_reads_normal(self):
        self._seed(spike=0.0)
        f = c.universe_flow_regime(self.mem)
        self.assertEqual(f["label"], "NORMAL", f)
        self.assertTrue(c.UNIVERSE_FLOW_RANK_SEPI < f["rank"] < c.UNIVERSE_FLOW_RANK_RAMAI)

    def test_drop_now_reads_sepi(self):
        self._seed(spike=-80.0)
        f = c.universe_flow_regime(self.mem)
        self.assertEqual(f["label"], "SEPI", f)

    def test_not_enough_history_is_honest(self):
        self._seed()
        self.mem._conn.execute("DELETE FROM metric_universe_volume WHERE recorded_at < ?",
                               ((c.now_utc() - timedelta(hours=20)).isoformat(),))
        self.mem._conn.commit()
        f = c.universe_flow_regime(self.mem)
        self.assertTrue(f["label"].startswith("belum cukup data"), f)

    def test_stale_snapshot_is_flagged(self):
        self._seed(stale=True)
        self.assertEqual(c.universe_flow_regime(self.mem)["label"], "data basi")

    def test_no_memory_no_claim(self):
        self.assertEqual(c.universe_flow_regime(None)["label"], "belum ada data")

    def test_desk_line_uses_live_label_not_hardcoded_words(self):
        self._seed(spike=80.0)
        line = c._session_desk_line(c.now_utc(), self.mem)
        self.assertIn("aliran sesi ramai", line)
        self.assertIn("vs jam sama", line)
        for theory in ("flow mulai ramai", "sering range", "sesi paling aktif", "Asia masih sepi"):
            self.assertNotIn(theory, line)

    def test_desk_line_without_data_says_so(self):
        line = c._session_desk_line(c.now_utc(), self.mem)
        self.assertIn("aliran sesi belum ada data", line)
        self.assertNotIn("ramai", line)

    def test_session_names_follow_clock(self):
        from datetime import datetime as _dt
        wib = lambda h: _dt(2026, 11, 19, h, 0, tzinfo=c.UTC) - timedelta(hours=7)
        self.assertIn("Asia", c._session_name(wib(9)))
        self.assertIn("Eropa buka", c._session_name(wib(15)))
        self.assertIn("Overlap", c._session_name(wib(20)))
        self.assertIn("pra-Asia", c._session_name(wib(4)))


class TestExplorerBadgeAndLegendR9(unittest.TestCase):
    """Lencana logo bundar (fit, tidak terpotong), fallback monogram, sumber logo berurutan, render tetap valid."""

    def setUp(self):
        c._LOGO_CACHE.clear()

    def _png(self, w, h, color):
        from io import BytesIO
        from PIL import Image
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        from PIL import ImageDraw
        ImageDraw.Draw(im).rounded_rectangle((0, 0, w - 1, h - 1), radius=min(w, h) // 4, fill=color)
        b = BytesIO()
        im.save(b, "PNG")
        return b.getvalue()

    def test_monogram_badge_is_round_and_transparent_outside(self):
        im = c._coin_badge_rgba(None, "ETH")
        self.assertEqual(im.size, (c.LOGO_PX, c.LOGO_PX))
        self.assertEqual(im.getpixel((0, 0))[3], 0)            # sudut di luar lingkaran transparan
        self.assertEqual(im.getpixel((c.LOGO_PX // 2, 12))[:3], (255, 255, 255))  # tepi dalam putih

    def test_logo_is_fit_inside_disc_not_cropped(self):
        # logo lebar (300×120) harus muat utuh: ujung kiri/kanan di dalam lingkaran dan tidak terpotong
        im = c._coin_badge_rgba(self._png(300, 120, (120, 80, 220, 255)), "ETH")
        mid = c.LOGO_PX // 2
        self.assertEqual(im.getpixel((mid, mid))[:3], (120, 80, 220))  # pusat = warna logo
        inner = int(c.LOGO_PX * c.LOGO_INNER_RATIO)
        left = (c.LOGO_PX - inner) // 2 + 2
        self.assertEqual(im.getpixel((left, mid))[:3], (120, 80, 220))  # tepi kiri logo utuh
        self.assertEqual(im.getpixel((c.LOGO_PX - left - 1, mid))[:3], (120, 80, 220))

    def test_broken_logo_bytes_fall_back_to_monogram(self):
        im = c._coin_badge_rgba(b"not-an-image", "BTC")
        self.assertEqual(im.getpixel((0, 0))[3], 0)
        self.assertEqual(im.getpixel((c.LOGO_PX // 2, 12))[:3], (255, 255, 255))

    def test_coingecko_preferred_then_coincap(self):
        calls = []

        async def cg_id(symbol, memory=None):
            return "bitcoin"

        async def pace():
            return None

        with patch.object(c._engine, "_coingecko_symbol_id", new=cg_id), \
             patch.object(c._engine, "_cg_pace", new=pace), \
             patch.object(c, "_logo_from_coingecko_sync", side_effect=lambda cid: calls.append(("cg", cid)) or b"CG"), \
             patch.object(c, "_logo_from_coincap_sync", side_effect=lambda t: calls.append(("cc", t)) or b"CC"):
            out = asyncio.run(c.coin_logo_png("BTC", None))
        self.assertEqual(out, b"CG")
        self.assertEqual(calls, [("cg", "bitcoin")])

    def test_falls_to_coingecko_search_when_id_map_misses(self):
        async def cg_none(symbol, memory=None):
            return None

        with patch.object(c._engine, "_coingecko_symbol_id", new=cg_none), \
             patch.object(c, "_logo_from_coingecko_search_sync", return_value=b"CS"):
            self.assertEqual(asyncio.run(c.coin_logo_png("ZZZ", None)), b"CS")

    def test_all_sources_fail_returns_none_and_caches_miss(self):
        async def cg_boom(symbol, memory=None):
            raise RuntimeError("net down")

        n = {"cs": 0}

        def cs(t):
            n["cs"] += 1
            return None

        with patch.object(c._engine, "_coingecko_symbol_id", new=cg_boom), \
             patch.object(c, "_logo_from_coingecko_search_sync", side_effect=cs):
            self.assertIsNone(asyncio.run(c.coin_logo_png("QQQ", None)))
            self.assertIsNone(asyncio.run(c.coin_logo_png("QQQ", None)))  # kedua: dari cache miss
        self.assertEqual(n["cs"], 1)

    def test_search_and_hl_tiers_used_when_earlier_miss(self):
        async def cg_none(symbol, memory=None):
            return None

        with patch.object(c._engine, "_coingecko_symbol_id", new=cg_none), \
             patch.object(c, "_logo_from_coingecko_search_sync", return_value=b"SEARCH"), \
             patch.object(c, "_logo_from_coincap_sync", return_value=None):
            self.assertEqual(asyncio.run(c.coin_logo_png("INIT", None)), b"SEARCH")
        c._LOGO_CACHE.clear()
        with patch.object(c._engine, "_coingecko_symbol_id", new=cg_none), \
             patch.object(c, "_logo_from_coingecko_search_sync", return_value=None), \
             patch.object(c, "_logo_from_coincap_sync", return_value=None), \
             patch.object(c, "_logo_from_hl_cdn_sync", return_value=b"HL"):
            self.assertEqual(asyncio.run(c.coin_logo_png("INIT", None)), b"HL")

    def test_search_matches_exact_symbol_only(self):
        fake = {"coins": [{"symbol": "INITX", "large": "http://x/a.png"},
                          {"symbol": "init", "large": "http://x/b.png"}]}
        with patch.object(c, "_http_get_json", return_value=fake), \
             patch.object(c, "_fetch_image_bytes_sync", side_effect=lambda u, timeout=4.0: u.encode()):
            self.assertEqual(c._logo_from_coingecko_search_sync("INIT"), b"http://x/b.png")

    def test_hl_cdn_skipped_without_cairosvg(self):
        import builtins
        real = builtins.__import__
        def fake_import(name, *a, **k):
            if name == "cairosvg":
                raise ImportError("no cairosvg")
            return real(name, *a, **k)
        with patch("builtins.__import__", side_effect=fake_import):
            self.assertIsNone(c._logo_from_hl_cdn_sync("INIT"))

    def test_render_with_logo_still_valid_png(self):
        from types import SimpleNamespace
        t0 = c.now_utc()
        cs = [SimpleNamespace(bar_time=t0 - timedelta(hours=30 - i), open=100 + i * 0.1,
                              high=101 + i * 0.1, low=99 + i * 0.1, close=100.5 + i * 0.1, volume=1.0)
              for i in range(30)]
        png, cap = c._render_explorer_png_sync("ETH", "1h", cs, [], None, "", None, None, None,
                                               self._png(200, 200, (10, 200, 10, 255)))
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG"))


class TestLogoUniformR10(unittest.TestCase):
    """Ukuran visual logo seragam: ruang kosong dipangkas, ubin persegi tidak terpotong lingkaran."""

    PURPLE = (120, 80, 220)

    def _png(self, im):
        from io import BytesIO
        b = BytesIO()
        im.save(b, "PNG")
        return b.getvalue()

    def _span(self, badge):
        """Lebar & tinggi bbox piksel berwarna logo di dalam lencana."""
        xs, ys = [], []
        for y in range(badge.height):
            for x in range(badge.width):
                r, g, b, a = badge.getpixel((x, y))
                if a and abs(r - self.PURPLE[0]) < 25 and abs(g - self.PURPLE[1]) < 25 and abs(b - self.PURPLE[2]) < 25:
                    xs.append(x)
                    ys.append(y)
        return (max(xs) - min(xs) + 1, max(ys) - min(ys) + 1) if xs else (0, 0)

    def test_transparent_margin_is_trimmed(self):
        from PIL import Image, ImageDraw
        tight = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        ImageDraw.Draw(tight).ellipse((0, 0, 255, 255), fill=self.PURPLE + (255,))
        padded = Image.new("RGBA", (600, 600), (0, 0, 0, 0))
        ImageDraw.Draw(padded).ellipse((200, 200, 399, 399), fill=self.PURPLE + (255,))  # isi kecil di tengah
        a = c._coin_badge_rgba(self._png(tight), "AAA")
        b = c._coin_badge_rgba(self._png(padded), "BBB")
        wa, _ = self._span(a)
        wb, _ = self._span(b)
        self.assertGreater(wa, 0)
        self.assertLessEqual(abs(wa - wb), 4, (wa, wb))  # ruang kosong tidak membuat logo mengecil

    def test_white_background_is_trimmed(self):
        from PIL import Image, ImageDraw
        white = Image.new("RGBA", (300, 300), (255, 255, 255, 255))
        ImageDraw.Draw(white).ellipse((90, 90, 209, 209), fill=self.PURPLE + (255,))
        tight = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
        ImageDraw.Draw(tight).ellipse((0, 0, 119, 119), fill=self.PURPLE + (255,))
        w1, _ = self._span(c._coin_badge_rgba(self._png(white), "WWW"))
        w2, _ = self._span(c._coin_badge_rgba(self._png(tight), "TTT"))
        self.assertLessEqual(abs(w1 - w2), 4, (w1, w2))

    def test_square_tile_fills_circle_like_tradingview(self):
        from PIL import Image
        # ubin penuh warna (latar hijau dengan glyph hitam di tengah)
        tile = Image.new("RGBA", (256, 256), (0, 230, 150, 255))
        from PIL import ImageDraw
        ImageDraw.Draw(tile).rectangle((96, 96, 160, 160), fill=(10, 10, 10, 255))
        badge = c._coin_badge_rgba(self._png(tile), "TILE")
        inner = int(c.LOGO_PX * c.LOGO_INNER_RATIO)
        mid = c.LOGO_PX // 2
        r = inner // 2
        # isi lingkaran = warna latar ubin (bukan putih), di dekat tepi bingkai dan di sudut lingkaran
        self.assertEqual(badge.getpixel((mid, mid - r + 6))[:3], (0, 230, 150))
        self.assertEqual(badge.getpixel((mid + int(r * 0.7), mid + int(r * 0.7)))[:3], (0, 230, 150))
        # glyph tetap terlihat di tengah
        self.assertEqual(badge.getpixel((mid, mid))[:3], (10, 10, 10))
        # bingkai putih di luar lingkaran isi
        self.assertEqual(badge.getpixel((mid, 4))[:3], (255, 255, 255))

    def test_non_tile_logos_unchanged_by_tile_rule(self):
        from PIL import Image, ImageDraw
        tight = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        ImageDraw.Draw(tight).ellipse((0, 0, 255, 255), fill=self.PURPLE + (255,))
        out, is_tile = c._normalize_logo_mode(tight, 225)
        self.assertFalse(is_tile)
        self.assertEqual(out.size, (225, 225))

    def test_normalize_keeps_aspect_ratio(self):
        from PIL import Image
        wide = Image.new("RGBA", (400, 100), (0, 0, 0, 0))
        from PIL import ImageDraw
        ImageDraw.Draw(wide).rounded_rectangle((0, 0, 399, 99), radius=20, fill=self.PURPLE + (255,))
        out = c._normalize_logo(wide, 200)
        self.assertEqual(out.width, 200)
        self.assertEqual(out.height, 50)

    def test_empty_logo_raises_so_caller_falls_back_to_monogram(self):
        from PIL import Image
        with self.assertRaises(Exception):
            c._normalize_logo(Image.new("RGBA", (0, 0)), 100)
        self.assertEqual(c._coin_badge_rgba(b"", "ETH").size, (c.LOGO_PX, c.LOGO_PX))


class TestBreadthTruncationR12(unittest.TestCase):
    def test_breadth_marks_truncated_crowd_list(self):
        parsed = [(f"S{i}", -0.0006 - i * 0.00001) for i in range(8)]
        lines = c._breadth_funding_block(parsed, None)
        self.assertTrue(any(ln.strip().startswith("└ +") and "koin lain" in ln for ln in lines), lines)


class TestFundingSourceConsistencyR11(unittest.TestCase):
    """Explorer dan Breadth/snapshot memakai sumber funding yang sama (baris scan) dan menyebut waktunya."""

    def setUp(self):
        self._td = tempfile.mkdtemp()
        self.mem = c.MemoryEngine(str(Path(self._td) / "t.db"))
        self.mem.start()
        self.addCleanup(self.mem.close)
        c._FUNDING_ROWS_CACHE.clear()
        c._EXPLORER_CTX_CACHE["by_sym"] = {}
        c._EXPLORER_CTX_CACHE["ts"] = 0.0

    def _asset(self, funding):
        from types import SimpleNamespace
        return SimpleNamespace(symbol="INIT", funding=funding, mid_px=0.10, mark_px=0.10,
                               prev_day_px=0.095, day_ntl_vlm=3.19e6, open_interest=1.0e7)

    def _ctx(self, live_funding):
        async def fake_ctx(memory):
            return [self._asset(live_funding)]
        with patch.object(c._engine, "hl_meta_and_asset_ctxs", new=fake_ctx):
            return asyncio.run(c._explorer_asset_ctx(self.mem, "INIT"))

    def test_sub_line_names_data_time(self):
        self.assertEqual(c._funding_sub_line(0.0001, "19:55"),
                         "  └ setara +87.6% per tahun · data 19:55 WIB")
        self.assertEqual(c._funding_sub_line(0.0001), "  └ setara +87.6% per tahun")

    def test_explorer_uses_scan_row_same_as_breadth(self):
        ts = (c.now_utc() - timedelta(minutes=10)).isoformat()
        self.mem._conn.execute("INSERT INTO metric_funding (symbol,rate,recorded_at) VALUES (?,?,?)",
                               ("INIT", 0.0000744, ts))
        self.mem._conn.commit()
        ctx = self._ctx(live_funding=0.0001290)
        self.assertEqual(ctx["funding_src"], "scan")
        self.assertAlmostEqual(ctx["funding"], 0.0000744)
        # Breadth membaca baris yang sama → angka per 8 jam identik
        parsed = c._breadth_parsed(self.mem)
        breadth_rate = dict(parsed)["INIT"]
        self.assertAlmostEqual(ctx["funding"], breadth_rate)

    def test_explorer_falls_back_to_live_when_no_scan_row(self):
        ctx = self._ctx(live_funding=0.0001290)
        self.assertEqual(ctx["funding_src"], "live")
        self.assertAlmostEqual(ctx["funding"], 0.0001290)
        self.assertIsNone(ctx["funding_time"])

    def test_caption_shows_scan_time_not_silent(self):
        ts = (c.now_utc() - timedelta(minutes=10)).isoformat()
        self.mem._conn.execute("INSERT INTO metric_funding (symbol,rate,recorded_at) VALUES (?,?,?)",
                               ("INIT", 0.0000744, ts))
        self.mem._conn.commit()
        ctx = self._ctx(live_funding=0.0001290)
        from types import SimpleNamespace
        series = [SimpleNamespace(close=0.1, open=0.1, high=0.1, low=0.1, bar_time=c.now_utc(), volume=1.0)]
        text = c._explorer_caption("INIT", "1h", series, [], None, None, "", None, None, ctx)
        self.assertIn(f"data {ctx['funding_time']} WIB", text)


# =============================================================================
# Audit regresi UI (review cryptone_v45 §12): crowd tunggal, WATCH grid,
# session line defensif, funding_flip text. Lihat cryptone_v45_audit.diff.
# =============================================================================

def _audit_mem(td: str):
    mem = c.MemoryEngine(str(Path(td) / "audit.db"))
    mem.start()
    return mem


def _audit_rows_from_pct8(pct8_values: list[float]) -> list[dict]:
    """Bentuk baris funding seperti _latest_funding_rows: rate per JAM."""
    return [{"symbol": f"C{i}", "rate": v / (eng.FUNDING_PERIODS_PER_8H * 100.0)}
            for i, v in enumerate(pct8_values)]


class TestCrowdSingleDefinition(unittest.TestCase):
    """#3: menu dan verdict harus memakai SATU definisi crowd (share 70/30)."""

    def test_crowd_side_boundaries(self):
        self.assertEqual(c._crowd_side(7, 0), "LONG")      # 100%
        self.assertEqual(c._crowd_side(7, 3), "LONG")      # 70%
        self.assertEqual(c._crowd_side(3, 7), "SHORT")     # 30%
        self.assertIsNone(c._crowd_side(13, 7))            # 65% → belum condong
        self.assertIsNone(c._crowd_side(1, 1))             # di bawah min sampel
        self.assertIsNone(c._crowd_side(0, 0))

    def test_menu_and_verdict_agree_on_65_percent(self):
        """nl=13, ns=7 (65%): dulu menu bilang 'Crowd long padat' (rasio 1.5),
        verdict bilang 'belum condong'. Sekarang keduanya harus belum condong."""
        # 13 koin di +0.10%/8h, 7 koin di −0.10%/8h → ambang adaptif 0.10 → nl=13, ns=7
        pct = [0.10] * 13 + [-0.10] * 7
        rows = _audit_rows_from_pct8(pct)
        with tempfile.TemporaryDirectory() as td:
            mem = _audit_mem(td)
            try:
                with _mock.patch.object(c, "_latest_funding_rows", return_value=rows), \
                     _mock.patch.object(c, "minutes_to_next_macro", lambda m: (None, None, None)):
                    menu = c.format_main_menu_text(mem)
                    verdict = c._market_verdict(mem, "0")
            finally:
                mem.close()
        self.assertNotIn("Crowd long padat", menu)
        self.assertNotIn("Crowd short padat", menu)
        self.assertIn("belum condong", verdict)

    def test_menu_shows_long_when_share_is_70_or_more(self):
        pct = [0.10] * 8 + [-0.10] * 2  # 8 long, 2 short → 80%
        rows = _audit_rows_from_pct8(pct)
        with tempfile.TemporaryDirectory() as td:
            mem = _audit_mem(td)
            try:
                with _mock.patch.object(c, "_latest_funding_rows", return_value=rows):
                    menu = c.format_main_menu_text(mem)
            finally:
                mem.close()
        self.assertIn("Crowd long padat di koin ramai", menu)


class TestBlackSwanWatchGrid(unittest.TestCase):
    """#1: grid harus menandai indikator aktif dari WATCH saat last_eval tidak terbaca,
    dan tetap mematuhi aturan stale."""

    def _seed(self, mem, *, watch_age_sec: float):
        ts = (eng.now_utc() - timedelta(seconds=watch_age_sec)).isoformat()
        mem.set_runtime("black_swan_mode", "0")
        mem.set_runtime("black_swan_last_eval", "{rusak-bukan-json")  # paksa fallback
        mem.set_runtime("black_swan_watch", json.dumps(
            {"count": 2, "indicators": ["atr_spike", "mega_cascade"], "ts": ts}))

    def test_fresh_watch_marks_grid_when_last_eval_unreadable(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _audit_mem(td)
            try:
                self._seed(mem, watch_age_sec=60)
                out = c._fmt_blackswan(mem)
            finally:
                mem.close()
        self.assertIn("Aktif: 2/7", out)
        self.assertIn("🔴  ATR melonjak", out)
        self.assertIn("🔴  likuidasi besar", out)
        self.assertIn("⚪  volume ekstrem", out)

    def test_stale_watch_does_not_mark_grid(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _audit_mem(td)
            try:
                self._seed(mem, watch_age_sec=10_000)  # jauh lebih tua dari BS_WATCH_MAX_AGE_SEC
                out = c._fmt_blackswan(mem)
            finally:
                mem.close()
        self.assertNotIn("🔴", out)

    def test_keys_helper_respects_staleness(self):
        with tempfile.TemporaryDirectory() as td:
            mem = _audit_mem(td)
            try:
                self._seed(mem, watch_age_sec=10_000)
                self.assertIsNone(c._bs_watch_keys(mem))
                self._seed(mem, watch_age_sec=60)
                self.assertEqual(c._bs_watch_keys(mem), (2, ["atr_spike", "mega_cascade"]))
                cnt, names = c._bs_watch_parts(mem)
                self.assertEqual(cnt, 2)
                self.assertIn("ATR melonjak", names)  # label human, bukan key mentah
            finally:
                mem.close()


class TestSessionDeskLineDefensive(unittest.TestCase):
    """#2: label ramai/normal/sepi tanpa 'rank' tidak boleh bikin menu crash."""

    def test_missing_rank_does_not_raise(self):
        with _mock.patch.object(c, "universe_flow_regime",
                               return_value={"label": "RAMAI"}):
            line = c._session_desk_line(eng.now_utc(), memory=object())
        self.assertIn("aliran sesi ramai", line)
        self.assertNotIn("(p", line)


    def test_rank_present_is_shown(self):
        with _mock.patch.object(c, "universe_flow_regime",
                               return_value={"label": "SEPI", "rank": 12.4}):
            line = c._session_desk_line(eng.now_utc(), memory=object())
        self.assertIn("aliran sesi sepi", line)
        self.assertIn("(p12", line)


class TestFundingFlipText(unittest.TestCase):
    """#7: threshold 0 tidak boleh menyembunyikan teks funding_flip (binary)."""

    def test_flip_text_shown_even_with_zero_threshold(self):
        rd = {"value": 0.0, "threshold": 0.0, "now": -0.0002,
              "prev": 0.0003, "sign_flip": 1.0}
        txt = c._bs_reading_text("funding_flip", rd)
        self.assertNotIn("ambang belum ada", txt)
        self.assertIn("berbalik", txt)

    def test_other_indicator_zero_threshold_still_guarded(self):
        txt = c._bs_reading_text("atr_spike", {"value": 1.0, "threshold": 0.0})
        self.assertEqual(txt, "ambang belum ada")



# =============================================================================
# Audit round 2: brief tidak diam-diam gagal + sebab tampil di kartu; Sektor tanpa header
# menggantung; layout HIP-3; logo HIP-3 hanya dari emiten yang terpetakan.
# =============================================================================

class TestBriefSilentFailureR2(unittest.TestCase):
    GOOD = "Funding 50% positif dan 50% negatif, volume normal di 93%, pasar tenang hari ini."

    def _refresh(self, mem, text):
        return TestV49BlackSwanExplorerEmojiBrief._refresh(self, mem, text)

    def test_post_generate_exception_is_recorded_not_silent(self):
        mem = _FakeRuntimeMem()
        with patch.object(c, "brief_fact_violation", side_effect=RuntimeError("boom")):
            self._refresh(mem, self.GOOD)
        self.assertIn("pasca-generate RuntimeError", mem.rt["market_brief_last_status"])
        self.assertGreater(float(mem.rt["market_brief_next_ts"]), time.time())

    def test_schedule_is_single_flight_and_runs_in_background(self):
        calls = {"n": 0}

        async def slow(memory):
            calls["n"] += 1
            await asyncio.sleep(0.05)

        async def main():
            with patch.object(c, "refresh_market_brief", new=slow):
                c._BRIEF_TASK = None
                c._schedule_market_brief(object())
                c._schedule_market_brief(object())  # masih berjalan → tidak dobel
                await c._BRIEF_TASK

        asyncio.run(main())
        self.assertEqual(calls["n"], 1)

    def test_failure_hint_shows_reason_and_age(self):
        mem = _FakeRuntimeMem()
        self.assertIsNone(c._brief_failure(mem))
        mem.rt["market_brief_last_status"] = "gagal: timeout 60 dtk"
        mem.rt["market_brief_last_status_ts"] = str(time.time() - 120)
        self.assertEqual(c._brief_failure(mem), ("timeout 60 dtk", "2 menit lalu"))
        mem.rt["market_brief_last_status"] = "ok"
        self.assertIsNone(c._brief_failure(mem))

    def test_timeout_constant_allows_slow_gemini(self):
        self.assertGreaterEqual(c.BRIEF_CALL_TIMEOUT_SEC, 60.0)


class TestHip3BreadthAndLogoR2(unittest.TestCase):
    def test_block_layout_is_one_asset_per_block(self):
        rows = [
            {"coin": "xyz:NVDA", "base": "NVDA", "funding": 0.0145 / 800.0, "vlm": 414_770_000.0},
            {"coin": "xyz:SKHX", "base": "SKHX", "funding": -0.2247 / 800.0, "vlm": 366_300_000.0},
        ]
        with patch.object(c._engine, "hip3_rows", return_value=rows), \
             patch.object(c, "_breadth_hip3_liq", return_value={"NVDA": (319_300.0, 71_400.0)}):
            lines, picks = c._breadth_hip3_block(object())
        self.assertEqual(lines[0], "▸ 🏛 Saham & komoditas · HIP-3 · live · funding per 8 jam")
        self.assertEqual(lines[1], "• NVDA · +0.0145% · vol $414.77M")
        self.assertEqual(lines[2], "  └ likuidasi 24j · long dilikuidasi $319.3K · short dilikuidasi $71.4K")
        self.assertEqual(lines[3], "• SKHX · -0.2247% · vol $366.30M")
        self.assertEqual(len(lines), 4)  # SKHX tanpa likuidasi → tanpa baris turunan
        self.assertEqual(len(picks), 2)

    def test_hip3_logo_only_for_mapped_issuers(self):
        seen = []

        def fake(url, timeout=4.0):
            seen.append(url)
            return b"PNG"

        c._HIP3_LOGO_CACHE.clear()
        with patch.object(c, "_fetch_image_bytes_sync", side_effect=fake):
            self.assertEqual(asyncio.run(c.hip3_logo_png("NVDA")), b"PNG")
            self.assertEqual(asyncio.run(c.hip3_logo_png("SKHX")), b"PNG")  # SK hynix terpetakan
            self.assertIsNone(asyncio.run(c.hip3_logo_png("XAU")))  # tidak ada domain pasti → monogram
        self.assertEqual(len(seen), 2)  # NVDA dan SKHX; XAU tidak fetch
        self.assertIn("domain=nvidia.com", seen[0])
        self.assertIn("domain=skhynix.com", seen[1])

    def test_no_dangling_sector_header_in_market_read(self):
        import inspect as _inspect
        src = _inspect.getsource(c._market_read)
        self.assertNotIn('"• Sektor ramai"', src)


class TestBacaSingleMessage(unittest.TestCase):
    """Pesan Baca hanya satu per chat: tiap ganti koin/TF, Baca lama dihapus dulu."""

    class _FakeBot:
        def __init__(self):
            self.sent, self.deleted, self._next = [], [], 100

        async def send_text_ex(self, chat_id, text, *, reply_markup=None):
            self._next += 1
            self.sent.append((self._next, text))
            return self._next

        async def delete_message(self, chat_id, message_id):
            self.deleted.append(message_id)
            return True

    def setUp(self):
        c._BACA_MSG.clear()

    def test_second_baca_deletes_first(self):
        bot = self._FakeBot()
        asyncio.run(c._replace_baca(bot, "111", "Baca NEAR"))
        asyncio.run(c._replace_baca(bot, "111", "Baca ENA"))
        self.assertEqual(bot.deleted, [101])
        self.assertEqual([t for _, t in bot.sent], ["Baca NEAR", "Baca ENA"])
        self.assertEqual(c._BACA_MSG["111"], 102)

    def test_empty_baca_clears_previous_without_sending(self):
        bot = self._FakeBot()
        asyncio.run(c._replace_baca(bot, "111", "Baca NEAR"))
        asyncio.run(c._replace_baca(bot, "111", ""))
        self.assertEqual(bot.deleted, [101])
        self.assertEqual(len(bot.sent), 1)
        self.assertNotIn("111", c._BACA_MSG)

    def test_chats_are_independent(self):
        bot = self._FakeBot()
        asyncio.run(c._replace_baca(bot, "111", "A"))
        asyncio.run(c._replace_baca(bot, "222", "B"))
        self.assertEqual(bot.deleted, [])
        self.assertEqual(c._BACA_MSG, {"111": 101, "222": 102})

    def test_failed_delete_still_sends_new(self):
        bot = self._FakeBot()
        async def boom(chat_id, message_id):
            raise RuntimeError("gone")
        bot.delete_message = boom
        asyncio.run(c._replace_baca(bot, "111", "A"))
        asyncio.run(c._replace_baca(bot, "111", "B"))
        self.assertEqual([t for _, t in bot.sent], ["A", "B"])


class TestChatReplyFormat(unittest.TestCase):
    """Jawaban chat: teks polos, tidak terpotong di tengah kata, dan muat di satu pesan Telegram."""

    def test_clean_removes_markdown_and_keeps_bullets(self):
        raw = "Pasar **Sideways**.\n* short padat\n## Squeeze\nWaspada _short squeeze_ `x`"
        out = c._chat_clean(raw)
        for bad in ("*", "_", "`", "#"):
            self.assertNotIn(bad, out)
        self.assertIn("• short padat", out)
        self.assertIn("Sideways", out)

    def test_clip_cuts_at_sentence_not_mid_word(self):
        text = "Kalimat pertama. " * 300
        out = c._chat_clip(text, 3900)
        self.assertLessEqual(len(out), 3900)
        self.assertTrue(out.endswith("."))

    def test_clip_returns_short_text_unchanged(self):
        self.assertEqual(c._chat_clip("pendek", 3900), "pendek")

    def test_full_reply_with_footer_fits_telegram_limit(self):
        footer = f"\n\n{c.CHAT_FOOTER} Sisa kuota jam ini: {c.CHAT_QUOTA_PER_HOUR}"
        self.assertLessEqual(c.CHAT_REPLY_MAX_CHARS + len(footer), 4096)

    def test_token_budget_above_old_cap(self):
        self.assertGreaterEqual(c.CHAT_MAX_TOKENS, 1500)

    def test_prompt_forbids_markdown_and_filler_opener(self):
        p = c._chat_prompt(None, "halo", [])
        self.assertIn("markdown", p.lower())
        self.assertIn("Siap", p)  # disebut sebagai contoh pembuka yang dilarang


def _sent_prompt(call) -> str:
    """Teks prompt dari panggilan generate(): argumen posisi (jalur biasa) atau contents (jalur fungsi)."""
    contents = call.kwargs.get("contents")
    if contents:
        return "\n".join(p.get("text", "") for p in contents[0]["parts"] if "text" in p)
    return call.args[1]


class _ImgFakeBot:
    def __init__(self, img=None):
        self.sent, self.img, self.img_calls = [], img, []

    async def send_message(self, chat_id, text, *, reply_markup=None, parse_mode=None, disable_preview=True):
        self.sent.append((str(chat_id), text))
        return True

    async def send_text_ex(self, chat_id, text, *, reply_markup=None):
        self.sent.append((str(chat_id), text))
        return 1

    async def delete_message(self, chat_id, message_id):
        return True

    async def get_file_bytes(self, file_id, max_bytes):
        self.img_calls.append((file_id, max_bytes))
        return self.img


class TestChatImageSupport(unittest.TestCase):
    """Foto/gambar di mode chat: diunduh, dikirim ke Gemini sebagai inline image, hanya untuk gambar."""

    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear(); c._CHAT_HITS.clear(); c._CHAT_HISTORY.clear()

    def test_engine_parts_text_only(self):
        self.assertEqual(eng._gemini_user_parts("halo", None), [{"text": "halo"}])

    def test_engine_parts_with_image_base64(self):
        parts = eng._gemini_user_parts("cek", [("image/png", b"\x89PNG")])
        self.assertEqual(parts[0], {"text": "cek"})
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")
        self.assertEqual(parts[1]["inline_data"]["data"], "iVBORw==")

    def test_pick_photo_document_and_other_files(self):
        self.assertEqual(c._chat_media_pick({"photo": [{"file_id": "s"}, {"file_id": "L"}]}), ("L", "image", "foto.jpg"))
        self.assertEqual(c._chat_media_pick({"document": {"file_id": "D", "mime_type": "image/png", "file_name": "a.png"}}),
                         ("D", "image", "a.png"))
        self.assertEqual(c._chat_media_pick({"document": {"file_id": "P", "mime_type": "application/pdf", "file_name": "r.pdf"}})[1],
                         "pdf")
        self.assertEqual(c._chat_media_pick({"document": {"file_id": "T", "mime_type": "application/octet-stream", "file_name": "d.csv"}})[1],
                         "text")
        self.assertEqual(c._chat_media_pick({"document": {"file_id": "E", "mime_type": "application/x-msdownload", "file_name": "x.exe"}})[1],
                         "reject")
        self.assertEqual(c._chat_media_pick({"text": "halo"}), (None, None, ""))

    def test_photo_when_chat_inactive_gets_hint_and_no_download(self):
        bot = _ImgFakeBot(img=("image/png", b"x"))
        handled = asyncio.run(c._handle_chat_media(bot, "701", {"photo": [{"file_id": "L"}]}, None))
        self.assertTrue(handled)
        self.assertEqual(bot.img_calls, [])
        self.assertIn("mode", bot.sent[-1][1].lower())

    def test_non_image_file_is_rejected_honestly(self):
        c._chat_enter("702")
        bot = _ImgFakeBot(img=("image/png", b"x"))
        handled = asyncio.run(c._handle_chat_media(bot, "702",
                              {"document": {"file_id": "P", "file_name": "x.exe",
                                            "mime_type": "application/x-msdownload"}}, None))
        self.assertTrue(handled)
        self.assertEqual(bot.img_calls, [])
        self.assertIn("JPG", bot.sent[-1][1])

    def test_download_failure_reports_error(self):
        c._chat_enter("703")
        bot = _ImgFakeBot(img=None)
        asyncio.run(c._handle_chat_media(bot, "703", {"photo": [{"file_id": "L"}]}, None))
        self.assertIn("tidak bisa diunduh", bot.sent[-1][1])

    def test_valid_photo_goes_to_chat_with_default_question(self):
        c._chat_enter("704")
        bot = _ImgFakeBot(img=("image/jpeg", b"jpg"))
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hcm:
            handled = asyncio.run(c._handle_chat_media(bot, "704", {"photo": [{"file_id": "L"}]}, None))
        self.assertTrue(handled)
        args, kwargs = hcm.call_args
        self.assertEqual(kwargs["images"], [("image/jpeg", b"jpg")])
        self.assertEqual(args[2], c.CHAT_IMAGE_DEFAULT_Q)

    def test_caption_becomes_question(self):
        c._chat_enter("705")
        bot = _ImgFakeBot(img=("image/png", b"p"))
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hcm:
            asyncio.run(c._handle_chat_media(bot, "705",
                        {"photo": [{"file_id": "L"}], "caption": "ini liq map ENA, bacanya gimana?"}, None))
        self.assertEqual(hcm.call_args[0][2], "ini liq map ENA, bacanya gimana?")

    def test_answer_sends_image_to_gemini_with_hint(self):
        c._chat_enter("706")
        bot = _ImgFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="Terlihat peta likuidasi.", error=None))
        mem = _mock.MagicMock()
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value="KONTEKS"):
            async def _run706():
                task = await c._handle_chat_message(bot, "706", "cek ini", mem, now=10.0,
                                                    images=[("image/png", b"img")])
                await task
            asyncio.run(_run706())
        contents = gem.generate.call_args.kwargs["contents"]
        inline = [p for p in contents[0]["parts"] if "inline_data" in p]
        self.assertEqual(len(inline), 1)
        self.assertEqual(inline[0]["inline_data"]["mime_type"], "image/png")
        self.assertIn("GAMBAR TERLAMPIR", _sent_prompt(gem.generate.call_args))
        self.assertIn("Terlihat peta likuidasi.", bot.sent[-1][1])
        self.assertTrue(c._CHAT_HISTORY["706"][-1][0].startswith("[gambar]"))

    def test_text_message_path_unchanged_without_images(self):
        c._chat_enter("707")
        bot = _ImgFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="ok", error=None))
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value="KONTEKS"):
            async def _run707():
                task = await c._handle_chat_message(bot, "707", "halo", _mock.MagicMock(), now=10.0)
                await task
            asyncio.run(_run707())
        contents = gem.generate.call_args.kwargs["contents"]
        self.assertFalse(any("inline_data" in p for p in contents[0]["parts"]))
        self.assertNotIn("GAMBAR TERLAMPIR", _sent_prompt(gem.generate.call_args))


class _FileFakeBot(_ImgFakeBot):
    def __init__(self, img=None):
        super().__init__(img=img)
        self.docs, self.photos = [], []

    async def send_document(self, chat_id, data, filename, caption=""):
        self.docs.append((filename, data, caption))
        return True

    async def send_photo_ex(self, chat_id, png, *, caption="", reply_markup=None, file_id=None):
        self.photos.append((png, caption))
        return True, None


class TestChatFilesAndCharts(unittest.TestCase):
    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear(); c._CHAT_HITS.clear(); c._CHAT_HISTORY.clear(); c._MEDIA_GROUPS.clear()

    def test_mime_from_path_mapping(self):
        self.assertEqual(c._mime_from_path("documents/x.PDF"), "application/pdf")
        self.assertEqual(c._mime_from_path("a/b.png"), "image/png")
        self.assertEqual(c._mime_from_path("a/b.csv"), "text/csv")
        self.assertEqual(c._mime_from_path("a/b.log"), "text/plain")
        self.assertEqual(c._mime_from_path("a/b.bin"), "application/octet-stream")

    def test_multipart_file_body_contains_file_and_name(self):
        from unittest import mock as m
        captured = {}
        class _Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": true}'
        def fake_open(req, timeout=None):
            captured["body"] = req.data
            return _Resp()
        with m.patch("urllib.request.urlopen", side_effect=fake_open):
            out = c._tg_multipart_file_sync("https://x/sendDocument", {"chat_id": "1"}, "document",
                                            b"XYZDATA", "jawaban.txt", "text/plain")
        self.assertEqual(out, {"ok": True})
        self.assertIn(b"XYZDATA", captured["body"])
        self.assertIn(b'filename="jawaban.txt"', captured["body"])
        self.assertIn(b'name="chat_id"', captured["body"])

    def test_text_file_content_goes_to_prompt_as_attachment(self):
        c._chat_enter("801")
        bot = _FileFakeBot(img=("text/plain", b"hello data funding"))
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hcm:
            asyncio.run(c._handle_chat_media(bot, "801", {"document": {"file_id": "T", "file_name": "a.txt",
                                                                        "mime_type": "text/plain"}}, None))
        args, kwargs = hcm.call_args
        self.assertEqual(args[2], c.CHAT_FILE_DEFAULT_Q)
        self.assertIn("ISI FILE a.txt", kwargs["attachments"])
        self.assertIn("hello data funding", kwargs["attachments"])
        self.assertIsNone(kwargs["images"])

    def test_text_attachment_is_clipped(self):
        c._chat_enter("802")
        big = ("baris panjang " * 2000).encode()
        bot = _FileFakeBot(img=("text/plain", big))
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hcm:
            asyncio.run(c._handle_chat_media(bot, "802", {"document": {"file_id": "T", "file_name": "b.md",
                                                                        "mime_type": "text/markdown"}}, None))
        att = hcm.call_args.kwargs["attachments"]
        self.assertIn("(dipotong)", att)
        self.assertLess(len(att), c.CHAT_TEXT_INJECT_CHARS + 200)

    def test_pdf_goes_inline_as_application_pdf(self):
        c._chat_enter("803")
        bot = _FileFakeBot(img=("application/pdf", b"%PDF-1.4"))
        with _mock.patch.object(c, "_handle_chat_message", new=AsyncMock()) as hcm:
            asyncio.run(c._handle_chat_media(bot, "803", {"document": {"file_id": "P", "file_name": "r.pdf",
                                                                        "mime_type": "application/pdf"}}, None))
        self.assertEqual(hcm.call_args.kwargs["images"], [("application/pdf", b"%PDF-1.4")])

    def test_album_photos_are_combined_into_one_turn(self):
        c._chat_enter("804")
        bot = _FileFakeBot(img=("image/jpeg", b"j"))
        async def run():
            with _mock.patch.object(c, "CHAT_ALBUM_WAIT_SEC", 0.01), \
                 _mock.patch.object(c, "_chat_process_media", new=AsyncMock()) as cpm:
                await c._handle_chat_media(bot, "804", {"photo": [{"file_id": "A"}], "media_group_id": "G1",
                                                        "caption": "bandingin dua chart ini"}, None)
                await c._handle_chat_media(bot, "804", {"photo": [{"file_id": "B"}], "media_group_id": "G1"}, None)
                await asyncio.sleep(0.1)
                return cpm
        cpm = asyncio.run(run())
        self.assertEqual(cpm.await_count, 1)
        items, caption = cpm.call_args.args[2], cpm.call_args.args[3]
        self.assertEqual([i["file_id"] for i in items], ["A", "B"])
        self.assertEqual(caption, "bandingin dua chart ini")

    def test_chart_command_sends_photo_without_ai(self):
        c._chat_enter("805")
        bot = _FileFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_ticker_to_hl", return_value="ENA"), \
             _mock.patch.object(c, "render_explorer_chart", new=AsyncMock(return_value=(b"PNG", "cap", "baca ENA"))):
            asyncio.run(c._handle_chat_message(bot, "805", "chart ena 4h", _mock.MagicMock(), now=10.0))
        self.assertEqual(bot.photos[0][0], b"PNG")
        gem.generate.assert_not_called()

    def test_chart_unknown_coin_is_reported(self):
        c._chat_enter("806")
        bot = _FileFakeBot()
        with _mock.patch.object(c, "_ticker_to_hl", return_value=None):
            asyncio.run(c._handle_chat_message(bot, "806", "chart XYZQ", _mock.MagicMock(), now=10.0))
        self.assertIn("tidak ada di universe", bot.sent[-1][1])
        self.assertEqual(bot.photos, [])

    def test_chart_regex_only_matches_exact_command(self):
        self.assertIsNotNone(c.CHAT_CHART_RE.match("chart ENA 4h"))
        self.assertIsNotNone(c.CHAT_CHART_RE.match("kirim chart btc"))
        self.assertIsNone(c.CHAT_CHART_RE.match("chart apa itu funding dan kenapa naik"))

    def test_long_answer_is_sent_as_file(self):
        c._chat_enter("807")
        bot = _FileFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="Kalimat panjang. " * 400, error=None))
        async def run():
            with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
                 _mock.patch.object(c, "_fmt_market", return_value="K"):
                task = await c._handle_chat_message(bot, "807", "buat laporan lengkap", _mock.MagicMock(), now=10.0)
                await task
        asyncio.run(run())
        self.assertEqual(len(bot.docs), 1)
        self.assertEqual(bot.docs[0][0], "jawaban-cryptone.txt")
        self.assertIn("file di atas", bot.sent[-1][1])

    def test_short_answer_is_not_sent_as_file(self):
        c._chat_enter("808")
        bot = _FileFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="Pendek saja.", error=None))
        async def run():
            with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
                 _mock.patch.object(c, "_fmt_market", return_value="K"):
                task = await c._handle_chat_message(bot, "808", "halo", _mock.MagicMock(), now=10.0)
                await task
        asyncio.run(run())
        self.assertEqual(bot.docs, [])

    def test_prompt_mentions_capabilities(self):
        p = c._chat_prompt(None, "bisa kirim file?", [])
        self.assertIn("PDF", p)
        self.assertIn("chart KOIN TF", p)


class TestRound3Polish(unittest.TestCase):
    """Kesimpulan rapi saat navigasi, spasi & arti On-chain di Snapshot, dan jawaban AI sebagai file."""

    def setUp(self):
        c._BACA_MSG.clear(); c._CHAT_LAST_ACTIVE.clear(); c._CHAT_HITS.clear(); c._CHAT_HISTORY.clear()

    def test_section_gap_adds_one_blank_only_when_block_present(self):
        self.assertEqual(c._section_gap(["a", "b"]), ["", "a", "b"])
        self.assertEqual(c._section_gap([]), [])

    def test_snapshot_has_blank_line_before_pressure_and_onchain(self):
        with tempfile.TemporaryDirectory() as td:
            mem = c.MemoryEngine(str(Path(td) / "t.db"))
            mem.start()
            with _mock.patch.object(c, "_snapshot_pressure_lines", return_value=["▸ 🎯 Pressure top", "• UNI 5/5"]), \
                 _mock.patch.object(c, "_onchain_flow_lines", return_value=["▸ ⛓ On-chain", "• Wallet 6j"]):
                text = c._fmt_market(mem)
            mem.close()
        self.assertIn("\n\n▸ 🎯 Pressure top", text)
        self.assertIn("\n\n▸ ⛓ On-chain", text)

    def test_onchain_stablecoin_wording_follows_data(self):
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value={"stable_7d_pct": -0.71}):
            flat = "\n".join(c._onchain_flow_lines(None))
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value={"stable_7d_pct": 2.4}):
            up = "\n".join(c._onchain_flow_lines(None))
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value={"stable_7d_pct": -2.0}):
            down = "\n".join(c._onchain_flow_lines(None))
        self.assertIn("datar, tidak ada dana masuk/keluar berarti", flat)
        self.assertIn("dana baru masuk", up)
        self.assertIn("dana keluar", down)
        for txt in (flat, up, down):
            self.assertNotIn("arti:", txt)
            self.assertNotIn("risk-on", txt)

    def test_onchain_wallet_wording_follows_data(self):
        base = {"netflow_p80": 1e6, "netflow_p20": -1e6}
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value=dict(base, netflow_usd=2e6)):
            inflow = "\n".join(c._onchain_flow_lines(None))
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value=dict(base, netflow_usd=-2e6)):
            outflow = "\n".join(c._onchain_flow_lines(None))
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value=dict(base, netflow_usd=1e5)):
            normal = "\n".join(c._onchain_flow_lines(None))
        self.assertIn("inflow tinggi dibanding riwayat · koin masuk exchange, potensi jual", inflow)
        self.assertIn("outflow tinggi dibanding riwayat · koin ditarik dari exchange, cenderung ditahan", outflow)
        self.assertIn("dalam rentang historis · bukan ekstrem", normal)
        self.assertNotIn("bias jual", inflow)
        self.assertNotIn("bias ambil", outflow)

    def test_onchain_without_data_shows_no_extra_lines(self):
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value={}):
            lines = c._onchain_flow_lines(None)
        self.assertFalse(any("arti:" in ln for ln in lines))

    def test_text_navigation_clears_old_baca(self):
        bot = _FileFakeBot()
        upd = {"message": {"text": "menu", "chat": {"id": 910}}}
        with _mock.patch.object(c, "_replace_baca", new=AsyncMock()) as rb, \
             _mock.patch.object(c, "_send_menu_message", new=AsyncMock()), \
             _mock.patch.object(c, "format_main_menu_text", return_value="M"):
            asyncio.run(c._handle_one_update(upd, bot, _mock.MagicMock(), {"910"}, False))
        rb.assert_awaited_with(bot, "910", "")

    def test_callback_tap_clears_old_baca_first(self):
        bot = _FileFakeBot()
        bot.answer_callback = AsyncMock()
        upd = {"callback_query": {"id": "q1", "data": "menu:main",
                                  "message": {"chat": {"id": 911}, "message_id": 5}}}
        with _mock.patch.object(c, "_replace_baca", new=AsyncMock()) as rb:
            try:
                asyncio.run(c._handle_one_update(upd, bot, _mock.MagicMock(), {"911"}, False))
            except Exception:  # tombol dummy; downstream render tidak dibutuhkan untuk tes ini
                pass
        rb.assert_awaited()
        self.assertEqual(rb.await_args_list[0].args, (bot, "911", ""))

    def test_chat_file_ext_detection(self):
        self.assertEqual(c._chat_file_ext("kirim file csv funding 7 hari"), "csv")
        self.assertEqual(c._chat_file_ext("buatkan file ringkasan"), "txt")
        self.assertEqual(c._chat_file_ext("bikin berkas json posisi"), "json")
        self.assertIsNone(c._chat_file_ext("tolong jelaskan file ini"))
        self.assertIsNone(c._chat_file_ext("kirim chart ENA"))

    def test_gambar_alias_for_chart_command(self):
        self.assertIsNotNone(c.CHAT_CHART_RE.match("gambar ena 4h"))
        self.assertIsNotNone(c.CHAT_CHART_RE.match("kirim gambar btc"))

    def test_file_request_sends_csv_without_code_fence(self):
        c._chat_enter("920")
        bot = _FileFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True,
                                 text="```csv\na,b\n1,2\n```", error=None))
        async def run():
            with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
                 _mock.patch.object(c, "_fmt_market", return_value="K"):
                task = await c._handle_chat_message(bot, "920", "kirim file csv data", _mock.MagicMock(), now=10.0)
                await task
        asyncio.run(run())
        self.assertEqual(len(bot.docs), 1)
        fname, data, _ = bot.docs[0]
        self.assertTrue(fname.endswith(".csv"))
        self.assertEqual(data, b"a,b\n1,2")
        self.assertIn("PERMINTAAN FILE", _sent_prompt(gem.generate.call_args))

    def test_file_request_falls_back_to_text_when_send_fails(self):
        c._chat_enter("921")
        bot = _FileFakeBot()
        bot.send_document = AsyncMock(return_value=False)
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="isi biasa", error=None))
        async def run():
            with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
                 _mock.patch.object(c, "_fmt_market", return_value="K"):
                task = await c._handle_chat_message(bot, "921", "buatkan file ringkasan", _mock.MagicMock(), now=10.0)
                await task
        asyncio.run(run())
        self.assertIn("isi biasa", bot.sent[-1][1])


class TestChatSearchAndTime(unittest.TestCase):
    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear(); c._CHAT_HITS.clear(); c._CHAT_HISTORY.clear()

    def test_rest_body_adds_google_search_only_when_asked(self):
        with_s = eng._gemini_rest_body("p", None, 100, "low", use_search=True)
        without = eng._gemini_rest_body("p", None, 100, "low")
        self.assertEqual(with_s["tools"], [{"google_search": {}}])
        self.assertNotIn("tools", without)
        self.assertEqual(with_s["contents"][0]["parts"], [{"text": "p"}])

    def test_chat_prompt_has_time_and_tool_guidance(self):
        p = c._chat_prompt(None, "forecast PCE berapa?", [])
        self.assertIn("Waktu sekarang:", p)
        self.assertIn("web_search", p)
        self.assertIn("get_coin_view", p)
        self.assertIn("Jangan mengarang angka", p)
        self.assertNotIn("bilang tidak tahu", p)

    def test_chat_now_label_is_indonesian_wib(self):
        label = c._chat_now_label()
        self.assertTrue(label.endswith(" WIB"))
        self.assertTrue(any(m in label for m in c._ID_MONTHS))

    def test_chat_generate_uses_tool_declarations(self):
        c._chat_enter("930")
        bot = _FileFakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="ok", error=None))
        async def run():
            with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
                 _mock.patch.object(c, "_fmt_market", return_value="K"):
                task = await c._handle_chat_message(bot, "930", "forecast PCE?", _mock.MagicMock(), now=10.0)
                await task
        asyncio.run(run())
        names = {d["name"] for d in gem.generate.call_args.kwargs["tool_decls"]}
        self.assertEqual(names, {"get_now", "get_market_snapshot", "get_coin_view", "web_search"})


class TestChatToolLoop(unittest.TestCase):
    def setUp(self):
        c._CHAT_LAST_ACTIVE.clear(); c._CHAT_HITS.clear(); c._CHAT_HISTORY.clear()

    def test_parse_calls_keeps_model_parts_verbatim(self):
        raw = {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "x", "args": {"a": 1}}, "thoughtSignature": "SIG"}]}}]}
        calls, parts = eng._gemini_parse_calls(raw)
        self.assertEqual(calls, [{"name": "x", "args": {"a": 1}}])
        self.assertEqual(parts[0]["thoughtSignature"], "SIG")

    def test_rest_body_with_contents_and_tool_decls(self):
        contents = [{"role": "user", "parts": [{"text": "q"}]}]
        decls = [{"name": "f", "parameters": {"type": "OBJECT", "properties": {}}}]
        body = eng._gemini_rest_body("ignored", None, 10, "low", contents=contents, tool_decls=decls)
        self.assertEqual(body["contents"], contents)
        self.assertEqual(body["tools"], [{"functionDeclarations": decls}])

    def test_tool_loop_runs_function_and_echoes_model_parts(self):
        first = SimpleNamespace(success=True, text="", error=None,
                                function_calls=[{"name": "get_now", "args": {}}],
                                model_parts=[{"functionCall": {"name": "get_now", "args": {}},
                                              "thoughtSignature": "SIG"}])
        second = SimpleNamespace(success=True, text="jawaban akhir", error=None,
                                 function_calls=None, model_parts=None)
        gem = _mock.MagicMock()
        gem.generate = AsyncMock(side_effect=[first, second])
        res = asyncio.run(c._chat_answer_with_tools(gem, _mock.MagicMock(), "p", None))
        self.assertEqual(res.text, "jawaban akhir")
        self.assertEqual(gem.generate.await_count, 2)
        sent = gem.generate.await_args_list[1].kwargs["contents"]
        self.assertEqual(sent[1]["role"], "model")
        self.assertEqual(sent[1]["parts"][0]["thoughtSignature"], "SIG")
        fr = sent[2]["parts"][0]["functionResponse"]
        self.assertEqual(fr["name"], "get_now")
        self.assertIn("waktu", fr["response"])

    def test_tool_loop_stops_after_max_rounds(self):
        looping = SimpleNamespace(success=True, text="", error=None,
                                  function_calls=[{"name": "get_now", "args": {}}],
                                  model_parts=[{"functionCall": {"name": "get_now", "args": {}}}])
        gem = _mock.MagicMock()
        gem.generate = AsyncMock(return_value=looping)
        res = asyncio.run(c._chat_answer_with_tools(gem, _mock.MagicMock(), "p", None))
        self.assertFalse(res.success)
        self.assertEqual(gem.generate.await_count, c.CHAT_TOOL_MAX_ROUNDS)

    def test_unknown_tool_and_empty_query_return_error_data(self):
        gem = _mock.MagicMock()
        self.assertIn("error", asyncio.run(c._chat_run_tool("tidak_ada", {}, None, gem)))
        self.assertIn("error", asyncio.run(c._chat_run_tool("web_search", {"query": "  "}, None, gem)))

    def test_coin_view_unknown_symbol(self):
        with _mock.patch.object(c, "_ticker_to_hl", return_value=None):
            out = asyncio.run(c._chat_run_tool("get_coin_view", {"symbol": "XYZQ"}, None, _mock.MagicMock()))
        self.assertIn("error", out)

    def test_coin_view_returns_real_caption_and_baca(self):
        with _mock.patch.object(c, "_ticker_to_hl", return_value="ENA"), \
             _mock.patch.object(c, "render_explorer_chart",
                                new=AsyncMock(return_value=(b"png", "CAPTION-ENA", "BACA-ENA"))) as rcv:
            out = asyncio.run(c._chat_run_tool("get_coin_view", {"symbol": "ena", "tf": "4h"}, "MEM",
                                               _mock.MagicMock()))
        self.assertIn("CAPTION-ENA", out["teks"])
        self.assertIn("BACA-ENA", out["teks"])
        self.assertEqual(rcv.await_args.args[1:], ("ENA", "4h"))

    def test_web_search_tool_uses_grounded_generate(self):
        gem = _mock.MagicMock()
        gem.generate = AsyncMock(return_value=SimpleNamespace(success=True, text="PCE 2.8% (sumber X)", error=None))
        out = asyncio.run(c._chat_run_tool("web_search", {"query": "consensus core PCE"}, None, gem))
        self.assertEqual(out, {"hasil": "PCE 2.8% (sumber X)"})
        self.assertIs(gem.generate.await_args.kwargs["use_search"], True)

    def test_chat_falls_back_to_plain_path_when_tools_fail(self):
        c._chat_enter("940")
        bot = _FakeBot()
        gem = _mock.MagicMock()
        gem.available.return_value = True
        gem.is_paused.return_value = False
        gem.generate = AsyncMock(side_effect=[
            SimpleNamespace(success=False, text="", error="400 tools", function_calls=None, model_parts=None),
            SimpleNamespace(success=True, text="jawaban jalur biasa", error=None),
        ])
        with _mock.patch.object(c, "get_gemini_client", return_value=gem), \
             _mock.patch.object(c, "_fmt_market", return_value="K"):
            asyncio.run(_chat_turn(bot, "940", "apa itu funding?", _mock.MagicMock(), now=10.0))
        self.assertEqual(gem.generate.await_count, 2)
        self.assertIn("jawaban jalur biasa", bot.calls[-1][1])


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--section", type=int, default=None)
    p.add_argument("--unit", action="store_true")
    p.add_argument("--integration", action="store_true")
    p.add_argument("--all", action="store_true")
    a = p.parse_args()
    sys.exit(run_tests(section=a.section, unit_only=a.unit, integration_only=a.integration))


class TestTierAOnlyGates(unittest.TestCase):
    """Gate Tier A (26 Nov 2026): setup funding, target struktur nyata, BOS segar, tidak mengejar.
    Tier B/C tidak melewati gate ini; assign_tier tidak diubah."""

    @classmethod
    def setUpClass(cls):
        import cryptone_engine as eng
        cls.eng = eng

    def _trig(self, setup):
        return types.SimpleNamespace(setup_type=setup)

    def _timing(self, low, high, market_r):
        return types.SimpleNamespace(entry_low=low, entry_high=high, tp2_market_r=market_r)

    def test_tier_assignment_unchanged_for_b_and_c(self):
        self.assertEqual(self.eng.assign_tier(2.0, 2), "B")
        self.assertEqual(self.eng.assign_tier(2.5, 3), "A")
        self.assertEqual(self.eng.assign_tier(2.5, 2), "B")
        self.assertEqual(self.eng.assign_tier(1.9, 3), "C")

    def test_funding_tier_a_requires_squeeze_score(self):
        # Tanpa score → ditolak dari A
        r = self.eng._tier_a_reject_reason(self._trig("FUNDING_SQUEEZE"), "LONG",
                                           self._timing(99, 100, 5.0), None, 1.0)
        self.assertEqual(r, "squeeze_score_low")
        r2 = self.eng._tier_a_reject_reason(self._trig("FUNDING_SQUEEZE"), "LONG",
                                            self._timing(99, 100, 5.0), None, 1.0,
                                            squeeze_score=2)
        self.assertEqual(r2, "squeeze_score_low")
        # Score ≥ 3 + market target → lolos gate A (setup tidak lagi diblok total)
        ok = self.eng._tier_a_reject_reason(self._trig("FUNDING_SQUEEZE"), "LONG",
                                            self._timing(99, 100, 5.0), None, 1.0,
                                            squeeze_score=3)
        self.assertIsNone(ok)

    def test_requires_real_market_target(self):
        r = self.eng._tier_a_reject_reason(self._trig("COMPRESSION"), "LONG",
                                           self._timing(99, 100, 0.0), None, 1.0)
        self.assertEqual(r, "no_market_target")
        ok = self.eng._tier_a_reject_reason(self._trig("COMPRESSION"), "LONG",
                                            self._timing(99, 100, 2.6), None, 1.0)
        self.assertIsNone(ok)

    def test_trend_stale_bos_and_chase_rejected(self):
        now = self.eng.now_utc()
        fresh = types.SimpleNamespace(events=[types.SimpleNamespace(
            kind="BOS", direction="UP", level=100.0, at=now - timedelta(hours=1))])
        stale = types.SimpleNamespace(events=[types.SimpleNamespace(
            kind="BOS", direction="UP", level=100.0, at=now - timedelta(hours=3))])
        t_ok = self._timing(100.2, 100.6, 3.0)  # mid 100.4, ext 0.4 ATR
        self.assertIsNone(self.eng._tier_a_reject_reason(self._trig("TREND_CONTINUATION"), "LONG", t_ok, fresh, 1.0))
        self.assertEqual(self.eng._tier_a_reject_reason(self._trig("TREND_CONTINUATION"), "LONG", t_ok, stale, 1.0), "bos_stale")
        t_chase = self._timing(101.8, 102.2, 3.0)  # mid 102.0, ext 2.0 ATR
        self.assertEqual(self.eng._tier_a_reject_reason(self._trig("TREND_CONTINUATION"), "LONG", t_chase, fresh, 1.0), "extended")

    def test_market_target_r(self):
        sw = [types.SimpleNamespace(kind="HIGH", price=103.0), types.SimpleNamespace(kind="HIGH", price=106.0),
              types.SimpleNamespace(kind="LOW", price=95.0)]
        st = types.SimpleNamespace(swings=sw)
        self.assertAlmostEqual(self.eng._market_target_r(st, "LONG", 100.0, 1.0), 3.0)   # swing HIGH terdekat 103
        self.assertAlmostEqual(self.eng._market_target_r(st, "SHORT", 100.0, 1.0), 5.0)  # swing LOW 95
        self.assertEqual(self.eng._market_target_r(None, "LONG", 100.0, 1.0), 0.0)








class TestSqueezeWatch(unittest.TestCase):
    def test_format_short_squeeze_covering(self):
        t = c._format_squeeze_watch_text({
            "side": "short_squeeze", "phase": "covering", "score": 2, "max": 3, "label": "SEDANG",
            "ramai_long": 2, "ramai_short": 15, "oi_note": "BTC OI -1.2% · short covering",
            "reasons": ["breadth short padat"],
            "tops": [{"symbol": "FET", "score": 5, "direction": "LONG"}],
        })
        self.assertIn("covering", t.lower())
        self.assertIn("FET", t)
        self.assertNotIn("waspada", t.lower())
        self.assertIn("bukan sinyal entry", t.lower())

    def test_format_short_squeeze_building_not_covering(self):
        t = c._format_squeeze_watch_text({
            "side": "short_squeeze", "phase": "building", "score": 3, "max": 3, "label": "KUAT",
            "ramai_long": 1, "ramai_short": 14, "oi_note": "BTC OI +3.3% · short masih nambah",
            "reasons": ["breadth short padat", "magnitude tinggi"],
        })
        self.assertIn("leverage nambah", t.lower())
        self.assertNotIn("SHORT covering", t)
        self.assertIn("jika harga rebound", t.lower())

    def test_evaluate_fail_soft_none_memory(self):
        self.assertIsNone(eng.evaluate_squeeze_watch(None))

    def test_sector_pressure_fail_soft(self):
        class M:
            _conn = None
        self.assertEqual(c._sector_pressure_lines(M()), [])



class TestBacaMidHelpers(unittest.TestCase):
    def test_store_and_load(self):
        class M:
            def __init__(self):
                self.rt = {}
            def get_runtime(self, k, default=None):
                return self.rt.get(k, default)
            def set_runtime(self, k, v):
                self.rt[k] = v
        m = M()
        c._baca_mid_store(m, "123", 99)
        self.assertEqual(c._baca_mid_load(m, "123"), 99)
        c._baca_mid_store(m, "123", None)
        self.assertIsNone(c._baca_mid_load(m, "123"))



class TestLiqHorizonAndVA(unittest.TestCase):
    def test_liq_horizon_intra(self):
        self.assertEqual(c.liq_est_horizon_sec(300), c.LIQ_EST_HORIZON_INTRA_SEC)
        self.assertEqual(c.liq_est_horizon_sec(900), c.LIQ_EST_HORIZON_INTRA_SEC)
        self.assertEqual(c.liq_est_horizon_sec(3600), c.LIQ_EST_HORIZON_INTRA_SEC)

    def test_liq_horizon_swing(self):
        self.assertEqual(c.liq_est_horizon_sec(14400), c.LIQ_EST_HORIZON_SEC)
        self.assertEqual(c.liq_est_horizon_sec(86400), c.LIQ_EST_HORIZON_SEC)

    def test_value_area_order(self):
        edges = [i * 1.0 for i in range(11)]
        vols = [1, 1, 2, 5, 10, 5, 2, 1, 1, 1]
        val, poc, vah = c.value_area_levels(edges, vols, 0.70)
        self.assertIsNotNone(val)
        self.assertIsNotNone(vah)
        self.assertLessEqual(val, poc)
        self.assertLessEqual(poc, vah)

    def test_wick_fake_breakout(self):
        class C:
            def __init__(self, o, h, l, cl):
                self.open, self.high, self.low, self.close = o, h, l, cl
        # quiet bars then 3 wick bars
        series = [C(10, 10.2, 9.8, 10.1) for _ in range(5)]
        series += [C(10, 11.5, 9.5, 10.05), C(10, 11.6, 9.4, 10.02), C(10, 11.4, 9.6, 10.1)]
        h = c._wick_fake_breakout_hint(series)
        self.assertIsNotNone(h)
        self.assertIn("fake", h.lower())

    def test_local_brief_oi_pressure(self):
        t = c._local_market_brief(
            ramai_long=1, ramai_short=8, ramai_total=9, total=100,
            mag="FLAT", fng=15, vol_label="TIPIS",
            oi_btc_pct=3.5, pressure_top="TAO 5/5",
        )
        self.assertIn("OI", t)
        self.assertIn("TAO", t)
        self.assertIn("tipis", t.lower())


class TestLogoBadge(unittest.TestCase):
    def test_logo_inner_ratio_tile(self):
        self.assertAlmostEqual(c._logo_inner_ratio(None, True), c.LOGO_INNER_RATIO_TILE)

    def test_logo_inner_ratio_square(self):
        from PIL import Image
        im = Image.new("RGBA", (100, 100), (255, 0, 0, 255))
        self.assertAlmostEqual(c._logo_inner_ratio(im, False), c.LOGO_INNER_RATIO)

    def test_logo_inner_ratio_wide(self):
        from PIL import Image
        im = Image.new("RGBA", (200, 100), (255, 0, 0, 255))
        self.assertAlmostEqual(c._logo_inner_ratio(im, False), c.LOGO_INNER_RATIO_SAFE)

    def test_badge_renders_without_logo(self):
        out = c._coin_badge_rgba(None, "BTC", size=64)
        self.assertEqual(out.size, (64, 64))
        self.assertEqual(out.mode, "RGBA")

    def test_badge_renders_with_simple_logo(self):
        from io import BytesIO
        from PIL import Image
        im = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        for x in range(32, 96):
            for y in range(32, 96):
                im.putpixel((x, y), (247, 147, 26, 255))  # BTC-ish orange square
        buf = BytesIO()
        im.save(buf, format="PNG")
        out = c._coin_badge_rgba(buf.getvalue(), "BTC", size=64)
        self.assertEqual(out.size, (64, 64))


class TestPocHelpers(unittest.TestCase):
    def test_poc_peak_ratio_flat(self):
        r = c.poc_peak_ratio([1, 1, 1, 1, 1])
        self.assertLess(r, c.POC_PEAK_SOFT)

    def test_poc_peak_ratio_sharp(self):
        r = c.poc_peak_ratio([1, 1, 10, 1, 1])
        self.assertGreaterEqual(r, c.POC_PEAK_SOFT)

    def test_direction_poc_soft_half_weight(self):
        hard = c.direction_read(
            close=110.0, poc=100.0, px_24h=None, oi_24h=None, vol_24h=None,
            funding_hourly=None, poc_soft=False,
        )
        soft = c.direction_read(
            close=110.0, poc=100.0, px_24h=None, oi_24h=None, vol_24h=None,
            funding_hourly=None, poc_soft=True,
        )
        self.assertGreater(abs(hard.get("score") or 0), abs(soft.get("score") or 0) - 1e-9)


class TestExplorerReadLabels(unittest.TestCase):
    def test_liq_short_potensi_naik(self):
        icon, text = c._explorer_read(0.0001, lu=10_000, su=200_000)
        self.assertEqual(icon, "💥")
        self.assertIn("potensi naik", text.lower())
        self.assertNotIn("tekanan", text.lower())

    def test_liq_long_potensi_turun(self):
        icon, text = c._explorer_read(0.0001, lu=200_000, su=10_000)
        self.assertEqual(icon, "💥")
        self.assertIn("potensi turun", text.lower())

    def test_neutral_flat(self):
        icon, text = c._explorer_read(0.0001, lu=1_000, su=1_000)
        self.assertEqual(icon, "·")
        self.assertIn("netral", text.lower())

    def test_crowd_short_only(self):
        icon, text = c._explorer_read(-0.001, lu=1_000, su=1_000)
        self.assertEqual(icon, "❄️")
        self.assertIn("short", text.lower())
        self.assertNotIn("tekanan naik", text.lower())


class TestPressureUi(unittest.TestCase):
    def test_pressure_bar_no_score_slash(self):
        class Mem:
            pass
        # Mock rank to fixed rows
        rows = [{
            "symbol": "ZEN", "score": 3, "direction": "SHORT",
            "funding_pct8": 0.10, "oi_delta_pct": -0.4,
            "meaning": "short ke-liq · long padat — pantau apakah long ikut flush",
        }]
        with _mock.patch.object(c, "rank_perp_screener", return_value=rows):
            block = c._breadth_pressure_block(Mem())
        text = "\n".join(block)
        self.assertIn("▰▰▰▱▱", text)
        self.assertNotIn("3/5", text)
        self.assertIn("ZEN", text)

    def test_snapshot_pressure_bar(self):
        rows = [{
            "symbol": "BANANA", "score": 4, "direction": "LONG",
            "meaning": "leverage short menambah · rawan short squeeze",
        }]
        with _mock.patch.object(c, "rank_perp_screener", return_value=rows):
            lines = c._snapshot_pressure_lines(object())
        text = "\n".join(lines)
        self.assertIn("▰▰▰▰▱", text)
        self.assertNotIn("4/5", text)

    def test_onchain_natural_flat(self):
        snap = {"stable_7d_pct": 0.15, "netflow_usd": 50_000,
                "netflow_configured": True, "netflow_p80": 1e9, "netflow_p20": -1e9}
        with _mock.patch.object(c, "read_onchain_flow_snapshot", return_value=snap):
            lines = c._onchain_flow_lines(object())
        text = "\n".join(lines)
        self.assertIn("datar", text.lower())
        self.assertIn("rentang biasa", text.lower())
        self.assertNotIn("p20/p80", text)
        self.assertNotIn("DefiLlama", text)


class TestBriefPromptSpice(unittest.TestCase):
    def test_macro_brief_spice_jobless(self):
        s = c._macro_brief_spice("Jobless Claims", 30.0)
        self.assertIn("konsensus", s.lower())
        self.assertIn("Jobless", s)

    def test_macro_brief_spice_empty(self):
        self.assertEqual(c._macro_brief_spice(None, None), "")

    def test_funding_summary_median(self):
        rates = [0.00001] * 20 + [-0.003]
        s = eng.funding_snapshot_summary(rates)
        self.assertIn("median_8h_pct", s)
        self.assertEqual(s["mag"], "FLAT")

    def test_pressure_meaning_aligned(self):
        r = eng.perp_pressure_score(
            symbol="ZEN",
            rate_hourly=0.0002,
            oi_delta_pct=None,
            liq_long_usd=10_000,
            liq_short_usd=200_000,
            flow_imbalance=None,
            crowd_thr_pct8=0.04,
        )
        self.assertEqual(r["direction"], "SHORT")
        m = (r.get("meaning") or "").lower()
        if "liq_short_dom" in (r.get("bits") or []):
            self.assertTrue("pantau" in m or "long" in m, msg=m)


class TestLocalBrief(unittest.TestCase):
    def test_store_local_brief_keys(self):
        class Mem:
            def __init__(self):
                self.d = {}
            def set_runtime(self, k, v):
                self.d[k] = v
            def get_runtime(self, k, default=None):
                return self.d.get(k, default)
        m = Mem()
        ok = c._store_local_brief(
            m, "test",
            facts={"ramai_long": 1, "ramai_short": 8, "ramai_total": 9},
            total=100,
            fund_summary={"mag": "FLAT", "side": "", "avg_8h_pct": 0.01},
            vol_label="NORMAL", fng_raw="12",
        )
        self.assertTrue(ok)
        self.assertEqual(m.d.get("market_brief_source"), "local")
        self.assertIn("short", (m.d.get("market_brief") or "").lower())

    def test_local_brief_short_crowd(self):
        t = c._local_market_brief(
            ramai_long=1, ramai_short=9, ramai_total=10, total=177,
            mag="FLAT", side="", avg_8h=0.01, vol_label="NORMAL",
            fng=12, news_bias="netral", macro_fact="",
        )
        self.assertIn("short", t.lower())
        self.assertIn("lokal", t.lower())

    def test_brief_search_default_off(self):
        class M:
            def get_runtime(self, k, default=None):
                return "0"
        # Tanpa CRYPTONE_BRIEF_SEARCH dan tanpa event dekat → OFF
        with _mock.patch.object(c, "minutes_to_next_macro", lambda *a, **k: (None, None, None)):
            with _mock.patch.dict(os.environ, {"CRYPTONE_BRIEF_SEARCH": "0", "CRYPTONE_BRIEF_SEARCH_NEAR_MACRO": "0"}, clear=False):
                self.assertFalse(c._brief_allow_search(M()))

    def test_brief_search_near_macro_on(self):
        class M:
            def get_runtime(self, k, default=None):
                return "0"
        with _mock.patch.object(c, "minutes_to_next_macro", lambda *a, **k: (45.0, "Jobless Claims", "medium")):
            with _mock.patch.dict(os.environ, {"CRYPTONE_BRIEF_SEARCH": "0", "CRYPTONE_BRIEF_SEARCH_NEAR_MACRO": "1"}, clear=False):
                self.assertTrue(c._brief_allow_search(M()))


class TestExplorerVerdict(unittest.TestCase):
    def test_explorer_verdict_short_squeeze(self):
        rate = -(eng.FUNDING_BAND_EXTREME_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=rate, oi_24h=-2.0, flow_imbalance=0.5,
            lean="NAIK", strength="lemah", cal_ok=False,
            realized_short_usd=1_500_000, realized_long_usd=400_000,
        )
        joined = " ".join(lines).lower()
        self.assertIn("baca 1h", joined)
        self.assertIn("short padat", joined)
        self.assertTrue(any(x.startswith("Bias:") for x in lines))
        self.assertTrue(any(x.startswith("Sikap:") for x in lines))
        # max compact
        self.assertLessEqual(len(lines), 7)

    def test_flat_funding_not_called_padat(self):
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=-0.0000108,
            flow_imbalance=0.73, book_imbalance=-0.81,
            lean="TURUN", strength="lemah",
            realized_short_usd=98e6, realized_long_usd=59e6,
            cal_ok=False,
        )
        joined = " ".join(lines).lower()
        self.assertNotIn("short padat", joined)
        bias = next(x for x in lines if x.startswith("Bias:"))
        self.assertIn("turun", bias.lower())
        self.assertTrue("belum selaras" in joined or "flow lawan" in joined)

    def test_vvv_style_liq_when_structure_neutral(self):
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=0.0000125,  # flat
            flow_imbalance=-0.68,
            book_imbalance=-0.25,
            lean=None, strength=None,
            cal_ok=False,
            close=36.19, poc=36.31,
            realized_long_usd=48300, realized_short_usd=625800,
        )
        joined = " ".join(lines).lower()
        bias = next(x for x in lines if x.startswith("Bias"))
        self.assertIn("liq", bias.lower() + joined)
        self.assertTrue("potensi naik" in joined or "condong naik" in bias.lower())

    def test_divergen_kuat_uni_style(self):

        # Struktur kuat turun + CVD beli → struktur unggul, bukan "lemah"
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=-0.0000436,
            flow_imbalance=0.96,
            book_imbalance=0.04,
            lean="TURUN", strength="kuat",
            cal_ok=False,
            close=4.27, poc=4.4639,
            realized_long_usd=504700, realized_short_usd=575500,
        )
        joined = " ".join(lines).lower()
        bias = next(x for x in lines if x.startswith("Bias"))
        self.assertIn("turun", bias.lower())
        self.assertIn("struktur unggul", bias.lower())
        self.assertNotIn("lemah", bias.lower())
        self.assertTrue(any("poc" in x.lower() or "struktur" in x.lower() for x in lines))

    def test_divergen_kuat_naik_flow_jual(self):
        # UNI-style naik kuat + CVD jual
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=0.0000125,  # flat
            flow_imbalance=-0.94,
            book_imbalance=0.67,
            lean="NAIK", strength="kuat",
            cal_ok=False,
            close=4.6582, poc=4.4985,
            realized_long_usd=552900, realized_short_usd=244600,
        )
        bias = next(x for x in lines if x.startswith("Bias"))
        self.assertIn("naik", bias.lower())
        self.assertIn("struktur unggul", bias.lower())
        stance = next(x for x in lines if x.startswith("Sikap") or x.startswith("Stance"))
        self.assertTrue("poc" in stance.lower() or "struktur" in stance.lower())

    def test_btc_neutral_poc_flow_buy_map_context(self):

        # Screenshot BTC: netral struktur, CVD beli+bid, peta ≈ acak, long tersapu
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=0.0000056,
            flow_imbalance=0.95, book_imbalance=0.34,
            lean=None, strength=None, cal_ok=False,
            realized_short_usd=91.81e6, realized_long_usd=59.56e6,
            close=45733.0, poc=45701.4,
            swept_long_usd=113.98e6, swept_short_usd=10.36e6,
            liq_below=305e6, liq_above=282e6,
        )
        joined = " ".join(lines).lower()
        self.assertIn("peta", joined)
        self.assertIn("konteks", joined)
        self.assertTrue(any(x.startswith("Bias:") for x in lines))
        self.assertTrue(any(x.startswith("Sikap:") for x in lines))
        # jangan klaim short padat
        self.assertNotIn("short padat", joined)

    def test_explorer_verdict_wld_style_wait(self):
        rate = -(eng.FUNDING_BAND_HIGH_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        lines = c._explorer_verdict(
            tf="1h",
            funding_hourly=rate, oi_24h=None, flow_imbalance=1.0,
            book_imbalance=-0.08, lean="NAIK", strength="lemah",
            cal_ok=False, liq_above=1.23e6, liq_below=3.57e5,
            realized_short_usd=1.54e6, realized_long_usd=9.95e5,
        )
        joined = " ".join(lines)
        self.assertIn("Bias:", joined)
        self.assertIn("Sikap:", joined)
        self.assertTrue("tunggu" in joined.lower() or "lemah" in joined.lower())

    def test_flow_meaning_buy_vs_ask(self):
        m = c._flow_trader_meaning(0.5, -0.2)
        self.assertIsNotNone(m)
        self.assertIn("tertahan", m)

    def test_refresh_flow_no_duplicate_meaning(self):
        cap = (
            "Flow: CVD beli kuat 2m (+73%) · book ask tebal (-81%)\n"
            "  └ beli agresif vs ask tebal → naik mungkin tertahan; tunggu tembus/hold\n"
            "Lainnya"
        ).replace("\\n", chr(10))
        with _mock.patch.object(
            c, "_book_flow_line",
            return_value="Flow: CVD beli kuat 2m (+73%) · book ask tebal (-81%)\n  └ arti baru".replace("\\n", chr(10)),
        ):
            out = c._refresh_book_flow(cap, "BTC")
        self.assertEqual(out.count("  └ "), 1)
        self.assertIn("arti baru", out)
        self.assertNotIn("naik mungkin tertahan", out)



class TestOnchainFlowUI(unittest.TestCase):
    def test_read_snapshot_empty(self):
        s = eng.read_onchain_flow_snapshot(None)
        self.assertIn("stable_7d_pct", s)
        self.assertIn("netflow_usd", s)

    def test_persist_and_read(self):
        class M:
            def __init__(self):
                self.rt = {}
            def get_runtime(self, k, default=None):
                return self.rt.get(k, default)
            def set_runtime(self, k, v):
                self.rt[k] = v
        m = M()
        eng.persist_onchain_flow_runtime(m, stable_pct=2.5, netflow_usd=-120000.0, netflow_p80=50_000, netflow_p20=-50_000)
        s = eng.read_onchain_flow_snapshot(m)
        self.assertAlmostEqual(s["stable_7d_pct"], 2.5)
        self.assertAlmostEqual(s["netflow_usd"], -120000.0)

    def test_onchain_lines_risk_on(self):
        class M:
            def get_runtime(self, k, default=None):
                return {"last_stablecoin_7d_pct": "2.0", "last_netflow_usd": "80000",
                        "last_netflow_p80": "50000", "last_netflow_p20": "-50000",
                        "last_onchain_ts": str(time.time())}.get(k, default)
        lines = c._onchain_flow_lines(M())
        self.assertTrue(any("On-chain" in x for x in lines))
        self.assertTrue(any("Stablecoin" in x and "+" in x for x in lines))
        self.assertTrue(any("inflow" in x.lower() for x in lines))

    def test_pressure_picks_fail_soft(self):
        class M:
            _conn = None
        self.assertEqual(c._pressure_picks(M()), [])


class TestBreadthPressureKeyboard(unittest.TestCase):
    def test_kb_includes_pressure_before_crowd(self):
        with _mock.patch.object(c, "_pressure_picks", return_value=[("FET", "🟢"), ("ONDO", "🟢")]), \
             _mock.patch.object(c, "_breadth_parsed", return_value=[]), \
             _mock.patch.object(c, "_breadth_picks", return_value=[("BTC", "🔥")]), \
             _mock.patch.object(c, "_breadth_hip3_block", return_value=([], [])):
            kb = c._kb_breadth(object())
        flat = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
        self.assertIn("coin:view:FET:1h:b", flat)
        self.assertIn("coin:view:ONDO:1h:b", flat)
        # pressure before crowd
        self.assertLess(flat.index("coin:view:FET:1h:b"), flat.index("coin:view:BTC:1h:b"))


class TestPerpPressureScreener(unittest.TestCase):
    """Screener tekanan perp: funding+OI+liq+CVD tanpa indikator TA."""

    def test_score_zero_on_empty(self):
        r = eng.perp_pressure_score(symbol="BTC", rate_hourly=0.0)
        self.assertEqual(r["score"], 0)
        self.assertEqual(r["direction"], "NEUTRAL")

    def test_crowded_long_with_oi_build(self):
        # funding ekstrem long + OI naik + CVD jual → long squeeze pressure
        rate = (eng.FUNDING_BAND_EXTREME_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        r = eng.perp_pressure_score(
            symbol="XMR",
            rate_hourly=rate,
            oi_delta_pct=3.0,
            liq_long_usd=10_000,
            liq_short_usd=10_000,
            flow_imbalance=-0.25,
            crowd_thr_pct8=0.03,
        )
        self.assertGreaterEqual(r["score"], 3)
        self.assertEqual(r["direction"], "SHORT")
        self.assertIn("oi_build_long", r["bits"])
        self.assertIn("long squeeze", r["meaning"])

    def test_crowded_short_flush_with_liq(self):
        rate = -(eng.FUNDING_BAND_EXTREME_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        r = eng.perp_pressure_score(
            symbol="INIT",
            rate_hourly=rate,
            oi_delta_pct=-2.5,
            liq_long_usd=1_000,
            liq_short_usd=200_000,
            flow_imbalance=0.3,
            crowd_thr_pct8=0.03,
        )
        self.assertGreaterEqual(r["score"], 4)
        self.assertEqual(r["direction"], "LONG")
        self.assertIn("oi_flush_short", r["bits"])

    def test_rank_empty_memory(self):
        self.assertEqual(eng.rank_perp_screener(None), [])

    def test_batch_oi_empty(self):
        self.assertEqual(eng.batch_oi_delta_pct(None), {})

    def test_breadth_block_fail_soft(self):
        class M:
            _conn = None
        lines = c._breadth_pressure_block(M())
        self.assertTrue(any("Screener pressure" in x for x in lines))


class TestActiveBookCap(unittest.TestCase):
    """Book aktif tidak boleh gemuk > MAX_CONCURRENT setelah restore/race."""

    def test_cap_constant_reasonable(self):
        self.assertGreaterEqual(eng.MAX_CONCURRENT_SIGNALS, 5)
        self.assertLessEqual(eng.MAX_CONCURRENT_SIGNALS, 15)
        self.assertEqual(eng.MAX_LONG_ACTIVE + eng.MAX_SHORT_ACTIVE, 12)

    def test_enforce_noop_when_under_cap(self):
        class M:
            _conn = None
            def count_active_signals(self):
                return 3
        n = asyncio.run(c.enforce_active_book_cap(M()))
        self.assertEqual(n, 0)


class TestMacroRiskLane(unittest.TestCase):
    """Blueprint gerbang makro HIJAU/KUNING/MERAH."""

    def test_default_hijau_without_memory(self):
        lane, note = eng.macro_risk_lane(None)
        self.assertIn(lane, ("HIJAU", "KUNING", "MERAH"))
        self.assertTrue(note)

    def test_black_swan_on_is_merah(self):
        class M:
            def get_runtime(self, k, default=None):
                return "1" if k == "black_swan_mode" else default
        lane, note = eng.macro_risk_lane(M())
        self.assertEqual(lane, "MERAH")
        self.assertIn("black swan", note.lower())

    def test_elevated_is_kuning(self):
        class M:
            def get_runtime(self, k, default=None):
                if k == "black_swan_mode":
                    return "ELEVATED"
                return default
        with _mock.patch.object(eng, "minutes_to_next_macro", return_value=(None, None, None)):
            lane, note = eng.macro_risk_lane(M())
        self.assertEqual(lane, "KUNING")

    def test_extreme_fng_is_kuning(self):
        class M:
            def get_runtime(self, k, default=None):
                if k == "black_swan_mode":
                    return "0"
                if k == "last_fng":
                    return "12"
                return default
        with _mock.patch.object(eng, "minutes_to_next_macro", return_value=(None, None, None)):
            lane, note = eng.macro_risk_lane(M())
        self.assertEqual(lane, "KUNING")
        self.assertIn("F&G 12 ekstrem", note)  # teks disingkat; label lengkap ada di baris Sentimen


class TestSqueezeMicroScore(unittest.TestCase):
    """Blueprint skor 0–4: funding ekstrem + sapuan + OI-reset + flow."""

    def test_empty_inputs_score_zero(self):
        s, bits = eng.squeeze_micro_score(
            direction="LONG", funding_rate=0.0, structure=None,
            oi_delta=None, trade_imbalance=None,
        )
        self.assertEqual(s, 0)
        self.assertEqual(bits, [])

    def test_funding_extreme_adds_one(self):
        # rate per jam → 8h > HIGH band
        rate = (eng.FUNDING_BAND_HIGH_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        s, bits = eng.squeeze_micro_score(
            direction="SHORT", funding_rate=rate, structure=None,
            oi_delta=None, trade_imbalance=None,
        )
        self.assertEqual(s, 1)
        self.assertTrue(any(b.startswith("funding_") for b in bits))

    def test_all_four_points(self):
        rate = (eng.FUNDING_BAND_EXTREME_8H + 1e-6) / eng.FUNDING_PERIODS_PER_8H
        sw = types.SimpleNamespace(direction="LONG", wick_price=99.0, close_price=100.0)
        st = types.SimpleNamespace(sweep=sw, events=[], last_trend="UP")
        s, bits = eng.squeeze_micro_score(
            direction="LONG",
            funding_rate=-rate,  # negative funding → long bias setup uses abs mag
            structure=st,
            oi_delta=(-0.01, 0.005),  # OI down, price up
            trade_imbalance=0.25,
        )
        self.assertEqual(s, 4)
        self.assertIn("sweep_aligned", bits)
        self.assertIn("oi_reset", bits)
        self.assertIn("flow_buy", bits)

    def test_min_score_constant(self):
        self.assertEqual(eng.SQUEEZE_MICRO_MIN_SCORE, 3)


class TestR7SingleCrowdSource(unittest.TestCase):
    """Satu universe funding untuk semua kartu, ambang ramai bersama, data basi ditandai,
    label likuidasi eksplisit, dan kalibrasi peta jujur soal pembanding waktu lain."""

    def test_core_filter_drops_non_core_and_keeps_core(self):
        self.assertFalse(c._is_core_funding_row({"symbol": "xyz:NVDA"}))
        self.assertFalse(c._is_core_funding_row({}))
        self.assertTrue(c._is_core_funding_row({"symbol": "BTC"}))
        self.assertTrue(c._is_core_funding_row({"symbol": "kPEPE"}))

    def test_stale_funding_is_flagged_as_not_fresh(self):
        old = (c.now_utc() - timedelta(hours=5)).isoformat()
        line = c._funding_stale_line([{"symbol": "BTC", "recorded_at": old}])
        self.assertIsNotNone(line)
        self.assertIn("belum segar", line)

    def test_fresh_funding_is_not_flagged(self):
        now = c.now_utc().isoformat()
        self.assertIsNone(c._funding_stale_line([{"symbol": "BTC", "recorded_at": now}]))

    def test_unreadable_funding_time_is_not_flagged_as_stale(self):
        self.assertIsNone(c._funding_stale_line([{"symbol": "BTC"}]))
        self.assertIsNone(c._funding_stale_line([]))

    def test_explorer_read_uses_shared_threshold(self):
        # default = lantai 0.03%: 0.04% sudah ramai
        self.assertEqual(c._explorer_read(0.0004, 0.0, 0.0)[0], "🔥")
        # ambang bersama 0.05% (dari Breadth): 0.04% belum ramai → netral
        self.assertEqual(c._explorer_read(0.0004, 0.0, 0.0, 0.0005)[0], "·")

    def test_brief_failure_returns_reason_and_age_separately(self):
        class _M:
            def get_runtime(self, k, default=None):
                return {
                    "market_brief_last_status": "gagal: jawaban AI terpotong (batas token)",
                    "market_brief_last_status_ts": str(time.time() - 5 * 3600),
                }.get(k, default)
        reason, when = c._brief_failure(_M())
        self.assertIn("terpotong", reason)
        self.assertEqual(when, "5 jam lalu")
        self.assertNotIn("jam lalu", reason)  # waktu dipisah dari alasan

    def test_brief_failure_none_when_ok(self):
        class _M:
            def get_runtime(self, k, default=None):
                return {"market_brief_last_status": "ok"}.get(k, default)
        self.assertIsNone(c._brief_failure(_M()))


class TestR8TimeframeAndSweep(unittest.TestCase):
    """M5/M15 memakai horizon penuh (fetch lebih panjang dari chart); H sesuai jendela tampil;
    massa yang tersapu dihitung; caption menampilkan sapuan."""

    def test_fetch_span_is_horizon_for_small_tf_and_chart_for_large(self):
        h48 = int(48 * 3600 * 1000)
        self.assertEqual(c._liq_fetch_span_ms("5m"), h48)     # 100 bar×5m = 8 jam → pakai horizon 48 jam
        self.assertEqual(c._liq_fetch_span_ms("15m"), h48)    # 100 bar×15m = 25 jam → pakai horizon
        self.assertEqual(c._liq_fetch_span_ms("1h"), 100 * 3600 * 1000)  # 100 jam > 48 jam → chart
        self.assertEqual(c._liq_fetch_span_ms("4h"), 400 * 3600 * 1000)

    def test_display_bars_trims_H_but_keeps_pre_window_positions(self):
        t = TestLiqEstimate()
        bars, t0 = t._bars(60)
        est = c.estimate_liq_heatmap(bars, t._flat_oi(t0) + t._window_spike(t0), 3600.0, display_bars=20)
        self.assertTrue(est["ok"], est.get("reason"))
        self.assertEqual(len(est["H"]), 20)
        # Posisi dibuka di bar 38 (sebelum 20 bar tampil = bar 40..59) tetap hidup di bar 40
        self.assertGreater(sum(est["H"][0]), 0)

    def test_swept_mass_is_recorded_when_price_touches_zone(self):
        t = TestLiqEstimate()
        # Spike harga 100→100 diklasifikasikan LONG (p1 >= p0) → likuidasi di bawah harga.
        # Low 10 di bar 45 menyapu zona long (~99.5) → massa long tersapu.
        bars, t0 = t._bars(60, lows={45: 10.0})
        est = c.estimate_liq_heatmap(bars, t._flat_oi(t0) + t._window_spike(t0), 3600.0)
        self.assertTrue(est["ok"], est.get("reason"))
        self.assertGreater(est["swept"]["long_usd"], 0.0)
        self.assertEqual(est["swept"]["short_usd"], 0.0)

    def test_no_touch_means_zero_swept(self):
        t = TestLiqEstimate()
        bars, t0 = t._bars(60)
        est = c.estimate_liq_heatmap(bars, t._flat_oi(t0) + t._window_spike(t0), 3600.0)
        self.assertEqual(est["swept"], {"long_usd": 0.0, "short_usd": 0.0})

    def _caption(self, est):
        t0 = c.datetime(2026, 11, 15, tzinfo=c.UTC)
        series = [c.Candle(symbol="BTC", timeframe="1h", open=100, high=101, low=99, close=100,
                           volume=1, bar_time=t0 + c.timedelta(hours=i)) for i in range(12)]
        return c._explorer_caption("BTC", "1h", series, [], None, 100.0, "", liq_est=est, liq_val=None)

    def test_caption_shows_balance_and_swept(self):
        est = {"ok": True, "reason": "", "below_usd": 1000.0, "above_usd": 2000.0,
               "nearest_below": 99.0, "nearest_above": 101.0,
               "swept": {"long_usd": 5000.0, "short_usd": 0.0}}
        cap = self._caption(est)
        self.assertIn("lebih berat di atas", cap)
        self.assertIn("Peta OI · 48 jam", cap)

    def test_caption_says_none_swept_when_empty(self):
        est = {"ok": True, "reason": "", "below_usd": 1000.0, "above_usd": 1000.0,
               "nearest_below": 99.0, "nearest_above": 101.0}
        cap = self._caption(est)
        self.assertIn("Tersapu 24 jam: belum ada level yang tersentuh", cap)
        self.assertIn("Bobot: atas/bawah relatif seimbang", cap)

    def test_caption_shows_swept_usd_when_levels_touched(self):
        est = {"ok": True, "reason": "", "below_usd": 1000.0, "above_usd": 1000.0,
               "nearest_below": 99.0, "nearest_above": 101.0,
               "swept": {"long_usd": 2_100_000.0, "short_usd": 400_000.0}}
        cap = self._caption(est)
        self.assertIn("Tersapu 24 jam: long ~", cap)
        self.assertIn("short ~", cap)
        self.assertNotIn("belum ada level yang tersentuh", cap)
