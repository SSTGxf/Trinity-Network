"""TLS material via reviewed libraries only.

Transport security is Python ``ssl`` backed by OpenSSL. Certificate
generation shells out to the OpenSSL CLI (same approach as the existing
host/worker ``__main__`` LAN setup, including the Git for Windows path).
No cryptography is implemented here. If no OpenSSL CLI is present, the
exact blocker is raised instead of falling back to plaintext or to a
hand-rolled alternative.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import ssl
import subprocess
from pathlib import Path

from .loader import core


def find_openssl():
    found = shutil.which("openssl")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Git" / "usr" / "bin" / "openssl.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Programs" / "Git" / "usr" / "bin" / "openssl.exe",
        ]
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def generate_self_signed(directory, cn="Trinity Division III loopback"):
    """Create cert/key for 127.0.0.1/localhost. Returns (cert, key, pin)."""
    openssl = find_openssl()
    if not openssl:
        raise core.TrinityError(
            "BLOCKER: no OpenSSL CLI found (PATH or Git for Windows); "
            "cannot generate a TLS certificate with a reviewed library. "
            "Python ssl/OpenSSL runtime is present, certificate generation "
            "is the missing piece. No plaintext fallback is offered.")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    cert = directory / "host-cert.pem"
    key = directory / "host-key.pem"
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-sha256",
         "-days", "365", "-nodes", "-subj", "/CN=" + cn,
         "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
         "-keyout", str(key), "-out", str(cert)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pin = hashlib.sha256(
        ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="utf-8"))).hexdigest()
    return str(cert), str(key), pin


def server_context(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(cert, key)
    return ctx
