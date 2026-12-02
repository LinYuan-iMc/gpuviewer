"""SQLite(WAL) 时序存储：写入快照标量、历史桶聚合查询、保留策略。"""
import contextlib
import logging
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("gpuviewer.retention")

# 清理分批：每批单独持锁并提交，批间让出锁——采样写入得以穿插。
# 冷缓存实测：四表全表扫描 103s vs 走 ts 索引分批删除 10 万行 3.3s。
_PRUNE_BATCH = 2000
_PRUNE_YIELD_S = 0.01
# 聚合分片：每条语句只处理约 5 分钟的原始行。冷缓存下"整小时一条语句"单次
# 占锁 10~17s（daemon 自己的那轮：聚合 25.7s、采样断档最长 17s）——分片后
# 同盘冷缓存副本实测单次占锁最长 0.3s，片间让步让采样写入穿插。
_AGG_SLICE_MIN = 5
_SLOW_JOB_S = 30.0            # 保留任务超过此时长即告警（正常为数秒）

_STATIC = {"cpu_total": "cpu_total", "load1": "load1", "load5": "load5", "load15": "load15",
           "mem_total": "mem_total", "mem_used": "mem_used", "mem_avail": "mem_avail",
           "swap_used": "swap_used"}
_GPU_FIELDS = {"util": "util", "mem_util": "mem_util", "mem_used": "mem_used",
               "mem_total": "mem_total", "temp": "temp", "power_draw": "power_draw",
               "power_limit": "power_limit", "fan": "fan"}
_NET_FIELDS = {"rx": "rx", "tx": "tx"}
_DISK_FIELDS = {"pct": "pct", "used": "used", "total": "total", "avail": "avail"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(
  server_id TEXT NOT NULL, ts REAL NOT NULL,
  cpu_total REAL, load1 REAL, load5 REAL, load15 REAL,
  mem_total INTEGER, mem_used INTEGER, mem_avail INTEGER,
  swap_total INTEGER, swap_used INTEGER, uptime_s REAL);
CREATE INDEX IF NOT EXISTS ix_samples ON samples(server_id, ts);
CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS gpu_samples(
  server_id TEXT NOT NULL, ts REAL NOT NULL, gpu_index INTEGER NOT NULL,
  util REAL, mem_util REAL, mem_used REAL, mem_total REAL,
  temp REAL, power_draw REAL, power_limit REAL, fan REAL);
CREATE INDEX IF NOT EXISTS ix_gpu ON gpu_samples(server_id, gpu_index, ts);
CREATE INDEX IF NOT EXISTS ix_gpu_samples_ts ON gpu_samples(ts);
CREATE TABLE IF NOT EXISTS net_samples(
  server_id TEXT NOT NULL, ts REAL NOT NULL, iface TEXT NOT NULL, rx REAL, tx REAL);
CREATE INDEX IF NOT EXISTS ix_net ON net_samples(server_id, iface, ts);
CREATE INDEX IF NOT EXISTS ix_net_samples_ts ON net_samples(ts);
CREATE TABLE IF NOT EXISTS disk_samples(
  server_id TEXT NOT NULL, ts REAL NOT NULL, mount TEXT NOT NULL,
  used INTEGER, total INTEGER, avail INTEGER, pct REAL);
CREATE INDEX IF NOT EXISTS ix_disk ON disk_samples(server_id, mount, ts);
CREATE INDEX IF NOT EXISTS ix_disk_samples_ts ON disk_samples(ts);
"""


def _agg_schema() -> str:
    """聚合表与原表同构，表名加 _agg 后缀；索引名加 ix_agg_ 前缀避免与原表索引同名被跳过。"""
    return _SCHEMA.replace("ix_", "ix_agg_").replace("samples", "samples_agg")


_AGG_SPECS = [
    # 聚合读取强制走 ts 索引（INDEXED BY）：条件只有 server_id 与时间段时，查询规划器
    # 会选 (server_id, gpu_index, ts) 这类旧索引——它只能定位到"该服务器的全部条目"，
    # 冷缓存下等于每表每台服务器把整条索引扫一遍（线上实测聚合阶段 114s、采样断档
    # 最长 37s）。ts 索引只触碰"水位线之后"的那一小段。索引名由 _ts_index 给出。
    ("samples", "samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, AVG(cpu_total), "
     "AVG(load1), AVG(load5), AVG(load15), AVG(mem_total), AVG(mem_used), "
     "AVG(mem_avail), AVG(swap_total), AVG(swap_used), AVG(uptime_s) "
     "FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts >= ? AND ts < ? GROUP BY server_id, 2"),
    ("gpu_samples", "gpu_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, gpu_index, AVG(util), "
     "AVG(mem_util), AVG(mem_used), AVG(mem_total), AVG(temp), AVG(power_draw), "
     "AVG(power_limit), AVG(fan) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts >= ? AND ts < ? "
     "GROUP BY server_id, 2, gpu_index"),
    ("net_samples", "net_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, iface, AVG(rx), "
     "AVG(tx) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts >= ? AND ts < ? GROUP BY server_id, 2, iface"),
    ("disk_samples", "disk_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, mount, AVG(used), "
     "AVG(total), AVG(avail), AVG(pct) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts >= ? AND ts < ? "
     "GROUP BY server_id, 2, mount"),
]


def _ts_index(raw_table: str) -> str:
    """原始表上 (ts) 索引的名字——由 _SCHEMA 在启动时保证存在（ix_<表名>_ts）。"""
    return "ix_%s_ts" % raw_table


def _next_slice_end(t: float, cutoff: float) -> float:
    """从 t 起下一片的结束时刻。

    片界落在整分钟上（聚合按分钟分桶，片界不能把同一个桶切到两片里）；
    长度不足 _AGG_SLICE_MIN 分钟；末片止于窗口终点 cutoff；始终大于 t。
    """
    return min(float(cutoff), float((int(t // 60) + _AGG_SLICE_MIN) * 60))


class Storage:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.executescript(_agg_schema())
        self._db.commit()
        self.path = path
        # history 查询移入线程后（api 层 asyncio.to_thread），同一条连接会被
        # 事件循环与工作线程并发使用——串行化全部库访问。
        self._lock = threading.Lock()
        self._closing = False           # close() 置位：保留任务在下一步骤前退出

    # ---------- 写入 ----------
    def write_snapshot(self, server_id: str, snap: dict,
                       net_rates: dict | None = None) -> None:
        net_rates = net_rates or {}
        with self._lock:
            return self._write_snapshot_impl(server_id, snap, net_rates)

    def _write_snapshot_impl(self, server_id: str, snap: dict,
                             net_rates: dict | None = None) -> None:
        net_rates = net_rates or {}
        ts = snap["ts"]
        cpu, mem = snap.get("cpu", {}), snap.get("memory", {})
        host = snap.get("host", {})
        try:
            self._db.execute(
                "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (server_id, ts, cpu.get("utilization_total"), cpu.get("load1"),
                 cpu.get("load5"), cpu.get("load15"), mem.get("total"), mem.get("used"),
                 mem.get("available"), mem.get("swap_total"), mem.get("swap_used"),
                 host.get("uptime_s")))
            for g in snap.get("gpus", []):
                self._db.execute(
                    "INSERT INTO gpu_samples VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (server_id, ts, g.get("index"), g.get("utilization"),
                     g.get("mem_utilization"), g.get("mem_used"), g.get("mem_total"),
                     g.get("temperature"), g.get("power_draw"), g.get("power_limit"),
                     g.get("fan_speed")))
            for iface, (rx, tx) in net_rates.items():
                self._db.execute("INSERT INTO net_samples VALUES (?,?,?,?,?)",
                                 (server_id, ts, iface, rx, tx))
            for d in snap.get("disks", []):
                self._db.execute("INSERT INTO disk_samples VALUES (?,?,?,?,?,?,?)",
                                 (server_id, ts, d.get("mount"), d.get("used"),
                                  d.get("total"), d.get("avail"), d.get("pct")))
            self._db.commit()
        except Exception:
            # sqlite3 默认在第一条 INSERT 前隐式 BEGIN，异常不会自动回滚：悬挂的事务会
            # 被下一次写方的 commit 一起提交——半份快照混进别的服务器的数据（已复现）。
            with contextlib.suppress(Exception):
                self._db.rollback()
            raise

    # ---------- 查询 ----------
    def _route(self, key: str):
        if key in _STATIC:
            return "samples", _STATIC[key], "", []
        if key.startswith("gpu:"):
            rest = key[len("gpu:"):]
            idx, field = rest.split(".", 1)
            return "gpu_samples", _GPU_FIELDS[field], " AND gpu_index = ?", [int(idx)]
        if key.startswith("net:"):
            rest = key[len("net:"):]
            iface, field = rest.split(".", 1)
            return "net_samples", _NET_FIELDS[field], " AND iface = ?", [iface]
        if key.startswith("disk:"):
            rest = key[len("disk:"):]
            mount, field = rest.rsplit(".", 1)
            return "disk_samples", _DISK_FIELDS[field], " AND mount = ?", [mount]
        raise KeyError("unknown history key: %s" % key)

    def history(self, server_id: str, keys: list[str], t_from: float, t_to: float,
                max_points: int = 500) -> dict[str, list[list[float]]]:
        # 整段不加锁：_history_impl 每条 SQL 单独持锁——大查询期间写库可穿插，
        # 采集不中断（持有大锁会让事件循环上的写方阻塞冻结整个服务）。
        return self._history_impl(server_id, keys, t_from, t_to, max_points)

    def _history_impl(self, server_id: str, keys: list[str], t_from: float,
                      t_to: float, max_points: int = 500) -> dict[str, list[list[float]]]:
        out: dict[str, list[list[float]]] = {}
        span = max(t_to - t_from, 1.0)
        bucket = max(1.0, span / max(max_points, 1))
        for key in keys:
            table, col, extra_sql, extra_args = self._route(key)
            merged: dict[float, float] = {}
            # 先 agg 后 raw 才能让 raw 覆盖同桶聚合值
            for t in (table + "_agg", table):
                sql = (f"SELECT CAST(ts / {bucket} AS INTEGER) * {bucket} AS b, AVG({col}) "
                       f"FROM {t} WHERE server_id = ? AND ts BETWEEN ? AND ?{extra_sql} "
                       "GROUP BY b ORDER BY b")
                with self._lock:
                    rows = self._db.execute(sql, [server_id, t_from, t_to] + extra_args).fetchall()
                for b, v in rows:                        # 原始表后查，覆盖聚合桶
                    if v is not None:
                        merged[float(b)] = float(v)
            out[key] = [[b, v] for b, v in sorted(merged.items())]
        return out

    # ---------- 保留策略 ----------
    def _watermark(self, key: str) -> float:
        row = self._db.execute("SELECT value FROM meta WHERE k = ?", (key,)).fetchone()
        return row[0] if row else 0.0

    def _with_lock(self, fn):
        with self._lock:
            return fn()

    def _server_ids(self) -> list[str]:
        """已有 server 列表——逐个沿索引 seek 取 distinct，O(服务器数)。

        不用 SELECT DISTINCT：那是对整条 (server_id, ts) 索引的全扫描，
        冷缓存下要读十几 MB。
        """
        out: list[str] = []
        last = ""
        while True:
            row = self._with_lock(lambda: self._db.execute(
                "SELECT server_id FROM samples WHERE server_id > ? "
                "ORDER BY server_id LIMIT 1", (last,)).fetchone())
            if row is None:
                return out
            out.append(row[0])
            last = row[0]

    def _yield_between_batches(self):
        """批间让步。threading.Lock 不保证先来先得：主动睡一下，
        让已经在等锁的采样写入先拿到。"""
        time.sleep(_PRUNE_YIELD_S)

    def _prune_batches(self, table: str, cutoff: float) -> int:
        """删除 table 中 ts < cutoff 的行：分批、每批单独持锁并提交。

        子查询靠 (table).ts 上的索引只定位待删行；没有该索引时它会退化成
        "每批一次全表扫描"，比原来还糟——索引由 _SCHEMA 在启动时保证存在
        （test_retention_locking 对查询计划有断言）。
        """
        deleted = 0
        while not self._closing:
            def _one_batch():
                try:
                    cur = self._db.execute(
                        f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} "
                        f"WHERE ts < ? LIMIT {int(_PRUNE_BATCH)})", (cutoff,))
                    n = cur.rowcount
                    if n:
                        self._db.commit()
                    return n
                except Exception:
                    with contextlib.suppress(Exception):
                        self._db.rollback()
                    raise
            n = self._with_lock(_one_batch)
            deleted += n
            if n < _PRUNE_BATCH:
                return deleted
            self._yield_between_batches()
        return deleted

    def aggregate_and_prune(self, now: float | None = None) -> None:
        """保留策略：48h 前的原始数据聚合成分钟级；删除过期原始/聚合行。

        绝不整体持锁。这个任务原先从头到尾攥着 storage 锁：平时库页都在
        缓存里、几秒跑完看不出来；一旦缓存被挤掉、盘 I/O 又被训练任务抢占，
        四表全表扫描实测 103s（夜间 4~9 分钟），期间三台机器的采样写入全部
        排队——正是"接口毫秒级响应、数据却几分钟不更新"的成因。
        现在每条语句单独持锁、删除分批并在批间让出：任务再慢也只是自己在
        后台慢慢跑，采集不再停摆。
        """
        t0 = time.monotonic()
        now = now if now is not None else time.time()
        log.info("保留任务开始")
        self._with_lock(lambda: self._db.execute(
            "CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, value REAL)"))
        # 清理线对齐到整分钟：聚合按分钟分桶，若 cutoff 落在分钟中间，这一分钟会被
        # 本轮（cutoff 之前的部分）和下一轮（cutoff 之后的部分）各聚合一次 → 重复行
        # （每小时、每台、每表一条，已复现）。对齐后下一轮恰好从整分钟起。
        raw_cutoff = (now - 48 * 3600) // 60 * 60
        agg_cutoff = now - 30 * 86400
        servers = self._server_ids()
        for raw_table, agg_table, tmpl in _AGG_SPECS:
            for srv in servers:
                wm_key = f"agg_wm_{raw_table}:{srv}"         # 每表每 server 一条水位线
                wm = self._with_lock(lambda: self._watermark(wm_key))
                sql = tmpl.format(raw=raw_table, agg=agg_table,
                                  tsix=_ts_index(raw_table))
                self._aggregate_window(sql, raw_table, srv, wm, raw_cutoff, wm_key)
                if self._closing:
                    return
                # 表与表、机与机之间同样让步：锁不保证先来先得
                self._yield_between_batches()
            self._with_lock(self._db.commit)
        t_prune = time.monotonic()
        pruned = 0
        for raw_table, agg_table, _ in _AGG_SPECS:
            pruned += self._prune_batches(raw_table, raw_cutoff)
            pruned += self._prune_batches(agg_table, agg_cutoff)
        total = time.monotonic() - t0
        msg = ("保留任务完成：聚合 %.1fs，清理 %.1fs（删 %d 行），合计 %.1fs",
               t_prune - t0, time.monotonic() - t_prune, pruned, total)
        (log.warning if total > _SLOW_JOB_S else log.info)(*msg)

    def _oldest_ts(self, table: str) -> float:
        """表里最早的原始行时间（走 ts 索引，瞬时）。"""
        row = self._with_lock(lambda: self._db.execute(
            "SELECT MIN(ts) FROM %s" % table).fetchone())
        return float(row[0]) if row and row[0] is not None else 0.0

    def _aggregate_window(self, sql: str, raw_table: str, srv: str, wm: float,
                          cutoff: float, wm_key: str) -> None:
        """把 [起点, cutoff) 内的原始行按小片聚合成分钟级。

        每片单独持锁，做完一片就把水位线推进到该片结束时刻，片间让步：
        - 单次占锁时长有上限：采样写入最多等一片（约 5 分钟的数据），而不是整小时
        - 中途中断（关闭、异常）后，下次从已完成的那一片继续——不重复、不遗漏

        片与片是首尾相接的半开区间 [t, end)：水位线的含义是"ts < 水位线的行已聚合"，
        续跑从 [水位线, …) 起，恰好接上（片界若用开区间，恰好落在整分钟上的行会两边都不算）。
        聚合表没有唯一键、是纯 INSERT，重叠即重复行——所以区间只能这样首尾相接。

        起点取"水位线"与"表里最早的原始行"中较晚者：首次运行时水位线为 0，
        若不夹住，会从 1970 年起逐片空转（每片之间还让步一次）；表里没有原始行
        （MIN(ts) 为 NULL → 0）时同理，直接无事可做。
        """
        oldest = self._oldest_ts(raw_table)
        if oldest <= 0.0:
            return
        t = max(wm, oldest)
        while t < cutoff and not self._closing:
            end = _next_slice_end(t, cutoff)

            def _one(sql=sql, srv=srv, t=t, end=end, wm_key=wm_key):
                try:
                    self._db.execute(sql, (srv, t, end))
                    self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                     (wm_key, end))
                except Exception:
                    # 聚合行已写入但水位线没写上（如磁盘满）：回滚整片，下轮重做，不重复
                    with contextlib.suppress(Exception):
                        self._db.rollback()
                    raise

            self._with_lock(_one)
            t = end
            if t < cutoff:
                self._yield_between_batches()

    def db_size(self) -> int:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                return p.stat().st_size
        return 0

    def close(self):
        # 持锁关闭：工作线程可能正在执行语句（to_thread 写库/查询），
        # 无锁并发 close 是 C 层 use-after-close 访问违例。
        with self._lock:
            self._closing = True      # 保留任务在下一步骤前让路，close 不被长任务拖住
            self._db.close()
