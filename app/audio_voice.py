# -*- coding: utf-8 -*-
"""Короткий фрагмент голоса говорящего из исходной записи — чтобы понять, кто это.

Звук берётся из локальной записи: сайдкар переводит её в WAV 16 кГц (как при распознавании),
из него вырезается кусок. Подготовленный WAV живёт в закрытой временной папке и удаляется при
выходе. В журнал и наружу идут только размеры и коды ошибок, не речь."""

from __future__ import annotations

import base64
import io
import logging
import threading
import wave
from collections import OrderedDict
from pathlib import Path
from typing import Optional

import audio_sidecar

logger = logging.getLogger(__name__)

MAX_SAMPLE_MS = 7000
MIN_SAMPLE_MS = 800
MAX_CACHED = 3
PREPARED_NAME = "audio16k.wav"


class VoiceError(Exception):
    pass


class VoiceSampler:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._work: "OrderedDict[str, object]" = OrderedDict()

    def _prepared(self, key: str, source: Path):
        import audio_pipeline
        with self._lock:
            work = self._work.get(key)
            if work is not None:
                self._work.move_to_end(key)
                return work
        work = audio_pipeline._Work()
        try:
            audio_sidecar.check_sidecar()
            audio_sidecar.prepare(source, work.path, None, None)
            if not (work.path / PREPARED_NAME).is_file():
                raise VoiceError("no wav")
        except BaseException:
            work.close()
            raise
        with self._lock:
            self._work[key] = work
            while len(self._work) > MAX_CACHED:
                self._work.popitem(last=False)[1].close()
        return work

    def sample(self, key: str, source: Path, from_ms: int, to_ms: int) -> str:
        """`data:audio/wav;base64,...` с фрагментом реплики (до 7 с)."""
        if to_ms - from_ms < MIN_SAMPLE_MS:
            to_ms = from_ms + MIN_SAMPLE_MS
        to_ms = min(to_ms, from_ms + MAX_SAMPLE_MS)
        work = self._prepared(key, Path(source))
        try:
            with wave.open(str(work.path / PREPARED_NAME), "rb") as reader:
                rate = reader.getframerate()
                total = reader.getnframes()
                start = max(0, min(total, int(from_ms * rate / 1000)))
                end = max(start, min(total, int(to_ms * rate / 1000)))
                reader.setpos(start)
                frames = reader.readframes(end - start)
                params = (reader.getnchannels(), reader.getsampwidth(), rate)
        except (OSError, wave.Error, EOFError) as exc:
            logger.warning("Не удалось вырезать фрагмент голоса (%s)", type(exc).__name__)
            raise VoiceError("cut") from None
        if not frames:
            raise VoiceError("empty")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(params[0])
            writer.setsampwidth(params[1])
            writer.setframerate(params[2])
            writer.writeframes(frames)
        return "data:audio/wav;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")

    def close(self) -> None:
        with self._lock:
            items, self._work = list(self._work.values()), OrderedDict()
        for work in items:
            try:
                work.close()
            except Exception:
                pass
