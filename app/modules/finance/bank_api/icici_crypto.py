"""
Encryption for ICICI Corporate API Suite (doc "APIGW-Account Services & Payments Suite v2.4", §6).

Two schemes, chosen per integration by ICICI:

  asymmetric  body = Base64(RSA/ECB/PKCS1(json, ICICI public cert)), sent as text/plain.
              The response comes back the same way, encrypted with OUR public cert.
  hybrid      one-time AES key (16 chars) + random 16-byte IV:
                encryptedKey  = Base64(RSA/ECB/PKCS1(aesKey, ICICI cert))
                encryptedData = Base64(AES/CBC/PKCS5(json, aesKey, iv))
              sent as a JSON envelope. In a response the IV is the first 16 bytes of
              Base64Decode(encryptedData) (or in the "iv" tag when that is filled).

Keys never leave this server: we encrypt with ICICI's certificate and decrypt with our
own private key. Nothing here logs payloads or keys.
"""

import base64
import json
import secrets
import string

from cryptography import x509
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import pkcs12

_PKCS1 = asym_padding.PKCS1v15()
_KEY_CHARS = string.ascii_letters + string.digits
_PKCS1_OVERHEAD = 11


class CibCryptoError(Exception):
    """A payload could not be encrypted or decrypted (wrong key, bad data)."""


# ── keys ──────────────────────────────────────────────────────────────────────

def load_public_key(data: bytes) -> RSAPublicKey:
    """ICICI's certificate (X.509, PEM or DER) or a bare PEM public key."""
    data = data.strip()
    for loader in (lambda d: x509.load_pem_x509_certificate(d).public_key(),
                   lambda d: x509.load_der_x509_certificate(d).public_key(),
                   serialization.load_pem_public_key):
        try:
            key = loader(data)
        except Exception:
            continue
        if isinstance(key, RSAPublicKey):
            return key
    raise CibCryptoError("Not an RSA certificate or public key")


def load_private_key(data: bytes, password: str | None = None) -> RSAPrivateKey:
    """Our private key: PEM (optionally encrypted) or a PKCS#12 (.p12/.pfx) bundle."""
    pwd = password.encode() if password else None
    try:
        key = serialization.load_pem_private_key(data, password=pwd)
    except Exception:
        try:
            key, _cert, _chain = pkcs12.load_key_and_certificates(data, pwd)
        except Exception as e:
            raise CibCryptoError("Could not read the private key (wrong file or password)") from e
    if not isinstance(key, RSAPrivateKey):
        raise CibCryptoError("Private key is not RSA")
    return key


# ── RSA (PKCS#1 v1.5, as ICICI's RSA/ECB/PKCS1Padding) ──────────────────────────

def rsa_encrypt(plain: bytes, public_key: RSAPublicKey) -> bytes:
    limit = public_key.key_size // 8 - _PKCS1_OVERHEAD
    if len(plain) > limit:
        raise CibCryptoError(f"Payload is {len(plain)} bytes; RSA can encrypt at most {limit}. Use hybrid encryption.")
    return public_key.encrypt(plain, _PKCS1)


def rsa_decrypt(cipher: bytes, private_key: RSAPrivateKey) -> bytes:
    """Decrypt one block, or several back-to-back blocks of the key's size."""
    size = private_key.key_size // 8
    if not cipher or len(cipher) % size:
        raise CibCryptoError("Encrypted data length does not match the private key")
    try:
        return b"".join(private_key.decrypt(cipher[i:i + size], _PKCS1) for i in range(0, len(cipher), size))
    except ValueError as e:
        raise CibCryptoError("RSA decryption failed (wrong private key?)") from e


# ── AES-CBC / PKCS5 ─────────────────────────────────────────────────────────────

def aes_cbc_encrypt(plain: bytes, key: bytes, iv: bytes) -> bytes:
    padder = sym_padding.PKCS7(128).padder()
    data = padder.update(plain) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data) + enc.finalize()


def aes_cbc_decrypt(cipher: bytes, key: bytes, iv: bytes) -> bytes:
    if len(key) not in (16, 24, 32) or len(iv) != 16 or not cipher or len(cipher) % 16:
        raise CibCryptoError("Bad AES key, IV or data length")
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    data = dec.update(cipher) + dec.finalize()
    try:
        unpadder = sym_padding.PKCS7(128).unpadder()
        return unpadder.update(data) + unpadder.finalize()
    except ValueError as e:
        raise CibCryptoError("AES decryption failed (wrong session key?)") from e


def _b64decode(value: str, what: str) -> bytes:
    try:
        return base64.b64decode("".join(str(value).split()), validate=True)
    except Exception as e:
        raise CibCryptoError(f"{what} is not valid Base64") from e


# ── asymmetric scheme ───────────────────────────────────────────────────────────

def asymmetric_encrypt(payload: bytes, bank_public_key: RSAPublicKey) -> str:
    return base64.b64encode(rsa_encrypt(payload, bank_public_key)).decode()


def asymmetric_decrypt(body: str, private_key: RSAPrivateKey) -> bytes:
    return rsa_decrypt(_b64decode(body, "Response"), private_key)


# ── hybrid scheme ───────────────────────────────────────────────────────────────

def new_session_key(length: int = 16) -> bytes:
    """ICICI: 'randomly generated string of length 16 (OR 32)', used as the AES key bytes."""
    if length not in (16, 32):
        raise ValueError("session key length must be 16 or 32")
    return "".join(secrets.choice(_KEY_CHARS) for _ in range(length)).encode()


def hybrid_encrypt(payload: bytes, bank_public_key: RSAPublicKey, service: str = "",
                   request_id: str = "", session_key: bytes | None = None, iv: bytes | None = None) -> dict:
    """Build the request envelope. The IV goes in the "iv" tag (ICICI's recommended option)."""
    key = session_key or new_session_key()
    iv = iv or secrets.token_bytes(16)
    return {
        "requestId": request_id,
        "service": service,
        "encryptedKey": base64.b64encode(rsa_encrypt(key, bank_public_key)).decode(),
        "oaepHashingAlgorithm": "NONE",
        "iv": base64.b64encode(iv).decode(),
        "encryptedData": base64.b64encode(aes_cbc_encrypt(payload, key, iv)).decode(),
        "clientInfo": "",
        "optionalParam": "",
    }


def _session_key_from(raw: bytes) -> bytes:
    # ICICI keys are 16 or 32 characters; 24 bytes is what a Base64-wrapped 16-byte key looks like
    if len(raw) in (16, 32):
        return raw
    # the doc's formula wraps the key in Base64 in some places; accept that form too
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception:
        decoded = b""
    if len(decoded) in (16, 24, 32):
        return decoded
    raise CibCryptoError("Decrypted session key has an unexpected length")


def hybrid_decrypt(envelope: dict, private_key: RSAPrivateKey) -> bytes:
    """Decrypt a hybrid envelope (field names matched case-insensitively)."""
    env = {str(k).lower(): v for k, v in envelope.items()}
    if not env.get("encryptedkey") or not env.get("encrypteddata"):
        raise CibCryptoError("Envelope has no encryptedKey / encryptedData")
    if str(env.get("oaephashingalgorithm") or "NONE").upper() != "NONE":
        raise CibCryptoError("Only oaepHashingAlgorithm NONE (RSA/ECB/PKCS1) is supported")

    key = _session_key_from(rsa_decrypt(_b64decode(env["encryptedkey"], "encryptedKey"), private_key))
    data = _b64decode(env["encrypteddata"], "encryptedData")
    if env.get("iv"):
        iv, cipher = _b64decode(env["iv"], "iv"), data
    else:
        iv, cipher = data[:16], data[16:]
    plain = aes_cbc_decrypt(cipher, key, iv)

    # The doc also shows a Base64 layer around the decrypted response; accept both forms.
    if plain.lstrip()[:1] not in (b"{", b"["):
        try:
            unwrapped = base64.b64decode(plain, validate=True)
            if unwrapped.lstrip()[:1] in (b"{", b"["):
                return unwrapped
        except Exception:
            pass
    return plain


def is_hybrid_envelope(obj) -> bool:
    return isinstance(obj, dict) and any(str(k).lower() == "encryptedkey" for k in obj)


def to_json_bytes(payload: dict) -> bytes:
    """Compact JSON, as ICICI expects."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
