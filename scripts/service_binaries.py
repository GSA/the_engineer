#!/usr/bin/env python3
"""Install the service binaries from pinned kenn-io release archives.

  install [--root DIR] NAME...   put each NAME's binary in place under DIR (default: the
                                 runtime root): a pinned release is downloaded and checked
                                 against its SHA-256; a NAME without a pin is built from
                                 its submodule source with scripts/build.sh
  latest NAME...                 print the latest upstream release and its SHA-256 (read-only)

Pins live in scripts/service-releases.json. A null pin means "build from source": use it
for a fork carrying patches that upstream has not released yet.

Release assets are fetched with parallel HTTP range requests. A TLS-inspecting proxy can
throttle each connection, and many short ranges finish much sooner than one long stream.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
PINS_FILE = Path("scripts/service-releases.json")
OWNER = "kenn-io"
# Each service: its upstream repository, the archive member and the binary path in the checkout.
SERVICES = {
    "kata": {"repo": "kata", "member": "kata", "path": "kata/kata"},
    "roborev": {"repo": "roborev", "member": "roborev", "path": "roborev/bin/roborev"},
    "agentsview": {"repo": "agentsview", "member": "agentsview", "path": "agentsview/agentsview"},
    "forge": {"repo": "forge", "member": "kenn-forge", "path": "forge/kenn-forge"},
}
PARTS = 16
ATTEMPTS = 4
PART_TIMEOUT = 300


class ReleaseError(RuntimeError):
    pass


def log(message):
    print(f"[binaries] {message}", flush=True)


def arch():
    machine = platform.machine()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)


def read_pins(root=ROOT):
    pins = json.loads((root / PINS_FILE).read_text())
    unknown = set(pins) - set(SERVICES)
    if unknown:
        raise ReleaseError(f"{PINS_FILE} names unknown services: {', '.join(sorted(unknown))}")
    return {name: pins.get(name) for name in SERVICES}


def write_pins(pins, root=ROOT):
    path = root / PINS_FILE
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps({name: pins.get(name) for name in SERVICES}, indent=2) + "\n")
    os.replace(temporary, path)


def asset_name(name, version):
    return f"{SERVICES[name]['repo']}_{version}_linux_{arch()}.tar.gz"


def asset_url(name, version):
    repo = SERVICES[name]["repo"]
    return f"https://github.com/{OWNER}/{repo}/releases/download/v{version}/{asset_name(name, version)}"


def _request(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": "engineer-service-binaries",
                                                    **(headers or {})})
    return urllib.request.urlopen(request, timeout=PART_TIMEOUT)


def latest(name):
    """Return {"version", "sha256"} of the latest upstream release, from the GitHub API."""
    repo = SERVICES[name]["repo"]
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with _request(f"https://api.github.com/repos/{OWNER}/{repo}/releases/latest", headers) as response:
        release = json.load(response)
    version = release["tag_name"].removeprefix("v")
    wanted = asset_name(name, version)
    for asset in release.get("assets", []):
        if asset["name"] == wanted and str(asset.get("digest", "")).startswith("sha256:"):
            return {"version": version, "sha256": asset["digest"].removeprefix("sha256:")}
    raise ReleaseError(f"{OWNER}/{repo} {release['tag_name']} has no {wanted} with a SHA-256 digest")


def _size(url):
    with _request(url, {"Range": "bytes=0-0"}) as response:
        content_range = response.headers.get("Content-Range", "")
    if response.status != 206 or "/" not in content_range:
        raise ReleaseError(f"{url} does not support range requests")
    return int(content_range.rsplit("/", 1)[1])


def _fetch_part(url, start, end, target):
    expected = end - start + 1
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with _request(url, {"Range": f"bytes={start}-{end}"}) as response, open(target, "wb") as out:
                if response.status != 206:
                    raise ReleaseError(f"range {start}-{end} returned HTTP {response.status}")
                shutil.copyfileobj(response, out, 1 << 16)
            if target.stat().st_size == expected:
                return
            raise ReleaseError(f"range {start}-{end} returned {target.stat().st_size} of {expected} bytes")
        except (OSError, urllib.error.URLError, ReleaseError):
            if attempt == ATTEMPTS:
                raise
            time.sleep(2 * attempt)


def download(url, sha256, target, parts=PARTS):
    """Download ``url`` to ``target`` with parallel ranges; nothing is left unless the hash matches."""
    target.parent.mkdir(parents=True, exist_ok=True)
    size = _size(url)
    chunk = -(-size // parts)
    ranges = [(start, min(start + chunk, size) - 1) for start in range(0, size, chunk)]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as scratch:
        pieces = [Path(scratch) / f"{index:03d}" for index in range(len(ranges))]
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            for future in [pool.submit(_fetch_part, url, start, end, piece)
                           for (start, end), piece in zip(ranges, pieces)]:
                future.result()
        digest = hashlib.sha256()
        assembled = Path(scratch) / "assembled"
        with open(assembled, "wb") as out:
            for piece in pieces:
                with open(piece, "rb") as source:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        digest.update(block)
                        out.write(block)
        if digest.hexdigest() != sha256:
            raise ReleaseError(f"checksum mismatch for {url}: got {digest.hexdigest()}, pinned {sha256}")
        os.replace(assembled, target)
    log(f"downloaded {target.name} ({size / 1e6:.1f} MB) in {time.monotonic() - started:.0f}s")


def _verified(path, sha256):
    if not path.is_file():
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest() == sha256


def fetch(name, pin, cache):
    """Return the verified release archive in ``cache``, downloading it when missing."""
    archive = cache / asset_name(name, pin["version"])
    if not _verified(archive, pin["sha256"]):
        download(asset_url(name, pin["version"]), pin["sha256"], archive)
    # One cached archive per service; a rollback restores the previous binary itself.
    for old in cache.glob(f"{SERVICES[name]['repo']}_*_linux_{arch()}.tar.gz"):
        if old != archive:
            old.unlink()
    return archive


def extract(name, archive, destination):
    """Write the service binary from ``archive`` to ``destination`` (atomic replace)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.release")
    with tarfile.open(archive) as bundle:
        try:
            member = bundle.getmember(SERVICES[name]["member"])
        except KeyError:
            raise ReleaseError(f"{archive.name} has no {SERVICES[name]['member']} binary") from None
        if not member.isfile():
            raise ReleaseError(f"{archive.name}: {member.name} is not a regular file")
        with bundle.extractfile(member) as source, open(temporary, "wb") as out:
            shutil.copyfileobj(source, out)
    temporary.chmod(0o755)
    os.replace(temporary, destination)
    return destination


def install_release(name, pin, root, cache):
    """Put the pinned release binary at its checkout path under ``root``."""
    destination = extract(name, fetch(name, pin, cache), root / SERVICES[name]["path"])
    log(f"{name} {pin['version']} -> {destination}")
    return destination


def install(names, root=ROOT, pins=None, cache=None):
    """Install each service binary: pinned ones from releases, the rest from source."""
    pins = read_pins(root) if pins is None else pins
    cache = cache or ROOT / ".local/downloads"
    unknown = set(names) - set(SERVICES)
    if unknown:
        raise ReleaseError(f"unknown services: {', '.join(sorted(unknown))}")
    from_source = [name for name in names if not pins.get(name)]
    for name in names:
        if pins.get(name):
            install_release(name, pins[name], root, cache)
    if from_source:
        log(f"building from source (no release pin): {', '.join(from_source)}")
        subprocess.run(["bash", "scripts/build.sh", *from_source], cwd=root, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    install_parser = commands.add_parser("install")
    install_parser.add_argument("--root", type=Path, default=ROOT)
    install_parser.add_argument("names", nargs="+", choices=sorted(SERVICES))
    latest_parser = commands.add_parser("latest")
    latest_parser.add_argument("names", nargs="+", choices=sorted(SERVICES))
    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            install(args.names, args.root.resolve())
        else:
            for name in args.names:
                print(json.dumps({name: latest(name)}))
    except (ReleaseError, OSError, urllib.error.URLError, subprocess.CalledProcessError) as error:
        print(f"service_binaries: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
