"""Unit and integration tests for automatic PII redaction on non-local APIs."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from spider_harness.config import (
    PrivacyConfig,
    SpiderPaths,
    default_config,
    load_config,
    write_default_config,
)
from spider_harness.llm import (
    LLMResponse,
    LLMToolCall,
    MockLLMProvider,
    PIIRedactingProvider,
    build_provider,
)
from spider_harness.pii import PIIRedactor, is_local_url


def _make_luhn_number(prefix15: str) -> str:
    """Compute a synthetic Luhn-valid 16-digit card number for tests."""
    digits = [int(c) for c in prefix15]
    total = 0
    for idx, n in enumerate(reversed(digits)):
        if idx % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    check = (10 - (total % 10)) % 10
    return f"{prefix15}{check}"


class TestPII(unittest.TestCase):
    def test_is_local_url_distinguishes_loopback_and_remote(self) -> None:
        self.assertTrue(is_local_url("http://localhost:11434"))
        self.assertTrue(is_local_url("http://127.0.0.1:11434/api/chat"))
        self.assertTrue(is_local_url("http://[::1]:11434"))
        self.assertFalse(is_local_url("https://api.openai.com/v1"))
        self.assertFalse(is_local_url("https://api.anthropic.com/v1"))
        self.assertFalse(is_local_url("https://generativelanguage.googleapis.com/v1beta"))
        self.assertFalse(is_local_url("http://192.168.1.50:11434"))

    def test_redactor_masks_all_pii_preserves_uuids_timestamps_and_allowlist(self) -> None:
        card_valid = _make_luhn_number("411111111111111")
        card_spaced = f"{card_valid[:4]}-{card_valid[4:8]}-{card_valid[8:12]}-{card_valid[12:]}"
        fake_non_luhn = "4111-1111-1111-1119"
        uuid_str = "e0e57ce9-2b14-4336-838c-e58769113c4a"
        ts_str = "2026-12-01T00:02:11Z"

        redactor = PIIRedactor(
            custom_terms=["Acme Corp"],
            allowlist=["allowed@example.org", "10.0.0.1"],
        )
        raw = (
            f"<{uuid_str} exec>ts={ts_str} "
            f"contact=alice.doe@company.com allowed=allowed@example.org "
            f"phone=+33 6 12 34 56 78 us_phone=(415) 555-0199 "
            f"iban=FR7630006000011234567890189 ssn=123-45-6789 "
            f"card={card_spaced} non_card={fake_non_luhn} "
            f"remote_ip=203.0.113.42 local_ip=127.0.0.1 allow_ip=10.0.0.1 "
            f"path=/home/alice/project/app.py org=Acme Corp "
            f"secret=sk-testSecretKeyValue1234567890</{uuid_str}>"
        )
        redacted, count = redactor.redact_text(raw)
        self.assertGreaterEqual(count, 8)

        # Sensitive values must be absent from outgoing text
        for sensitive in (
            "alice.doe@company.com",
            "+33 6 12 34 56 78",
            "(415) 555-0199",
            "FR7630006000011234567890189",
            "123-45-6789",
            card_spaced,
            "203.0.113.42",
            "/home/alice/",
            "Acme Corp",
            "sk-testSecretKeyValue1234567890",
        ):
            self.assertNotIn(sensitive, redacted)

        # UUID, ISO timestamp, loopback IP, non-Luhn, and allowlist preserved
        self.assertIn(f"<{uuid_str} exec>", redacted)
        self.assertIn(f"</{uuid_str}>", redacted)
        self.assertIn(ts_str, redacted)
        self.assertIn("127.0.0.1", redacted)
        self.assertIn("allowed@example.org", redacted)
        self.assertIn("10.0.0.1", redacted)
        self.assertIn(fake_non_luhn, redacted)
        self.assertIn("[REDACTED]", redacted)
        self.assertIn("<PII_EMAIL_1>", redacted)
        self.assertIn("<PII_USER_1>", redacted)

        # Restoration brings back PII but NEVER restores one-way secrets
        restored = redactor.restore_text(redacted)
        self.assertIn("alice.doe@company.com", restored)
        self.assertIn("/home/alice/project/app.py", restored)
        self.assertIn("Acme Corp", restored)
        self.assertNotIn("sk-testSecretKeyValue1234567890", restored)
        self.assertIn("[REDACTED]", restored)

    def test_pii_redacting_provider_masks_remote_and_restores_locally(self) -> None:
        seen_remote_prompts: list[str] = []

        def remote_handler(messages, _tools, _json_mode):
            seen_remote_prompts.append(json.dumps(messages, ensure_ascii=False))
            return LLMResponse(
                content="Checked user <PII_EMAIL_1> at /home/<PII_USER_1>/app.py",
                tool_calls=[
                    LLMToolCall(
                        id="tc1",
                        name="fs",
                        arguments={"action": "read", "path": "/home/<PII_USER_1>/app.py"},
                    )
                ],
            )

        inner = MockLLMProvider(handler=remote_handler)
        redactor = PIIRedactor()
        wrapper = PIIRedactingProvider(inner, redactor=redactor, restore_in_responses=True)

        resp = wrapper.chat(
            [{"role": "user", "content": "Inspect /home/bob/app.py for bob@corp.io"}]
        )

        # Remote provider never saw raw PII
        self.assertEqual(len(seen_remote_prompts), 1)
        self.assertNotIn("bob@corp.io", seen_remote_prompts[0])
        self.assertNotIn("/home/bob/", seen_remote_prompts[0])
        self.assertIn("<PII_EMAIL_1>", seen_remote_prompts[0])
        self.assertIn("<PII_USER_1>", seen_remote_prompts[0])

        # Local caller receives restored values
        self.assertIn("bob@corp.io", resp.content)
        self.assertIn("/home/bob/app.py", resp.content)
        self.assertEqual(resp.tool_calls[0].arguments["path"], "/home/bob/app.py")

        # When restore_in_responses=False, placeholders remain in output
        wrapper_no_restore = PIIRedactingProvider(
            inner, redactor=PIIRedactor(), restore_in_responses=False
        )
        resp_masked = wrapper_no_restore.chat(
            [{"role": "user", "content": "Inspect /home/bob/app.py for bob@corp.io"}]
        )
        self.assertIn("<PII_EMAIL_1>", resp_masked.content)
        self.assertNotIn("bob@corp.io", resp_masked.content)

    def test_build_provider_wraps_only_remote_endpoints_and_config_roundtrip(self) -> None:
        cfg = default_config()
        local_ollama = build_provider(cfg, "ollama")
        self.assertNotIsInstance(local_ollama, PIIRedactingProvider)

        remote_openai = build_provider(cfg, "openai")
        self.assertIsInstance(remote_openai, PIIRedactingProvider)

        remote_gemini = build_provider(cfg, "gemini")
        self.assertIsInstance(remote_gemini, PIIRedactingProvider)

        # Remote Ollama IP must also be wrapped
        cfg.providers["ollama"].base_url = "http://192.168.1.99:11434"
        remote_ollama = build_provider(cfg, "ollama")
        self.assertIsInstance(remote_ollama, PIIRedactingProvider)

        # Opt-out via [privacy] disables wrapping
        cfg.privacy = PrivacyConfig(
            redact_pii_for_remote_apis=False,
            restore_pii_in_responses=False,
            custom_terms=["InternalProjectX"],
            allowlist=["ops@example.com"],
        )
        unwrapped_openai = build_provider(cfg, "openai")
        self.assertNotIsInstance(unwrapped_openai, PIIRedactingProvider)

        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            write_default_config(paths, cfg)
            loaded = load_config(paths)
            self.assertFalse(loaded.privacy.redact_pii_for_remote_apis)
            self.assertFalse(loaded.privacy.restore_pii_in_responses)
            self.assertEqual(loaded.privacy.custom_terms, ["InternalProjectX"])
            self.assertEqual(loaded.privacy.allowlist, ["ops@example.com"])

        remote_openai.close()
        remote_gemini.close()
        remote_ollama.close()

    def test_ephemeral_session_sqlite_vault_purge_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "pii-session.db"
            redactor = PIIRedactor(session_id="sess-test-1", ephemeral_db_path=db_path)
            masked, count = redactor.redact_text("Contact bob@acme.io and bob@acme.io from 203.0.113.5")
            self.assertEqual(count, 3)
            self.assertTrue(db_path.exists())
            st = redactor.stats()
            self.assertEqual(st["session_id"], "sess-test-1")
            self.assertEqual(st["distinct_mappings"], 2)
            # Stats never expose original raw values
            self.assertNotIn("bob@acme.io", json.dumps(st))

            self.assertIn("bob@acme.io", redactor.restore_text(masked))
            purged = redactor.purge_session()
            self.assertEqual(purged, 2)
            self.assertEqual(redactor.restore_text(masked), masked)

            redactor.close()
            self.assertFalse(db_path.exists())


if __name__ == "__main__":
    unittest.main()
