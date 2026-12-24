from dataclasses import replace

import pytest

from tv_cast import cast, hls, media, progress


@pytest.fixture(autouse=True)
def _fresh_globals(monkeypatch, tmp_path):
    # One failing test must not leave library entries that fail the next one.
    monkeypatch.setattr(media, "_library", {})
    # Tests must never touch the real watch history in ~/.local/state.
    monkeypatch.setattr(progress, "store", progress.Progress(tmp_path / "progress.json"))
    # Autoplay starts a thread that scans the real library; tests that need it turn it on.
    monkeypatch.setattr(cast, "settings", replace(cast.settings, autoplay=False))
    monkeypatch.setattr(hls, "settings", replace(hls.settings, cache_dir=tmp_path / "cache"))
