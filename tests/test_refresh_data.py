from scripts import refresh_data


def test_refresh_data_exits_nonzero_when_any_region_fails(monkeypatch, capsys):
    def fail(_region):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr(refresh_data.cache, "_do_scrape", fail)
    assert refresh_data.main(["--region", "us"]) == 1
    output = capsys.readouterr().out
    assert "refresh failed for us" in output
    assert "regions that failed: us" in output


def test_refresh_data_exits_zero_when_regions_succeed(monkeypatch):
    calls = []
    monkeypatch.setattr(
        refresh_data.cache, "_do_scrape", lambda region: calls.append(region)
    )
    assert refresh_data.main(["--region", "us"]) == 0
    assert calls == ["us"]
