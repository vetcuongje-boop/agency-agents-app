#!/usr/bin/env python3
"""Package the no-build Python edition into a rootless Dopamine .deb.

No compilation happens here: the deb contains the Python server
source, the static web UI, the bundled corpus, a CLI entry point and
a launchd daemon that starts the server at boot (127.0.0.1:4787).
Requires Procursus `python3` on the device (declared as a Depends so
Sileo pulls it automatically).

    python3 tools/ios/package_python_deb.py \
        --output dist-ios/AgencyAgents-python_0.3.3_iphoneos-arm64.deb \
        --version 0.3.3
"""

import argparse
import plistlib
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import package_deb as pd  # noqa: E402  (tar_gz / ar_member helpers)

REPO = Path(__file__).resolve().parents[2]
DAEMON_LABEL = "com.zerologic.agency-agents"
SHARE = Path("var/jb/usr/share/agency-agents")

POSTINST = """#!/bin/sh
export PATH="$PATH:/var/jb/usr/bin:/usr/bin:/bin"
chmod +x /var/jb/usr/share/agency-agents/server.py 2>/dev/null || true
PLIST=/var/jb/Library/LaunchDaemons/com.zerologic.agency-agents.plist
if [ -f "$PLIST" ]; then
    launchctl bootstrap system "$PLIST" 2>/dev/null || launchctl load -w "$PLIST" 2>/dev/null || true
fi
exit 0
"""

PRERM = """#!/bin/sh
PLIST=/var/jb/Library/LaunchDaemons/com.zerologic.agency-agents.plist
launchctl bootout system/com.zerologic.agency-agents 2>/dev/null || true
launchctl unload -w "$PLIST" 2>/dev/null || true
exit 0
"""



WRAPPER = """#!/bin/sh
# Resolve python3 across rootless/roothide bootstrap prefixes, then
# exec the server. (The .deb patcher rewrites /var/jb in binaries,
# but a plist ProgramArguments string is plain text — so resolution
# happens here at runtime instead.)
export PATH="/var/jb/usr/bin:/var/jb/usr/local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
echo "[agency-agents-daemon] starting" >&2
JBROOT="/var/jb"
TARGET=$(readlink /var/jb 2>/dev/null || true)
case "$TARGET" in /*) JBROOT="$TARGET" ;; esac
PYBIN=""
for PY in "$JBROOT/usr/bin/python3" "/var/jb/usr/bin/python3" "/usr/bin/python3" "python3"; do
    if command -v "$PY" >/dev/null 2>&1; then PYBIN=$(command -v "$PY"); break; fi
    if [ -x "$PY" ]; then PYBIN="$PY"; break; fi
done
if [ -z "$PYBIN" ]; then
    echo "[agency-agents-daemon] ERROR: python3 not found (PATH=$PATH)" >&2
    exit 127
fi
echo "[agency-agents-daemon] python3: $PYBIN" >&2
exec "$PYBIN" /var/jb/usr/share/agency-agents/server.py
"""

def daemon_plist():
    return {
        "Label": DAEMON_LABEL,
        "ProgramArguments": [
            "/bin/sh",
            "/var/jb/usr/share/agency-agents/agency-agents-daemon",
        ],
        "WorkingDirectory": "/var/jb/usr/share/agency-agents",
        "UserName": "mobile",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": "/tmp/agency-agents.log",
        "StandardErrorPath": "/tmp/agency-agents.err.log",
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    }


def collect(stage: Path):
    entries = []
    for path in sorted(stage.rglob("*"), key=lambda p: p.relative_to(stage).as_posix()):
        rel = path.relative_to(stage).as_posix()
        if path.is_dir() and not path.is_symlink():
            entries.append((rel, None, 0o755))
        else:
            entries.append((rel, path, None))
    return entries


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--server", default=str(REPO / "tools/ios/python-agent/agency_agents_server.py"))
    ap.add_argument("--web", default=str(REPO / "tools/ios/python-agent/web/index.html"))
    ap.add_argument("--corpus", default=str(REPO / "src-tauri/resources/corpus-baseline"))
    ap.add_argument("--package", default="com.zerologic.agency-agents-python")
    ap.add_argument("--arch", default="iphoneos-arm64")
    args = ap.parse_args()

    for required, what in ((args.server, "server.py"), (args.web, "web/index.html"), (args.corpus, "corpus")):
        if not Path(required).exists():
            sys.exit(f"{what} not found: {required}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        stage = tmp / "stage"
        share = stage / SHARE
        (share / "web").mkdir(parents=True)
        shutil.copy2(args.server, share / "server.py")
        (share / "server.py").chmod(0o755)
        wrapper_file = share / "agency-agents-daemon"
        wrapper_file.write_text(WRAPPER)
        wrapper_file.chmod(0o755)
        shutil.copy2(args.web, share / "web" / "index.html")
        shutil.copytree(args.corpus, share / "corpus")

        bin_dir = stage / "var/jb/usr/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "agency-agents").symlink_to("../share/agency-agents/server.py")

        daemons = stage / "var/jb/Library/LaunchDaemons"
        daemons.mkdir(parents=True)
        with open(daemons / f"{DAEMON_LABEL}.plist", "wb") as fh:
            plistlib.dump(daemon_plist(), fh)

        control_dir = tmp / "control"
        control_dir.mkdir()
        control = f"""Package: {args.package}
Name: Agency Agents (Python)
Version: {args.version}
Architecture: {args.arch}
Maintainer: Agency Agents
Depends: firmware (>= 15.0), python3
Section: Utilities
Description: Agency Agents no-build edition — catalog + on-device agent
 Pure-Python server (launchd, 127.0.0.1:4787) with the bundled agent
 catalog and a web UI. Open http://127.0.0.1:4787/ in Safari after
 installing; use "Add to Home Screen" for an app-like icon.
"""
        (control_dir / "control").write_text(control)
        (control_dir / "postinst").write_text(POSTINST)
        (control_dir / "postinst").chmod(0o755)
        (control_dir / "prerm").write_text(PRERM)
        (control_dir / "prerm").chmod(0o755)

        deb = (
            b"!<arch>\n"
            + pd.ar_member("debian-binary", b"2.0\n")
            + pd.ar_member("control.tar.gz", pd.tar_gz([
                ("./control", control_dir / "control", 0o644),
                ("./postinst", control_dir / "postinst", 0o755),
                ("./prerm", control_dir / "prerm", 0o755),
            ]))
            + pd.ar_member("data.tar.gz", pd.tar_gz(collect(stage)))
        )

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(deb)
    print(f"wrote {out} ({len(deb)} bytes) — python edition {args.version} {args.arch}")


if __name__ == "__main__":
    main()
