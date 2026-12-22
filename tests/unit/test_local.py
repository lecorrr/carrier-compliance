"""Starting the local stack again after an update."""

import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts import local


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Processes of this test alone, stopped even when it fails."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(local, "STATE", tmp_path)
    monkeypatch.setattr(local, "FEDERAL_PORT", port)
    yield tmp_path
    local.down()


@pytest.mark.filterwarnings("ignore:subprocess:ResourceWarning")
def test_starting_again_replaces_the_federal_stand_in(state: Path) -> None:
    """After an update the running one would still answer with the code of the old version."""
    pid_file = state / "federal-stub.pid"
    local.start_federal_stub()
    first = pid_file.read_text()
    local.start_federal_stub()
    second = pid_file.read_text()
    assert "federal_stub" not in local._command_line(first)
    assert "federal_stub" in local._command_line(second)
    local.down()
    assert "federal_stub" not in local._command_line(second)
    assert not pid_file.exists()
