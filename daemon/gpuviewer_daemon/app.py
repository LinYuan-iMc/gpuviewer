"""Daemon 容器：配置/存储/调度/保留策略的组装点，API 层只依赖它。"""
import asyncio
import contextlib
import time
from pathlib import Path

from gpuviewer_daemon import __version__
from gpuviewer_daemon.config import AppConfig, ServerEntry, load_config, save_config
from gpuviewer_daemon.scheduler import Scheduler
from gpuviewer_daemon.storage import Storage


class Daemon:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        self.config: AppConfig = load_config(self.config_path)
        self.version = __version__
        self.started_at = time.time()
        self.storage: Storage | None = None
        self.scheduler: Scheduler | None = None
        self._retention_task: asyncio.Task | None = None
        self._retention_period = 3600.0          # 测试可注入更短周期

    async def start(self):
        db_path = Path(self.config.daemon.db_path)
        if not db_path.is_absolute():
            db_path = self.config_path.parent / db_path
        self.storage = Storage(db_path)
        # SSH 被监控机的主机密钥记录（TOFU）：与数据库同目录，首次连接记录、之后严格校验
        self.known_hosts_path = str(db_path.parent / "known_hosts")
        self.scheduler = Scheduler(self)
        await self.scheduler.start()
        self._retention_task = asyncio.create_task(self._retention_loop())

    async def stop(self):
        if self._retention_task:
            self._retention_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._retention_task
            self._retention_task = None
        if self.scheduler:
            await self.scheduler.stop()
        if self.storage:
            self.storage.close()

    async def _retention_loop(self):
        while True:
            await asyncio.sleep(self._retention_period)
            await self._run_retention_once()

    async def _run_retention_once(self):
        """跑一轮保留任务。单次失败只记日志、不影响下一轮——否则一次异常
        （磁盘满、库被占用等）之后循环就此终止，再也无人清理数据。"""
        import logging
        try:
            # 聚合+清理扫百万行级原始表，同样不得阻塞事件循环
            await asyncio.to_thread(self.storage.aggregate_and_prune)
        except Exception:                                    # noqa: BLE001
            logging.getLogger("gpuviewer.retention").exception("保留任务失败，下一周期重试")

    def snapshot_payload(self) -> dict:
        servers = ([m.state() for m in self.scheduler.monitors.values()]
                   if self.scheduler else [])
        order = {e.id: i for i, e in enumerate(self.config.servers)}
        servers.sort(key=lambda s: order.get(s["id"], 999))
        return {"version": self.version, "servers": servers}

    def db_size(self) -> int:
        return self.storage.db_size() if self.storage else 0

    # CRUD 一律"先落盘成功、再改内存"：写盘失败（磁盘满等）时内存与文件不分叉，
    # 调用方拿到 500 而不是"返回成功、重启后服务器又回来了"。
    async def add_server(self, entry: ServerEntry):
        if any(s.id == entry.id for s in self.config.servers):
            raise ValueError("duplicate server id: %s" % entry.id)
        new = self.config.servers + [entry]
        save_config(self.config_path, self.config, servers=new)
        self.config.servers = new
        self.scheduler.add_server(entry)

    async def update_server(self, entry: ServerEntry):
        if not any(s.id == entry.id for s in self.config.servers):
            raise ValueError("no such server: %s" % entry.id)
        new = [entry if s.id == entry.id else s for s in self.config.servers]
        save_config(self.config_path, self.config, servers=new)
        self.config.servers = new
        await self.scheduler.replace_server(entry)

    async def remove_server(self, server_id: str):
        new = [s for s in self.config.servers if s.id != server_id]
        save_config(self.config_path, self.config, servers=new)
        self.config.servers = new
        self.scheduler.remove_server(server_id)
