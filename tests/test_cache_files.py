import gzip
import json
import os

from scripts import cache_files


def _write_plain(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_gz(path, payload):
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)


def test_find_cache_prefers_newer_gzip_over_older_plain(tmp_path):
    plain = tmp_path / "cache_us.json"
    gz = tmp_path / "cache_us.json.gz"
    _write_plain(plain, {"newer": False})
    _write_gz(gz, {"newer": True})
    os.utime(plain, (1000, 1000))
    os.utime(gz, (2000, 2000))
    assert cache_files.find_cache(tmp_path, "us") == str(gz)


def test_find_cache_prefers_newer_plain_over_older_gzip(tmp_path):
    plain = tmp_path / "cache_us.json"
    gz = tmp_path / "cache_us.json.gz"
    _write_plain(plain, {"newer": True})
    _write_gz(gz, {"newer": False})
    os.utime(plain, (2000, 2000))
    os.utime(gz, (1000, 1000))
    assert cache_files.find_cache(tmp_path, "us") == str(plain)
