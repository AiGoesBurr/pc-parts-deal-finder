"""Generate a VAPID public/private key pair for browser Web Push.

Usage:
  python scripts/generate_vapid_keys.py

Copy the two output lines into the Render environment (or a local .env).
The private key is a secret. Do not commit it.
"""

import base64

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def main():
    vapid = Vapid()
    vapid.generate_keys()
    private = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
    public = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    print("VAPID_PRIVATE_KEY=" + b64(private))
    print("VAPID_PUBLIC_KEY=" + b64(public))


if __name__ == "__main__":
    main()
