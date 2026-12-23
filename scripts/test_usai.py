import contextlib
import getpass
import io
import json
import runpy
import shlex
import sys
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
import urllib.request

import local_env
import test_support
import usai


class UsaiTests(test_support.PrivateStateCase):
    """Tests for USAi keys, the model catalog and model limits."""

    def test_provider_reads_the_key_through_the_helper_command_per_request(self):
        self.provider()
        helper = str(local_env.RUNTIME_ROOT / "scripts/usai-key.py")
        api_key = json.loads((self.state / "pi/models.json").read_text())["providers"]["usai"]["apiKey"]
        self.assertTrue(api_key.startswith("!"))
        self.assertEqual(shlex.split(api_key[1:]), [sys.executable, helper])

    def test_selected_model_removed_from_catalog_fails_before_loading_key(self):
        self.provider()
        path = self.state / "pi/models.json"
        config = json.loads(path.read_text())
        config["providers"]["usai"]["models"] = [{"id": "new-unverified-model"}]
        local_env.json_write(path, config, replace=True)
        with patch.object(usai, "load_usai_key") as key, \
                patch.object(local_env.env_core, "verify_pi", return_value="/usr/bin/pi"), \
                self.assertRaisesRegex(RuntimeError, "missing from pi/models.json"):
            local_env.pi_launch(["--no-session", "-p", "Synthetic test"])
        key.assert_not_called()

    def test_configure_provider_populates_usai_subagent_settings(self):
        path = self.state / "pi/settings.json"
        local_env.json_write(path, {"defaultThinkingLevel": "off"}, replace=True)
        self.provider()
        saved = json.loads(path.read_text())
        self.assertEqual(saved["defaultProvider"], "usai")
        self.assertEqual(saved["defaultModel"], "demo-model")
        self.assertEqual(saved["subagents"]["defaultProvider"], "usai")
        self.assertEqual(saved["subagents"]["defaultModel"], "inherit")
        self.assertEqual(saved["subagents"]["toolActivation"], "eager")
        self.assertEqual(saved["subagents"]["modelScope"]["allow"], ["inherit", "usai/*"])
        for name in ("delegate", "oracle", "reviewer", "scout", "worker"):
            self.assertEqual(saved["subagents"]["agentOverrides"][name]["model"], "inherit")
        for disabled_name in local_env.PI_DISABLED_BUILTIN_SUBAGENTS:
            self.assertTrue(saved["subagents"]["agentOverrides"][disabled_name]["disabled"])
        with contextlib.redirect_stdout(io.StringIO()):
            local_env.configure_provider(
                "https://usai.example.test/v1", "claude-sonnet-5.5", "openai-completions",
                review_model="gemini-4-argon",
            )
        paired = json.loads(path.read_text())
        self.assertEqual(
            paired["subagents"]["agentOverrides"]["reviewer"]["model"],
            "usai/gemini-4-argon",
        )
        for name in ("delegate", "oracle", "scout", "worker"):
            self.assertEqual(paired["subagents"]["agentOverrides"][name]["model"], "inherit")

    def test_invalid_key_does_not_appear_in_error(self):
        for bad in ("test-only-token\nanother-line", "test-only-token\x00"):
            with self.subTest(), self.assertRaises(RuntimeError) as error:
                local_env.validate_key(bad)
            self.assertNotIn(bad, str(error.exception))

    def test_key_handoff_accepts_piped_stdin_and_rejects_invalid_pipe(self):
        for invalid in ("", "two-lines\nsecond-line\n"):
            with self.subTest(invalid=invalid), \
                    patch.object(sys, "stdin", io.StringIO(invalid)):
                with self.assertRaisesRegex(RuntimeError, "one nonempty token"):
                    local_env.set_key()
            self.assertFalse((self.state / "secrets/usai-api-key").exists())
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("piped-test-only-token\n")), \
                patch.object(getpass, "getpass", side_effect=AssertionError("tty prompt")), \
                contextlib.redirect_stdout(output):
            local_env.set_key()
        path = self.state / "secrets/usai-api-key"
        self.assertEqual(local_env.load_usai_key(), "piped-test-only-token")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("piped-test-only-token", output.getvalue())

    def test_private_only_key_handoff_does_not_read_or_change_global_profiles(self):
        self.cli_providers()
        before = {path.name: path.read_bytes() for path in self.global_pi.iterdir()}
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(getpass, "getpass", return_value="test-only-token"), \
                patch.object(usai, "link_cli_key", side_effect=AssertionError("global access")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            local_env.set_key(private_only=True)
        self.assertEqual(local_env.load_usai_key(), "test-only-token")
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.global_pi.iterdir()})

    def cli_providers(self):
        models = {"providers": {
            "usai": {"apiKey": "old-test-only-token", "models": [{"id": "retained"}]},
            "other": {"apiKey": "$OTHER_KEY"},
        }}
        settings = {"theme": "retained", "packages": ["retained-package"], "litellm": {
            "providers": {"litellm-usai": {"apiKey": "!old-helper", "baseUrl": "https://usai.example.test"}},
            "mcp": {"enabled": False},
        }}
        for name, config in (("models.json", models), ("settings.json", settings)):
            (self.global_pi / name).write_text(json.dumps(config))
            (self.global_pi / name).chmod(0o644)
        return models, settings

    def test_set_key_links_both_profiles_without_copying_token_or_settings(self):
        models, settings = self.cli_providers()
        local_env.json_write(self.state / "pi/settings.json", {"defaultThinkingLevel": "off"})
        before = (self.state / "pi/settings.json").read_bytes()
        output = io.StringIO()
        for token in ("first-test-only-token", "rotated-test-only-token"):
            with patch.object(sys.stdin, "isatty", return_value=True):
                with patch.object(getpass, "getpass", return_value=token):
                    with contextlib.redirect_stdout(output):
                        local_env.set_key()
            self.assertEqual(local_env.load_usai_key(), token)
            cli_models = json.loads((self.global_pi / "models.json").read_text())
            cli_settings = json.loads((self.global_pi / "settings.json").read_text())
            command = cli_models["providers"]["usai"]["apiKey"]
            self.assertTrue(command.startswith("!"))
            self.assertIn(str(local_env.RUNTIME_ROOT / "scripts/usai-key.py"), command)
            if local_env.RUNTIME_ROOT != local_env.ROOT:
                self.assertNotIn(str(local_env.ROOT / "scripts/usai-key.py"), command)
            self.assertEqual(cli_settings["litellm"]["providers"]["litellm-usai"]["apiKey"], command)
            models["providers"]["usai"]["apiKey"] = command
            settings["litellm"]["providers"]["litellm-usai"]["apiKey"] = command
            self.assertEqual(cli_models, models)
            self.assertEqual(cli_settings, settings)
            for name in ("models.json", "settings.json"):
                path = self.global_pi / name
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertNotIn(token, path.read_text())
            self.assertNotIn(token, output.getvalue())
        self.assertEqual((self.state / "pi/settings.json").read_bytes(), before)
        self.assertEqual((self.state / "secrets/usai-api-key").stat().st_mode & 0o777, 0o600)
        self.assertIn("2 existing global Pi", output.getvalue())

    def test_set_key_does_not_create_unconfigured_global_providers(self):
        output = io.StringIO()
        with patch.object(sys.stdin, "isatty", return_value=True):
            with patch.object(getpass, "getpass", return_value="test-only-token"):
                with contextlib.redirect_stdout(output):
                    local_env.set_key()
        self.assertEqual(local_env.load_usai_key(), "test-only-token")
        self.assertEqual(list(self.global_pi.iterdir()), [])
        self.assertIn("0 existing global Pi", output.getvalue())

    def test_cli_key_link_rejects_symlink_without_replacing_private_key(self):
        self.cli_providers()
        self.key()
        path = self.global_pi / "settings.json"
        content = path.read_bytes()
        path.unlink()
        target = self.root / "outside-settings"
        target.write_bytes(content)
        path.symlink_to(target)
        before = (self.global_pi / "models.json").read_bytes()
        with patch.object(sys.stdin, "isatty", return_value=True):
            with patch.object(getpass, "getpass", return_value="new-test-only-token"):
                with self.assertRaises(OSError):
                    local_env.set_key()
        self.assertEqual((self.global_pi / "models.json").read_bytes(), before)
        self.assertEqual(target.read_bytes(), content)
        self.assertEqual(local_env.load_usai_key(), "test-only-token")

    def test_cli_key_link_rejects_writable_config_and_saved_auth_override(self):
        self.cli_providers()
        path = self.global_pi / "models.json"
        before = path.read_bytes()
        path.chmod(0o666)
        with self.assertRaisesRegex(RuntimeError, "non-writable-by-others"):
            local_env.link_cli_key()
        path.chmod(0o644)
        local_env.json_write(self.global_pi / "auth.json", {
            "litellm-usai": {"type": "api_key", "key": "test-only-token"},
        })
        with self.assertRaisesRegex(RuntimeError, "auth.json overrides"):
            local_env.link_cli_key()
        self.assertEqual(path.read_bytes(), before)

    def test_cli_key_link_invalid_config_does_not_partially_update_other_profile(self):
        self.cli_providers()
        path = self.global_pi / "settings.json"
        before = (self.global_pi / "models.json").read_bytes()
        for config in ([], {"litellm": []}, {"litellm": {"providers": []}}):
            path.write_text(json.dumps(config))
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                local_env.link_cli_key()
            self.assertEqual((self.global_pi / "models.json").read_bytes(), before)

    def test_set_key_rejects_unsafe_private_key_before_changing_cli_configs(self):
        self.cli_providers()
        self.key()
        (self.state / "secrets/usai-api-key").chmod(0o644)
        before = {name: (self.global_pi / name).read_bytes() for name in ("models.json", "settings.json")}
        with patch.object(sys.stdin, "isatty", return_value=True):
            with patch.object(getpass, "getpass", return_value="new-test-only-token"):
                with self.assertRaisesRegex(RuntimeError, "private regular file"):
                    local_env.set_key()
        for name, content in before.items():
            self.assertEqual((self.global_pi / name).read_bytes(), content)

    def test_credential_helper_reads_current_private_key_without_logs(self):
        for token in ("first-test-only-token", "rotated-test-only-token"):
            local_env.private_write(self.state / "secrets/usai-api-key", token + "\n", replace=True)
            output, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                runpy.run_path(str(local_env.ROOT / "scripts/usai-key.py"))
            self.assertEqual(output.getvalue(), token + "\n")
            self.assertEqual(errors.getvalue(), "")

    def test_credential_helper_missing_key_fails_explicitly_without_stdout(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            with self.assertRaises(SystemExit) as error:
                runpy.run_path(str(local_env.ROOT / "scripts/usai-key.py"))
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("ERROR:", errors.getvalue())

    def test_model_discovery_saves_only_metadata_without_changing_provider(self):
        self.provider()
        self.key()
        provider_before = (self.state / "pi/models.json").read_bytes()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
            "data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}],
        }).encode()
        output = io.StringIO()
        with patch.object(urllib.request, "build_opener", return_value=opener):
            with contextlib.redirect_stdout(output):
                ids = local_env.list_models("https://usai.example.test/v1/")
        self.assertEqual(ids, ["model-a", "model-b"])
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://usai.example.test/v1/models")
        saved = (self.state / "usai-models.json").read_text()
        self.assertNotIn("test-only-token", saved + output.getvalue())
        self.assertEqual((self.state / "pi/models.json").read_bytes(), provider_before)
        self.assertEqual((self.state / "usai-models.json").stat().st_mode & 0o777, 0o600)

    def test_model_discovery_refuses_redirects_and_does_not_log_body(self):
        self.key()
        opener = MagicMock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://usai.example.test/v1/models", 302, "redirect", {}, None)
        with patch.object(urllib.request, "build_opener", return_value=opener) as build:
            with self.assertRaisesRegex(RuntimeError, "redirects are refused"):
                local_env.list_models("https://usai.example.test/v1")
            handler = build.call_args.args[0]
            self.assertIsNone(handler.redirect_request(None, None, 302, "", {}, "https://other.example"))
        self.assertFalse((self.state / "usai-models.json").exists())

    def test_invalid_model_list_preserves_previous_catalog(self):
        self.key()
        saved = self.state / "usai-models.json"
        local_env.json_write(saved, {"models": ["retained"]})
        before = saved.read_bytes()
        opener = MagicMock()
        for payload in ({"data": []}, {"data": [{"id": None}]}, {"other": []}):
            opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            with self.subTest(payload=payload):
                with patch.object(urllib.request, "build_opener", return_value=opener):
                    with self.assertRaises(RuntimeError):
                        local_env.list_models("https://usai.example.test/v1")
                self.assertEqual(saved.read_bytes(), before)

    def test_configure_provider_populates_usai_chat_models_and_excludes_embeddings(self):
        local_env.json_write(
            self.state / "usai-models.json",
            {
                "base_url": "https://usai.example.test/v1",
                "fetched_at": "2026-04-16T00:00:00+00:00",
                "models": [*local_env.USAI_CHAT_MODELS, "cohere-v4", "cohere_english_v3",
                           "text-embedding-005"],
            },
            replace=True,
        )
        local_env.configure_provider(
            "https://usai.example.test/v1",
            "claude-opus-5",
            "openai-completions",
        )
        models = json.loads((self.state / "pi/models.json").read_text())
        entries = models["providers"]["usai"]["models"]
        ids = {entry["id"] for entry in entries}
        for chat_model in local_env.USAI_CHAT_MODELS:
            self.assertIn(chat_model, ids)
        for embedding_model in ("cohere-v4", "cohere_english_v3", "text-embedding-005"):
            self.assertNotIn(embedding_model, ids)
        for entry in entries:
            self.assertEqual(entry["compat"].get("supportsDeveloperRole"), False)

    def test_catalog_discovery_extracts_advertised_limits_and_keeps_models_list(self):
        self.key()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({"data": [
            {"id": "a", "context_window": 300000, "max_output_tokens": 8000},
            {"id": "b", "context_length": 100000, "output_token_limit": 4000},
            {"id": "c", "max_input_tokens": 90000, "max_completion_tokens": 2000},
            {"id": "d", "input_token_limit": 70000},
            {"id": "e", "top_provider": {"context_length": 60000, "max_completion_tokens": 1000}},
            {"id": "f", "context_window": "big", "max_output_tokens": True},
            {"id": "g"},
        ]}).encode()
        with patch.object(urllib.request, "build_opener", return_value=opener), \
                contextlib.redirect_stdout(io.StringIO()):
            local_env.list_models("https://usai.example.test/v1")
        saved = json.loads((self.state / "usai-models.json").read_text())
        self.assertEqual(saved["models"], list("abcdefg"))
        self.assertEqual(saved["model_limits"], {
            "a": {"contextWindow": 300000, "maxTokens": 8000},
            "b": {"contextWindow": 100000, "maxTokens": 4000},
            "c": {"contextWindow": 90000, "maxTokens": 2000},
            "d": {"contextWindow": 70000},
            "e": {"contextWindow": 60000, "maxTokens": 1000},
        })

    def test_resolve_model_limits_precedence(self):
        resolve = local_env.resolve_model_limits
        self.assertEqual(resolve("gemini-4-argon", {}), {"contextWindow": 200_000, "maxTokens": 32_000})
        self.assertEqual(resolve("claude-sonnet-5.5", {}), {"contextWindow": 400_000, "maxTokens": 32_000})
        self.assertEqual(resolve("gpt-6.1-sol-latest-guardrails-defaultv2", {}),
                         {"contextWindow": 272_000, "maxTokens": 32_000})
        # Advertised limits clamp the operational cap; the cap clamps a larger advertised window.
        self.assertEqual(resolve("gemini-4-argon", {"gemini-4-argon": {"contextWindow": 120_000, "maxTokens": 8_000}}),
                         {"contextWindow": 120_000, "maxTokens": 8_000})
        self.assertEqual(resolve("gemini-4-argon", {"gemini-4-argon": {"contextWindow": 1_000_000, "maxTokens": 64_000}}),
                         {"contextWindow": 200_000, "maxTokens": 32_000})
        # Without an operational cap the advertised window applies; no window means Pi's defaults.
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"contextWindow": 131_072}}),
                         {"contextWindow": 131_072, "maxTokens": 16_000})
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"contextWindow": 8_000, "maxTokens": 9_000}}),
                         {"contextWindow": 8_000, "maxTokens": 4_000})
        self.assertEqual(resolve("llama_4_maverick", {}), {})
        # An advertised output cap alone still bounds output; Pi keeps its default window.
        self.assertEqual(resolve("llama_4_maverick", {"llama_4_maverick": {"maxTokens": 4_000}}),
                         {"maxTokens": 4_000})

    def test_resolve_model_limits_reads_the_saved_catalog(self):
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"), {})
        self.save_catalog({"llama_4_maverick": {"contextWindow": 131_072, "maxTokens": 8_000}})
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"),
                         {"contextWindow": 131_072, "maxTokens": 8_000})
        local_env.json_write(self.state / "usai-models.json", {"models": ["x"]}, replace=True)
        self.assertEqual(local_env.resolve_model_limits("llama_4_maverick"), {})

    def test_every_hardcoded_chat_model_has_a_family_and_llama_is_not_adversarial(self):
        for model in local_env.USAI_CHAT_MODELS:
            with self.subTest(model=model):
                self.assertIsNotNone(local_env.usai_model_family(model))
        self.assertEqual(local_env.usai_model_family("llama_4_maverick"), "llama")
        self.assertNotIn("llama", local_env.ADVERSARIAL_MODEL_FAMILIES)
        self.assertTrue(local_env.USAI_EMBEDDING_MODELS.isdisjoint(local_env.USAI_CHAT_MODELS))

    def test_model_discovery_flags_models_without_a_known_family(self):
        self.key()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps({
            "data": [{"id": "claude-opus-5"}, {"id": "mistral-9"}, {"id": "cohere-v4"}],
        }).encode()
        output = io.StringIO()
        with patch.object(urllib.request, "build_opener", return_value=opener):
            with contextlib.redirect_stdout(output):
                local_env.list_models("https://usai.example.test/v1")
        self.assertIn("WARN unclassified models", output.getvalue())
        self.assertIn("mistral-9", output.getvalue().split("WARN")[1])
        self.assertNotIn("cohere-v4", output.getvalue().split("WARN")[1])


if __name__ == "__main__":
    unittest.main()
