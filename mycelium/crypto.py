"""Client-side helpers for secret letters (libsodium sealed boxes via PyNaCl).

The server never imports this module's seal/open functions for letter bodies:
it only stores ciphertexts handed to it by clients.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from nacl.public import PrivateKey, PublicKey, SealedBox


def b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def generate_keypair() -> tuple[str, str]:
    """Return (secret_b64, public_b64)."""
    sk = PrivateKey.generate()
    return b64e(bytes(sk)), b64e(bytes(sk.public_key))


def public_from_secret(secret_b64: str) -> str:
    return b64e(bytes(PrivateKey(b64d(secret_b64)).public_key))


def make_envelope(*, sender: str, letter_id: str, thread_id: str, body: str) -> bytes:
    """Plaintext envelope sealed per recipient. `sig` is reserved for v0.2."""
    env = {"v": 1, "from": sender, "letter_id": letter_id, "thread_id": thread_id, "body": body, "sig": None}
    return json.dumps(env, ensure_ascii=False).encode("utf-8")


def seal(plaintext: bytes, recipient_pub_b64: str) -> str:
    return b64e(SealedBox(PublicKey(b64d(recipient_pub_b64))).encrypt(plaintext))


def open_sealed(ciphertext_b64: str, secret_b64: str) -> bytes:
    return SealedBox(PrivateKey(b64d(secret_b64))).decrypt(b64d(ciphertext_b64))


def open_envelope(ciphertext_b64: str, secret_b64: str) -> dict:
    return json.loads(open_sealed(ciphertext_b64, secret_b64))


def default_key_path() -> Path:
    if os.environ.get("MYCELIUM_KEY_FILE"):
        return Path(os.environ["MYCELIUM_KEY_FILE"])
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "mycelium" / "key"


def write_key_file(path: Path, secret_b64: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(secret_b64 + "\n")


def read_key_file(path: Path | None = None) -> str:
    path = path or default_key_path()
    return path.read_text().strip()
