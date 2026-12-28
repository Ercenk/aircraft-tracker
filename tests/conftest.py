import pytest

import plane_alert


@pytest.fixture(autouse=True)
def offline_plane_alert(monkeypatch):
    """Keep the plane-alert refresh worker off the network unless a test opts in."""
    monkeypatch.setattr(plane_alert, "refresh_once", lambda halt: False)
