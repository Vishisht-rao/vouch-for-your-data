import os
from cryptography.hazmat.primitives.asymmetric import mldsa

import pcc

# Makes a new ML-DSA-87 keypair. The private key file holds the 32-byte seed the key is
# derived from; keep it secret. The public key file is what verifiers check signatures with.
def main():
    sk = mldsa.MLDSA87PrivateKey.generate()
    sk_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), pcc.SK_FILE)
    pk_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), pcc.PK_FILE)

    with open(sk_path, "wb") as f:
        f.write(sk.private_bytes_raw())
    print(f"Wrote secret key to {sk_path}")

    with open(pk_path, "wb") as f:
        f.write(sk.public_key().public_bytes_raw())
    print(f"Wrote public key to {pk_path}")

if __name__ == "__main__":
    main()
