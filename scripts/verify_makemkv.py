"""Check both MakeMKV downloads before the Docker build extracts either one."""

import hashlib
from pathlib import Path
import sys
import tarfile


# Update with MAKEMKV_VERSION using the vendor's release checksums.
# https://www.makemkv.com/download/makemkv-sha-2.1.0.txt
SHA256 = {
    "oss": "352123e47030b2445817900f4553940935e973490831e5bae10dc724903f3161",
    "bin": "4f8b9d23bca6721193faf65be88acfa02513a7a683cb4deaf87cf17170c51b79",
}


def verify(version: str) -> None:
    for part, installer in (("oss", "configure"), ("bin", "Makefile")):
        root = f"makemkv-{part}-{version}"
        path = Path(f"{root}.tar.gz")
        with path.open("rb") as download:
            digest = hashlib.file_digest(download, "sha256").hexdigest()
        if digest != SHA256[part]:
            raise SystemExit(
                f"{path}: SHA-256 mismatch (got {digest}). Check for a redirected "
                "release and verify MAKEMKV_VERSION and both pinned checksums."
            )

        required = f"{root}/{installer}"
        with tarfile.open(path, "r:gz") as archive:
            for entry in archive:
                if entry.name.split("/")[0] != root or ".." in entry.name.split("/"):
                    raise SystemExit(f"{path}: expected only {root}/, found {entry.name!r}")
            if required not in archive.getnames() or not archive.getmember(required).isfile():
                raise SystemExit(f"{path}: missing installer file {required}")
        print(f"Verified {path} SHA-256 and layout")


if __name__ == "__main__":
    verify(sys.argv[1])
