#!/usr/bin/env python3
"""Release binaries: a verified archive installs its binary; a bad download installs nothing."""

import contextlib
import hashlib
import http.server
import io
from pathlib import Path
import re
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import service_binaries


def archive_bytes(member, payload):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        info = tarfile.TarInfo(member)
        info.size, info.mode = len(payload), 0o755
        bundle.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


class RangeServer(http.server.BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
        start, end = int(match[1]), min(int(match[2]), len(self.body) - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(self.body)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(self.body[start:end + 1])

    def log_message(self, *args):
        pass


class InstallReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.body = archive_bytes("kenn-forge", b"#!/bin/sh\necho forge\n" * 5000)
        RangeServer.body = self.body
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/forge.tar.gz"
        patcher = patch.object(service_binaries, "asset_url", lambda name, version: url)
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, sha256):
        with contextlib.redirect_stdout(io.StringIO()):
            return service_binaries.install_release(
                "forge", {"version": "1.0.0", "sha256": sha256}, self.root, self.root / "cache")

    def test_verified_release_installs_an_executable_binary(self):
        binary = self.install(hashlib.sha256(self.body).hexdigest())
        self.assertEqual(binary, self.root / "forge/kenn-forge")
        self.assertTrue(binary.read_bytes().startswith(b"#!/bin/sh\necho forge"))
        self.assertTrue(binary.stat().st_mode & 0o111)

    def test_checksum_mismatch_installs_and_caches_nothing(self):
        with self.assertRaisesRegex(service_binaries.ReleaseError, "checksum mismatch"):
            self.install("0" * 64)
        self.assertFalse((self.root / "forge/kenn-forge").exists())
        self.assertEqual(list((self.root / "cache").iterdir()), [])


class PinFileTests(unittest.TestCase):
    def test_tracked_pins_name_known_services_with_a_full_checksum(self):
        for name, pin in service_binaries.read_pins().items():
            with self.subTest(name=name):
                if pin:
                    self.assertRegex(pin["version"], r"^\d+\.\d+\.\d+$")
                    self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
