from __future__ import annotations

import threading

from src.metrics.models.metric_sample import MetricSample


class MetricBuffer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._samples: list[MetricSample] = []

    def append(self, sample: MetricSample) -> None:
        with self._lock:
            self._samples.append(sample)

    def drain(self) -> list[MetricSample]:
        with self._lock:
            samples = self._samples
            self._samples = []
            return samples

    def __len__(self) -> int:
        with self._lock:
            return len(self._samples)
