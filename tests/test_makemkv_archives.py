"""Exercise the Docker build checks with small, offline archives."""

import hashlib
from pathlib import Path
import tarfile

import pytest

from scripts import verify_makemkv


def archive(part, *names):
    path = Path(f"makemkv-{part}-1.2.3.tar.gz")
    with tarfile.open(path, "w:gz") as tar:
        for name in names:
            entry = tarfile.TarInfo(name)
            if name.endswith("/"):
                entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def pins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    hashes = {
        "oss": archive("oss", "makemkv-oss-1.2.3/configure"),
        "bin": archive("bin", "makemkv-bin-1.2.3/Makefile"),
    }
    monkeypatch.setattr(verify_makemkv, "SHA256", hashes)
    return hashes


def test_matching_pair(pins):
    verify_makemkv.verify("1.2.3")


@pytest.mark.parametrize("part", ["oss", "bin"])
def test_changed_download_rejected(pins, part):
    archive(part, f"makemkv-{part}-9.9.9/configure")
    with pytest.raises(SystemExit, match=rf"makemkv-{part}-1.2.3.*SHA-256"):
        verify_makemkv.verify("1.2.3")


@pytest.mark.parametrize("part, names, error", [
    ("oss", ["makemkv-oss-9.9.9/configure"], "9.9.9"),
    ("bin", ["makemkv-bin-1.2.3/Makefile", "unexpected/file"], "unexpected"),
    ("bin", ["makemkv-bin-1.2.3/Makefile", "makemkv-bin-1.2.3/../other"], "other"),
    ("oss", ["makemkv-oss-1.2.3/configure/"], "missing installer"),
    ("oss", ["makemkv-oss-1.2.3/readme"], "configure"),
    ("bin", [], "Makefile"),
])
def test_bad_layout_even_with_matching_hash(pins, part, names, error):
    pins[part] = archive(part, *names)
    with pytest.raises(SystemExit, match=rf"makemkv-{part}-1.2.3.*{error}"):
        verify_makemkv.verify("1.2.3")
