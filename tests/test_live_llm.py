from __future__ import annotations

import unittest

from app.ai import LLM
from tests.live_gate import live_skip_reason

LIVE_ENV = ("LLM_API_KEY",)


@unittest.skipUnless(not live_skip_reason(*LIVE_ENV), live_skip_reason(*LIVE_ENV))
class LiveLLMTests(unittest.TestCase):
    """Calls the real provider. Opt in with ISG_RUN_LIVE_TESTS=1 and a real key."""

    def test_probe_round_trip(self):
        result = LLM().probe()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertGreater(result["latency_ms"], 0)

    def test_answer_uses_llm_mode(self):
        import tempfile
        from pathlib import Path

        from app.ai import Tools, ask
        from app.evidence import EvidenceStore
        from app.market import MarketStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tools = Tools(EvidenceStore(Path(tmp.name) / "e.db"),
                      MarketStore(Path(tmp.name) / "m.db"), "creator", 1)
        result = ask("What data do you have about me?", "creator", tools)
        self.assertEqual(result["mode"], "llm", result.get("llm_error"))
        self.assertTrue(result["answer"])
