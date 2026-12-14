"""Build the HACS release asset without changing the source manifest."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "remeha_home_hitmarten"


def verify_release(archive_path: Path, tag: str) -> None:
    """Reject an unreadable or incorrectly tagged HACS asset before upload."""
    hacs = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    if not hacs["zip_release"] or archive_path.name != hacs["filename"]:
        raise ValueError("Release ZIP does not match hacs.json")
    with ZipFile(archive_path) as archive:
        if archive.testzip() is not None:
            raise ValueError("Corrupt release ZIP")
        archive.getinfo("__init__.py")
        manifest = json.loads(archive.read("manifest.json"))
    if manifest["domain"] != COMPONENT.name:
        raise ValueError("Manifest domain does not match the integration directory")
    if manifest["version"] != tag:
        raise ValueError("Manifest version does not match the release tag")


def build_release(tag: str, output_dir: Path) -> None:
    """Place the component files at the archive root for extraction by HACS."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = tag
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir.resolve() / "remeha_home.zip"
    with ZipFile(archive_path, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for path in sorted(COMPONENT.rglob("*")):
            relative = path.relative_to(COMPONENT)
            if relative == Path("manifest.json") or path == archive_path:
                continue
            if "__pycache__" in relative.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.is_file() and not path.is_symlink():
                archive.write(path, relative)
    verify_release(archive_path, tag)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    build_release(args.tag, args.output_dir)
