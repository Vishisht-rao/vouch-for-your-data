'''
This contains functions to hash, sign, and verify.
'''

import hashlib

def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()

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


def load_sk(path=SK_FILE):
    with open(path, "rb") as f:
        raw = f.read()
    return _load(_mldsa().MLDSA87PrivateKey.from_seed_bytes, raw)

def load_pk(path=PK_FILE):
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
