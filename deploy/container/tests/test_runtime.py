"""Host-side checks; these do not claim Docker acceptance."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deploy.container.backend_entrypoint import backend_arguments, configure_environment
from deploy.container.healthcheck import is_ready


class RuntimeTests(unittest.TestCase):
    def settings(self, **extra):
        return {"MLSTUDIO_HOME": str(Path(tempfile.gettempdir()) / "container-fixture"), **extra}

    def test_manual_execution_cannot_be_enabled_by_container_environment(self):
        original = self.settings(MLSTUDIO_CODE_EXECUTION_ENABLED="true")
        result = configure_environment(original)
        self.assertEqual(result["MLSTUDIO_CODE_EXECUTION_ENABLED"], "false")
        self.assertEqual(original["MLSTUDIO_CODE_EXECUTION_ENABLED"], "true")
        self.assertEqual(result["MLSTUDIO_ENVIRONMENT"], "production")

    def test_case_insensitive_environment_cannot_override_manual_execution_denial(self):
        result = configure_environment(
            self.settings(
                MLSTUDIO_CODE_EXECUTION_ENABLED="false", mlstudio_code_execution_enabled="true"
            )
        )
        values = {key.lower(): value for key, value in result.items()}
        self.assertEqual(values["mlstudio_code_execution_enabled"], "false")

    def test_database_follows_configured_workspace(self):
        result = configure_environment(self.settings())
        expected = (Path(result["MLSTUDIO_HOME"]) / "mlstudio.db").as_posix()
        self.assertEqual(result["MLSTUDIO_DATABASE_URL"], "sqlite+pysqlite:///" + expected)

    def test_external_database_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "MLSTUDIO_DATABASE_URL"):
            configure_environment(self.settings(MLSTUDIO_DATABASE_URL="sqlite:////other.db"))

    def test_relative_workspace_in_app_workspace_and_wrong_prefix_are_rejected(self):
        for values in (
            self.settings(MLSTUDIO_HOME="relative"),
            self.settings(MLSTUDIO_API_PREFIX="/different"),
            self.settings(MLSTUDIO_HOME=str(Path(__file__).resolve().parents[3] / "data")),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                configure_environment(values)

    def test_separate_homes_have_separate_databases(self):
        a = configure_environment(self.settings())
        b = configure_environment(
            self.settings(MLSTUDIO_HOME=str(Path(tempfile.gettempdir()) / "other-fixture"))
        )
        self.assertNotEqual(a["MLSTUDIO_DATABASE_URL"], b["MLSTUDIO_DATABASE_URL"])

    def test_uvicorn_factory_arguments(self):
        args = backend_arguments("python")
        self.assertEqual(args[0], "python")
        self.assertIn("mlstudio.main:create_app", args)
        self.assertIn("--factory", args)
        self.assertEqual(args[args.index("--host") + 1], "0.0.0.0")

    def test_real_startup_handoff_passes_only_sanitized_environment(self):
        from deploy.container import backend_entrypoint as entry

        fake_fcntl = SimpleNamespace(flock=lambda *_: None, LOCK_EX=1, LOCK_NB=2)
        with tempfile.TemporaryDirectory() as temporary:
            env = {
                "MLSTUDIO_HOME": temporary,
                "MLSTUDIO_CODE_EXECUTION_ENABLED": "false",
                "mlstudio_code_execution_enabled": "true",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.dict(sys.modules, {"fcntl": fake_fcntl}),
                patch.object(entry.subprocess, "run") as migration,
                patch.object(entry.os, "chdir"),
                patch.object(entry.os, "execv", side_effect=RuntimeError("unsafe inherited env")),
                patch.object(entry.os, "execve", side_effect=RuntimeError("handoff")) as execute,
                self.assertRaisesRegex(RuntimeError, "handoff"),
            ):
                entry.main()
            actual = execute.call_args.args[2]
            self.assertNotIn("mlstudio_code_execution_enabled", actual)
            self.assertEqual(actual["MLSTUDIO_CODE_EXECUTION_ENABLED"], "false")
            self.assertEqual(migration.call_args.kwargs["env"], actual)

    def test_health_requires_actual_backend_and_database_readiness(self):
        self.assertTrue(is_ready({"status": "ok", "service": "ml-studio-api", "database": "ready"}))
        for value in (
            {},
            {"status": "ok"},
            {"status": "ok", "service": "other", "database": "ready"},
        ):
            self.assertFalse(is_ready(value))


if __name__ == "__main__":
    unittest.main()
