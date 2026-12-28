import sys

import pytest

from agent.v2.tools.bash import bash


class _FakeProc:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode

    async def communicate(self):
        return self._stdout, self._stderr

    def kill(self):
        return None


@pytest.mark.asyncio
async def test_bash_uses_powershell_on_windows(monkeypatch, tmp_path):
    calls = []

    async def _fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProc(stdout=b"ok")

    monkeypatch.setattr("agent.v2.tools.bash.is_windows_host", lambda: True)
    monkeypatch.setattr("agent.v2.tools.bash.confined_command", lambda argv, *args: argv)
    monkeypatch.setattr("agent.v2.tools.bash.asyncio.create_subprocess_exec", _fake_exec)

    result = await bash("Get-ChildItem", workspace_dir=tmp_path)

    assert result == "ok"
    assert calls
    args, kwargs = calls[0]
    assert args == ("powershell", "-NoProfile", "-Command", "Get-ChildItem")
    assert kwargs["cwd"] == str(tmp_path)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Windows uses PowerShell")
async def test_bash_uses_bash_syntax_elsewhere(tmp_path):
    result = await bash('[[ ab == a* ]] && echo "$BASH_VERSION in $PWD"', workspace_dir=tmp_path)

    assert " in " in result and result.strip().endswith(tmp_path.name)
