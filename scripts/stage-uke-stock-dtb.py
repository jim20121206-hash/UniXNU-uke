#!/usr/bin/env python3
"""Stage the stock vendor_boot device tree inside the resolved build tree.

The stock DTB is a local build input kept under the device repository's
build/uke/uke.dtb. The build tree has its own empty build/ directory, so copy
the stock DTB to build/uke/uke.dtb before bootimg packs the boot image.
"""
import os
import shutil
from pathlib import Path


def main() -> None:
    env_dtb = os.environ.get("UNIXNU_DTB", "").strip()
    source = Path(env_dtb).expanduser() if env_dtb else None
    device = os.environ.get("UNIXNU_DEVICE", "").strip()
    if (source is None or not source.is_file()) and device:
        source = Path(device) / "build/uke/uke.dtb"
    if source is None or not source.is_file():
        raise SystemExit(
            "stock device tree not found; set UNIXNU_DTB or place build/uke/uke.dtb in the device repository"
        )

    destination = Path("build/uke/uke.dtb")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() != destination.resolve():
        shutil.copyfile(source, destination)
    if destination.read_bytes()[:4] != b"\xd0\x0d\xfe\xed":
        raise SystemExit(f"{destination} is not a valid flattened device tree")
    print(
        f"staged stock device tree {source} -> {destination} "
        f"({destination.stat().st_size} bytes)"
    )


if __name__ == "__main__":
    main()
