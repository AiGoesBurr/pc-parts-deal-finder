from scrapers.prebuilt import _is_component, _is_prebuilt


def test_sama_aio_is_not_a_prebuilt():
    titles = [
        "360mm SAMA SM360 AIO Liquid CPU Cooler w/ LCD Display (Black) $49.99 + Free Shipping",
        "SAMA L40 240mm AIO Liquid CPU Cooler w/ ARGB PWM Fans (White) $29.99 + Free Shipping",
    ]
    for title in titles:
        assert _is_component(title), title
        assert not _is_prebuilt(title), title


def test_gaming_case_is_not_a_prebuilt():
    title = (
        "GAMDIAS E-ATX Mid-Tower Gaming PC Case with 3X 120mm ARGB Fans, "
        "Tempered Glass Side Panel, Swing Door, PSU Shroud, ATX Support, "
        "Desktop Computer Case for RGB Builds TALOS P1A $50"
    )
    assert _is_component(title)
    assert not _is_prebuilt(title)


def test_genuine_prebuilts_with_aio_specs_still_pass():
    titles = [
        (
            "Skytech Gaming PC Desktop, Ryzen 7 9800X3D, RX 9070 XT, 32GB RAM, "
            "1TB SSD, Windows 11, 360 ARGB AIO"
        ),
        (
            "CyberPowerPC Gaming PC: Ryzen 7 9800X3D, RX 9070 XT 16GB, X870E, "
            "32GB DDR5-6000, 2TB SSD, 360mm LCD AIO - $2,283.80 + Free Shipping"
        ),
        "Periphio Reaper Gaming PC 1080p Gaming Bundle - $899.97 (10% Off)",
    ]
    for title in titles:
        assert not _is_component(title), title
        assert _is_prebuilt(title), title
