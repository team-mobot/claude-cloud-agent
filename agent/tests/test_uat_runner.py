import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import uat_runner


class FakeProcess:
    def __init__(self, output: str, return_code: int = 0):
        self.stdout = io.StringIO(output)
        self.return_code = return_code

    def wait(self) -> int:
        return self.return_code


class UatRunnerTests(unittest.TestCase):
    def config(self) -> uat_runner.RunnerConfig:
        return uat_runner.RunnerConfig(
            session_id="uat-123",
            target_url="https://uat.example.test/path",
            results_s3_uri="s3://results/uat-123/results.json",
            artifacts_s3_uri="s3://results/uat-123/artifacts/",
            mobot_base_url="https://app.teammobot.dev",
            mobot_api_key_secret_id="",
            runner_prompt="Test {{targetUrl}}",
            azure_responses_endpoint="https://uat-gateway.example.openai.azure.com",
            azure_responses_api_key="dedicated-key",
        )

    def test_load_config_requires_dedicated_azure_values_and_defaults_model(self):
        values = {
            "SESSION_ID": "uat-123",
            "TARGET_URL": "https://uat.example.test",
            "RESULTS_S3_URI": "s3://results/uat-123/results.json",
            "TEST_PLAN_JSON": '{"testCases": []}',
            "RUNNER_PROMPT": "run {{targetUrl}}",
            "UAT_RUNNER_AZURE_RESPONSES_ENDPOINT": "https://gateway.example.openai.azure.com",
            "UAT_RUNNER_AZURE_RESPONSES_API_KEY": "dedicated-key",
        }
        with patch.dict(os.environ, values, clear=True):
            config = uat_runner.load_config()

        self.assertEqual(config.azure_responses_model, "gpt-5.6-terra")
        self.assertEqual(
            config.azure_responses_endpoint,
            "https://gateway.example.openai.azure.com",
        )

    def test_load_config_rejects_missing_dedicated_azure_key(self):
        values = {
            "SESSION_ID": "uat-123",
            "TARGET_URL": "https://uat.example.test",
            "RESULTS_S3_URI": "s3://results/uat-123/results.json",
            "UAT_RUNNER_AZURE_RESPONSES_ENDPOINT": "https://gateway.example.openai.azure.com",
        }
        with patch.dict(os.environ, values, clear=True):
            with self.assertRaisesRegex(
                RuntimeError, "UAT_RUNNER_AZURE_RESPONSES_API_KEY"
            ):
                uat_runner.load_config()

    def test_pi_command_uses_azure_responses_and_enabled_browser_workflow_tools(self):
        command = uat_runner.build_pi_command(
            self.config(), {"testCases": []}, "Run {{targetUrl}}"
        )

        self.assertEqual(command[0], "pi")
        self.assertIn("azure-openai-responses", command)
        self.assertIn("gpt-5.6-terra", command)
        self.assertIn("--mode", command)
        self.assertIn("json", command)
        self.assertIn("--tools", command)
        self.assertIn("bash,read,write,edit,grep,find,ls", command)
        self.assertIn("Run https://uat.example.test/path", command)
        self.assertNotIn("claude", command)
        self.assertNotIn("--dangerously-skip-permissions", command)

    def test_run_pi_maps_only_dedicated_azure_env_and_streams_progress(self):
        config = self.config()
        with tempfile.TemporaryDirectory() as temporary_directory:
            artifact_dir = Path(temporary_directory) / "artifacts"
            log_path = artifact_dir / "pi-output.log"
            process = FakeProcess(
                json.dumps(
                    {
                        "type": "tool_execution_start",
                        "toolName": "bash",
                        "args": {"command": "npx playwright test"},
                    }
                )
                + "\n"
            )
            with (
                patch.object(uat_runner, "ARTIFACT_DIR", artifact_dir),
                patch.object(uat_runner, "PI_LOG_PATH", log_path),
                patch.dict(
                    os.environ,
                    {
                        "CLAUDE_CODE_USE_BEDROCK": "1",
                        "ANTHROPIC_MODEL": "old-model",
                        "ANTHROPIC_DEFAULT_OPUS_MODEL": "old-opus",
                    },
                    clear=True,
                ),
                patch("agent.uat_runner.subprocess.Popen", return_value=process) as popen,
                patch("agent.uat_runner.append_progress") as progress,
            ):
                exit_code = uat_runner.run_pi(config, {"testCases": []}, "Run {{targetUrl}}")

        self.assertEqual(exit_code, 0)
        _, kwargs = popen.call_args
        child_env = kwargs["env"]
        self.assertEqual(
            child_env["AZURE_OPENAI_BASE_URL"], config.azure_responses_endpoint
        )
        self.assertEqual(child_env["AZURE_OPENAI_API_KEY"], config.azure_responses_api_key)
        self.assertNotIn("CLAUDE_CODE_USE_BEDROCK", child_env)
        self.assertNotIn("ANTHROPIC_MODEL", child_env)
        self.assertNotIn("ANTHROPIC_DEFAULT_OPUS_MODEL", child_env)
        progress_messages = [call.args[0] for call in progress.call_args_list]
        self.assertIn("starting Pi with Azure OpenAI Responses", progress_messages)
        self.assertIn("tool bash: npx playwright test", progress_messages)
        self.assertIn("Pi exited with code 0", progress_messages)

    def test_pi_text_and_completion_events_produce_progress(self):
        with patch("agent.uat_runner.append_progress") as progress:
            uat_runner.handle_pi_stream_line(
                json.dumps(
                    {
                        "type": "message_update",
                        "assistantMessageEvent": {
                            "type": "text_delta",
                            "delta": "This is enough assistant progress to publish.",
                        },
                    }
                )
            )
            uat_runner.handle_pi_stream_line(json.dumps({"type": "agent_end"}))

        messages = [call.args[0] for call in progress.call_args_list]
        self.assertIn("This is enough assistant progress to publish.", messages)
        self.assertIn("Pi agent completed", messages)

    # ENG-8368: secrets must not reach S3.
    FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyIjoiZmFrZS11c2VyIn0.c2lnbmF0dXJlLXZhbHVl"

    def upload_artifacts(self, files: dict[str, bytes], env: dict[str, str] | None = None):
        uploaded: dict[str, bytes] = {}

        class FakeClient:
            def upload_file(self, filename, bucket, key):
                uploaded[key] = Path(filename).read_bytes()

            def upload_fileobj(self, fileobj, bucket, key):
                uploaded[key] = fileobj.read()

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            for name, content in files.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            with patch.dict(os.environ, env or {}, clear=False), patch(
                "agent.uat_runner.s3_client", return_value=FakeClient()
            ):
                uat_runner.upload_directory(source, "s3://bucket/prefix/app-1/")
        return uploaded

    def test_upload_skips_pi_output_log(self):
        cookie_line = f'playwright-cli -s=uat cookie-set token \\\n  "{self.FAKE_JWT}" --httpOnly'
        uploaded = self.upload_artifacts(
            {
                "pi-output.log": cookie_line.encode(),
                "nested/pi-output.log": cookie_line.encode(),
                "progress.jsonl": b'{"message":"ok"}\n',
                "shot.png": b"\x89PNG-bytes",
            }
        )

        self.assertEqual(
            sorted(uploaded),
            ["prefix/app-1/progress.jsonl", "prefix/app-1/shot.png"],
        )
        self.assertEqual(uploaded["prefix/app-1/shot.png"], b"\x89PNG-bytes")

    def test_upload_scrubs_jwt_cookie_set_and_env_secrets_from_text_files(self):
        uploaded = self.upload_artifacts(
            {
                "console.log": f"cookie-set token {self.FAKE_JWT} --path=/".encode(),
                "notes.txt": b"Authorization: Token abcdef0123456789abcdef0123456789",
                "results.json": b'{"cases": [{"notes": "uses opaque-secret-value-123"}]}',
                "keep.txt": b"The token expired after login.",
            },
            env={"MOBOT_AUTH_TOKEN": "opaque-secret-value-123"},
        )

        everything = b"".join(uploaded.values())
        self.assertNotIn(self.FAKE_JWT.encode(), everything)
        self.assertNotIn(b"abcdef0123456789abcdef0123456789", everything)
        self.assertNotIn(b"opaque-secret-value-123", everything)
        self.assertIn(b"cookie-set token [redacted] --path=/", uploaded["prefix/app-1/console.log"])
        self.assertEqual(uploaded["prefix/app-1/keep.txt"], b"The token expired after login.")

    def test_progress_text_and_upload_scrub_truncated_jwt_in_cookie_code(self):
        code = 'await page.context().addCookies([{"name":"token","value":"' + self.FAKE_JWT[:40]
        self.assertNotIn("eyJhbGci", uat_runner.redact_progress_text(code))
        uploaded = self.upload_artifacts({"progress.jsonl": json.dumps({"message": code}).encode()})
        self.assertNotIn(b"eyJhbGci", uploaded["prefix/app-1/progress.jsonl"])

    # Skipped cases stay skipped and the overall status follows the case statuses.
    def normalize(self, agent_results: dict) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            results_path = Path(tmp) / "results.json"
            results_path.write_text(json.dumps(agent_results), encoding="utf-8")
            with patch.object(uat_runner, "RESULTS_PATH", results_path):
                return uat_runner.normalize_results(self.config(), {"testCases": []})

    def cases(self, *statuses: str) -> list[dict]:
        return [{"id": f"TC-{i}", "title": f"Case {i}", "status": status} for i, status in enumerate(statuses)]

    def test_normalize_status_keeps_skipped_and_unknown_is_blocked(self):
        self.assertEqual(uat_runner.normalize_status("skipped"), "skipped")
        self.assertEqual(uat_runner.normalize_status("Skip"), "skipped")
        self.assertEqual(uat_runner.normalize_status("passed"), "pass")
        self.assertEqual(uat_runner.normalize_status("failure"), "fail")
        self.assertEqual(uat_runner.normalize_status("blocked"), "blocked")
        self.assertEqual(uat_runner.normalize_status("weird"), "blocked")
        self.assertEqual(uat_runner.normalize_status(None), "blocked")

    def test_all_skipped_cases_give_skipped_status_even_when_agent_wrote_blocked(self):
        for agent_status in ("", "blocked", "passed", "skipped"):
            result = self.normalize({"status": agent_status, "cases": self.cases("skipped", "skip")})
            self.assertEqual(result["status"], "skipped", agent_status)
            self.assertEqual([c["status"] for c in result["cases"]], ["skipped", "skipped"])

    def test_pass_with_skipped_cases_gives_passed_status(self):
        result = self.normalize({"status": "", "cases": self.cases("pass", "skipped")})
        self.assertEqual(result["status"], "passed")

    def test_fail_wins_over_skipped_pass_and_blocked(self):
        result = self.normalize({"status": "", "cases": self.cases("fail", "blocked", "pass", "skipped")})
        self.assertEqual(result["status"], "failed")

    def test_blocked_wins_over_skipped_and_pass(self):
        result = self.normalize({"status": "passed", "cases": self.cases("blocked", "pass", "skipped")})
        self.assertEqual(result["status"], "blocked")

    def test_unknown_case_status_stays_blocked(self):
        result = self.normalize({"status": "", "cases": self.cases("pass", "inconclusive")})
        self.assertEqual(result["cases"][1]["status"], "blocked")
        self.assertEqual(result["status"], "blocked")

    def test_error_status_and_empty_cases_keep_their_meaning(self):
        self.assertEqual(self.normalize({"status": "error", "cases": self.cases("skipped")})["status"], "error")
        self.assertEqual(self.normalize({"status": "", "cases": []})["status"], "error")


if __name__ == "__main__":
    unittest.main()
