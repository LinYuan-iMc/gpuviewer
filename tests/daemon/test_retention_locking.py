"""保留任务：不得整体持锁 / 清理走时间索引 / 分批删除精确。

背景（2026-12-02 定案）：每小时聚合清理任务从头到尾持有 storage 锁。平时库页
都在缓存里、几秒跑完；一旦缓存被挤掉、盘 I/O 又被同机训练任务抢占，四表全表
扫描实测 103s（夜间 4~9 分钟），期间三台机器的采样写入全部排队——"接口毫秒级
响应、数据却几分钟不更新"。部署后 16 小时内仍发生 5 次三机同步停摆，起点恰为
"上次结束 + 60 分钟"。
"""
import logging
import sqlite3
import threading
import time

import pytest
from gpuviewer_daemon import storage as st
from gpuviewer_daemon.storage import Storage

RAW_TABLES = ("samples", "gpu_samples", "net_samples", "disk_samples")
AGG_TABLES = tuple(t + "_agg" for t in RAW_TABLES)
NOW = 2_000_000.0


def _snap(ts):
    return {"ts": ts, "cpu": {}, "memory": {}, "host": {}, "gpus": [], "gpu_processes": [],
            "net": [], "disks": [], "top_cpu": [], "top_mem": []}


def _fill(s, server, tss):
    for ts in tss:
        s.write_snapshot(server, _snap(ts), {})


def _plan(s, sql, args=()):
    return " | ".join(r[3] for r in s._db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())


# ---------------------------------------------------------------- 走索引
def test_prune_lookup_uses_ts_index(tmp_path):
    """清理的定位子查询必须走 (table).ts 索引——没有它，分批删除会退化成
    "每批一次全表扫描"，比原来还糟。原始表与聚合表都要有。"""
    s = Storage(tmp_path / "t.db")
    try:
        for t in RAW_TABLES + AGG_TABLES:
            plan = _plan(s, "SELECT rowid FROM %s WHERE ts < ? LIMIT 5000" % t, (NOW,))
            assert "SCAN" not in plan, "%s 未走索引: %s" % (t, plan)
            assert "INDEX" in plan, "%s 查询计划异常: %s" % (t, plan)
    finally:
        s.close()


def test_server_ids_seek_not_full_scan(tmp_path):
    """server 列表沿索引逐个 seek（O(服务器数)），不做全索引扫描。"""
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "b", [NOW])
        _fill(s, "a", [NOW - 1, NOW - 2])
        _fill(s, "c", [NOW - 3])
        plan = _plan(s, "SELECT server_id FROM samples WHERE server_id > ? "
                        "ORDER BY server_id LIMIT 1", ("",))
        assert "SCAN" not in plan, plan
        assert s._server_ids() == ["a", "b", "c"]
    finally:
        s.close()


# ---------------------------------------------------------------- 分批删除
def test_prune_is_batched_and_exact(tmp_path, monkeypatch):
    """跨多个批次删除：恰好删掉过期的，新的一行不动；批间确有让步。"""
    monkeypatch.setattr(st, "_PRUNE_BATCH", 7)
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(50)])      # 50 行过期
        _fill(s, "a", [NOW - 3600 + i for i in range(5)])            # 5 行保留
        yields = []
        monkeypatch.setattr(s, "_yield_between_batches", lambda: yields.append(1))
        s.aggregate_and_prune(NOW)
        left = s._db.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        assert left == 5
        assert s._db.execute("SELECT MIN(ts) FROM samples").fetchone()[0] >= NOW - 3600
        assert len(yields) >= 6                           # 50/7 → 至少 7 批，批间让步
    finally:
        s.close()


def test_prune_stops_when_more_than_one_batch_remains(tmp_path, monkeypatch):
    """剩余行数恰为批大小整数倍时不能漏删，也不能死循环。"""
    monkeypatch.setattr(st, "_PRUNE_BATCH", 10)
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(20)])      # 恰 2 批
        s.aggregate_and_prune(NOW)
        assert s._db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 0
    finally:
        s.close()


# ---------------------------------------------------------------- 不整体持锁
def test_sampling_writes_interleave_during_retention(tmp_path, monkeypatch):
    """保留任务执行期间，采样写入必须能插进去（行为验证，非看代码）。

    在"批间让步"处从另一个线程真实执行 write_snapshot：若任务仍整体持锁，
    这次写入会一直阻塞到超时。数据紧贴 48h 清理线（窗口只有 40 秒），
    让步次数少；前 12 次让步各真实写一条，其后只计数（每次起线程+落盘很慢）。"""
    monkeypatch.setattr(st, "_PRUNE_BATCH", 5)
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(40)])
        done = []
        attempts = []

        def write_during_yield():
            attempts.append(1)
            if len(attempts) > 12:
                return
            result = {}

            def target():
                result["ok"] = s.write_snapshot("a", _snap(NOW), {})

            th = threading.Thread(target=target, daemon=True)
            th.start()
            th.join(3.0)
            done.append(not th.is_alive())

        monkeypatch.setattr(s, "_yield_between_batches", write_during_yield)
        t0 = time.monotonic()
        s.aggregate_and_prune(NOW)
        assert len(done) == 12 and all(done), "任务执行期间采样写入被阻塞超过 3s（仍在整体持锁）"
        # 让步期间写入的是新数据（ts=NOW），不被清理
        assert s._db.execute("SELECT COUNT(*) FROM samples WHERE ts = ?",
                             (NOW,)).fetchone()[0] == 12
        assert len(attempts) >= 12                        # 任务全程确有多次让步
        assert time.monotonic() - t0 < 5
    finally:
        s.close()


def test_retention_takes_lock_per_statement_not_once(tmp_path):
    """结构兜底：任务过程中锁被多次获取（每条语句一次），而不是从头到尾一次。"""
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(3)])
        real = s._lock
        acquisitions = []

        class CountingLock:
            def __enter__(self_inner):
                acquisitions.append(1)
                return real.__enter__()

            def __exit__(self_inner, *a):
                return real.__exit__(*a)

        s._lock = CountingLock()
        s.aggregate_and_prune(NOW)
        # 12 条聚合语句 + 水位线 + 提交 + 8 张表的清理批次……远多于 1 次
        assert len(acquisitions) > 20, "持锁次数 %d——疑似整体持锁" % len(acquisitions)
    finally:
        s.close()


def test_empty_table_is_not_sliced_from_epoch_zero(tmp_path, monkeypatch):
    """只有 samples 有数据、其余三张表为空时，空表必须直接跳过。

    空表 MIN(ts) 为 NULL → 起点 0：若照常分片，会从 1970 年起逐片空转到今天
    （数百万片、每片还让步一次）——线上表现为保留任务永远跑不完。"""
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(3)])
        yields = []
        monkeypatch.setattr(s, "_yield_between_batches", lambda: yields.append(1))
        s.aggregate_and_prune(NOW)
        assert len(yields) <= 8, "让步 %d 次——空表在从 1970 年起逐片空转" % len(yields)
    finally:
        s.close()


def test_closing_stops_retention_before_touching_closed_db(tmp_path):
    """close() 之后任务在下一步骤前让路：不会对已关闭的连接执行语句。"""
    s = Storage(tmp_path / "t.db")
    _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(3)])
    s._closing = True
    s.aggregate_and_prune(NOW)                 # 不抛异常即通过
    s._closing = False


# ---------------------------------------------------------------- 可观测性
def test_retention_logs_duration(tmp_path, caplog):
    """任务此前零日志（导致排障时被误判排除）：现在记录开始与耗时。"""
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60 - i for i in range(3)])
        with caplog.at_level(logging.INFO, logger="gpuviewer.retention"):
            s.aggregate_and_prune(NOW)
        msgs = [r.getMessage() for r in caplog.records]
        assert any("保留任务开始" in m for m in msgs)
        done = [m for m in msgs if "保留任务完成" in m]
        assert done and "删 3 行" in done[0] and "合计" in done[0]
    finally:
        s.close()


def test_slow_retention_is_logged_as_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(st, "_SLOW_JOB_S", 0.0)
    s = Storage(tmp_path / "t.db")
    try:
        _fill(s, "a", [NOW - 48 * 3600 - 60])
        with caplog.at_level(logging.INFO, logger="gpuviewer.retention"):
            s.aggregate_and_prune(NOW)
        done = [r for r in caplog.records if "保留任务完成" in r.getMessage()]
        assert done and done[0].levelno == logging.WARNING
    finally:
        s.close()


# ---------------------------------------------------------------- 聚合阶段
def test_aggregation_reads_only_the_recent_window(tmp_path):
    """聚合"最近一小时"的读取必须走 ts 索引。

    只按 server_id 约束时，(server_id, gpu_index, ts) 这类索引只能定位到"该服务器
    的全部条目"——冷缓存下等于每张表、每台服务器把整条索引扫一遍：线上实测聚合
    阶段 114s、期间采样断档最长 37s（同一次任务里清理部分只要 2.8s）。
    """
    from gpuviewer_daemon.storage import _AGG_SPECS, _ts_index

    s = Storage(tmp_path / "t.db")
    try:
        for raw_table, agg_table, tmpl in _AGG_SPECS:
            sql = tmpl.format(raw=raw_table, agg=agg_table, tsix=_ts_index(raw_table))
            assert "INDEXED BY %s" % _ts_index(raw_table) in sql
            assert "ts >= ? AND ts < ?" in sql            # 首尾相接的半开区间，见 _aggregate_window
            select = sql.split("INSERT INTO %s " % agg_table, 1)[1]
            plan = _plan(s, select, ("srv", NOW - 3600, NOW))
            # 查询计划里 SQLite 把 >= 也写成 ts>?（只表示范围），故区间形态在 SQL 文本上断言
            assert _ts_index(raw_table) in plan and "ts>?" in plan, "%s: %s" % (raw_table, plan)
    finally:
        s.close()


def test_retention_loop_survives_a_failing_run(tmp_path, caplog):
    """单次保留任务抛异常，不能让保留循环就此终止（否则再也无人清理数据）；
    失败要留下带堆栈的错误日志。"""
    import asyncio
    import logging

    from gpuviewer_daemon.app import Daemon

    cfg = tmp_path / "config.toml"
    cfg.write_text("[daemon]" + chr(10) + 'token = "t"' + chr(10), encoding="utf-8")
    d = Daemon(cfg)

    class Boom:
        calls = 0

        def aggregate_and_prune(self):
            Boom.calls += 1
            raise RuntimeError("disk on fire")

    d.storage = Boom()
    with caplog.at_level(logging.ERROR, logger="gpuviewer.retention"):
        asyncio.run(d._run_retention_once())
        asyncio.run(d._run_retention_once())       # 第一次失败后，第二次仍会被执行
    assert Boom.calls == 2
    failed = [r for r in caplog.records if "保留任务失败" in r.getMessage()]
    assert len(failed) == 2 and failed[0].exc_info is not None


# ---------------------------------------------------------------- 聚合分片
def test_next_slice_end_is_minute_aligned_and_bounded():
    """片界落在分钟边界（聚合按分钟分桶，片界不能切开一个桶）；长度不足一个片长；
    不超过窗口终点；始终向前推进。"""
    from gpuviewer_daemon.storage import _AGG_SLICE_MIN, _next_slice_end

    far = 10 ** 12
    assert _next_slice_end(0.0, far) == _AGG_SLICE_MIN * 60
    assert _next_slice_end(300.0, far) == 300.0 + _AGG_SLICE_MIN * 60
    assert _next_slice_end(299.5, far) == 540.0                # 不足一个片长，但对齐到分钟
    assert _next_slice_end(100.0, 250.0) == 250.0               # 末片止于窗口终点
    t = 1234.567
    for _ in range(50):
        end = _next_slice_end(t, far)
        assert t < end <= t + _AGG_SLICE_MIN * 60
        assert end % 60 == 0                                   # 非末片必为整分钟
        t = end


def _fill_minutes(s, start, minutes, step=10, value=50.0):
    """在 start 起连续 minutes 分钟内，每 step 秒写一行（server 固定 "a"）。"""
    ts = start
    end = start + minutes * 60
    while ts < end:
        snap = _snap(ts)
        snap["cpu"]["utilization_total"] = value
        s.write_snapshot("a", snap, {})
        ts += step


def _agg_minutes(s):
    return s._db.execute(
        "SELECT CAST(ts/60 AS INTEGER), COUNT(*), AVG(cpu_total) FROM samples_agg "
        "WHERE server_id='a' GROUP BY 1 ORDER BY 1").fetchall()


def test_multi_slice_aggregation_matches_whole_window(tmp_path, monkeypatch):
    """跨多片的窗口：每个分钟桶恰好一行聚合、均值正确——与整段一条语句等价。"""
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        start = int(NOW - 48 * 3600) // 60 * 60 - 13 * 60   # 清理线前的 13 分钟，对齐到分钟
        _fill_minutes(s, start, 13)                        # 13 分钟：至少跨 3 片
        yields = []
        monkeypatch.setattr(s, "_yield_between_batches", lambda: yields.append(1))
        s.aggregate_and_prune(NOW)
        rows = _agg_minutes(s)
        assert [r[0] for r in rows] == [start // 60 + i for i in range(13)]
        assert all(r[1] == 1 for r in rows), "同一分钟出现了重复聚合行"
        assert all(r[2] == pytest.approx(50.0) for r in rows)
        assert len(yields) >= 6                          # samples 跨 3 片 → 2 次片间让步；4 张表各 1 次表间让步
    finally:
        s.close()


def test_interrupted_aggregation_resumes_without_duplicates(tmp_path, monkeypatch):
    """聚合做到一半被中断（关闭/异常退出）：已完成部分的水位线已推进，
    下次从断点继续——不重复、不遗漏。"""
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        start = int(NOW - 48 * 3600) // 60 * 60 - 13 * 60
        _fill_minutes(s, start, 13)

        def stop_after_first_slice():
            s._closing = True                              # 第一片做完后"中断"
        monkeypatch.setattr(s, "_yield_between_batches", stop_after_first_slice)
        s.aggregate_and_prune(NOW)
        done = [r[0] for r in _agg_minutes(s)]
        assert 0 < len(done) < 13, "应在第一片后停下（实际聚合了 %d 分钟）" % len(done)
        # 水位线 = 已完成那一片的结束时刻（整分钟），而不是窗口终点
        wm = s._watermark("agg_wm_samples:a")
        assert wm % 60 == 0 and wm == done[-1] * 60 + 60

        s._closing = False                                  # 恢复后接着做
        monkeypatch.setattr(s, "_yield_between_batches", lambda: None)
        s.aggregate_and_prune(NOW)
        rows = _agg_minutes(s)
        assert [r[0] for r in rows] == [start // 60 + i for i in range(13)]
        assert all(r[1] == 1 for r in rows), "续跑后出现了重复聚合行"
    finally:
        s.close()


def test_rows_exactly_on_slice_boundary_are_aggregated_once(tmp_path, monkeypatch):
    """片界是整分钟；恰好落在片界上的原始行必须被聚合，且只聚合一次。

    对照：片界若写成开区间 (t, end)，这类行前后两片都不算——静默丢失。
    聚合表没有唯一键，区间若重叠则会出重复行。"""
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        start = int(NOW - 48 * 3600) // 60 * 60 - 13 * 60
        _fill(s, "a", [start + k * 60 for k in range(13)])      # 含两个 5 分钟片界上的行
        s.aggregate_and_prune(NOW)
        rows = _agg_minutes(s)
        assert [r[0] for r in rows] == [start // 60 + k for k in range(13)]
        s.aggregate_and_prune(NOW)                              # 再跑一轮：不重复
        assert [r[0] for r in _agg_minutes(s)] == [start // 60 + k for k in range(13)]
    finally:
        s.close()


def test_fractional_cutoff_does_not_duplicate_boundary_minute(tmp_path, monkeypatch):
    """now 不落在整分钟上（线上必然如此）：清理线所在的那一分钟不能被两轮各聚合一次。
    对照：cutoff 不对齐时，本轮聚合 cutoff 之前的部分、下一轮聚合之后的部分 → 2 行。"""
    monkeypatch.setattr(st, "_PRUNE_YIELD_S", 0)
    s = Storage(tmp_path / "t.db")
    try:
        NOWF = 2_000_000.7                         # 小数秒
        C = NOWF - 48 * 3600
        _fill(s, "a", [C - 5, C + 5])              # 同一分钟、分别位于清理线两侧
        s.aggregate_and_prune(NOWF)
        s.aggregate_and_prune(NOWF + 3600)
        minute = int(C // 60) * 60
        n = s._db.execute("SELECT COUNT(*) FROM samples_agg WHERE ts = ?", (minute,)).fetchone()[0]
        assert n == 1, "清理线所在分钟出现 %d 条聚合行（应为 1）" % n
    finally:
        s.close()


def test_failed_write_rolls_back(tmp_path):
    """写入中途失败不得留下悬挂事务——否则半份快照会被下一次写方的 commit 带进去。"""
    s = Storage(tmp_path / "t.db")
    try:
        bad = _snap(1.0)
        bad["gpus"] = [{"index": None}]            # gpu_index NOT NULL → IntegrityError
        with pytest.raises(sqlite3.IntegrityError):
            s.write_snapshot("a", bad, {})
        assert not s._db.in_transaction
        s.write_snapshot("b", _snap(2.0), {})       # 别的服务器正常写入
        assert [r[0] for r in s._db.execute("SELECT server_id FROM samples")] == ["b"]
    finally:
        s.close()
