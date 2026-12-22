import os
import sys
from types import SimpleNamespace


def test_portable_uses_edge_for_legacy_http_association(server, tmp_path, monkeypatch):
    edge = tmp_path / "Microsoft/Edge/Application/msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.touch()
    class Key:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
    registry = SimpleNamespace(HKEY_CURRENT_USER=1, OpenKey=lambda *a: Key(),
                               QueryValueEx=lambda *a: ("IE.HTTP", 1))
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(server, "os", SimpleNamespace(
        name="nt", path=os.path, environ={"CLASSNOTE_CODE_ROOT": "app", "ProgramFiles(x86)": str(tmp_path)}))
    assert server._portable_modern_browser() == str(edge)
    registry.QueryValueEx = lambda *a: ("ChromeHTML", 1)
    assert server._portable_modern_browser() is None
