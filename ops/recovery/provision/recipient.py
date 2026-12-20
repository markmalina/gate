"""One-time age provisioning outside the backup service. No network or console secrets."""

import argparse
import hashlib
import hmac
import os
import secrets
import stat
import sys
from pathlib import Path

import pyrage


def directory(path: Path) -> int:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise ValueError("private directory required")
    return fd


def new_file(path: Path, data: bytes) -> None:
    parent = directory(path.parent)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(path.name, flags, 0o600, dir_fd=parent), "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.fsync(parent)
    finally:
        os.close(parent)


def create(path: Path) -> str:
    """Return only the digest for independent custody verification."""
    raw = (str(pyrage.x25519.Identity.generate()) + "\n").encode("ascii")
    new_file(path, raw)
    return hashlib.sha256(raw).hexdigest()


def read_verified(path: Path, digest: str):
    parent = directory(path.parent)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as src:
            info = os.fstat(src.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
                or not 1 <= info.st_size <= 256
            ):
                raise ValueError("unsafe input")
            raw = src.read(257)
    finally:
        os.close(parent)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
        raise ValueError("custody mismatch")
    identity = pyrage.x25519.Identity.from_str(raw.decode("ascii").strip())
    if raw != (str(identity) + "\n").encode("ascii"):
        raise ValueError("noncanonical identity")
    challenge = secrets.token_bytes(64)
    sealed = pyrage.encrypt(challenge, [identity.to_public()])
    if not hmac.compare_digest(challenge, pyrage.decrypt(sealed, [identity])):
        raise ValueError("round trip failed")
    return identity


def publish_recipient(path: Path, digest: str, dest: Path) -> None:
    public = read_verified(path, digest).to_public()
    new_file(dest, (str(public) + "\n").encode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("create").add_argument("path", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("path", type=Path)
    verify.add_argument("sha256")
    verify.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.action == "create":
        print(create(args.path))
    else:
        publish_recipient(args.path, args.sha256, args.destination)
        print("verified")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception:
        sys.exit("Recovery provisioning refused. Check file, custody digest and permissions.")
