import os

import pytest

from swarmui_worker import swarm


@pytest.mark.parametrize("major", [0, 11, 12, 13, 14])
def test_only_matching_cudnn_is_visible(monkeypatch, major):
    monkeypatch.setattr(swarm, "_driver_major", lambda: major)
    monkeypatch.setattr(swarm.os.path, "isdir", lambda path: path == "/opt/cudnn")
    monkeypatch.setattr(swarm.os.path, "isfile", lambda path: path.replace("\\", "/") in {
        "/opt/cudnn/cuda12/lib/libcudnn.so.9", "/opt/cudnn/cuda13/lib/libcudnn.so.9"})
    env = {"LD_LIBRARY_PATH": "/driver"}
    child = swarm.child_env(env)
    expected = f"/opt/cudnn/cuda{major}/lib{os.pathsep}/driver" if major in (12, 13) else "/driver"
    assert child["LD_LIBRARY_PATH"] == expected
    assert env["LD_LIBRARY_PATH"] == "/driver"
