"""Resource budgets for the 2-vCPU VPS. All counters belong to the bot loop."""
import asyncio
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path

import psutil


class Limits:
    def __init__(self):
        self.downloads = asyncio.Semaphore(4)
        self.background = asyncio.Semaphore(2)
        self.metadata = asyncio.Semaphore(4)
        self.cooldowns = OrderedDict()
        self.waiting = 0

    def admit(self, user, command, playlist=False):
        now = time.monotonic()
        while self.cooldowns and next(iter(self.cooldowns.values())) <= now - 15:
            self.cooldowns.popitem(last=False)
        key = (user, command)
        if self.cooldowns.get(key, 0) > now:
            return False
        if playlist and self.cooldowns.get((user, "list"), 0) > now:
            return False
        self.cooldowns[key] = now + (3 if command in ("play", "search") else 1)
        if playlist:
            self.cooldowns[user, "list"] = now + 15
        while len(self.cooldowns) > 10000:
            self.cooldowns.popitem(last=False)
        return True

    async def meta(self, fn, *args):
        async with self.metadata:
            return await asyncio.to_thread(fn, *args)


class Resources:
    def __init__(self):
        self.last = None

    def read(self):
        net = psutil.net_io_counters()
        stamp = time.monotonic()
        old = self.last or (stamp, net)
        self.last = stamp, net
        dt = max(stamp - old[0], .001)
        disk = shutil.disk_usage("downloads")
        ram = psutil.virtual_memory()
        return dict(cpu=psutil.cpu_percent(interval=.1), ram=ram.percent,
                    total_mb=round(ram.total / 2**20), free_mb=round(ram.available / 2**20),
                    disk=round(100*disk.used/disk.total, 1), disk_free=round(disk.free/2**30, 2),
                    rx=round(max(0, net.bytes_recv-old[1].bytes_recv)*8/dt/1e6, 2),
                    tx=round(max(0, net.bytes_sent-old[1].bytes_sent)*8/dt/1e6, 2),
                    container=os.getenv("MONITOR_CONTAINER") == "1")


def prune_files(protected, root=Path("downloads")):
    cutoff = time.time() - 6*3600
    for path in root.iterdir():
        try:
            prefix = path.name.split("_", 1)[0]
            if (len(prefix) == 32 and all(c in "0123456789abcdef" for c in prefix)
                    and path.name not in protected and not path.is_symlink()
                    and path.is_file() and path.stat().st_mtime < cutoff):
                path.unlink()
        except OSError:
            continue
