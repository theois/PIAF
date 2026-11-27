# Pipeline In A Folder — installer

Downloads the portable open-source animation/VFX/3D apps listed in a manifest,
unpacks them into a shared folder, and optionally throws the archives away.

```
piaf/
├── piaf.py           the whole tool, stdlib only, Python 3.9+
├── manifest.json     app name -> download endpoint
├── sets/             csv files of (app, version) pairs
│   ├── piaf-2026-summer.csv
│   ├── vfx-minimal.csv
│   └── latest-everything.csv
└── test_piaf.py      offline test suite (68 checks, no network)
```

No dependencies to install. `.7z` archives are the one exception — they need
either `pip install py7zr` or a `7z` binary on PATH.

## Usage

```bash
python piaf.py                              # latest version of every app in the manifest
python piaf.py sets/piaf-2026-summer.csv    # exactly the versions in that set
python piaf.py sets/vfx-minimal.csv --dest /mnt/pipeline/apps --delete-archives
python piaf.py --only blender,gaffer --dry-run
python piaf.py --jobs 4                     # four downloads at once
python piaf.py --freeze sets/locked.csv     # record what "latest" resolved to
python piaf.py --list                       # what's in the manifest
python piaf.py --show-assets gaffer         # what files a GitHub release actually has
```

Give it a set file and it installs those exact versions. Omit the set file and
it resolves the newest release of everything. A set file can also say `latest`
in the version column, so you can pin most of your pipeline and float the parts
you don't care about.

Useful flags:

| Flag | Effect |
|---|---|
| `-d, --dest` | shared folder to unpack into (or `PIAF_ROOT` env var) |
| `--delete-archives` | delete each archive after successful extraction |
| `--no-cache` | re-download instead of reusing a cached archive |
| `--platform` | `windows` / `linux` / `macos`; defaults to the host |
| `--only` / `--skip` | comma-separated app subsets |
| `-j, --jobs` | parallel downloads |
| `-f, --force` | reinstall over an existing version folder |
| `-n, --dry-run` | resolve and print URLs, download nothing |
| `--link-current` | maintain an `<app>/current` pointer for launchers |
| `--freeze FILE.csv` | write out resolved versions **with checksums** |

Exit code is `0` on success, `1` if any app failed, `2` for a usage or manifest
problem. One broken app doesn't abort the rest of the run.

## What you end up with

```
/mnt/pipeline/apps/
├── blender/
│   ├── 4.2.9/          <- unpacked, with a .piaf.json marker inside
│   └── current -> 4.2.9
├── gaffer/1.5.6.0/
├── _archives/          <- per-app subfolders; gone if --delete-archives
│   └── gaffer/gaffer-1.5.6.0-linux-gcc11.tar.gz
└── .piaf-state.json    <- what's installed, from where, when
```

Re-running is cheap: anything already recorded in `.piaf-state.json` is skipped
unless you pass `--force`.

## Set files

Plain csv. Blank lines and `#` comments are ignored, the header row is
optional, and columns 3 and 4 are optional:

```csv
app,version,platform,sha256
blender,4.2.9
gaffer,1.5.6.0,,
krita,5.2.9,windows,
ffmpeg,latest
```

- `version` — a version string, or `latest` to resolve at run time
- `platform` — overrides `--platform` for that one row, handy when one
  workstation needs the Windows build of a single app
- `sha256` — when present the download is verified and a mismatch aborts that
  app without installing anything

`--freeze` writes this format back out with checksums filled in, which turns a
`latest` run into a reproducible lock file you can push to the farm.

## Manifest

The simple case is exactly the mapping you'd expect:

```json
{ "apps": { "myapp": "https://example.com/{version}/myapp-{version}.zip" } }
```

Swap the string for an object when you need per-platform filenames or automatic
`latest` resolution. Keys starting with `_` are ignored, which is how you leave
comments in JSON.

### Placeholders

`{version}` `{version_bare}` `{v_version}` `{version_nodots}`
`{version_underscores}` `{major}` `{minor}` `{patch}` `{major_minor}`
`{platform}` `{arch}` — plus anything you define in the app's `platforms`
block. Platform values may themselves use version placeholders, so
`"file": "krita-{version}.zip"` works.

### `url_template` source

For projects that publish predictable URLs:

```json
"blender": {
  "source": {
    "type": "url_template",
    "template": "https://download.blender.org/release/Blender{major_minor}/blender-{version}-{os_tag}.{ext}",
    "latest": {
      "type": "html_index",
      "steps": [
        { "url": "https://download.blender.org/release/", "pattern": "Blender([0-9]+\\.[0-9]+)/" },
        { "url": "https://download.blender.org/release/Blender{prev}/", "pattern": "blender-([0-9][0-9.]*)-{os_tag}" }
      ]
    }
  },
  "platforms": {
    "windows": { "os_tag": "windows-x64", "ext": "zip" },
    "linux":   { "os_tag": "linux-x64",   "ext": "tar.xz" }
  }
}
```

`html_index` scrapes an index page for version numbers and takes the highest.
Each step's capture is available to the next one as `{prev}`, which is how the
Blender entry finds the newest series and then the newest build inside it.
Release candidates are filtered out unless you set `"allow_prerelease": true`.
If a project has a permanent "latest" download link, use
`{"type": "direct_url", "url": "..."}` instead and skip the scraping.

### `github_release` source

For everything hosted on GitHub Releases:

```json
"gaffer": {
  "source": {
    "type": "github_release",
    "repo": "GafferHQ/gaffer",
    "tag_pattern": "v?(.+)",
    "tag_template": "{version}",
    "scan_releases": 8,
    "asset_match": {
      "windows": ["gaffer-{version}-windows.zip", "*windows*.zip"],
      "linux":   ["gaffer-{version}-linux*.tar.gz", "*linux*.tar.gz"]
    }
  }
}
```

- `asset_match` — glob patterns per platform, tried in order, so you can put a
  precise name first and a loose fallback second. Prefix with `re:` for a regex.
  Without it the tool guesses from platform keywords and refuses to act if the
  guess is ambiguous.
- `tag_pattern` — regex turning a tag into a version (`4.4.1-stable` → `4.4.1`).
- `tag_template` — the inverse, for pinned installs (`4.4.1` → `4.4.1-stable`).
- `scan_releases: N` — walk back through up to N recent releases when the newest
  has no asset for your platform. Meshroom needs this: its most recent stable
  tag carries no binaries at all, so the tool falls back to the newest tag that
  does and tells you it did.
- `download_template` — if the asset URL is fully predictable, set this and
  pinned installs skip the API entirely.
- `include_prereleases: true` — consider prereleases as `latest`.

The unauthenticated GitHub API allows 60 requests/hour per IP. Set `GITHUB_TOKEN`
(or `PIAF_GITHUB_TOKEN`) to raise that to 5000; the tool reports rate limiting
explicitly rather than failing mysteriously.

### Adding an app

1. `python piaf.py --show-assets <app>` to see the real asset filenames.
2. Add the entry, with an `asset_match` glob per platform you support.
3. `python piaf.py --only <app> --dry-run` and check the URL it prints.

## Notes on robustness

Things that are easy to get wrong and are handled here:

- **Zip-slip / path traversal.** Archive members with `../` or absolute paths
  are rejected before anything is written.
- **Executable bits.** `zipfile` discards Unix permissions, which silently
  breaks launcher scripts and bundled binaries on Linux and macOS. Modes are
  restored from the archive, symlinks included.
- **Atomic installs.** Each app is unpacked into a staging directory on the same
  filesystem and moved into place with a single rename, so a failed or
  interrupted download never leaves a half-extracted app in the shared folder
  for someone to launch.
- **Single-root collapse.** Archives that wrap everything in one top-level
  folder are flattened, so you get `blender/4.2.9/blender.exe` rather than
  `blender/4.2.9/blender-4.2.9-windows-x64/blender.exe`. Set
  `"strip_root": false` per app to opt out.
- **Installer formats.** `.dmg`, `.msi`, `.deb` and friends are refused with an
  explanation rather than being unpacked into nonsense — they aren't portable
  apps. `.AppImage` files are treated as single-file payloads and made
  executable.
- **`current` pointer.** Falls back to writing `current.txt` where symlinks
  aren't permitted, which on a Windows box without developer mode is most of
  the time.

## Manifest caveat

The manifest ships with ~13 apps and is a starting point, not gospel. Asset
naming conventions drift between releases, and a couple of the projects listed
publish installers rather than portable archives on some platforms (noted in
their `notes` field). Run `--dry-run` after any manifest edit, and use
`--show-assets` rather than guessing at filenames.
