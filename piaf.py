#!/usr/bin/env python3
"""
piaf.py -- Pipeline In A Folder installer.

Downloads portable open-source DCC apps described in a manifest, extracts them
into a shared folder, and (optionally) throws the archives away afterwards.

    python piaf.py                          # latest of everything in the manifest
    python piaf.py sets/piaf-2026-summer.csv  # pinned versions from a set file
    python piaf.py --only blender,gaffer --delete-archives
    python piaf.py --show-assets gaffer     # inspect a GitHub release's files

Standard library only. Python 3.9+.
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import hashlib
import json
import os
import platform as _platform
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST = SCRIPT_DIR / "manifest.json"
STATE_FILENAME = ".piaf-state.json"
MARKER_FILENAME = ".piaf.json"
ARCHIVES_DIRNAME = "_archives"
USER_AGENT = "piaf/1.0 (+https://github.com/) python-urllib"

TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar")
ZIP_SUFFIXES = (".zip",)
PASSTHROUGH_SUFFIXES = (".appimage", ".exe", ".bin", ".run")
UNSUPPORTED_SUFFIXES = (".dmg", ".pkg", ".msi", ".deb", ".rpm", ".snap", ".flatpak")
PRERELEASE_RE = re.compile(r"(?:^|[-._])(rc|alpha|beta|dev|pre|nightly|snapshot)", re.I)


# --------------------------------------------------------------------------- #
#  logging
# --------------------------------------------------------------------------- #

class Log:
    """Minimal thread-safe logger."""

    LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}

    def __init__(self, level: str = "info") -> None:
        self.threshold = self.LEVELS[level]
        self._lock = threading.Lock()

    def _emit(self, level: str, msg: str) -> None:
        if self.LEVELS[level] < self.threshold:
            return
        prefix = {"debug": "  ..", "info": "  ", "warn": "!!", "error": "XX"}[level]
        with self._lock:
            sys.stderr.write(f"{prefix} {msg}\n")
            sys.stderr.flush()

    def debug(self, m: str) -> None: self._emit("debug", m)
    def info(self, m: str) -> None: self._emit("info", m)
    def warn(self, m: str) -> None: self._emit("warn", m)
    def error(self, m: str) -> None: self._emit("error", m)

    def headline(self, msg: str) -> None:
        with self._lock:
            sys.stderr.write(f"\n== {msg}\n")
            sys.stderr.flush()


LOG = Log()


class PiafError(RuntimeError):
    """Anything that should abort a single app without killing the run."""


# --------------------------------------------------------------------------- #
#  version helpers
# --------------------------------------------------------------------------- #

def version_key(v: str) -> tuple:
    """Sort key for loosely-semver-ish version strings ('4.2.1', 'v1.4.10.0')."""
    out: list[tuple] = []
    for part in re.findall(r"\d+|[a-z]+", v.lower().lstrip("v")):
        if part.isdigit():
            out.append((0, int(part), ""))
        else:
            out.append((1, 0, part))
    return tuple(out)


def version_tokens(version: str) -> dict[str, str]:
    """Derived placeholders available to URL / pattern templates."""
    bare = version.lstrip("vV")
    nums = re.findall(r"\d+", bare)
    tokens = {
        "version": version,
        "version_bare": bare,
        "v_version": bare if bare.startswith("v") else "v" + bare,
        "version_nodots": bare.replace(".", ""),
        "version_underscores": bare.replace(".", "_"),
        "major": nums[0] if len(nums) > 0 else "",
        "minor": nums[1] if len(nums) > 1 else "",
        "patch": nums[2] if len(nums) > 2 else "",
    }
    tokens["major_minor"] = ".".join(nums[:2]) if len(nums) > 1 else tokens["major"]
    return tokens


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:  # pragma: no cover - defensive
        raise PiafError(f"template referenced unknown placeholder {{{key}}}")


def expand(template: str, tokens: dict[str, str]) -> str:
    """Format a template, but leave doubled braces and complain about typos."""
    try:
        return template.format_map(_SafeDict(tokens))
    except (IndexError, ValueError) as exc:
        raise PiafError(f"bad template {template!r}: {exc}") from exc


# --------------------------------------------------------------------------- #
#  http
# --------------------------------------------------------------------------- #

def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    token = os.environ.get("PIAF_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_open(url: str, headers: Optional[dict[str, str]] = None,
              retries: int = 3, timeout: int = 60):
    """Open a URL with retries. Caller must close the returned response."""
    hdrs = {"User-Agent": USER_AGENT}
    if url.startswith("https://api.github.com/"):
        hdrs.update(_github_headers())
    if headers:
        hdrs.update(headers)

    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            # 4xx other than 429 will not get better by trying again.
            if exc.code < 500 and exc.code != 429:
                detail = ""
                if exc.code in (403, 429) and "api.github.com" in url:
                    detail = (" (GitHub API rate limit? set GITHUB_TOKEN "
                              "to raise it from 60 to 5000 requests/hour)")
                raise PiafError(f"HTTP {exc.code} {exc.reason} for {url}{detail}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt < retries:
            delay = 2 ** attempt
            LOG.debug(f"retry {attempt}/{retries - 1} in {delay}s: {url} ({last})")
            time.sleep(delay)
    raise PiafError(f"could not fetch {url}: {last}")


def http_json(url: str) -> Any:
    with http_open(url) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_text(url: str) -> str:
    with http_open(url) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def download(url: str, dest: Path, progress: bool = True) -> Path:
    """Download to dest, atomically, returning dest. Resumes nothing; keeps it simple."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with http_open(url) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_paint = 0.0
        with open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress and time.monotonic() - last_paint > 0.2:
                    last_paint = time.monotonic()
                    _paint_progress(dest.name, done, total)
    if progress:
        _paint_progress(dest.name, done, total, final=True)
    tmp.replace(dest)
    return dest


def _paint_progress(name: str, done: int, total: int, final: bool = False) -> None:
    if not sys.stderr.isatty():
        return
    mb = done / 1_048_576
    if total:
        pct = 100.0 * done / total
        bar_len = 24
        filled = int(bar_len * done / total)
        bar = "#" * filled + "-" * (bar_len - filled)
        line = f"  [{bar}] {pct:5.1f}%  {mb:7.1f} MB  {name}"
    else:
        line = f"  {mb:7.1f} MB  {name}"
    sys.stderr.write("\r" + line[:110].ljust(112))
    if final:
        sys.stderr.write("\n")
    sys.stderr.flush()


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
#  archive extraction
# --------------------------------------------------------------------------- #

def archive_kind(filename: str) -> str:
    low = filename.lower()
    # Strip any query string that survived from the URL.
    low = low.split("?", 1)[0]
    if low.endswith(ZIP_SUFFIXES):
        return "zip"
    if low.endswith(TAR_SUFFIXES):
        return "tar"
    if low.endswith(".7z"):
        return "7z"
    if low.endswith(PASSTHROUGH_SUFFIXES):
        return "single_file"
    if low.endswith(UNSUPPORTED_SUFFIXES):
        return "unsupported"
    return "unknown"


def _reject_traversal(base: Path, member_name: str) -> Path:
    """Resolve a member path and refuse anything escaping base (zip-slip)."""
    if member_name.startswith("/") or (len(member_name) > 1 and member_name[1] == ":"):
        raise PiafError(f"archive member has an absolute path: {member_name!r}")
    target = (base / member_name).resolve()
    if base.resolve() != target and base.resolve() not in target.parents:
        raise PiafError(f"archive member escapes the target folder: {member_name!r}")
    return target


def extract_zip(archive: Path, target: Path) -> None:
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            _reject_traversal(target, info.filename)
        zf.extractall(target)
        # zipfile drops the unix mode bits, which matters for launcher scripts
        # and bundled binaries on Linux/macOS.
        if os.name != "nt":
            for info in zf.infolist():
                mode = info.external_attr >> 16
                if not mode:
                    continue
                path = target / info.filename
                if not path.exists():
                    continue
                if stat.S_ISLNK(mode):
                    link_target = zf.read(info).decode("utf-8", "replace")
                    try:
                        _reject_traversal(target, os.path.join(
                            os.path.dirname(info.filename), link_target))
                    except PiafError:
                        LOG.warn(f"skipping unsafe symlink {info.filename} -> {link_target}")
                        continue
                    path.unlink()
                    os.symlink(link_target, path)
                else:
                    os.chmod(path, mode & 0o7777)


def extract_tar(archive: Path, target: Path) -> None:
    with tarfile.open(archive) as tf:
        try:
            tf.extractall(target, filter="data")   # 3.12+, backported to 3.9.17+
        except TypeError:
            for member in tf.getmembers():
                _reject_traversal(target, member.name)
                if member.issym() or member.islnk():
                    _reject_traversal(target, os.path.join(
                        os.path.dirname(member.name), member.linkname))
            tf.extractall(target)


def extract_7z(archive: Path, target: Path) -> None:
    try:
        import py7zr  # type: ignore
    except ImportError:
        seven = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
        if not seven:
            raise PiafError(".7z archive needs either `pip install py7zr` or the 7z CLI")
        import subprocess
        target.mkdir(parents=True, exist_ok=True)
        res = subprocess.run([seven, "x", "-y", f"-o{target}", str(archive)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode != 0:
            raise PiafError(f"7z failed: {res.stderr.decode(errors='replace')[:300]}")
        return
    with py7zr.SevenZipFile(archive) as zf:
        zf.extractall(target)


def unpack(archive: Path, staging: Path, kind: str) -> None:
    staging.mkdir(parents=True, exist_ok=True)
    if kind == "zip":
        extract_zip(archive, staging)
    elif kind == "tar":
        extract_tar(archive, staging)
    elif kind == "7z":
        extract_7z(archive, staging)
    elif kind == "single_file":
        dest = staging / archive.name
        shutil.copy2(archive, dest)
        if os.name != "nt":
            dest.chmod(dest.stat().st_mode | 0o755)
    elif kind == "unsupported":
        raise PiafError(f"{archive.name} is an installer/disk image, not a portable archive; "
                        "pick a different asset for this platform")
    else:
        raise PiafError(f"do not know how to unpack {archive.name}")


def collapse_single_root(staging: Path) -> Path:
    """If the archive contained exactly one top-level folder, return it."""
    entries = [p for p in staging.iterdir() if p.name not in (".", "..")]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return staging


# --------------------------------------------------------------------------- #
#  manifest
# --------------------------------------------------------------------------- #

@dataclass
class AppSpec:
    name: str
    display_name: str
    source: dict[str, Any]
    platforms: dict[str, dict[str, str]]
    strip_root: bool = True
    notes: str = ""

    @property
    def kind(self) -> str:
        return self.source.get("type", "url_template")

    def platform_tokens(self, plat: str, arch: str) -> dict[str, str]:
        block = self.platforms.get(plat)
        if block is None:
            raise PiafError(f"{self.name} has no entry for platform {plat!r} "
                            f"(manifest lists: {', '.join(sorted(self.platforms)) or 'none'})")
        tokens = {"platform": plat, "arch": arch}
        tokens.update({k: str(v) for k, v in block.items() if isinstance(v, (str, int, float))})
        return tokens

    def tokens_for(self, version: str, plat: str, arch: str) -> dict[str, str]:
        """Version + platform placeholders, with one level of nesting allowed.

        This lets a platform block say `"file": "krita-{version}.zip"` and have
        the version substituted before the outer template uses {file}.
        """
        base = version_tokens(version)
        platform_block = self.platform_tokens(plat, arch)
        base.update({"platform": platform_block["platform"], "arch": platform_block["arch"]})
        resolved = dict(base)
        for key, value in platform_block.items():
            resolved[key] = expand(value, base) if "{" in value else value
        return resolved


class Manifest:
    def __init__(self, data: dict[str, Any], path: Path) -> None:
        self.path = path
        self.defaults = data.get("defaults", {})
        raw_apps = data.get("apps", data)
        self.apps: dict[str, AppSpec] = {}
        for name, cfg in raw_apps.items():
            if name in ("schema", "defaults") or name.startswith("_"):
                continue  # "_note"-style keys are how you comment a json manifest
            self.apps[name] = self._build(name, cfg)

    def _build(self, name: str, cfg: Any) -> AppSpec:
        # Shorthand: "blender": "https://.../blender-{version}-{os_tag}.zip"
        if isinstance(cfg, str):
            cfg = {"source": {"type": "url_template", "template": cfg}}
        if not isinstance(cfg, dict):
            raise PiafError(f"manifest entry for {name!r} must be a string or an object")

        source = cfg.get("source")
        if source is None:
            raise PiafError(f"manifest entry for {name!r} has no 'source' block")
        if isinstance(source, str):
            source = {"type": "url_template", "template": source}

        platforms = cfg.get("platforms") or self.defaults.get("platforms") or {}
        if not platforms:
            platforms = {p: {} for p in ("windows", "linux", "macos")}
        return AppSpec(
            name=name,
            display_name=cfg.get("display_name", name),
            source=source,
            platforms=platforms,
            strip_root=bool(cfg.get("strip_root", self.defaults.get("strip_root", True))),
            notes=cfg.get("notes", ""),
        )

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        if not path.exists():
            raise PiafError(f"manifest not found: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PiafError(f"manifest {path} is not valid JSON: {exc}") from exc
        return cls(data, path)


# --------------------------------------------------------------------------- #
#  version sets (the csv files)
# --------------------------------------------------------------------------- #

@dataclass
class Request:
    app: str
    version: str = "latest"          # "latest" means resolve at run time
    platform: Optional[str] = None
    sha256: Optional[str] = None


def read_set(path: Path) -> list[Request]:
    """Read an (app, version) csv. Blank lines and #comments are ignored."""
    if not path.exists():
        raise PiafError(f"set file not found: {path}")
    rows: list[Request] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        lines = [ln for ln in fh
                 if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return rows

    reader = csv.reader(lines)
    records = list(reader)
    header: list[str] = []
    first = [c.strip().lower() for c in records[0]]
    if first and first[0] in ("app", "name", "app_name"):
        header = first
        records = records[1:]

    for lineno, record in enumerate(records, start=2):
        cells = [c.strip() for c in record]
        if not cells or not cells[0]:
            continue
        if header:
            row = dict(zip(header, cells))
            app = row.get("app") or row.get("name") or row.get("app_name") or ""
            req = Request(
                app=app,
                version=row.get("version") or "latest",
                platform=row.get("platform") or None,
                sha256=(row.get("sha256") or "").lower() or None,
            )
        else:
            req = Request(
                app=cells[0],
                version=cells[1] if len(cells) > 1 and cells[1] else "latest",
                platform=cells[2] if len(cells) > 2 and cells[2] else None,
                sha256=cells[3].lower() if len(cells) > 3 and cells[3] else None,
            )
        if not req.app:
            raise PiafError(f"{path}:{lineno}: row has no app name")
        rows.append(req)
    return rows


def write_set(path: Path, resolved: list["Target"]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        fh.write("# generated by piaf --freeze on "
                 f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        writer.writerow(["app", "version", "platform", "sha256"])
        for t in sorted(resolved, key=lambda t: t.app):
            writer.writerow([t.app, t.version, t.platform, t.sha256 or ""])


# --------------------------------------------------------------------------- #
#  resolvers: turn (app, version-or-latest, platform) into a concrete URL
# --------------------------------------------------------------------------- #

@dataclass
class Target:
    app: str
    display_name: str
    version: str
    platform: str
    url: str
    filename: str
    kind: str
    strip_root: bool
    sha256: Optional[str] = None
    extras: dict[str, Any] = field(default_factory=dict)


def _asset_matches(asset_name: str, pattern: str, tokens: dict[str, str]) -> bool:
    pattern = expand(pattern, tokens)
    if pattern.startswith("re:"):
        return re.search(pattern[3:], asset_name, re.I) is not None
    return fnmatch.fnmatch(asset_name.lower(), pattern.lower())


def _pick_asset(assets: list[dict[str, Any]], spec: AppSpec, plat: str,
                tokens: dict[str, str]) -> dict[str, Any]:
    patterns = spec.source.get("asset_match", {})
    if isinstance(patterns, dict):
        patterns = patterns.get(plat, [])
    if isinstance(patterns, str):
        patterns = [patterns]

    for pattern in patterns:
        for asset in assets:
            if _asset_matches(asset["name"], pattern, tokens):
                return asset

    if patterns:
        names = ", ".join(a["name"] for a in assets[:12]) or "(none)"
        raise PiafError(f"no release asset matched {patterns} for {plat}. "
                        f"Assets: {names}. Run --show-assets {spec.name} to see them all.")

    # No pattern configured: guess from platform keywords + archive extension.
    keywords = {
        "windows": ("win", "windows", "w64", "msvc"),
        "linux": ("linux", "gcc", "glibc"),
        "macos": ("mac", "macos", "osx", "darwin"),
    }[plat]
    candidates = [a for a in assets
                  if archive_kind(a["name"]) in ("zip", "tar", "7z", "single_file")
                  and any(k in a["name"].lower() for k in keywords)]
    if len(candidates) == 1:
        return candidates[0]
    names = ", ".join(a["name"] for a in assets[:12]) or "(none)"
    raise PiafError(
        f"could not guess which asset to use for {plat} "
        f"({len(candidates)} candidates). Add an 'asset_match' pattern to the manifest. "
        f"Assets: {names}")


def _version_from_tag(spec: AppSpec, tag: str) -> str:
    pattern = spec.source.get("tag_pattern", r"v?(.+)")
    match = re.search(pattern, tag)
    return match.group(1) if match and match.groups() else tag


def resolve_github(spec: AppSpec, req: Request, plat: str, arch: str) -> Target:
    src = spec.source
    repo = src.get("repo")
    if not repo:
        raise PiafError(f"{spec.name}: github_release source needs a 'repo'")
    api = f"https://api.github.com/repos/{repo}"

    if req.version != "latest":
        tokens = spec.tokens_for(req.version, plat, arch)
        tag = expand(src.get("tag_template", "{version}"), tokens)
        # A direct URL template avoids the API call, and its rate limit, entirely.
        if src.get("download_template"):
            url = expand(src["download_template"], {**tokens, "tag": tag})
            return _make_target(spec, req.version, plat, url, req.sha256)
        release = http_json(f"{api}/releases/tags/{urllib.parse.quote(tag)}")
        asset = _pick_asset(release.get("assets", []), spec, plat, tokens)
        return _make_target(spec, req.version, plat, asset["browser_download_url"],
                            req.sha256, filename=asset["name"],
                            extras={"size": asset.get("size")})

    # "latest". Projects sometimes tag a release without attaching binaries for
    # every platform (or any at all), so optionally walk back through recent
    # releases until one actually has an asset we can use.
    scan = max(1, int(src.get("scan_releases", 1)))
    include_pre = bool(src.get("include_prereleases"))

    if scan == 1 and not include_pre:
        releases = [http_json(f"{api}/releases/latest")]
    else:
        releases = [r for r in http_json(f"{api}/releases") if not r.get("draft")]
        if not include_pre:
            releases = [r for r in releases if not r.get("prerelease")]
        releases = releases[:scan]

    if not releases:
        raise PiafError(f"{spec.name}: no published releases found for {repo}")

    reasons: list[str] = []
    for release in releases:
        version = _version_from_tag(spec, release.get("tag_name", ""))
        tokens = spec.tokens_for(version, plat, arch)
        try:
            asset = _pick_asset(release.get("assets", []), spec, plat, tokens)
        except PiafError as exc:
            reasons.append(f"{release.get('tag_name')}: {exc}")
            continue
        if reasons:
            LOG.warn(f"{spec.name}: newer releases had no {plat} build; "
                     f"falling back to {version}")
        return _make_target(spec, version, plat, asset["browser_download_url"],
                            req.sha256, filename=asset["name"],
                            extras={"size": asset.get("size")})

    raise PiafError(f"{spec.name}: checked {len(releases)} release(s) of {repo} without "
                    f"finding a {plat} asset.\n       " + "\n       ".join(reasons[:3]))


def resolve_url_template(spec: AppSpec, req: Request, plat: str, arch: str) -> Target:
    src = spec.source
    version = req.version
    if version == "latest":
        latest = src.get("latest")
        if not latest:
            raise PiafError(f"{spec.name}: no 'latest' resolver configured; "
                            "pin a version in a set file instead")
        if latest.get("type") == "direct_url":
            url = expand(latest["url"], spec.platform_tokens(plat, arch))
            return _make_target(spec, "latest", plat, url, req.sha256)
        version = resolve_html_index(spec, latest, plat, arch)
        LOG.debug(f"{spec.name}: latest resolved to {version}")

    tokens = spec.tokens_for(version, plat, arch)
    template = src.get("template")
    if not template:
        raise PiafError(f"{spec.name}: url_template source needs a 'template'")
    return _make_target(spec, version, plat, expand(template, tokens), req.sha256)


def resolve_html_index(spec: AppSpec, latest: dict[str, Any], plat: str, arch: str) -> str:
    """Walk one or more index pages, regexing out version numbers.

    Each step captures a value; the next step can use it as {prev}. The last
    step's capture is the version.
    """
    steps = latest.get("steps")
    if not steps:
        steps = [{"url": latest["url"], "pattern": latest["pattern"]}]
    allow_pre = bool(latest.get("allow_prerelease"))
    tokens = spec.platform_tokens(plat, arch)
    prev = ""

    for index, step in enumerate(steps):
        url = expand(step["url"], {**tokens, "prev": prev})
        pattern = expand(step["pattern"], {**tokens, "prev": prev})
        html = http_text(url)
        found = re.findall(pattern, html)
        found = [f if isinstance(f, str) else f[0] for f in found]
        if not allow_pre:
            found = [f for f in found if not PRERELEASE_RE.search(f)]
        if not found:
            raise PiafError(f"{spec.name}: pattern {pattern!r} matched nothing at {url} "
                            f"(step {index + 1}/{len(steps)})")
        prev = max(set(found), key=version_key)
    return prev


def _make_target(spec: AppSpec, version: str, plat: str, url: str,
                 sha256: Optional[str], filename: Optional[str] = None,
                 extras: Optional[dict[str, Any]] = None) -> Target:
    if not filename:
        filename = os.path.basename(urllib.parse.urlparse(url).path) or f"{spec.name}-{version}"
    kind = archive_kind(filename)
    if kind == "unknown":
        LOG.warn(f"{spec.name}: cannot tell the archive type of {filename!r}; "
                 "extraction will probably fail")
    return Target(app=spec.name, display_name=spec.display_name, version=version,
                  platform=plat, url=url, filename=filename, kind=kind,
                  strip_root=spec.strip_root, sha256=sha256, extras=extras or {})


RESOLVERS = {
    "github_release": resolve_github,
    "url_template": resolve_url_template,
}


def resolve(spec: AppSpec, req: Request, plat: str, arch: str) -> Target:
    resolver = RESOLVERS.get(spec.kind)
    if not resolver:
        raise PiafError(f"{spec.name}: unknown source type {spec.kind!r} "
                        f"(known: {', '.join(sorted(RESOLVERS))})")
    return resolver(spec, req, plat, arch)


# --------------------------------------------------------------------------- #
#  install state
# --------------------------------------------------------------------------- #

class State:
    """Small json record of what is already unpacked in the shared folder."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {"schema": 1, "apps": {}}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
                    self.data.setdefault("apps", {})
            except json.JSONDecodeError:
                LOG.warn(f"{path} was unreadable; starting a fresh state file")

    def get(self, app: str, version: str) -> Optional[dict[str, Any]]:
        return self.data["apps"].get(app, {}).get(version)

    def record(self, target: Target, install_dir: Path) -> None:
        with self._lock:
            self.data["apps"].setdefault(target.app, {})[target.version] = {
                "path": str(install_dir),
                "platform": target.platform,
                "url": target.url,
                "sha256": target.sha256,
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }

    def forget(self, app: str, version: str) -> None:
        with self._lock:
            self.data["apps"].get(app, {}).pop(version, None)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
            tmp.replace(self.path)


# --------------------------------------------------------------------------- #
#  install
# --------------------------------------------------------------------------- #

@dataclass
class Options:
    dest: Path
    archives_dir: Path
    delete_archives: bool = False
    keep_downloads: bool = True
    force: bool = False
    dry_run: bool = False
    link_current: bool = False
    verify: bool = True
    progress: bool = True
    compute_hashes: bool = False


def install(target: Target, opts: Options, state: State) -> str:
    """Returns one of 'installed', 'skipped'. Raises PiafError on failure."""
    install_dir = opts.dest / target.app / target.version
    existing = state.get(target.app, target.version)

    if install_dir.exists() and not opts.force:
        if existing:
            LOG.info(f"{target.app} {target.version} already installed -- skipping")
            return "skipped"
        LOG.warn(f"{install_dir} exists but is not in the state file; "
                 "use --force to overwrite it")
        return "skipped"

    if opts.dry_run:
        LOG.info(f"[dry-run] would fetch {target.url}")
        LOG.info(f"[dry-run]        into {install_dir}")
        return "installed"

    # Per-app subfolder: release assets are often named generically ("v1.2.zip",
    # "latest.tar.xz") and would otherwise collide in the shared archive cache.
    archive = opts.archives_dir / target.app / target.filename
    if archive.exists() and opts.keep_downloads and not opts.force:
        LOG.info(f"reusing cached archive {archive.name}")
    else:
        LOG.info(f"fetching {target.url}")
        download(target.url, archive, progress=opts.progress)

    if target.sha256 and opts.verify:
        actual = sha256_of(archive)
        if actual != target.sha256:
            archive.unlink(missing_ok=True)
            raise PiafError(f"checksum mismatch for {target.filename}\n"
                            f"       expected {target.sha256}\n"
                            f"       actual   {actual}")
        LOG.debug("checksum ok")
    elif opts.compute_hashes:
        target.sha256 = sha256_of(archive)
        LOG.debug(f"sha256 {target.sha256}")

    # Unpack into a staging dir on the same filesystem, then swing it into
    # place with one rename, so a half-extracted app never appears in the
    # shared folder.
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".piaf-{target.app}-", dir=install_dir.parent))
    try:
        LOG.info(f"extracting {target.filename}")
        unpack(archive, staging, target.kind)
        payload = collapse_single_root(staging) if target.strip_root else staging
        (payload / MARKER_FILENAME).write_text(json.dumps({
            "app": target.app,
            "display_name": target.display_name,
            "version": target.version,
            "platform": target.platform,
            "source_url": target.url,
            "archive": target.filename,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }, indent=2), encoding="utf-8")

        if install_dir.exists():
            shutil.rmtree(_stale_path(install_dir), ignore_errors=True)
            install_dir.rename(_stale_path(install_dir))
        payload.rename(install_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(_stale_path(install_dir), ignore_errors=True)

    state.record(target, install_dir)
    LOG.info(f"installed -> {install_dir}")

    if opts.link_current:
        _point_current_at(opts.dest / target.app, install_dir)

    if opts.delete_archives:
        archive.unlink(missing_ok=True)
        LOG.debug(f"deleted {archive.name}")

    return "installed"


def _stale_path(install_dir: Path) -> Path:
    return install_dir.with_name(install_dir.name + ".piaf-old")


def _point_current_at(app_dir: Path, install_dir: Path) -> None:
    """Best-effort 'current' pointer so launchers have a stable path."""
    link = app_dir / "current"
    try:
        if link.is_symlink() or link.exists():
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
        link.symlink_to(install_dir.name, target_is_directory=True)
        LOG.debug(f"current -> {install_dir.name}")
    except (OSError, NotImplementedError) as exc:
        # Windows without developer mode, or a network share that hates links.
        (app_dir / "current.txt").write_text(install_dir.name + "\n", encoding="utf-8")
        LOG.debug(f"symlink failed ({exc}); wrote current.txt instead")


# --------------------------------------------------------------------------- #
#  cli
# --------------------------------------------------------------------------- #

def detect_platform() -> str:
    system = _platform.system().lower()
    return {"windows": "windows", "linux": "linux", "darwin": "macos"}.get(system, system)


def detect_arch() -> str:
    machine = _platform.machine().lower()
    if machine in ("amd64", "x86_64", "x64"):
        return "x64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return machine


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="piaf",
        description="Download and unpack the Pipeline In A Folder apps.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  piaf.py                                 latest version of every app
  piaf.py sets/piaf-2026-summer.csv       exactly the versions in that set
  piaf.py sets/vfx.csv --dest /mnt/pipeline/apps --delete-archives
  piaf.py --only blender,gaffer --dry-run
  piaf.py --freeze sets/locked.csv        record what 'latest' resolved to
  piaf.py --show-assets gaffer            list a GitHub release's files
""")
    p.add_argument("set_file", nargs="?",
                   help="csv of (app, version) pairs; omit to fetch latest of everything")
    p.add_argument("-m", "--manifest", type=Path, default=DEFAULT_MANIFEST,
                   help=f"manifest json (default: {DEFAULT_MANIFEST.name})")
    p.add_argument("-d", "--dest", type=Path,
                   default=Path(os.environ.get("PIAF_ROOT", SCRIPT_DIR / "apps")),
                   help="shared folder to unpack into (env: PIAF_ROOT)")
    p.add_argument("--archives-dir", type=Path, default=None,
                   help=f"where to put downloads (default: <dest>/{ARCHIVES_DIRNAME})")
    p.add_argument("--delete-archives", action="store_true",
                   help="remove each zip once it has been extracted")
    p.add_argument("--no-cache", action="store_true",
                   help="re-download even if the archive is already on disk")
    p.add_argument("--platform", choices=["windows", "linux", "macos"],
                   default=detect_platform(), help="target platform")
    p.add_argument("--arch", default=detect_arch(), help="target architecture tag")
    p.add_argument("--only", help="comma-separated subset of apps to process")
    p.add_argument("--skip", help="comma-separated apps to leave out")
    p.add_argument("-j", "--jobs", type=int, default=1,
                   help="how many apps to fetch in parallel (default: 1)")
    p.add_argument("-f", "--force", action="store_true",
                   help="reinstall even if the version folder already exists")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="resolve and print URLs without downloading")
    p.add_argument("--link-current", action="store_true",
                   help="maintain a <app>/current pointer to the version just installed")
    p.add_argument("--no-verify", action="store_true",
                   help="skip sha256 checks even when the set file supplies them")
    p.add_argument("--freeze", type=Path, metavar="CSV",
                   help="write the resolved (app, version) pairs to a new set file")
    p.add_argument("--list", action="store_true", help="list manifest apps and exit")
    p.add_argument("--show-assets", metavar="APP",
                   help="print the asset filenames of an app's latest GitHub release")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("-q", "--quiet", action="store_true")
    return p


def cmd_list(manifest: Manifest, plat: str) -> int:
    print(f"{len(manifest.apps)} apps in {manifest.path.name}\n")
    width = max((len(n) for n in manifest.apps), default=4)
    for name, spec in sorted(manifest.apps.items()):
        where = spec.source.get("repo") or spec.source.get("template", "")
        supported = "ok " if plat in spec.platforms else "-- "
        can_latest = "latest" if (spec.kind == "github_release"
                                  or spec.source.get("latest")) else "pinned-only"
        print(f"  {supported}{name.ljust(width)}  {spec.kind:<15} {can_latest:<12} {where[:60]}")
    print(f"\n('--' = no entry for platform {plat})")
    return 0


def cmd_show_assets(manifest: Manifest, app: str) -> int:
    spec = manifest.apps.get(app)
    if not spec:
        raise PiafError(f"{app!r} is not in the manifest")
    repo = spec.source.get("repo")
    if not repo:
        raise PiafError(f"{app!r} is not a github_release app")
    release = http_json(f"https://api.github.com/repos/{repo}/releases/latest")
    print(f"{repo} -- tag {release.get('tag_name')}")
    for asset in release.get("assets", []):
        size = (asset.get("size") or 0) / 1_048_576
        print(f"  {size:8.1f} MB  {asset['name']}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    global LOG
    LOG = Log("debug" if args.verbose else "warn" if args.quiet else "info")

    try:
        manifest = Manifest.load(args.manifest)
    except PiafError as exc:
        LOG.error(str(exc))
        return 2

    if args.list:
        return cmd_list(manifest, args.platform)
    if args.show_assets:
        try:
            return cmd_show_assets(manifest, args.show_assets)
        except PiafError as exc:
            LOG.error(str(exc))
            return 1

    # Work out what to install.
    if args.set_file:
        set_path = Path(args.set_file)
        if not set_path.exists() and (SCRIPT_DIR / "sets" / args.set_file).exists():
            set_path = SCRIPT_DIR / "sets" / args.set_file
        try:
            requests = read_set(set_path)
        except PiafError as exc:
            LOG.error(str(exc))
            return 2
        LOG.info(f"set: {set_path} ({len(requests)} entries)")
    else:
        requests = [Request(app=name) for name in manifest.apps]
        LOG.info(f"no set file given -- resolving latest for {len(requests)} apps")

    if args.only:
        wanted = {s.strip() for s in args.only.split(",") if s.strip()}
        requests = [r for r in requests if r.app in wanted]
        missing = wanted - {r.app for r in requests}
        if missing:
            LOG.warn(f"--only named apps that are not in play: {', '.join(sorted(missing))}")
    if args.skip:
        unwanted = {s.strip() for s in args.skip.split(",") if s.strip()}
        requests = [r for r in requests if r.app not in unwanted]

    if not requests:
        LOG.error("nothing to do")
        return 2

    dest = args.dest.expanduser().resolve()
    opts = Options(
        dest=dest,
        archives_dir=(args.archives_dir.expanduser().resolve()
                      if args.archives_dir else dest / ARCHIVES_DIRNAME),
        delete_archives=args.delete_archives,
        keep_downloads=not args.no_cache,
        force=args.force,
        dry_run=args.dry_run,
        link_current=args.link_current,
        verify=not args.no_verify,
        progress=args.jobs == 1,
        compute_hashes=bool(args.freeze),
    )
    state = State(dest / STATE_FILENAME)
    LOG.info(f"destination: {dest}")

    resolved: list[Target] = []
    failures: list[tuple[str, str]] = []
    counts = {"installed": 0, "skipped": 0}
    counts_lock = threading.Lock()

    def process(req: Request) -> None:
        spec = manifest.apps.get(req.app)
        if not spec:
            raise PiafError(f"{req.app!r} is not in {manifest.path.name}")
        plat = req.platform or args.platform
        LOG.headline(f"{spec.display_name} ({req.version}) [{plat}]")
        target = resolve(spec, req, plat, args.arch)
        outcome = install(target, opts, state)
        with counts_lock:
            resolved.append(target)
            counts[outcome] += 1

    def guarded(req: Request) -> None:
        try:
            process(req)
        except PiafError as exc:
            LOG.error(f"{req.app}: {exc}")
            failures.append((req.app, str(exc)))
        except Exception as exc:  # keep one bad app from killing the batch
            LOG.error(f"{req.app}: unexpected {type(exc).__name__}: {exc}")
            failures.append((req.app, f"{type(exc).__name__}: {exc}"))

    if args.jobs > 1:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(guarded, requests))
    else:
        for req in requests:
            guarded(req)

    if not args.dry_run:
        state.save()

    if args.freeze and resolved:
        write_set(args.freeze, resolved)
        LOG.info(f"froze {len(resolved)} entries into {args.freeze}")

    sys.stderr.write("\n")
    summary = (f"{counts['installed']} installed, {counts['skipped']} skipped, "
               f"{len(failures)} failed")
    LOG.info(summary if not args.dry_run else f"[dry-run] {summary}")
    for app, why in failures:
        LOG.error(f"  {app}: {why.splitlines()[0]}")
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.stderr.write("\ninterrupted\n")
        sys.exit(130)
