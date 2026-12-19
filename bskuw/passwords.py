"""Password hashing. Standard library only, so the hash script does not need Streamlit.

Hash format: pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>.
"""

import hashlib
import hmac
import secrets

HASH_ALGORITHM = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 600000
MIN_ITERATIONS = 100000
SALT_BYTES = 16


def hash_password(password, iterations=DEFAULT_ITERATIONS):
    if not password:
        raise ValueError("Password must not be empty.")
    if iterations < MIN_ITERATIONS:
        raise ValueError("Use at least {0} iterations.".format(MIN_ITERATIONS))
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "{0}${1}${2}${3}".format(HASH_ALGORITHM, iterations, salt.hex(), digest.hex())


def verify_password(password, stored_hash):
    """Return True when the password matches. Never raises."""
    try:
        algorithm, iterations_text, salt_text, digest_text = str(stored_hash).split("$")
        iterations = int(iterations_text)
    except (ValueError, TypeError):
        return False
    if algorithm != HASH_ALGORITHM or iterations < 1 or not salt_text or not digest_text:
        return False
    if _is_hex(salt_text) and _is_hex(digest_text):
        try:
            salt = bytes.fromhex(salt_text)
            expected = bytes.fromhex(digest_text)
        except ValueError:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, iterations)
        return hmac.compare_digest(digest, expected)
    return _verify_base64(password, salt_text, digest_text, iterations)


def normalize_username(username):
    return str(username or "").strip().lower()


def _is_hex(text):
    if len(text) % 2:
        return False
    try:
        bytes.fromhex(text)
    except ValueError:
        return False
    return True


def _verify_base64(password, salt, digest, iterations):
    import base64

    calculated = hashlib.pbkdf2_hmac(
        "sha256",
        str(password).encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    encoded = base64.b64encode(calculated).decode("ascii")
    return hmac.compare_digest(encoded, digest)
