'''
This contains functions to hash, sign, and verify.

The per-item hash lives here, in ONE place, because both sides need it: main.py signs
with it and verify.py re-derives it. When the two were written out separately they could
drift apart, and any drift breaks every signature.
'''

import hashlib
import json

# Version stamped into every record we hash. A record without it was written by an older
# build whose format is no longer accepted (see verify.py for the message shown).
HASH_VERSION = 2


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def canonical_json(obj) -> str:
    """Same value in, same text out, every time.

    Keys are sorted (recursively, so a nested model_params always serialises the same
    way) and all padding whitespace is dropped. This is what RFC 8785 describes, kept to
    the standard library so the downloadable verify kit needs nothing but `cryptography`.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def item_hash(timestamp: str, model: str, model_params: dict, prompt: str,
              output: str, file_hashes, pdf_mode=None) -> str:
    """The hash a receipt's signature covers for one request.

    Everything that shapes the answer is inside it: the sampling settings
    (model_params) and how a PDF was handed to the model (pdf_mode), not just the
    prompt and the reply. Editing any of them in a published record now breaks
    verification.

    The fields are hashed as a JSON object rather than joined with a separator. Joining
    was ambiguous: a "|" typed inside a prompt was indistinguishable from the "|" between
    fields, so prompt="a|b", output="c" hashed the same as prompt="a", output="b|c" and
    one signature backed both readings. JSON quotes every value, so the boundaries are
    explicit.

    Attached files contribute only their sorted content hashes; the file text itself is
    never part of the record.
    """
    payload = {
        "v": HASH_VERSION,
        "timestamp": timestamp,
        "model": model,
        "model_params": model_params or {},
        "pdf_mode": pdf_mode,          # None when no PDF was attached
        "prompt": prompt,
        "output": output,
        "files": sorted(file_hashes or []),
    }
    return sha256_bytes(canonical_json(payload).encode("utf-8"))

# Signatures are ML-DSA-87 (FIPS 204), the post-quantum signature standard, at its highest
# security level. The private key file holds the 32-byte seed the key is derived from; the
# public key file holds the raw 2,592-byte public key. A signature is 4,627 bytes.
SIGNATURE_ALGORITHM = "ML-DSA-87"
SK_FILE = "witness_sk.mldsa87"
PK_FILE = "witness_pk.mldsa87"


_OLD_CRYPTOGRAPHY = ("ML-DSA signatures need the cryptography package, version 48 or newer. "
                     "Update it with  pip install -U cryptography")


def _mldsa():
    try:
        from cryptography.hazmat.primitives.asymmetric import mldsa
        return mldsa
    except ImportError:
        raise RuntimeError(_OLD_CRYPTOGRAPHY) from None


def _load(make, raw):
    from cryptography.exceptions import UnsupportedAlgorithm
    try:
        return make(raw)
    except UnsupportedAlgorithm:
        raise RuntimeError(_OLD_CRYPTOGRAPHY) from None


def load_sk(path=f"keys/{SK_FILE}"):
    with open(path, "rb") as f:
        raw = f.read()
    return _load(_mldsa().MLDSA87PrivateKey.from_seed_bytes, raw)

def load_pk(path=f"keys/{PK_FILE}"):
    with open(path, "rb") as f:
        raw = f.read()
    return _load(_mldsa().MLDSA87PublicKey.from_public_bytes, raw)

def sign_hexhash(sk, hexhash: str) -> str:
    sig = sk.sign(bytes.fromhex(hexhash))
    return sig.hex()

def verify_hexhash(pk, hexhash: str, sig_hex: str) -> bool:
    try:
        pk.verify(bytes.fromhex(sig_hex), bytes.fromhex(hexhash))
        return True
    except Exception:
        return False

def sign_data(sk, data: bytes):
    h = sha256_bytes(data)
    sig_hex = sign_hexhash(sk, h)
    return h, sig_hex

def verify_data(pk, data: bytes, sig_hex: str) -> bool:
    h = sha256_bytes(data)
    return verify_hexhash(pk, h, sig_hex)
