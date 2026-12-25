from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
import os

if os.name == "nt":
    from launcher import main


@skipUnless(os.name == "nt", "Windows launcher")
class LauncherTests(TestCase):
    def frontend(self, bundled=False):
        root = Path(self.enterContext(TemporaryDirectory()))
        frontend = root / "frontend"
        frontend.mkdir()
        if bundled:
            dist = frontend / "dist"
            (dist / "assets").mkdir(parents=True)
            (dist / "index.html").write_text("release", encoding="utf-8")
            (dist / "assets/index-test.js").touch()
        self.enterContext(patch.object(main, "ROOT", root))
        return frontend

    def test_bundled_assets_skip_node_entirely(self):
        self.frontend(bundled=True)
        with patch.object(main, "find_node") as detect:
            main.prepare_frontend()
        detect.assert_not_called()

    def test_node_version_below_22_or_npm_below_9_is_rejected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "node.exe").touch()
            (root / "npm.cmd").touch()
            for node, npm in (("20.19.0", "10.1.0"), ("22.16.0", "8.3.0")):
                with (patch.dict(os.environ, {"PATH": directory}, clear=True),
                      patch.object(main, "command", side_effect=[
                          SimpleNamespace(stdout=node, returncode=0),
                          SimpleNamespace(stdout=npm, returncode=0),
                      ])):
                    self.assertIsNone(main.find_node())

    def test_missing_node_without_winget_explains_manual_option(self):
        self.frontend()
        with patch.object(main, "find_node", return_value=None), patch.object(main.shutil, "which", return_value=None):
            with self.assertRaisesRegex(main.LaunchError, "https://nodejs.org"):
                main.prepare_frontend()

    def test_declining_node_does_not_run_install(self):
        self.frontend()
        with (patch.object(main, "find_node", return_value=None),
              patch.object(main.shutil, "which", return_value="winget.exe"),
              patch("builtins.input", return_value="n"),
              patch.object(main, "install_command") as install):
            with self.assertRaisesRegex(main.LaunchError, "отменена"):
                main.prepare_frontend()
            install.assert_not_called()

    def test_node_consent_refreshes_path_then_builds(self):
        frontend = self.frontend()
        npm = Path("nodejs") / "npm.cmd"
        def run(args, **_):
            if args[1:] == ["run", "build"]:
                (frontend / "dist").mkdir()
                (frontend / "dist/index.html").touch()
            return SimpleNamespace(returncode=0)
        with (patch.object(main, "find_node", side_effect=[None, npm]) as detect,
              patch.object(main, "refresh_windows_path") as refresh,
              patch.object(main.shutil, "which", return_value="winget.exe"),
              patch("builtins.input", return_value="y"),
              patch.object(main, "install_command", return_value=0) as install,
              patch.object(main, "command", side_effect=run) as commands):
            main.prepare_frontend()
        self.assertIn("OpenJS.NodeJS.LTS", install.call_args.args[0])
        self.assertEqual(detect.call_count, 2)
        refresh.assert_called_once()
        self.assertEqual(commands.call_count, 2)

    def test_dependency_install_failure_explains_offline_first_run(self):
        with (patch.object(main, "ensure_venv"),
              patch.object(main, "dependencies_ok", return_value=False),
              patch.object(main, "command", return_value=SimpleNamespace(returncode=1))):
            with self.assertRaisesRegex(main.LaunchError, "Проверьте интернет"):
                main.prepare_dependencies()
