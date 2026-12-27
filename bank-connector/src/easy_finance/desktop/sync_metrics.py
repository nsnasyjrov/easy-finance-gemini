"""Low-rate resource sampling during an active capture only."""

from __future__ import annotations

import threading
from dataclasses import dataclass

import psutil


@dataclass(frozen=True)
class SyncResourceMetrics:
    peak_ram_mb: float
    average_cpu_percent: float
    peak_process_count: int


class SyncResourceMonitor:
    def __init__(self, *, interval_seconds: float = 1.0) -> None:
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._peak_rss = 0
        self._peak_process_count = 0
        self._cpu_sum = 0.0
        self._samples = 0
        self._process = psutil.Process()

    def start(self) -> None:
        self._sample()
        self._thread = threading.Thread(target=self._run, name="easy-finance-metrics", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self._sample()

    def _sample(self) -> None:
        processes = [self._process]
        try:
            processes.extend(self._process.children(recursive=True))
        except psutil.Error:
            pass
        live = []
        rss = 0
        cpu = 0.0
        for process in processes:
            try:
                rss += process.memory_info().rss
                cpu += process.cpu_percent(None)
                live.append(process)
            except psutil.Error:
                continue
        with self._lock:
            self._peak_rss = max(self._peak_rss, rss)
            self._peak_process_count = max(self._peak_process_count, len(live))
            self._cpu_sum += cpu
            self._samples += 1

    def stop(self) -> SyncResourceMetrics:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_seconds + 1)
        self._sample()
        with self._lock:
            return SyncResourceMetrics(
                peak_ram_mb=round(self._peak_rss / (1024 * 1024), 2),
                average_cpu_percent=round(self._cpu_sum / max(1, self._samples), 2),
                peak_process_count=self._peak_process_count,
            )
