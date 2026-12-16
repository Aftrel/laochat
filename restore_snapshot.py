"""Restore an authorized snapshot to a new private folder outside the checkout."""
import argparse
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import zipfile

import pyrage

ROOT = Path(__file__).resolve().parent
DIGEST = "fb187a056a9db3914f90955c035fc1aaf2a85946579e999065dc3c29948eeebc"


def restore(identity, destination):
    target = destination.resolve()
    if target == ROOT or ROOT in target.parents or target.exists():
        raise ValueError("Choose a new private folder outside this checkout")
    blob = b"".join((ROOT / "vault" / f"snapshot.age.{n:03}").read_bytes() for n in range(1, 5))
    if hashlib.sha256(blob).hexdigest() != DIGEST:
        raise ValueError("Ciphertext digest mismatch")
    key = pyrage.x25519.Identity.from_str(identity.read_text("ascii").strip())
    with zipfile.ZipFile(io.BytesIO(pyrage.decrypt(blob, [key]))) as archive:
        hashes = json.loads(archive.read("manifest.json"))["sha256"]
        if set(archive.namelist()) != set(hashes) | {"manifest.json"}:
            raise ValueError("Invalid manifest")
        for name, digest in hashes.items():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name:
                raise ValueError("Unexpected path")
            data = archive.read(name)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("File digest mismatch")
            if name.endswith(".sqlite3"):
                with closing(sqlite3.connect(":memory:")) as db:
                    db.deserialize(data)
                    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchall():
                        raise ValueError("Database validation failed")
        target.mkdir(mode=0o700)
        for name in [*hashes, "manifest.json"]:
            output = target / name
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as stream:
                stream.write(archive.read(name))
    print("Snapshot verified and extracted.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("identity", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    restore(args.identity, args.destination)
