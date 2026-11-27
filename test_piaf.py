#!/usr/bin/env python3
"""Offline tests for piaf.py. No network: http_* is stubbed out."""

import io
import json
import os
import stat
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pathlib

import piaf

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  -- ' + detail if detail and not cond else ''}")


M = piaf.Manifest.load(Path(__file__).parent / "manifest.json")


# ---------- version keys ----------
check("version sort 4.2.9 > 4.2.10 is false",
      piaf.version_key("4.2.10") > piaf.version_key("4.2.9"))
check("version sort picks 4.5 over 4.10 correctly",
      max(["4.5", "4.10", "3.6"], key=piaf.version_key) == "4.10")
check("v-prefix ignored", piaf.version_key("v1.4.10.0") == piaf.version_key("1.4.10.0"))

t = piaf.version_tokens("4.2.9")
check("derived tokens", t["major_minor"] == "4.2" and t["patch"] == "9" and t["version_nodots"] == "429",
      json.dumps(t))


# ---------- pinned url_template resolution ----------
r = piaf.resolve(M.apps["blender"], piaf.Request("blender", "4.2.9"), "windows", "x64")
check("blender windows url",
      r.url == "https://download.blender.org/release/Blender4.2/blender-4.2.9-windows-x64.zip",
      r.url)
check("blender windows kind is zip", r.kind == "zip", r.kind)

r = piaf.resolve(M.apps["blender"], piaf.Request("blender", "4.2.9"), "linux", "x64")
check("blender linux url tar.xz",
      r.url.endswith("blender-4.2.9-linux-x64.tar.xz"), r.url)
check("blender linux kind is tar", r.kind == "tar", r.kind)

# nested placeholder: platform block references {version}
r = piaf.resolve(M.apps["krita"], piaf.Request("krita", "5.2.9"), "windows", "x64")
check("krita nested {file} token",
      r.url == "https://download.kde.org/stable/krita/5.2.9/krita-5.2.9.zip", r.url)
r = piaf.resolve(M.apps["krita"], piaf.Request("krita", "5.2.9"), "linux", "x64")
check("krita appimage treated as single_file", r.kind == "single_file", r.kind)

# missing platform is a clear error, not a traceback
try:
    piaf.resolve(M.apps["synfig"], piaf.Request("synfig", "1.5.1"), "windows", "x64")
    check("missing platform raises", False)
except piaf.PiafError as e:
    check("missing platform raises PiafError", "no entry for platform" in str(e), str(e))

# shorthand string form
mini = piaf.Manifest({"apps": {"myapp": "https://example.com/{version}/myapp-{version}.zip"}},
                     Path("x"))
r = piaf.resolve(mini.apps["myapp"], piaf.Request("myapp", "2.1"), "linux", "x64")
check("string shorthand manifest entry",
      r.url == "https://example.com/2.1/myapp-2.1.zip", r.url)


# ---------- github resolution, with the API stubbed ----------
FAKE_RELEASE = {
    "tag_name": "1.5.6.0",
    "assets": [
        {"name": "gaffer-1.5.6.0-linux-gcc11.tar.gz", "size": 1,
         "browser_download_url": "https://example.com/gaffer-1.5.6.0-linux-gcc11.tar.gz"},
        {"name": "gaffer-1.5.6.0-windows.zip", "size": 2,
         "browser_download_url": "https://example.com/gaffer-1.5.6.0-windows.zip"},
        {"name": "gaffer-1.5.6.0-linux-debug.tar.gz", "size": 3,
         "browser_download_url": "https://example.com/debug.tar.gz"},
    ],
}
calls = []


def stub_api(payload):
    """Serve both /releases/latest and the /releases list from one payload."""
    def _get(url):
        calls.append(url)
        if url.rstrip("/").endswith("/releases"):
            return payload if isinstance(payload, list) else [payload]
        return payload[0] if isinstance(payload, list) else payload
    piaf.http_json = _get


stub_api(FAKE_RELEASE)

r = piaf.resolve(M.apps["gaffer"], piaf.Request("gaffer", "latest"), "windows", "x64")
check("gaffer latest queries the releases list (scan_releases is set)",
      calls[-1].endswith("/releases"), calls[-1])

# an app with scan_releases unset should use the cheaper /releases/latest endpoint
one_shot = piaf.Manifest({"apps": {"solo": {"source": {
    "type": "github_release", "repo": "o/r", "asset_match": {"linux": ["*.tar.gz"]}}}}}, pathlib.Path("x"))
stub_api({"tag_name": "v3.0", "assets": [
    {"name": "solo-3.0.tar.gz", "browser_download_url": "https://x/s"}]})
piaf.resolve(one_shot.apps["solo"], piaf.Request("solo", "latest"), "linux", "x64")
check("default latest uses /releases/latest", calls[-1].endswith("/releases/latest"), calls[-1])
stub_api(FAKE_RELEASE)
check("gaffer latest version from tag", r.version == "1.5.6.0", r.version)
check("gaffer picks the windows zip", r.filename == "gaffer-1.5.6.0-windows.zip", r.filename)

r = piaf.resolve(M.apps["gaffer"], piaf.Request("gaffer", "1.5.6.0"), "linux", "x64")
check("gaffer pinned hits /releases/tags/1.5.6.0", calls[-1].endswith("/releases/tags/1.5.6.0"), calls[-1])
check("gaffer prefers exact asset over the debug build",
      r.filename == "gaffer-1.5.6.0-linux-gcc11.tar.gz", r.filename)

# godot: tag_template adds -stable, tag_pattern strips it back off
stub_api({"tag_name": "4.4.1-stable", "assets": [
    {"name": "Godot_v4.4.1-stable_win64.exe.zip", "size": 1,
     "browser_download_url": "https://example.com/g.zip"}]})
r = piaf.resolve(M.apps["godot"], piaf.Request("godot", "4.4.1"), "windows", "x64")
check("godot tag_template", calls[-1].endswith("/releases/tags/4.4.1-stable"), calls[-1])
r = piaf.resolve(M.apps["godot"], piaf.Request("godot", "latest"), "windows", "x64")
check("godot tag_pattern strips -stable", r.version == "4.4.1", r.version)

# unmatched asset gives an actionable message
stub_api([{"tag_name": "9.9", "assets": [
    {"name": "source.tar.gz", "browser_download_url": "u"}]}])
try:
    piaf.resolve(M.apps["gaffer"], piaf.Request("gaffer", "latest"), "windows", "x64")
    check("unmatched asset raises", False)
except piaf.PiafError as e:
    check("unmatched asset lists what was available",
          "source.tar.gz" in str(e) and "--show-assets" in str(e), str(e))

# scan_releases: newest tag has no binaries, an older one does (the real
# Meshroom situation)
stub_api([
    {"tag_name": "v2025.1.0", "prerelease": False, "draft": False, "assets": []},
    {"tag_name": "nightly", "prerelease": True, "draft": False, "assets": [
        {"name": "Meshroom-2026.08.01-linux.tar.gz", "browser_download_url": "https://x/n"}]},
    {"tag_name": "v2023.3.0", "prerelease": False, "draft": False, "assets": [
        {"name": "Meshroom-2023.3.0-linux.tar.gz", "browser_download_url": "https://x/o"}]},
])
r = piaf.resolve(M.apps["meshroom"], piaf.Request("meshroom", "latest"), "linux", "x64")
check("scan_releases falls back past an assetless release", r.version == "2023.3.0", r.version)
check("scan_releases skips prereleases by default", "2026" not in r.version, r.version)

# everything empty -> one error naming how many were checked
stub_api([{"tag_name": "v1", "prerelease": False, "draft": False, "assets": []}])
try:
    piaf.resolve(M.apps["meshroom"], piaf.Request("meshroom", "latest"), "linux", "x64")
    check("no assets anywhere raises", False)
except piaf.PiafError as e:
    check("no assets anywhere reports how many releases were checked",
          "checked 1 release" in str(e), str(e))


# ---------- html_index latest resolution ----------
PAGES = {
    "https://download.blender.org/release/": (
        '<a href="Blender2.79/">Blender2.79/</a>'
        '<a href="Blender4.2/">Blender4.2/</a>'
        '<a href="Blender4.10/">Blender4.10/</a>'),
    "https://download.blender.org/release/Blender4.10/": (
        '<a href="blender-4.10.0-windows-x64.zip">x</a>'
        '<a href="blender-4.10.2-windows-x64.zip">x</a>'
        '<a href="blender-4.10.3rc-windows-x64.zip">x</a>'
        '<a href="blender-4.10.2-linux-x64.tar.xz">x</a>'),
}
piaf.http_text = lambda url: PAGES[url]
r = piaf.resolve(M.apps["blender"], piaf.Request("blender", "latest"), "windows", "x64")
check("blender two-step latest walks to newest minor then newest patch",
      r.version == "4.10.2", r.version)
check("blender latest skips release candidates", "rc" not in r.version, r.version)


# ---------- csv set files ----------
sets_dir = Path(__file__).parent / "sets"
rows = piaf.read_set(sets_dir / "piaf-2026-summer.csv")
check("headered csv parsed", len(rows) == 11, str(len(rows)))
check("csv comments and header skipped", all(r.app and not r.app.startswith("#") for r in rows))
check("csv version pinned", next(r.version for r in rows if r.app == "blender") == "4.2.9")
check("csv empty sha becomes None", all(r.sha256 is None for r in rows))

rows = piaf.read_set(sets_dir / "vfx-minimal.csv")
check("headerless csv parsed", len(rows) == 4 and rows[0].app == "blender", str(rows[:1]))
check("csv 'latest' passes through", rows[2].version == "latest", rows[2].version)

with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "s.csv"
    p.write_text("app,version,platform,sha256\nblender,4.2.9,linux,ABCDEF\n")
    rows = piaf.read_set(p)
    check("csv per-row platform override", rows[0].platform == "linux")
    check("csv sha lowercased", rows[0].sha256 == "abcdef")


# ---------- extraction ----------
with tempfile.TemporaryDirectory() as td:
    td = Path(td)

    # a zip with a single root dir and an executable inside
    zpath = td / "app-1.0-linux.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("app-1.0/readme.txt", "hello")
        info = zipfile.ZipInfo("app-1.0/bin/app")
        info.external_attr = (0o755 << 16)
        zf.writestr(info, "#!/bin/sh\necho hi\n")
    staging = td / "stage"
    piaf.unpack(zpath, staging, "zip")
    payload = piaf.collapse_single_root(staging)
    check("single root collapsed", payload.name == "app-1.0", payload.name)
    check("zip contents extracted", (payload / "readme.txt").read_text() == "hello")
    mode = (payload / "bin" / "app").stat().st_mode
    check("zip exec bit restored", bool(mode & stat.S_IXUSR), oct(mode))

    # a zip with several roots must NOT be collapsed
    zpath2 = td / "flat.zip"
    with zipfile.ZipFile(zpath2, "w") as zf:
        zf.writestr("a.txt", "a")
        zf.writestr("b/c.txt", "c")
    staging2 = td / "stage2"
    piaf.unpack(zpath2, staging2, "zip")
    check("multi-root archive not collapsed",
          piaf.collapse_single_root(staging2) == staging2)

    # zip slip
    evil = td / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../escaped.txt", "pwned")
    try:
        piaf.unpack(evil, td / "stage3", "zip")
        check("zip slip rejected", False, "no error raised")
    except piaf.PiafError as e:
        check("zip slip rejected", "escapes" in str(e), str(e))
    check("nothing escaped to disk", not (td.parent / "escaped.txt").exists())

    # absolute path member
    evil2 = td / "abs.zip"
    with zipfile.ZipFile(evil2, "w") as zf:
        zf.writestr("/etc/passwd", "x")
    try:
        piaf.unpack(evil2, td / "stage4", "zip")
        check("absolute member rejected", False)
    except piaf.PiafError as e:
        check("absolute member rejected", "absolute" in str(e), str(e))

    # tar.xz
    tpath = td / "app-2.0.tar.xz"
    with tarfile.open(tpath, "w:xz") as tf:
        data = b"tarred"
        info = tarfile.TarInfo("app-2.0/file.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    staging5 = td / "stage5"
    piaf.unpack(tpath, staging5, "tar")
    check("tar.xz extracted",
          (piaf.collapse_single_root(staging5) / "file.txt").read_text() == "tarred")

    # appimage passthrough
    app_img = td / "krita-5.2.9-x86_64.appimage"
    app_img.write_bytes(b"\x7fELF fake")
    staging6 = td / "stage6"
    piaf.unpack(app_img, staging6, "single_file")
    out = staging6 / app_img.name
    check("appimage copied and made executable",
          out.exists() and bool(out.stat().st_mode & stat.S_IXUSR))

    # installer formats are refused with a useful message
    dmg = td / "thing.dmg"
    dmg.write_bytes(b"x")
    try:
        piaf.unpack(dmg, td / "stage7", piaf.archive_kind(dmg.name))
        check("dmg refused", False)
    except piaf.PiafError as e:
        check("dmg refused with explanation", "portable archive" in str(e), str(e))


# ---------- kind detection ----------
kinds = {
    "a.zip": "zip", "a.tar.xz": "tar", "a.tgz": "tar", "a.txz": "tar",
    "a.7z": "7z", "a.AppImage": "single_file", "a.dmg": "unsupported",
    "a.msi": "unsupported", "a.zip?raw=1": "zip", "a.frobnicate": "unknown",
}
for fn, want in kinds.items():
    check(f"archive_kind({fn}) == {want}", piaf.archive_kind(fn) == want, piaf.archive_kind(fn))


# ---------- install: full round trip with a stubbed download ----------
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    src = td / "src" / "gaffer-1.5.6.0-windows.zip"
    src.parent.mkdir(parents=True)
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("gaffer-1.5.6.0/bin/gaffer", "#!/bin/sh\n")

    import shutil as _sh
    piaf.download = lambda url, dest, progress=True: (
        dest.parent.mkdir(parents=True, exist_ok=True), _sh.copy2(src, dest), dest)[2]

    dest = td / "pipeline"
    opts = piaf.Options(dest=dest, archives_dir=dest / "_archives")
    state = piaf.State(dest / piaf.STATE_FILENAME)
    target = piaf.Target(app="gaffer", display_name="GafferHQ", version="1.5.6.0",
                         platform="windows", url="https://example.com/x.zip",
                         filename=src.name, kind="zip", strip_root=True)

    check("install returns installed", piaf.install(target, opts, state) == "installed")
    installed = dest / "gaffer" / "1.5.6.0"
    check("landed at <dest>/<app>/<version>", (installed / "bin" / "gaffer").exists())
    check("marker file written", json.loads((installed / piaf.MARKER_FILENAME)
                                            .read_text())["version"] == "1.5.6.0")
    check("archive kept by default", (dest / "_archives" / "gaffer" / src.name).exists())
    check("no staging dirs left behind",
          not [p for p in (dest / "gaffer").iterdir() if p.name.startswith(".piaf-")],
          str(list((dest / "gaffer").iterdir())))

    check("second run skips", piaf.install(target, opts, state) == "skipped")

    opts.force = True
    check("force reinstalls", piaf.install(target, opts, state) == "installed")
    check("no .piaf-old residue",
          not any(p.name.endswith(".piaf-old") for p in (dest / "gaffer").iterdir()))

    # checksum failure must delete the bad archive and refuse to install
    bad = piaf.Target(app="djv", display_name="DJV", version="2.0.8", platform="windows",
                      url="https://example.com/x.zip", filename=src.name, kind="zip",
                      strip_root=True, sha256="0" * 64)
    try:
        piaf.install(bad, opts, state)
        check("bad checksum raises", False)
    except piaf.PiafError as e:
        check("bad checksum raises", "checksum mismatch" in str(e), str(e))
    check("bad archive deleted", not (dest / "_archives" / "djv" / src.name).exists())

    # delete-archives
    opts.delete_archives = True
    opts.force = True
    piaf.install(target, opts, state)
    check("--delete-archives removes the zip", not (dest / "_archives" / "gaffer" / src.name).exists())

    # current pointer
    opts.link_current = True
    opts.force = True
    piaf.install(target, opts, state)
    link = dest / "gaffer" / "current"
    check("current pointer created",
          (link.is_symlink() and os.readlink(link) == "1.5.6.0")
          or (dest / "gaffer" / "current.txt").exists())

    state.save()
    saved = json.loads((dest / piaf.STATE_FILENAME).read_text())
    check("state file records the install",
          saved["apps"]["gaffer"]["1.5.6.0"]["platform"] == "windows", json.dumps(saved))

    # freeze
    frozen = td / "frozen.csv"
    piaf.write_set(frozen, [target])
    reread = piaf.read_set(frozen)
    check("freeze round-trips", reread[0].app == "gaffer" and reread[0].version == "1.5.6.0")


print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
if FAIL:
    print("failures: " + ", ".join(FAIL))
sys.exit(1 if FAIL else 0)
