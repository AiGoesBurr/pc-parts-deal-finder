"""Read/write plain or gzipped cache snapshots used by the CSV importers."""
import gzip
import json
import os


def cache_names(region="us"):
    if region == "us":
        return ("cache_us.json", "cache.json", "cache_us.json.gz", "cache.json.gz")
    return (f"cache_{region}.json", f"cache_{region}.json.gz")


def existing_cache_paths(data_dir, region="us"):
    paths = []
    for name in cache_names(region):
        path = os.path.join(data_dir, name)
        if os.path.exists(path):
            paths.append(path)
    return paths


def find_cache(data_dir, region="us"):
    paths = existing_cache_paths(data_dir, region)
    if not paths:
        return None
    # Match cache.load_cache: use the newest snapshot. An older local plain JSON
    # must not shadow a newer committed .gz snapshot and roll back the dataset.
    def _mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0.0

    return max(paths, key=_mtime)


def load_json(path):
    if str(path).endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def write_json(path, payload, indent=None):
    """Write JSON or gzipped JSON atomically, preserving the target format."""
    path = str(path)
    temporary = path + ".tmp"
    if path.endswith(".gz"):
        with gzip.open(temporary, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            handle.flush()
    else:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(temporary, path)
