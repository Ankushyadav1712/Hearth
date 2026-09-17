import pytest


@pytest.fixture(autouse=True)
def hearth_home(tmp_path, monkeypatch):
    """Every test gets its own fake home; nothing touches the real ~/.hearth."""
    monkeypatch.setenv("HEARTH_HOME", str(tmp_path))
    return tmp_path
