"""合成的声音: 每一段都不同, 像人说话一样不断换音高."""

import numpy as np
from numpy.typing import NDArray

from amane.compilation.sound.prints import RATE, PrintBuilder, SoundPrint

type Voice = NDArray[np.float32]


def voice(seed: int, seconds: int) -> Voice:
    rng = np.random.default_rng(seed)
    beats = seconds * 8
    length = RATE // 8
    pitches = rng.uniform(80, 1800, (beats, 4))
    at = np.arange(length, dtype=np.float32) / RATE
    tones = np.sin(2 * np.pi * pitches[:, :, None].astype(np.float32) * at).sum(axis=1)
    return (tones * np.hanning(length)).astype(np.float32).ravel() * np.float32(0.15)


def pcm(sound: Voice) -> bytes:
    return (np.clip(sound, -1, 1) * 32767).astype("<i2").tobytes()


def print_of(sound: Voice, piece: int = 1_000_001) -> SoundPrint:
    """``piece``: 每次喂多少字节; 默认是奇数, 会把一个采样从中间切开."""
    builder, data = PrintBuilder(), pcm(sound)
    for start in range(0, len(data), piece):
        builder.feed(data[start : start + piece])
    return builder.finish()
