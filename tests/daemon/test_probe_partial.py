"""探针的部分结果：nvidia-smi 超时不得拖垮整份快照。

背景（2026-12-02 线上）：L40 负载 30~55 时三个 nvidia-smi 一起变慢，各自等 6s
串行最坏 18s；外层 10s 超时一到，连已经读好的 CPU/内存/网络也一起作废，
daemon 标离线、客户端横幅闪现、历史曲线出现缺口——每小时数次。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "daemon"))
import gpuviewer_daemon.probe.probe_script as probe  # noqa: E402
import gpuviewer_daemon.probe.runner as runner  # noqa: E402

FIX = Path(__file__).parents[1] / "fixtures" / "proc"


class _Hanging:
    """永不结束的 nvidia-smi：communicate 到点抛 TimeoutExpired，kill 只做记录。"""

    def __init__(self):
        self.timeouts = []
        self.killed = False

    def communicate(self, timeout=None):
        self.timeouts.append(timeout)
        raise subprocess.TimeoutExpired("nvidia-smi", timeout)

    def kill(self):
        self.killed = True


def test_nvidia_timeout_keeps_host_data(monkeypatch):
    procs = (_Hanging(), _Hanging(), _Hanging())
    monkeypatch.setattr(probe, "_nvidia_launch", lambda base, want_pmon=True: procs)
    snap = probe.collect(str(FIX), interval=0, top_n=3)
    assert "nvidia-smi gpu: timeout" in snap["errors"]
    assert snap["gpus"] == [] and snap["gpu_processes"] == []
    assert snap["cpu"].get("cores"), "GPU 超时把主机数据也一起丢了"
    assert all(p.killed for p in procs), "超时的 nvidia-smi 没有被 kill"
    # 超时不算"跑了但没数据"——否则 daemon 会当成驱动未开 accounting，停跑 pmon 6 小时
    assert snap["pmon_ran"] is False


def test_nvidia_waits_share_one_budget(monkeypatch):
    """三路 nvidia-smi 共用 NVIDIA_BUDGET_S：第一路把预算耗尽，后面只剩最小值。
    对照：旧实现各等 6s（串行最坏 18s），本用例在旧实现下 seen == [6, 6, 6]。"""
    clock = [1000.0]
    real = time

    class _FakeTime:
        monotonic = staticmethod(lambda: clock[0])
        time = staticmethod(real.time)
        sleep = staticmethod(real.sleep)

    monkeypatch.setattr(probe, "time", _FakeTime)
    seen = []

    def fake_collect(proc, timeout=6):
        seen.append(round(max(0.05, timeout), 2))
        clock[0] += max(0.05, timeout)              # 假装等满了这段时间
        return "", True

    monkeypatch.setattr(probe, "_nvidia_collect", fake_collect)
    monkeypatch.setattr(probe, "_nvidia_launch", lambda base, want_pmon=True: (1, 2, 3))
    probe.collect(str(FIX), interval=0, top_n=3)
    assert len(seen) == 3
    assert probe.NVIDIA_BUDGET_S - 0.01 <= seen[0] <= probe.NVIDIA_BUDGET_S
    assert sum(seen) <= probe.NVIDIA_BUDGET_S + 0.2, "三路等待没有共用一个预算: %s" % seen


@pytest.mark.skipif(sys.platform == "win32", reason="进程组清理是 POSIX 语义")
async def test_local_runner_timeout_kills_children(tmp_path):
    """探针超时后，它派生的 nvidia-smi 一类子进程不能残留（否则继续抢驱动锁）。
    对照：旧实现只 proc.kill()，子进程 sleep 会存活。"""
    pid_file = tmp_path / "child.pid"
    code = ("import subprocess, time, pathlib\n"
            "p = subprocess.Popen(['sleep', '100'])\n"
            "pathlib.Path(%r).write_text(str(p.pid))\n"
            "time.sleep(100)\n" % str(pid_file))
    with pytest.raises(runner.ProbeError, match="timeout"):
        await runner.LocalRunner()._exec(code, timeout=1.5)
    pid = int(pid_file.read_text())
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    os.kill(pid, 9)
    pytest.fail("探针超时后子进程 sleep(%d) 仍存活——进程组没有被清理" % pid)
