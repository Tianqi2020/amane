"""声纹: 声音的频谱峰值两两配对成哈希, 连同出现的时间. 转码、改音量、混一点别的声音都不影响大部分峰值."""

from __future__ import annotations

import io
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

__all__ = ["FRAMES_PER_SECOND", "RATE", "VERSION", "NoSound", "PrintBuilder", "SoundPrint", "joined"]

VERSION = 1
"""算法或下面任何一个数改了都要加一: 不同版本的声纹不能互相比."""
RATE = 8000
"""每秒取多少个采样, 单声道, 16 位."""
_WINDOW = 1024
_HOP = 256
FRAMES_PER_SECOND = RATE / _HOP
_BAND = slice(4, 260)
"""只看 30–2000 Hz: 人声的主要范围, 低码率音轨也留得住."""
_NEAR_FRAMES, _NEAR_BINS = 3, 15
"""峰值要在这个范围里最高."""
_ABOVE = 1.2
"""峰值至少比同一时刻的中位数高多少 (自然对数)."""
_FAN = 17
_GAP = (2, 63)
"""配对的两个峰值相隔的帧数."""
_SPREAD = 96
_STEP = _HOP * 2048


class NoSound(Exception):
    """没有取到声音."""


@dataclass(frozen=True, slots=True, eq=False)
class SoundPrint:
    hashes: NDArray[np.uint32]
    frames: NDArray[np.uint32]
    """每个哈希出现在第几帧, 从小到大."""
    seconds: float

    def dump(self) -> bytes:
        out = io.BytesIO()
        np.savez_compressed(out, h=self.hashes, a=self.frames, sec=np.float64(self.seconds))
        return out.getvalue()

    @classmethod
    def load(cls, data: bytes) -> SoundPrint:
        with np.load(io.BytesIO(data), allow_pickle=False) as saved:
            return cls(saved["h"].astype(np.uint32), saved["a"].astype(np.uint32), float(saved["sec"]))


def joined(parts: Sequence[SoundPrint]) -> SoundPrint:
    """分成几个文件的影片按次序接起来, 时间连续算."""
    if len(parts) == 1:
        return parts[0]
    offset, frames = 0.0, []
    for part in parts:
        frames.append(part.frames + np.uint32(round(offset * FRAMES_PER_SECOND)))
        offset += part.seconds
    return SoundPrint(np.concatenate([part.hashes for part in parts]), np.concatenate(frames), offset)


class PrintBuilder:
    """边读边算, 内存用量与片长无关."""

    def __init__(self) -> None:
        self._rest = b""
        self._carry = np.zeros(0, np.float32)
        self._base = 0
        self._samples = 0
        self._times: list[NDArray[np.int64]] = []
        self._bins: list[NDArray[np.int64]] = []

    def feed(self, data: bytes) -> None:
        """``data``: ``RATE`` 采样率、单声道、16 位小端的声音, 长短不限."""
        data = self._rest + data
        whole = len(data) // 2 * 2
        self._rest = data[whole:]
        fresh = np.frombuffer(data[:whole], np.dtype("<i2")).astype(np.float32) / np.float32(32768)
        self._samples += len(fresh)
        self._carry = np.concatenate([self._carry, fresh], dtype=np.float32)
        while len(self._carry) >= _STEP + _WINDOW:
            self._take(self._carry[: _STEP + _WINDOW - _HOP])
            self._carry = self._carry[_STEP:]

    def finish(self) -> SoundPrint:
        if len(self._carry) >= _WINDOW:
            self._take(self._carry)
        self._carry = np.zeros(0, np.float32)
        if not self._times or not sum(map(len, self._times)):
            raise NoSound("没有声音")
        times, bins = np.concatenate(self._times), np.concatenate(self._bins)
        hashes, anchors = [], []
        for step in range(1, _FAN + 1):
            apart = times[step:] - times[:-step]
            keep = (apart >= _GAP[0]) & (apart <= _GAP[1]) & (np.abs(bins[step:] - bins[:-step]) < _SPREAD)
            hashes.append((((bins[:-step] << 14) | (bins[step:] << 6) | apart)[keep]).astype(np.uint32))
            anchors.append(times[:-step][keep].astype(np.uint32))
        found, at = np.concatenate(hashes), np.concatenate(anchors)
        order = np.argsort(at, kind="stable")
        return SoundPrint(found[order], at[order], self._samples / RATE)

    def _take(self, block: NDArray[np.float32]) -> None:
        count = 1 + (len(block) - _WINDOW) // _HOP
        times, bins = _peaks(block, count)
        self._times.append(times + self._base)
        self._bins.append(bins)
        self._base += count


def _peaks(block: NDArray[np.float32], count: int) -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    at = np.arange(_WINDOW)[None, :] + _HOP * np.arange(count)[:, None]
    window = np.hanning(_WINDOW).astype(np.float32)
    loud = np.log(np.abs(np.fft.rfft(block[at] * window, axis=1)[:, _BAND]).astype(np.float32) + 1e-3)
    near = loud.copy()
    for k in range(1, _NEAR_FRAMES + 1):
        near[k:] = np.maximum(near[k:], loud[:-k])
        near[:-k] = np.maximum(near[:-k], loud[k:])
    top = near.copy()
    for k in range(1, _NEAR_BINS + 1):
        top[:, k:] = np.maximum(top[:, k:], near[:, :-k])
        top[:, :-k] = np.maximum(top[:, :-k], near[:, k:])
    times, bins = np.nonzero((loud >= top) & (loud > np.median(loud, axis=1, keepdims=True) + _ABOVE))
    return times, bins
