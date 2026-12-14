"""Verify the release workflow's ZIP in a temporary HACS installation."""

import json
from pathlib import Path
from shutil import copytree
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from scripts import build_release

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTest(TestCase):
    """Check the archive layout against the integration and HACS manifests."""

    def test_release_rejects_wrong_tag(self) -> None:
        """A valid ZIP built for another tag must fail the upload check."""
        with TemporaryDirectory() as temp:
            dist = Path(temp)
            build_release.build_release("v0.1.9", dist)
            with self.assertRaisesRegex(ValueError, "release tag"):
                build_release.verify_release(dist / "remeha_home.zip", "v0.1.10")

    def test_nested_assets_and_generated_files(self) -> None:
        """Ship non-Python assets while keeping generated files out of the ZIP."""
        with TemporaryDirectory() as temp:
            dist = Path(temp) / "dist"
            source = build_release.COMPONENT
            component = copytree(source, Path(temp) / source.name)
            assets = component / "assets"
            assets.mkdir(exist_ok=True)
            (assets / "example.txt").write_text("example", encoding="utf-8")
            (assets / "example.pyc").touch()
            (assets / "__pycache__").mkdir()
            (assets / "__pycache__" / "generated.txt").touch()
            with patch.object(build_release, "COMPONENT", component):
                build_release.build_release("v0.1.10", dist)
            with ZipFile(dist / "remeha_home.zip") as archive:
                self.assertEqual(archive.read("assets/example.txt"), b"example")
                self.assertNotIn("assets/example.pyc", archive.namelist())
                self.assertNotIn("assets/__pycache__/generated.txt", archive.namelist())

    def test_hacs_install(self) -> None:
        """Install the tagged archive directly under the Home Assistant domain."""
        hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
        self.assertTrue(hacs["zip_release"])
        self.assertEqual(hacs["filename"], "remeha_home.zip")
        domain = "remeha_home_hitmarten"
        tag = "v0.1.10-rc.1"
        with TemporaryDirectory() as temp:
            dist = Path(temp) / "dist"
            subprocess.run(
                [sys.executable, ROOT / "scripts/build_release.py", tag, dist], check=True
            )
            component = Path(temp) / "custom_components" / domain
            with ZipFile(dist / hacs["filename"]) as archive:
                self.assertFalse(any("__pycache__" in name for name in archive.namelist()))
                archive.extractall(component)

            manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], tag)
            self.assertEqual(manifest["domain"], domain)
            self.assertTrue((component / "__init__.py").is_file())
            source = ROOT / "custom_components" / domain
            for path in [*source.glob("*.py"), *source.glob("translations/*.json")]:
                installed = component / path.relative_to(source)
                self.assertEqual(installed.read_bytes(), path.read_bytes())
