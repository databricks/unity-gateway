import tempfile
import unittest
from pathlib import Path

from tinyledger.config import load_settings
from tinyledger.config.env import known_variables
from tinyledger.config.file import render_file
from tinyledger.retry import RetryPolicy


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        settings = load_settings(environ={})
        self.assertEqual(settings.get("retry.max_attempts"), 3)
        self.assertEqual(settings.source_for("retry.max_attempts"), "default")
        self.assertEqual(settings.section("export"), {"format": "csv", "include_void": False})

    def test_each_layer_overrides_previous_layer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.ini"
            path.write_text("[retry]\nmax_attempts = 4\n", encoding="utf-8")
            env = {"TINYLEDGER_RETRY__MAX_ATTEMPTS": "5"}
            cases = [({}, None, 4, "file"), (env, None, 5, "env"),
                     (env, {"retry.max_attempts": 6}, 6, "cli")]
            for environ, overrides, expected, source in cases:
                with self.subTest(source=source):
                    settings = load_settings(path, environ, overrides)
                    self.assertEqual(settings.get("retry.max_attempts"), expected)
                    self.assertEqual(settings.source_for("retry.max_attempts"), source)

    def test_legacy_fallback_and_primary_presence(self):
        settings = load_settings(environ={"TL_RETRIES": "7"})
        self.assertEqual(settings.get("retry.max_attempts"), 7)
        both = {"TL_RETRIES": "7", "TINYLEDGER_RETRY__MAX_ATTEMPTS": "2"}
        self.assertEqual(load_settings(environ=both).get("retry.max_attempts"), 2)
        both["TINYLEDGER_RETRY__MAX_ATTEMPTS"] = ""
        with self.assertRaises(ValueError):
            load_settings(environ=both)

    def test_none_cli_value_does_not_mask_environment(self):
        settings = load_settings(environ={"TL_RETRIES": "4"},
                                 cli_overrides={"retry.max_attempts": None})
        self.assertEqual(settings.get("retry.max_attempts"), 4)

    def test_retry_policy_bounds_but_settings_preserve_requested_value(self):
        for requested, expected in [(-5, 1), (0, 1), (1, 1), (6, 6), (99, 10)]:
            with self.subTest(requested=requested):
                settings = load_settings(environ={},
                                         cli_overrides={"retry.max_attempts": requested})
                self.assertEqual(settings.get("retry.max_attempts"), requested)
                self.assertEqual(RetryPolicy.from_settings(settings).max_attempts, expected)

    def test_boolean_and_currency_normalization(self):
        settings = load_settings(environ={"TINYLEDGER_EXPORT__INCLUDE_VOID": "yes",
                                          "TINYLEDGER_LEDGER__CURRENCY": "eur"})
        self.assertTrue(settings.get("export.include_void"))
        self.assertEqual(settings.get("ledger.currency"), "EUR")
        self.assertIn("TL_RETRIES", known_variables())

    def test_rejects_invalid_configuration(self):
        for overrides in [{"typo": 1}, {"ledger.page_size": 0},
                          {"retry.base_delay": float("nan")},
                          {"export.include_void": "sometimes"},
                          {"export.format": "yaml"}]:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                load_settings(environ={}, cli_overrides=overrides)

    def test_file_round_trip(self):
        values = {"retry.max_attempts": 8, "export.include_void": True}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.ini"
            path.write_text(render_file(values), encoding="utf-8")
            settings = load_settings(path, environ={})
        for key, value in values.items():
            self.assertEqual(settings.get(key), value)

    def test_rejects_unknown_file_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.ini"
            path.write_text("[retry]\nattempt = 2\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unknown setting"):
                load_settings(path, environ={})

    def test_snapshot_cannot_be_mutated(self):
        settings = load_settings(environ={})
        with self.assertRaises(TypeError):
            settings.values["retry.max_attempts"] = 7
        exported = settings.as_dict()
        exported["retry.max_attempts"] = 9
        self.assertEqual(settings.get("retry.max_attempts"), 3)
