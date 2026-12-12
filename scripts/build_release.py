"""Build the HACS release asset without changing the source manifest."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "remeha_home_hitmarten"


def build_release(tag: str, output_dir: Path) -> None:
    """Place the component files at the archive root for extraction by HACS."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = tag
    output_dir.mkdir(parents=True, exist_ok=True)
    with ZipFile(output_dir / "remeha_home.zip", "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for path in sorted(COMPONENT.rglob("*")):
            relative = path.relative_to(COMPONENT)
            if relative == Path("manifest.json") or path.suffix not in {".py", ".json"}:
                continue
            if path.is_file():
                archive.write(path, relative)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    build_release(args.tag, args.output_dir)
