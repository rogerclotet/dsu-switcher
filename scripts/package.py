"""Build the local Decky-installable archive from the compiled frontend."""

import argparse
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FOLDER = "dsu-switcher"


def entries():
    for path in ("main.py", "plugin.json", "package.json", "README.md", "LICENSE", "dist/index.js"):
        yield ROOT / path, path
    for module in sorted((ROOT / "py_modules" / "dsu_switcher").glob("*.py")):
        yield module, module.relative_to(ROOT).as_posix()

    # Decky UI is provided by the Loader. The Rollup bundle includes @decky/api.
    # Include the library source and plugin build inputs so the bundle can be rebuilt.
    for path in ("plugin.json", "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml",
                 "tsconfig.json", "rollup.config.js", "eslint.config.js"):
        yield ROOT / path, f"source/{path}"
    for source in sorted((ROOT / "src").glob("*.ts*")):
        yield source, f"source/src/{source.name}"
    api = ROOT / "node_modules" / "@decky" / "api"
    for path in ("LICENSE", "README.md", "package.json"):
        yield api / path, f"source/decky-api/{path}"
    for source in sorted((api / "src").rglob("*")):
        if source.is_file():
            yield source, f"source/decky-api/{source.relative_to(api).as_posix()}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "out")
    parser.add_argument("--version", help="Package version for a release build")
    args = parser.parse_args()
    manifest_path = ROOT / "package.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = args.version or manifest["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        parser.error("Expected a version in MAJOR.MINOR.PATCH form.")
    if not (ROOT / "dist" / "index.js").is_file():
        parser.error("Build dist/index.js with pnpm build first.")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    target = args.output_dir / f"{FOLDER}-v{version}.zip"
    manifest["version"] = version
    versioned_manifest = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    files = [
        (name, versioned_manifest if path == manifest_path else path.read_bytes())
        for path, name in entries()
    ]
    with ZipFile(target, "w") as archive:
        for name, contents in files:
            entry = ZipInfo(f"{FOLDER}/{name}")
            entry.compress_type = ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, contents, compresslevel=9)
    print(target.resolve())


if __name__ == "__main__":
    main()
