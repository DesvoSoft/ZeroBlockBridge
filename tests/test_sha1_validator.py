"""Tests for app/services/sha1_validator.py."""

import hashlib
from unittest.mock import patch

import requests

from app.services import sha1_validator
from app.services.sha1_validator import download_with_verification


def _writer(payload: bytes):
    def _stream(url, dest, timeout, progress_callback=None):
        with open(dest, "wb") as f:
            f.write(payload)
        return hashlib.sha1(payload).hexdigest()
    return _stream


def test_success_moves_part_file_into_place(tmp_path):
    dest = tmp_path / "mod.jar"
    with patch.object(sha1_validator, "stream_to_file", side_effect=_writer(b"data")):
        ok, path, err = download_with_verification("u", str(dest), hashlib.sha1(b"data").hexdigest())

    assert ok and path == str(dest) and err is None
    assert dest.read_bytes() == b"data"
    assert not (tmp_path / "mod.jar.part").exists()


def test_network_error_is_retried(tmp_path):
    dest = tmp_path / "mod.jar"
    calls = []

    def flaky(url, part, timeout, progress_callback=None):
        calls.append(part)
        if len(calls) < 3:
            with open(part, "wb") as f:
                f.write(b"trunc")
            raise requests.ConnectionError("dropped")
        return _writer(b"data")(url, part, timeout)

    with patch.object(sha1_validator, "stream_to_file", side_effect=flaky), \
            patch.object(sha1_validator.time, "sleep"):
        ok, _path, err = download_with_verification("u", str(dest))

    assert ok and err is None and len(calls) == 3
    assert dest.read_bytes() == b"data"


def test_failed_download_keeps_existing_file_intact(tmp_path):
    # A same-name mod update must not truncate the working jar.
    dest = tmp_path / "mod.jar"
    dest.write_bytes(b"working jar")

    def always_fails(url, part, timeout, progress_callback=None):
        with open(part, "wb") as f:
            f.write(b"trunc")
        raise requests.ConnectionError("dropped")

    with patch.object(sha1_validator, "stream_to_file", side_effect=always_fails), \
            patch.object(sha1_validator.time, "sleep"):
        ok, path, err = download_with_verification("u", str(dest), max_retries=2)

    assert not ok and path is None and "after 2 attempts" in err
    assert dest.read_bytes() == b"working jar"
    assert not (tmp_path / "mod.jar.part").exists()


def test_checksum_mismatch_never_reaches_final_path(tmp_path):
    dest = tmp_path / "mod.jar"
    with patch.object(sha1_validator, "stream_to_file", side_effect=_writer(b"evil")), \
            patch.object(sha1_validator.time, "sleep"):
        ok, _path, err = download_with_verification("u", str(dest), "0" * 40, max_retries=2)

    assert not ok and "corruption" in err
    assert not dest.exists() and not (tmp_path / "mod.jar.part").exists()


def test_disk_error_returns_tuple(tmp_path):
    dest = tmp_path / "mod.jar"
    with patch.object(sha1_validator, "stream_to_file", side_effect=PermissionError("locked")):
        ok, path, err = download_with_verification("u", str(dest))

    assert not ok and path is None and "Permission denied" in err
