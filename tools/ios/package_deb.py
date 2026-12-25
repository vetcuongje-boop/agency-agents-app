#!/usr/bin/env python3
"""Package a signed Tauri iOS `.app` into a rootless Dopamine `.deb`.

    python3 tools/ios/package_deb.py \
        --app src-tauri/gen/apple/build/.../AgencyAgents.app \
        --output dist-ios/AgencyAgents.deb --version 0.3.3

Layout produced (rootless; dopamine-roothide's patcher converts
/var/jb-prefixed rootless packages to its randomized bootstrap):

    DEBIAN/control          com.zerologic.agency-agents-app, iphoneos-arm64
    DEBIAN/postinst         uicache refresh
    var/jb/Applications/<App>.app/...

No dpkg required: the .deb `ar` archive is written directly (stdlib
only), so this runs identically on macOS CI runners and Linux.
"""

import argparse
import io
import plistlib
import sys
import tarfile
import tempfile
from pathlib import Path

POSTINST = """#!/bin/sh
# Refresh SpringBoard's app registry so the new app gets its icon.
export PATH="$PATH:/var/jb/usr/bin:/usr/bin:/bin"
if command -v uicache >/dev/null 2>&1; then
    uicache --all || true
fi
exit 0
"""


def tar_gz(entries):
    """entries: list of (arcname, source_path_or_None_for_dir, mode)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arcname, src, mode in entries:
            if src is None:
                info = tarfile.TarInfo(arcname)
                info.type = tarfile.DIRTYPE
                info.mode = mode
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                tf.addfile(info)
            elif Path(src).is_symlink():
                info = tarfile.TarInfo(arcname)
                info.type = tarfile.SYMTYPE
                info.linkname = __import__("os").readlink(src)
                info.mode = 0o777
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                tf.addfile(info)
            else:
                info = tf.gettarinfo(str(src), arcname)
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                if mode is not None:
                    info.mode = mode
                with open(src, "rb") as fh:
                    tf.addfile(info, fh)
    return buf.getvalue()


def ar_member(name, data):
    header = "%-16s%-12s%-6s%-6s%-8s%-10s`\n" % (
        name,
        0,
        0,
        0,
        oct(0o100644),
        len(data),
    )
    out = header.encode("ascii") + data
    if len(data) % 2 == 1:
        out += b"\n"
    return out


def collect_app_entries(app: Path, app_name: str):
    base = f"var/jb/Applications/{app_name}.app"
    entries = [
        ("var", None, 0o755),
        ("var/jb", None, 0o755),
        ("var/jb/Applications", None, 0o755),
        (base, None, 0o755),
    ]
    for path in sorted(app.rglob("*")):
        rel = path.relative_to(app).as_posix()
        arc = f"{base}/{rel}"
        if path.is_dir() and not path.is_symlink():
            entries.append((arc, None, 0o755))
        elif path.is_symlink():
            # tarfile follows symlinks via gettarinfo/getfile; record
            # the link target instead for frameworks' Versions/Current.
            entries.append((arc, path, None))
        else:
            entries.append((arc, path, None))
    return entries


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--app", required=True, help="Path to the built .app bundle")
    ap.add_argument("--output", required=True, help="Output .deb path")
    ap.add_argument("--version", required=True, help="Debian version string")
    ap.add_argument("--package", default="com.zerologic.agency-agents-app")
    ap.add_argument("--arch", default="iphoneos-arm64")
    args = ap.parse_args()

    app = Path(args.app)
    if not app.is_dir():
        sys.exit(f".app not found: {app}")
    info_plist = app / "Info.plist"
    if not info_plist.is_file():
        sys.exit(f"Info.plist missing in {app}")
    with open(info_plist, "rb") as fh:
        info = plistlib.load(fh)
    display = info.get("CFBundleDisplayName") or info.get("CFBundleName") or app.stem
    app_bundle = app.name  # e.g. "Agency Agents.app"

    # App bundle itself (top dir entry) — collect_app_entries adds it.
    data_entries = collect_app_entries(app, app_bundle[: -len(".app")])

    control = f"""Package: {args.package}
Name: {display}
Version: {args.version}
Architecture: {args.arch}
Maintainer: Agency Agents
Depends: firmware (>= 15.0), uikittools
Section: Utilities
Description: Agency Agents — AI agent catalog + on-device agent (Dopamine build)
 Browse/install agent personas; the Agent view runs a tool-calling
 agent whose file/shell tools execute on this device.
"""

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "control").write_text(control)
        postinst = tmp / "postinst"
        postinst.write_text(POSTINST)
        deb = (
            b"!<arch>\n"
            + ar_member("debian-binary", b"2.0\n")
            + ar_member(
                "control.tar.gz",
                tar_gz([("./control", tmp / "control", 0o644), ("./postinst", postinst, 0o755)]),
            )
            + ar_member("data.tar.gz", tar_gz(data_entries))
        )

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(deb)
    print(f"wrote {out} ({len(deb)} bytes) — {app_bundle} {args.version} {args.arch}")


if __name__ == "__main__":
    main()
