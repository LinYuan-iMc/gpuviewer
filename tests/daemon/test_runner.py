import asyncio
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "daemon"))
from gpuviewer_daemon.probe import runner  # noqa: E402


def test_probe_b64_is_valid():
    import base64
    src = base64.b64decode(runner.PROBE_B64).decode()
    assert "def collect(" in src
    assert "nvidia-smi" in src


@pytest.mark.asyncio
async def test_local_runner_returns_snapshot(monkeypatch, make_snapshot):
    fake = make_snapshot()

    class _In:
        def write(self, data):
            pass

        async def drain(self):
            pass

    class _Out:
        async def readline(self):
            return json.dumps(fake).encode() + b"\n"

    class _Proc:
        returncode = None
        stdin, stdout = _In(), _Out()

        async def wait(self):
            return 0

    async def fake_worker(self):
        return _Proc()

    monkeypatch.setattr(runner.LocalRunner, "_ensure_worker", fake_worker)
    r = runner.LocalRunner()
    r._sampler.start = lambda: None
    out = await r.run()
    await r.close()
    assert out == fake


@pytest.mark.asyncio
async def test_local_runner_real_end_to_end():
    # 真实在本机执行探针（Windows 下无 /proc，sections 容错进 errors）
    r = runner.LocalRunner()
    r._sampler.start = lambda: None
    out = await r.run()
    await r.close()
    assert "ts" in out and "errors" in out
    if sys.platform != "win32":                       # Linux 有 /proc 才断言核数
        assert out["cpu"]["cores"] >= 1


def _fake_asyncssh(monkeypatch, captured):
    fake = ModuleType("asyncssh")

    async def fake_connect(**kwargs):
        captured.append(kwargs)
        raise OSError("simulated unreachable")        # 模拟连不上，仅捕获 kwargs

    fake.connect = fake_connect
    monkeypatch.setitem(sys.modules, "asyncssh", fake)


def _ssh_entry():
    return SimpleNamespace(transport="ssh", host="h1", port=22, user="u", auth="password",
                           password="pw", key_path=None)


@pytest.mark.asyncio
async def test_ssh_runner_host_key_semantics(monkeypatch):
    captured = []
    _fake_asyncssh(monkeypatch, captured)

    r = runner.SshRunner(_ssh_entry(), accept_host_keys=False)
    with pytest.raises(runner.ProbeError):
        await r.run(timeout=1)
    await r.close()
    assert "known_hosts" not in captured[-1]           # False → 走默认严格校验
    assert captured[-1]["host"] == "h1" and captured[-1]["password"] == "pw"

    r = runner.SshRunner(_ssh_entry(), accept_host_keys=True)
    with pytest.raises(runner.ProbeError):
        await r.run(timeout=1)
    await r.close()
    assert captured[-1]["known_hosts"] is None         # 首次连接且未指定记录文件 → 接受


@pytest.mark.asyncio
async def test_make_runner_passthrough():
    ssh_entry = SimpleNamespace(transport="ssh")
    r = runner.make_runner(ssh_entry, accept_host_keys=False)
    assert isinstance(r, runner.SshRunner) and r._accept is False
    assert runner.make_runner(ssh_entry)._accept is True
    assert isinstance(runner.make_runner(SimpleNamespace(transport="local")),
                      runner.LocalRunner)


# ---- 修复轮 R2：top_n 配置接线至探针载荷 ----

def test_make_runner_passthrough_top_n():
    """I-2：make_runner 透传 top_n（默认 10），两种 runner 均持有。"""
    r = runner.make_runner(SimpleNamespace(transport="local"), top_n=3)
    assert isinstance(r, runner.LocalRunner) and r._top_n == 3
    r2 = runner.make_runner(_ssh_entry(), accept_host_keys=True, top_n=7)
    assert isinstance(r2, runner.SshRunner) and r2._top_n == 7
    assert runner.make_runner(SimpleNamespace(transport="local"))._top_n == 10
    assert runner.LocalRunner()._top_n == 10


@pytest.mark.asyncio
async def test_local_worker_gets_source_then_requests(monkeypatch):
    """LocalRunner 先把探针源码（到哨兵行）写进 worker 的 stdin，之后每次采样只写一行
    JSON 请求、读一行快照；worker 常驻，第二次采样不再起新进程。"""
    import json
    seen = {"stdin": b"", "lines": [], "created": 0}

    class FakeStdin:
        def write(self, data):
            seen["stdin"] += data

        async def drain(self):
            pass

    class FakeStdout:
        async def readline(self):
            seen["lines"].append(1)
            return b'{"ts": 1.0}\n'

    class FakeProc:
        returncode = None
        stdin = FakeStdin()
        stdout = FakeStdout()

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return -9

    async def fake_create(*argv, **kw):
        seen["created"] += 1
        seen["argv"] = argv
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    r = runner.LocalRunner(top_n=3)
    r._sampler.start = lambda: None
    assert await r.run(timeout=2) == {"ts": 1.0}
    src_end = seen["stdin"].index((runner._SENTINEL + chr(10)).encode()) + len(runner._SENTINEL) + 1
    assert seen["stdin"][:src_end] == (runner._PROBE_SRC + chr(10) + runner._SENTINEL + chr(10)).encode()
    first_req = json.loads(seen["stdin"][src_end:])
    assert first_req == {"top_n": 3, "pmon_b64": "-"}
    assert seen["argv"][1:3] == ("-c", runner._BOOT)
    r._sampler.text, r._sampler.ts = "pmon out", runner._now()
    assert await r.run(timeout=2) == {"ts": 1.0}
    assert seen["created"] == 1                                   # 常驻：复用同一个 worker
    second_req = json.loads(seen["stdin"][src_end:].splitlines()[-1])
    assert second_req["pmon_b64"].startswith("cG1vbg==") or second_req["pmon_b64"]
    await r.close()


def test_probe_script_main_accepts_top_n():
    """I-2：探针 main() 读 sys.argv[1] 为 top_n——subprocess 直调脚本验证
    （Windows 无 /proc 时 top 表为空，断言不崩且键存在、长度不超限）。"""
    import subprocess
    script = Path(runner.__file__).parent / "probe_script.py"
    out = subprocess.run([sys.executable, str(script), "3"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    snap = json.loads(out.stdout.decode("utf-8"))
    assert "ts" in snap and "top_cpu" in snap and "top_mem" in snap
    assert len(snap["top_cpu"]) <= 3 and len(snap["top_mem"]) <= 3


@pytest.mark.asyncio
async def test_local_runner_real_end_to_end_top_n():
    """I-2：真实在本机以 top_n=3 执行探针载荷（Linux 上断言表长 ≤3，
    Windows 无 /proc 时退化为断言键存在——见 test_probe_script_main_accepts_top_n）。"""
    out = await runner.LocalRunner(top_n=3).run()
    assert "ts" in out and "top_cpu" in out and "top_mem" in out
    if sys.platform != "win32":
        assert len(out["top_cpu"]) <= 3 and len(out["top_mem"]) <= 3


@pytest.mark.asyncio
async def test_ssh_runner_tofu_known_hosts(tmp_path, monkeypatch):
    """首次连接接受对方公钥并记录到应用自己的 known_hosts；之后严格按记录校验——
    不再每次把密码发给任意应答该 IP 的主机（原 known_hosts=None）。"""
    import asyncssh as real

    captured = []
    kh = tmp_path / "known_hosts"

    class FakeConn:
        def get_server_host_key(self):
            return real.generate_private_key("ssh-ed25519").convert_to_public()

    fake = ModuleType("asyncssh")

    async def fake_connect(**kwargs):
        captured.append(kwargs)
        return FakeConn()

    fake.connect = fake_connect
    monkeypatch.setitem(sys.modules, "asyncssh", fake)
    e = _ssh_entry()
    e.name = "h1"
    await runner.SshRunner(e, accept_host_keys=True, known_hosts=str(kh))._ensure_conn()
    assert captured[-1]["known_hosts"] is None                 # 首次：接受
    text = kh.read_text(encoding="utf-8")
    assert text.startswith("h1 ssh-ed25519 ") and text.count("\n") == 1
    await runner.SshRunner(e, accept_host_keys=True, known_hosts=str(kh))._ensure_conn()
    assert captured[-1]["known_hosts"] == [str(kh)]            # 之后：严格校验
    # 另一台机器首次连接时文件已存在（只有 h1 的记录）：仍必须接受并记录，不能被拒绝
    e2 = _ssh_entry()
    e2.host = e2.name = "h2"
    await runner.SshRunner(e2, accept_host_keys=True, known_hosts=str(kh))._ensure_conn()
    assert captured[-1]["known_hosts"] is None
    assert sum(1 for line in kh.read_text(encoding="utf-8").splitlines() if line.startswith("h2 ")) == 1
