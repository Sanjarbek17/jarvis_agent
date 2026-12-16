"""Publish a Jarvis App APK so phones update themselves (ticket 50b087e6), like the Taxi App's driver updates.

    /Users/sanjarbek/dev/side_project/projects/jarvis/.venv/bin/python \\
        /Users/sanjarbek/dev/side_project/projects/jarvis/scripts/publish_app.py <app-release.apk> ["what's new"]

Reads versionCode / versionName from the APK itself (aapt), copies it to var/state/app_release/ as
jarvis-app-<name>+<code>.apk and writes latest.json (atomically, the APK first) with its size and sha256.
The app checks GET /api/app/latest on open and every 15 minutes and offers the update. A versionCode not above
the published one is refused: phones only take newer ones anyway. The 3 newest APKs are kept.

Run where Jarvis doesn't (the Mac while a server runs Jarvis, ticket 757ea014), it hands the APK to the node that
does (core/relay.py, POST /relay/app_release), which publishes it there: the phones ask that node for updates, and
a release written into the Mac's own copy never reached them (ticket 14b8850d). The APK is still built and signed on
the Mac, which keeps the signing key.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from core import relay  # noqa: E402
from core.paths import VAR  # noqa: E402  (tests: a temporary folder, never the real one)

RELEASES = VAR / "state" / "app_release"
SDKS = [Path(os.environ[k]) for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT") if os.environ.get(k)] + [
    Path.home() / "Library" / "Android" / "sdk", Path.home() / "Android" / "Sdk"]      # the Mac's, a Linux server's
KEEP = 3


def apk_version(apk: Path) -> tuple[int, str, str]:
    """(versionCode, versionName, package) from the APK's manifest. A node without the Android SDK (the server) gets
    them from the Mac that built the APK, in JARVIS_APK_VERSION="code|name|package"."""
    if given := os.environ.get("JARVIS_APK_VERSION"):
        code, name, package = given.split("|")
        return int(code), name, package
    tools = next((found for sdk in SDKS if (found := sorted((sdk / "build-tools").glob("*/aapt")))), [])
    if not tools:
        sys.exit("aapt not found in the Android SDK build-tools")
    out = subprocess.run([str(tools[-1]), "dump", "badging", str(apk)], capture_output=True, text=True, check=True).stdout
    found = re.search(r"package: name='([^']+)' versionCode='(\d+)' versionName='([^']+)'", out)
    if not found:
        sys.exit("Couldn't read the APK's version")
    return int(found[2]), found[3], found[1]


def publish(apk: Path, notes: str = "") -> dict:
    code, name, package = apk_version(apk)
    if package != "com.sanjar.jarvis":
        sys.exit(f"That's not the Jarvis app ({package})")
    if not re.fullmatch(r"[0-9][0-9A-Za-z.]*", name):
        sys.exit(f"Odd versionName {name!r}")
    RELEASES.mkdir(parents=True, exist_ok=True)
    manifest = RELEASES / "latest.json"
    if manifest.exists():
        old = json.loads(manifest.read_text()).get("version_code", 0)
        if code <= old:
            sys.exit(f"versionCode {code} isn't above the published {old}: bump versionCode in app/build.gradle.kts")
    file = f"jarvis-app-{name}+{code}.apk"
    shutil.copyfile(apk, RELEASES / (file + ".tmp"))
    os.replace(RELEASES / (file + ".tmp"), RELEASES / file)
    data = (RELEASES / file).read_bytes()
    release = {"version_code": code, "version_name": name, "file": file, "sha256": hashlib.sha256(data).hexdigest(),
               "size_bytes": len(data), "notes": notes.strip()[:500]}
    tmp = manifest.with_suffix(".tmp")
    tmp.write_text(json.dumps(release, indent=1))
    os.replace(tmp, manifest)
    for old_apk in sorted(RELEASES.glob("jarvis-app-*.apk"), key=lambda p: p.stat().st_mtime)[:-KEEP]:
        old_apk.unlink(missing_ok=True)
    return release


def publish_there(url: str, apk: Path, notes: str) -> int:
    """The APK to the node agent of the node running Jarvis, which runs this script there."""
    code, name, package = apk_version(apk)            # read here: the node may have no aapt
    res = relay.post(url, "/relay/app_release", {"name": apk.name, "notes": notes, "version": f"{code}|{name}|{package}",
                                                 "b64": base64.b64encode(apk.read_bytes()).decode()}, timeout=120)
    if "rc" not in res:
        print(f"publish_app.py: {res.get('error') or 'no answer'}", file=sys.stderr)
        return 1
    sys.stdout.write(res.get("out") or "")
    sys.stderr.write(res.get("err") or "")
    return int(res["rc"])


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    apk, notes = Path(sys.argv[1]).expanduser(), " ".join(sys.argv[2:])
    if not apk.is_file():
        sys.exit(f"No such APK: {apk}")
    if url := relay.target():
        sys.exit(publish_there(url, apk, notes))
    r = publish(apk, notes)
    print(f"Published Jarvis App {r['version_name']} ({r['version_code']}), {r['size_bytes'] // 1024} KB: "
          "phones offer the update on their next check.")
