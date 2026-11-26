"""WAV 读写: 取段只接受 16 kHz 单声道 PCM16, 输出同格式 WAV。

用标准库 ``wave`` 处理, 不引入音频框架依赖; 样点搬运直接按小端 PCM16 字节切片,
不做重采样或混音。输出时可用 ``comment`` 把取段报告写进标准 ``LIST/INFO/ICMT``
元数据块, 让 WAV 自身就带着各口供样区间与缺录区间。
"""
from __future__ import annotations

import io
import struct
import wave
from dataclasses import dataclass

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
MAX_SECONDS = 120
MAX_RECORDING_SAMPLES = MAX_SECONDS * SAMPLE_RATE  # 1_920_000

_PCM_FORMAT = 1
_BYTE_RATE = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH_BYTES
_BLOCK_ALIGN = CHANNELS * SAMPLE_WIDTH_BYTES


class WavError(ValueError):
    """WAV 不符合取段要求。"""


@dataclass(frozen=True)
class PcmWav:
    frames: int
    pcm: bytes  # 小端有符号 16 位, 单声道


def read_pcm16_wav(data: bytes) -> PcmWav:
    """解析并严格校验 16 kHz / 单声道 / PCM16 / 不超过 120 秒的 WAV。"""
    if not data:
        raise WavError("WAV 文件为空")

    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            compression = wf.getcomptype()
            frames = wf.getnframes()
            if compression != "NONE":
                raise WavError(f"WAV 必须是未压缩 PCM, 实际压缩方式为 {compression}")
            if channels != CHANNELS:
                raise WavError(f"WAV 必须是单声道, 实际为 {channels} 声道")
            if width != SAMPLE_WIDTH_BYTES:
                raise WavError(f"WAV 必须是 16 位 PCM, 实际每样点 {width * 8} 位")
            if rate != SAMPLE_RATE:
                raise WavError(f"WAV 采样率必须是 {SAMPLE_RATE} Hz, 实际为 {rate} Hz")
            if frames > MAX_RECORDING_SAMPLES:
                raise WavError(
                    f"单路录音不得超过 {MAX_SECONDS} 秒, 实际为 {frames / SAMPLE_RATE:.3f} 秒"
                )
            pcm = wf.readframes(frames)
    except (wave.Error, EOFError) as exc:
        raise WavError(f"无法解析 WAV: {exc or '文件结构不完整'}") from exc

    expected = frames * SAMPLE_WIDTH_BYTES
    if len(pcm) != expected:
        raise WavError(f"WAV 数据不完整: 声明 {frames} 个样点, 实际读到 {len(pcm) // 2} 个")
    return PcmWav(frames=frames, pcm=pcm)


def _chunk(chunk_id: bytes, payload: bytes) -> bytes:
    padding = b"\x00" if len(payload) % 2 else b""
    return chunk_id + struct.pack("<I", len(payload)) + payload + padding


def read_wav_comment(data: bytes) -> str | None:
    """读出 ``LIST/INFO/ICMT`` 注释块(没有则返回 None)。"""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = data[offset : offset + 4]
        size = struct.unpack("<I", data[offset + 4 : offset + 8])[0]
        payload = data[offset + 8 : offset + 8 + size]
        if chunk_id == b"LIST" and payload[:4] == b"INFO":
            pos = 4
            while pos + 8 <= len(payload):
                sub_id = payload[pos : pos + 4]
                sub_size = struct.unpack("<I", payload[pos + 4 : pos + 8])[0]
                if sub_id == b"ICMT":
                    return payload[pos + 8 : pos + 8 + sub_size].rstrip(b"\x00").decode(
                        "utf-8", errors="replace"
                    )
                pos += 8 + sub_size + (sub_size % 2)
        offset += 8 + size + (size % 2)
    return None


def write_pcm16_wav(pcm: bytes, comment: str | None = None) -> bytes:
    """把单声道 PCM16 样点封装成 WAV 文件字节。

    ``comment`` 非空时写入 ``LIST/INFO/ICMT`` 元数据块(UTF-8), 常见播放器/解析器
    会忽略它, Python ``wave`` 也能正常读出样点。
    """
    if len(pcm) % SAMPLE_WIDTH_BYTES:
        raise ValueError("PCM 字节数必须是 2 的整数倍")

    fmt = struct.pack(
        "<HHIIHH", _PCM_FORMAT, CHANNELS, SAMPLE_RATE, _BYTE_RATE, _BLOCK_ALIGN, 16
    )
    body = b"WAVE" + _chunk(b"fmt ", fmt)
    if comment is not None:
        info = b"INFO" + _chunk(b"ICMT", comment.encode("utf-8") + b"\x00")
        body += _chunk(b"LIST", info)
    body += _chunk(b"data", pcm)
    return b"RIFF" + struct.pack("<I", len(body)) + body
