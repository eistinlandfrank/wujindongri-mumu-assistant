"""Build and verify the optional Release delta for a previous stable version."""
import argparse
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wjdr_portable_delta import apply_delta, create_delta, file_sha256
from wjdr_stable_update import MAX_DELTA_BYTES, VERSION_PATTERN, delta_filename


def version(path: Path) -> str:
    match = re.fullmatch(fr"WJDRMuMuAssistant_v({VERSION_PATTERN})_Portable\.exe", path.name)
    if not match:
        raise ValueError(f"Expected a versioned WJDR portable EXE: {path}")
    return match[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("portable", type=Path)
    args = parser.parse_args()
    previous, current = version(args.base), version(args.portable)
    if tuple(map(int, previous.split("."))) >= tuple(map(int, current.split("."))):
        parser.error("The target portable must be newer than the base")
    output = args.portable.with_name(delta_filename(previous, current))
    with TemporaryDirectory(dir=output.parent, prefix=".wjdr-delta-") as folder:
        path = Path(folder) / output.name
        create_delta(args.base, args.portable, path)
        size = args.portable.stat().st_size
        if path.stat().st_size >= min(size, MAX_DELTA_BYTES):
            raise SystemExit("No useful delta for this pair. Publish the complete portable.")
        apply_delta(args.base, path, path.with_suffix(".exe"), size, file_sha256(args.portable))
        path.rename(output)
    print(f"Verified {output} ({output.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
