#!/usr/bin/env python3
"""Package the no-build Python edition into an installable `.deb`.

No compilation happens here: the deb contains the Python server
source, the static web UI, the bundled corpus, a CLI entry point and
a launchd daemon that starts the server at boot (127.0.0.1:4787).
Requires Procursus `python3` on the device (declared as a Depends so
Sileo pulls it automatically).

Two install layouts, selected by architecture:

- ``iphoneos-arm64e`` — **roothide-native** (Dopamine-roothide /
  RootHide). Files sit at rootful-style paths (`usr/...`,
  `Library/...`, `Applications/...`) with NO `/var/jb` prefix; the
  roothide package manager redirects them into the randomized
  jbroot at install time. Architecture `iphoneos-arm64e` is how
  roothide Sileo recognizes native packages — an `iphoneos-arm64`
  package with `/var/jb`-prefixed files gets rejected with the
  "Not Updated … convert via roothide Patcher" dialog.
- ``iphoneos-arm64`` — classic rootless (Dopamine rootless,
  palera1n rootless). Everything under `/var/jb`, as before.

At install time the postinst resolves the real jbroot prefix on the
device (libroothide `jbroot` CLI → `/var/jb` symlink target →
`/var/jb`), rewrites the daemon plist from its `@JBROOT@` template,
creates a Home-Screen WebClip app pointing at the local UI, and
resprings so the icon appears immediately. The daemon wrapper also
resolves the server and python3 relative to its own location, so
runtime paths never depend on a single hardcoded prefix.

    python3 tools/ios/package_python_deb.py \
        --output dist-ios/AgencyAgents-python_0.3.5_iphoneos-arm64e.deb \
        --version 0.3.5 --arch iphoneos-arm64e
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
WEBCLIP_ID = "A6E17C47-5C10-4A6E-9C15-0A6E3C350478"
WEBCLIP_DIR = f"/var/mobile/Library/WebClips/{WEBCLIP_ID}.webclip"


def prefix_for_arch(arch):
    """Install-tree prefix inside the deb for a package architecture."""
    if arch == "iphoneos-arm64e":
        return ""  # roothide: rootful-style layout, redirected at install
    return "var/jb/"  # rootless


POSTINST = """#!/bin/sh
export PATH="/var/jb/usr/bin:/var/jb/usr/local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
LOG=/tmp/agency-agents.install.log

# Resolve the real jailbreak root on this device, newest evidence first:
# libroothide CLI, then the /var/jb symlink target, then /var/jb itself.
resolve_jbroot() {
    if command -v jbroot >/dev/null 2>&1; then
        J=$(jbroot /usr/share/agency-agents/server.py 2>/dev/null | sed 's|/usr/share/agency-agents/server.py$||')
        if [ -n "$J" ] && [ -f "$J/usr/share/agency-agents/server.py" ]; then
            printf '%s' "$J"; return 0
        fi
    fi
    T=$(readlink /var/jb 2>/dev/null || true)
    case "$T" in
        /*) if [ -f "$T/usr/share/agency-agents/server.py" ]; then printf '%s' "$T"; return 0; fi ;;
    esac
    if [ -f /var/jb/usr/share/agency-agents/server.py ]; then printf '%s' "/var/jb"; return 0; fi
    if [ -f /usr/share/agency-agents/server.py ]; then printf '%s' ""; return 0; fi
    printf '%s' "/var/jb"
}

JBROOT=$(resolve_jbroot)
SHARE="$JBROOT/usr/share/agency-agents"
{ echo "[agency-agents] postinst jbroot=$JBROOT share=$SHARE"; } >> "$LOG" 2>/dev/null || true
chmod +x "$SHARE/server.py" "$SHARE/agency-agents-daemon" 2>/dev/null || true

# Point the launchd plist at the resolved prefix (template ships with
# @JBROOT@ placeholders; never leave one behind for launchd to choke on).
PLIST="$JBROOT/Library/LaunchDaemons/com.zerologic.agency-agents.plist"
if [ -f "$PLIST" ]; then
    sed "s|@JBROOT@|$JBROOT|g" "$PLIST" > "$PLIST.tmp" 2>/dev/null && mv "$PLIST.tmp" "$PLIST"
    chmod 644 "$PLIST" 2>/dev/null || true
    if grep -q '@JBROOT@' "$PLIST" 2>/dev/null; then
        sed "s|@JBROOT@|/var/jb|g" "$PLIST" > "$PLIST.tmp" 2>/dev/null && mv "$PLIST.tmp" "$PLIST"
        echo "[agency-agents] WARNING: jbroot unresolved on plist; forced /var/jb" >> "$LOG" 2>/dev/null || true
    fi
    launchctl bootstrap system "$PLIST" 2>/dev/null || launchctl load -w "$PLIST" 2>/dev/null || true
fi

# Home-Screen app: a WebClip that opens the local UI full-screen.
CLIP=/var/mobile/Library/WebClips/A6E17C47-5C10-4A6E-9C15-0A6E3C350478.webclip
if [ -d "$SHARE/webclip" ] && mkdir -p "$CLIP" 2>/dev/null; then
    cp "$SHARE/webclip/Info.plist" "$CLIP/Info.plist" 2>/dev/null || true
    cp "$SHARE/webclip/icon.png" "$CLIP/icon.png" 2>/dev/null || true
    chmod 755 "$CLIP" 2>/dev/null || true
    chmod 644 "$CLIP/Info.plist" "$CLIP/icon.png" 2>/dev/null || true
    chown -R mobile:mobile "$CLIP" 2>/dev/null || chown -R mobile "$CLIP" 2>/dev/null || true
    echo "[agency-agents] webclip installed at $CLIP" >> "$LOG" 2>/dev/null || true
fi

if command -v uicache >/dev/null 2>&1; then
    uicache --all >/dev/null 2>&1 || true
fi
# Respring just after dpkg finishes so the new icon shows up right away.
if command -v killall >/dev/null 2>&1; then
    (sleep 2; killall -9 SpringBoard >/dev/null 2>&1) >/dev/null 2>&1 &
fi
exit 0
"""

PRERM = """#!/bin/sh
export PATH="/var/jb/usr/bin:/var/jb/usr/local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
LABEL=com.zerologic.agency-agents
PLIST_NAME=com.zerologic.agency-agents.plist
launchctl bootout system/$LABEL 2>/dev/null || true
CANDIDATES="/var/jb/Library/LaunchDaemons/$PLIST_NAME /Library/LaunchDaemons/$PLIST_NAME"
if command -v jbroot >/dev/null 2>&1; then
    R=$(jbroot /Library/LaunchDaemons/$PLIST_NAME 2>/dev/null || true)
    [ -n "$R" ] && CANDIDATES="$R $CANDIDATES"
fi
for PLIST in $CANDIDATES; do
    if [ -f "$PLIST" ]; then
        launchctl bootout system "$PLIST" 2>/dev/null || true
        launchctl unload -w "$PLIST" 2>/dev/null || true
    fi
done
rm -rf "/var/mobile/Library/WebClips/A6E17C47-5C10-4A6E-9C15-0A6E3C350478.webclip" 2>/dev/null || true
exit 0
"""


WRAPPER = """#!/bin/sh
# Resolve the server + python3 relative to this script first (works for
# rootless /var/jb, roothide's randomized jbroot, and rootful layouts),
# then fall back to libroothide / PATH lookups.
echo "[agency-agents-daemon] starting" >&2
DIR=$(cd "$(dirname "$0")" 2>/dev/null && pwd || echo "")
ROOT=""
if [ -n "$DIR" ] && [ -f "$DIR/server.py" ]; then
    ROOT=$(cd "$DIR/../../.." 2>/dev/null && pwd || echo "")
fi
JBROOT_CAND=""
if command -v jbroot >/dev/null 2>&1; then
    JBROOT_CAND=$(jbroot /usr/bin/python3 2>/dev/null | sed 's|/usr/bin/python3$||')
fi
TARGET=$(readlink /var/jb 2>/dev/null || true)
case "$TARGET" in
    /*) [ -z "$JBROOT_CAND" ] && JBROOT_CAND="$TARGET" ;;
esac

PYBIN=""
for PY in \\
    "$ROOT/usr/bin/python3" \\
    "$JBROOT_CAND/usr/bin/python3" \\
    "/var/jb/usr/bin/python3" \\
    "/usr/bin/python3" \\
    "python3"
do
    case "$PY" in
        */*) if [ -x "$PY" ]; then PYBIN="$PY"; break; fi ;;
        *) if command -v "$PY" >/dev/null 2>&1; then PYBIN=$(command -v "$PY"); break; fi ;;
    esac
done

SERVER=""
if [ -n "$DIR" ] && [ -f "$DIR/server.py" ]; then
    SERVER="$DIR/server.py"
elif [ -n "$JBROOT_CAND" ] && [ -f "$JBROOT_CAND/usr/share/agency-agents/server.py" ]; then
    SERVER="$JBROOT_CAND/usr/share/agency-agents/server.py"
elif [ -f /var/jb/usr/share/agency-agents/server.py ]; then
    SERVER="/var/jb/usr/share/agency-agents/server.py"
fi

if [ -z "$PYBIN" ]; then
    echo "[agency-agents-daemon] ERROR: python3 not found (PATH=$PATH)" >&2
    exit 127
fi
if [ -z "$SERVER" ]; then
    echo "[agency-agents-daemon] ERROR: server.py not found (DIR=$DIR ROOT=$ROOT JBROOT=$JBROOT_CAND)" >&2
    exit 127
fi
echo "[agency-agents-daemon] python3: $PYBIN server: $SERVER" >&2
exec "$PYBIN" "$SERVER"
"""


def daemon_plist():
    """LaunchDaemon plist template; @JBROOT@ is resolved by postinst."""
    return {
        "Label": DAEMON_LABEL,
        "ProgramArguments": [
            "/bin/sh",
            "@JBROOT@/usr/share/agency-agents/agency-agents-daemon",
        ],
        "WorkingDirectory": "@JBROOT@/usr/share/agency-agents",
        "UserName": "mobile",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": "/tmp/agency-agents.log",
        "StandardErrorPath": "/tmp/agency-agents.err.log",
        "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
    }


def webclip_plist():
    """Home-Screen WebClip bundle Info.plist (icon.png sits beside it)."""
    return {
        "Title": "Agency Agents",
        "Label": "Agency Agents",
        "URL": "http://127.0.0.1:4787/",
        "FullScreen": True,
        "IsRemovable": True,
        "Precomposed": True,
        "IconIsPrecomposed": True,
        "IconIsScreenShotBased": False,
        "ClassicMode": False,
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
    ap.add_argument("--icon", default=str(REPO / "landing/apple-touch-icon.png"),
                    help="180x180 PNG used for the Home-Screen WebClip icon")
    ap.add_argument("--package", default="com.zerologic.agency-agents-python")
    ap.add_argument("--arch", default="iphoneos-arm64e",
                    choices=("iphoneos-arm64e", "iphoneos-arm64"),
                    help="iphoneos-arm64e = roothide-native layout; "
                         "iphoneos-arm64 = rootless (/var/jb) layout")
    args = ap.parse_args()

    for required, what in ((args.server, "server.py"), (args.web, "web/index.html"), (args.corpus, "corpus")):
        if not Path(required).exists():
            sys.exit(f"{what} not found: {required}")

    prefix = prefix_for_arch(args.arch)
    scheme = "roothide-native" if args.arch == "iphoneos-arm64e" else "rootless"

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        stage = tmp / "stage"
        share = stage / prefix / "usr/share/agency-agents"
        (share / "web").mkdir(parents=True)
        shutil.copy2(args.server, share / "server.py")
        (share / "server.py").chmod(0o755)
        wrapper_file = share / "agency-agents-daemon"
        wrapper_file.write_text(WRAPPER)
        wrapper_file.chmod(0o755)
        shutil.copy2(args.web, share / "web" / "index.html")
        shutil.copytree(args.corpus, share / "corpus")

        # WebClip template bundle; postinst copies it to the real
        # /var/mobile/Library/WebClips location on the device.
        icon = Path(args.icon)
        if icon.is_file():
            clip = share / "webclip"
            clip.mkdir(parents=True)
            with open(clip / "Info.plist", "wb") as fh:
                plistlib.dump(webclip_plist(), fh)
            shutil.copy2(icon, clip / "icon.png")

        bin_dir = stage / prefix / "usr/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "agency-agents").symlink_to("../share/agency-agents/server.py")

        daemons = stage / prefix / "Library/LaunchDaemons"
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
Description: Agency Agents no-build edition ({scheme}) — catalog + on-device agent
 Pure-Python server (launchd, 127.0.0.1:4787) with the bundled agent
 catalog and a web UI. Installing also adds an "Agency Agents" icon
 to the Home Screen (WebClip) and resprings so it appears at once.
 Tap the icon, or open http://127.0.0.1:4787/ in Safari.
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
    print(f"wrote {out} ({len(deb)} bytes) — python edition {args.version} {args.arch} ({scheme})")


if __name__ == "__main__":
    main()
