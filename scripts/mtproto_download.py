"""Private Work-side receiver. Feed validated MTProto part JSON, never a credential.

Use a new private directory per target. Only original bytes and integrity metadata
are retained locally. A restart can enumerate missing blocks without a Gate token.
"""

import base64
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

UNIT = 128 * 1024


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_once(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != data:
                raise ValueError("conflicting local data") from None
    finally:
        os.unlink(tmp.name)


class Receiver:
    def __init__(self, folder, account, version, size):
        if account not in ("RU", "BY") or not re.fullmatch("[0-9a-f]{64}", version):
            raise ValueError("invalid binding")
        if type(size) is not int or not 0 < size <= 4 * 1024**3:
            raise ValueError("invalid size")
        self.folder = Path(folder)
        self.folder.mkdir(mode=0o700, exist_ok=True)
        if self.folder.is_symlink() or self.folder.stat().st_mode & 0o077:
            raise ValueError("use a private directory")
        self.meta = {"account": account, "version": version, "size": size}
        write_once(self.folder / "binding", json.dumps(self.meta, sort_keys=True).encode())
        self.size = size

    def put(self, part):
        if not self.meta.items() <= part.items():
            raise ValueError("different source")
        start = part["offset"]
        if type(start) is not int or start % UNIT or not 0 <= start < self.size:
            raise ValueError("invalid offset")
        if len(part["data"]) > 4 * ((8 * UNIT + 2) // 3):
            raise ValueError("oversized part")
        data = base64.b64decode(part["data"], validate=True)
        end = start + len(data)
        if (not data or end > self.size or len(data) > 8 * UNIT
                or (end != self.size and len(data) % UNIT)
                or part["length"] != len(data) or part["sha256"] != digest(data)
                or part["eof"] is not (end == self.size)
                or part["next_offset"] != (None if end == self.size else end)):
            raise ValueError("invalid part")
        for pos in range(0, len(data), UNIT):
            block = data[pos:pos + UNIT]
            write_once(self.folder / str(start + pos), digest(block).encode() + block)

    def read(self, offset):
        block = self.folder / str(offset)
        if block.is_symlink():
            raise ValueError("unexpected link")
        raw = block.read_bytes()
        data = raw[64:]
        if len(data) != min(UNIT, self.size - offset) or digest(data).encode() != raw[:64]:
            raise ValueError("damaged block")
        return data

    def missing(self):
        for pos in range(0, self.size, UNIT):
            try:
                self.read(pos)
            except FileNotFoundError:
                yield pos

    def finish(self, target, expected):
        path = Path(target)
        checksum = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                for pos in range(0, self.size, UNIT):
                    data = self.read(pos)
                    checksum.update(data)
                    tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                if expected and checksum.hexdigest() != expected:
                    raise ValueError("original checksum mismatch")
                os.link(tmp.name, path)
            finally:
                os.unlink(tmp.name)
        return checksum.hexdigest()


if __name__ == "__main__":
    # Arguments are local paths and non-secret metadata. File names never come from Telegram.
    action, directory, account, version, size, *args = sys.argv[1:]
    receiver = Receiver(directory, account, version, int(size))
    if action == "put":
        for line in sys.stdin.buffer:
            receiver.put(json.loads(line))
            print("ok", flush=True)
    elif action == "missing":
        print(json.dumps(list(receiver.missing())))
    elif action == "finish":
        print(receiver.finish(args[0], args[1] if len(args) > 1 else None))
    else:
        raise ValueError("expected put, missing or finish")
