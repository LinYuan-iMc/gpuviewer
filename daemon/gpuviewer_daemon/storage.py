"""SQLite(WAL) 时序存储：写入快照标量、历史桶聚合查询、保留策略。"""
import logging
import sqlite3
import threading
import time
from pathlib import Path

log = logging.getLogger("gpuviewer.retention")

# 清理分批：每批单独持锁并提交，批间让出锁——采样写入得以穿插。
# 冷缓存实测：四表全表扫描 103s vs 走 ts 索引分批删除 10 万行 3.3s。
_PRUNE_BATCH = 5000
_PRUNE_YIELD_S = 0.01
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
     "FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts > ? AND ts < ? GROUP BY server_id, 2"),
    ("gpu_samples", "gpu_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, gpu_index, AVG(util), "
     "AVG(mem_util), AVG(mem_used), AVG(mem_total), AVG(temp), AVG(power_draw), "
     "AVG(power_limit), AVG(fan) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts > ? AND ts < ? "
     "GROUP BY server_id, 2, gpu_index"),
    ("net_samples", "net_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, iface, AVG(rx), "
     "AVG(tx) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts > ? AND ts < ? GROUP BY server_id, 2, iface"),
    ("disk_samples", "disk_samples_agg",
     "INSERT INTO {agg} SELECT server_id, CAST(ts/60 AS INTEGER)*60, mount, AVG(used), "
     "AVG(total), AVG(avail), AVG(pct) FROM {raw} INDEXED BY {tsix} WHERE server_id = ? AND ts > ? AND ts < ? "
     "GROUP BY server_id, 2, mount"),
]


def _ts_index(raw_table: str) -> str:
    """原始表上 (ts) 索引的名字——由 _SCHEMA 在启动时保证存在（ix_<表名>_ts）。"""
    return "ix_%s_ts" % raw_table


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
                cur = self._db.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} "
                    f"WHERE ts < ? LIMIT {int(_PRUNE_BATCH)})", (cutoff,))
                n = cur.rowcount
                if n:
                    self._db.commit()
                return n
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
        raw_cutoff = now - 48 * 3600
        agg_cutoff = now - 30 * 86400
        servers = self._server_ids()
        for raw_table, agg_table, tmpl in _AGG_SPECS:
            for srv in servers:
                wm_key = f"agg_wm_{raw_table}:{srv}"         # 每表每 server 一条水位线
                wm = self._with_lock(lambda: self._watermark(wm_key))
                sql = tmpl.format(raw=raw_table, agg=agg_table,
                                  tsix=_ts_index(raw_table))

                def _aggregate(sql=sql, srv=srv, wm=wm, wm_key=wm_key):
                    self._db.execute(sql, (srv, wm, raw_cutoff))
                    self._db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                                     (wm_key, raw_cutoff))

                self._with_lock(_aggregate)
                if self._closing:
                    return
                # 聚合语句之间同样让步：锁不保证先来先得，不让的话等锁的采样写入
                # 要等好几条语句连着跑完（冷缓存实测单次断档 ~4s；让步后约一条语句的时长）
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
