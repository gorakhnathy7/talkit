"""Wrapping API keys before they reach the database.

What this protects against: a leaked backup, a dumped table, a read replica
someone forgot to lock down. In those cases the ciphertext is useless without
APP_SECRET_KEY, which lives in the environment rather than the database.

What it does NOT protect against: a compromised host. The application has to
decrypt to use a key, so on a machine an attacker controls, the secret is right
there beside the data. Envelope encryption with a KMS is the real answer to that
and is out of scope here. The README says so rather than implying more.
"""

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken

from app.config import APP_SECRET_KEY

_EPHEMERAL = secrets.token_urlsafe(32)

def _fernet() -> Fernet:
    secret = APP_SECRET_KEY or _EPHEMERAL

    digest = hashlib.sha256(secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))

def encrypt_key(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()

def decrypt_key(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise ValueError(
            "Stored credential could not be decrypted. APP_SECRET_KEY has "
            "changed since it was saved; the key must be entered again."
        )

def hash_token(token: str) -> str:
    """The digest of a bearer token, which is all the database ever holds.

    Session ids and the tokens inside verification and reset links are hashed
    rather than encrypted: the server only ever needs to recognise a token it has
    been handed, never to read one back out. Under the threat named above -- a
    dumped table -- a digest is worth nothing on its own, and unlike Fernet it
    does not depend on APP_SECRET_KEY still being the one that wrote it.
    """
    return hashlib.sha256(token.encode()).hexdigest()

def key_hint(plaintext: str) -> str:
    """The last four characters, for recognising a key without revealing it."""
    return plaintext[-4:] if len(plaintext) >= 4 else "****"
