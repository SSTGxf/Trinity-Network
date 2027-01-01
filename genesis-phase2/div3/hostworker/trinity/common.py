"""Wire protocol, authenticated transport, and shared bounds."""
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import re
import ssl
from pathlib import Path
from urllib.parse import urlsplit

CHUNK = 256 * 1024
MAX_ARTIFACT = 64 * 1024 * 1024
MAX_BODY = 512 * 1024
MAX_OUTPUT = 48 * 1024
STALE = 35
ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{64}$")

class TrinityError(Exception):
    pass

def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def valid_id(value):
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise TrinityError("Invalid identifier")
    return value

def valid_sha(value):
    if not isinstance(value, str) or not SHA_PATTERN.fullmatch(value):
        raise TrinityError("Invalid SHA-256")
    return value

def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise TrinityError(f"Expected integer between {low} and {high}")
    return value

def token_ok(expected, actual):
    return isinstance(actual, str) and isinstance(expected, str) and hmac.compare_digest(expected.encode(), actual.encode())

def encode(data):
    return base64.b64encode(data).decode("ascii")

def decode(data):
    try:
        raw = base64.b64decode(data, validate=True)
    except Exception as exc:
        raise TrinityError("Invalid base64") from exc
    if len(raw) > CHUNK:
        raise TrinityError("Chunk too large")
    return raw

def loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"

def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()

class Client:
    def __init__(self, url, token, pin=None, timeout=12):
        self.url = urlsplit(url)
        self.token = token
        self.pin = pin
        self.timeout = timeout
        if self.url.scheme not in ("http", "https") or not self.url.hostname or self.url.username or self.url.password or self.url.path not in ("", "/") or self.url.query or self.url.fragment:
            raise TrinityError("Use a bare http(s) endpoint")
        if self.url.scheme == "http" and not loopback(self.url.hostname):
            raise TrinityError("Plain HTTP is loopback-only")
        if self.url.scheme == "https":
            valid_sha(pin)
    def request(self, method, path, data=None):
        if self.url.scheme == "https":
            # Pin the exact certificate before sending any credentials or data.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            conn = http.client.HTTPSConnection(self.url.hostname, self.url.port or 443, timeout=self.timeout, context=context)
        else:
            conn = http.client.HTTPConnection(self.url.hostname, self.url.port or 80, timeout=self.timeout)
        try:
            conn.connect()
            if self.url.scheme == "https":
                actual = hashlib.sha256(conn.sock.getpeercert(binary_form=True)).hexdigest()
                if not token_ok(self.pin, actual):
                    raise TrinityError("TLS certificate pin mismatch")
            body = json.dumps(data, separators=(",", ":"),ensure_ascii=False).encode() if data is not None else None
            if body is not None and len(body) > MAX_BODY:
                raise TrinityError("Request too large")
            conn.request(method, path, body=body, headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise TrinityError("Response too large")
            result = json.loads(raw)
            if response.status >= 400:
                raise TrinityError(result.get("error", "HTTP error"))
            return result
        finally:
            conn.close()
    def get(self, path):
        return self.request("GET", path)
    def post(self, path, data):
        return self.request("POST", path, data)

def upload_file(client,path):
    path=Path(path)
    if not path.is_file() or path.stat().st_size>MAX_ARTIFACT: raise TrinityError("Artifact must be a file no larger than 64 MiB")
    size=path.stat().st_size; aid=digest(path)
    response=client.post("/api/artifacts/begin",{"sha256":aid,"size":size,"name":path.name})
    if response["complete"]: return {"id":aid,"complete":1}
    offset=response["received"]
    with path.open("rb") as f:
        f.seek(offset)
        while offset<size:
            raw=f.read(CHUNK)
            if not raw: raise TrinityError("File changed during upload")
            offset=client.post("/api/artifacts/chunk",{"id":aid,"offset":offset,"data":encode(raw)})["received"]
    return client.post("/api/artifacts/finish",{"id":aid})

