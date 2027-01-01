import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(
            application_version="0.6.0",
            python_version="3.14.2",
            node_version="24.13.0",
            backend_port=18000,
            frontend_port=13000,
            targets={"windows-x64": {"os": "windows", "arch": "x86_64"}},
        )
        self.components = dict(cli="0.5.0", backend="0.2.0", frontend="0.2.0")

    def test_browser_license_closure_includes_wrapper_loader_and_nested_dependency(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as temporary:
            frontend = Path(temporary)
            packages = {
                "node_modules/@monaco-editor/react": {
                    "name": "@monaco-editor/react",
                    "dependencies": {"@monaco-editor/loader": "1"},
                },
                "node_modules/@monaco-editor/loader": {
                    "name": "@monaco-editor/loader",
                    "dependencies": {"state-local": "1"},
                },
                "node_modules/@monaco-editor/loader/node_modules/state-local": {
                    "name": "state-local"
                },
                "node_modules/monaco-editor": {"name": "monaco-editor"},
            }
            for directory, info in packages.items():
                path = frontend / directory / "package.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(info))
            found = build.browser_manifests(frontend)
            names = {json.loads(path.read_text())["name"] for path in found}
            self.assertEqual(
                names,
                {"@monaco-editor/react", "@monaco-editor/loader", "state-local", "monaco-editor"},
            )

    def test_manifest_preserves_independent_versions_and_endpoint(self):
        result = build.runtime_manifest(self.config, "windows-x64", self.components)
        self.assertEqual(result["application_version"], "0.6.0")
        self.assertEqual(result["backend"]["version"], "0.2.0")
        self.assertEqual(result["frontend"]["api_base_url"], "http://127.0.0.1:18000/api/v1")
        self.assertEqual(result["python"]["executable"], "env/Scripts/python.exe")
        self.assertEqual(result["node_major"], 24)

    def test_frontend_build_is_explicit_and_does_not_default_to_development_api(self):
        env = build.frontend_env(self.config)
        self.assertEqual(env["MLSTUDIO_STANDALONE_BUILD"], "1")
        self.assertEqual(env["NEXT_PUBLIC_API_BASE_URL"], "http://127.0.0.1:18000/api/v1")

    def test_public_deployment_environment_cannot_replace_packaged_api_binding(self):
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {
                "NEXT_PUBLIC_API_BASE_URL": "/api/v1",
                "MLS_CONTROLLER_PUBLIC": "1",
                "MLS_HOST_IDLE_ENABLED": "1",
            },
        ):
            env = build.frontend_env(self.config)
        self.assertEqual(env["NEXT_PUBLIC_API_BASE_URL"], "http://127.0.0.1:18000/api/v1")
        self.assertNotIn("MLS_CONTROLLER_PUBLIC", env)
        self.assertNotIn("MLS_HOST_IDLE_ENABLED", env)

    def test_native_architecture_cannot_be_inferred_from_runner_label(self):
        with self.assertRaisesRegex(ValueError, "Native"):
            build.require_native(
                {"os": "linux", "arch": "aarch64"}, system="Linux", machine="x86_64"
            )
        build.require_native({"os": "windows", "arch": "x86_64"}, system="Windows", machine="AMD64")

    def test_port_contract_rejects_source_default_or_conflicting_values(self):
        for ports in [(8000, 3000), (18000, 18000)]:
            self.config.update(backend_port=ports[0], frontend_port=ports[1])
            with self.assertRaises(ValueError):
                build.runtime_manifest(self.config, "windows-x64", self.components)


if __name__ == "__main__":
    unittest.main()
