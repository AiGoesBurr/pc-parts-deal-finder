import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from scripts import watch_newegg_downloads as watcher


def test_is_candidate(tmp_path):
    good = tmp_path / "newegg_desktop-memory_1.csv"
    good.write_text("x")
    pcpp = tmp_path / "pcpartpicker_cpu_1.csv"
    pcpp.write_text("x")
    assert watcher.is_candidate(good)
    assert watcher.is_candidate(pcpp)
    assert not watcher.is_candidate(tmp_path / "other.csv")
    assert not watcher.is_candidate(tmp_path / "newegg_file.txt")
    assert not watcher.is_candidate(tmp_path / "newegg_file.csv.crdownload")


def test_importer_for(tmp_path):
    assert watcher.importer_for(tmp_path / "newegg_cpu_1.csv")[1] == "newegg"
    assert watcher.importer_for(tmp_path / "pcpartpicker_cpu_1.csv")[0].name == "import_pcpp.py"
    assert watcher.importer_for(tmp_path / "pcpartpicker_memory_1.csv")[0].name == "import_modern_parts.py"
    assert watcher.importer_for(tmp_path / "pcpartpicker_video-card_1.csv")[0].name == "import_pcpp.py"
    assert watcher.importer_for(tmp_path / "pcpartpicker_case_1.csv")[0].name == "import_modern_parts.py"
    assert watcher.importer_for(tmp_path / "pcpartpicker_monitor_1.csv") == (None, None)


def test_scan_folder(tmp_path):
    a = tmp_path / "newegg_a.csv"
    b = tmp_path / "newegg_b.csv"
    c = tmp_path / "pcpartpicker_cpu_1.csv"
    other = tmp_path / "other.csv"
    a.write_text("x")
    b.write_text("x")
    c.write_text("x")
    other.write_text("x")
    assert {p.name for p in watcher.scan_folder(tmp_path)} == {
        "newegg_a.csv", "newegg_b.csv", "pcpartpicker_cpu_1.csv"}


def test_select_initial(tmp_path):
    old = tmp_path / "newegg_old.csv"
    new = tmp_path / "newegg_new.csv"
    old.write_text("x")
    new.write_text("x")
    now = time.time()
    os.utime(old, (now - 3600, now - 3600))
    os.utime(new, (now, now))

    assert watcher.select_initial([old, new], since_minutes=10, process_existing=False) == [new]
    assert set(watcher.select_initial([old, new], since_minutes=10, process_existing=True)) == {old, new}


def test_unique_destination(tmp_path):
    source = tmp_path / "newegg_x.csv"
    source.write_text("x")
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / source.name).write_text("existing")
    destination = watcher.unique_destination(archive, source)
    assert destination != archive / source.name
    assert destination.name.startswith("newegg_x_")
    assert destination.suffix == ".csv"


def test_image_csv_routes_to_the_image_collector(tmp_path):
    path = tmp_path / "images_newegg_product_20261130-120000.csv"
    path.write_text("name,image_url\n", encoding="utf-8")
    assert watcher.is_candidate(path)
    assert watcher.importer_for(path) == (watcher.IMPORTER_IMAGES, "images")


def test_process_ready_dry_run(tmp_path):
    path = tmp_path / "newegg_ready.csv"
    path.write_text("Name,Price\n")
    stat = path.stat()
    args = SimpleNamespace(
        downloads=tmp_path, archive=tmp_path / "archive", failed=tmp_path / "failed",
        settle=0, dry_run=True,
    )
    known = {path}
    pending = {path: (stat.st_size, stat.st_mtime)}

    assert watcher.process_ready(known, pending, args) == 1
    assert path.exists()
    assert not pending
