"""跨口取段: 把多路录音口按节目样点拼成一段目标语种音频。

口径:
- 每路录音自带开录的节目样点号和换源记录; 首条记录前视为断开;
- 只有接通"目标语种"的那一段录音才算实际录到目标语种
  (目标语种 = 原声语种, 或某译席的输出语种);
- 输出保持节目时间轴: 区间含起点、不含终点, 录到的样点全部纳入, 缺录处补静音;
- 在目标语种连续有录音的每个区间里, 换口次数最少
  (等价于用最少的录音片段覆盖该区间; 经典"最远可达"贪心最优)。

本模块只做纯计算, 不依赖 FastAPI; WAV 校验/封装在 audio.py。
"""
from __future__ import annotations

from dataclasses import dataclass

FLOOR_KIND = "floor"
BOOTH_KIND = "booth"
DISCONNECTED_KIND = "disconnected"


@dataclass(frozen=True)
class SourceSwitch:
    """一路录音口的一条换源记录。"""

    at_sample: int
    kind: str  # "floor" | "booth" | "disconnected"
    booth: str | None = None


@dataclass(frozen=True)
class PortData:
    """一路已解码的录音素材。"""

    id: str
    start_sample: int  # 开录的节目样点号
    frames: int
    pcm: bytes
    switches: tuple[SourceSwitch, ...]


@dataclass(frozen=True)
class Interval:
    start: int
    end: int


@dataclass(frozen=True)
class Piece:
    """输出里由某一路录音口供样的一小段(节目样点, 含起点不含终点)。"""

    port: str
    start: int
    end: int


@dataclass(frozen=True)
class CoveredInterval:
    """目标语种连续有录音的一个区间, 以及覆盖它所用的片段。"""

    start: int
    end: int
    pieces: tuple[Piece, ...]

    @property
    def port_switches(self) -> int:
        return sum(1 for a, b in zip(self.pieces, self.pieces[1:]) if a.port != b.port)


@dataclass(frozen=True)
class PortReport:
    id: str
    recording_start: int
    recording_end: int
    recorded_intervals: tuple[Interval, ...]  # 本口实际录到目标语种的区间
    supplied_intervals: tuple[Interval, ...]  # 最终被取用的区间
    supplied_samples: int


@dataclass(frozen=True)
class Extraction:
    pcm: bytes
    intervals: tuple[CoveredInterval, ...]
    missing_intervals: tuple[Interval, ...]
    ports: tuple[PortReport, ...]

    @property
    def switch_count(self) -> int:
        return sum(i.port_switches for i in self.intervals)


@dataclass(frozen=True)
class _Segment:
    start: int
    end: int
    port: str
    order: int


def _is_target(sw: SourceSwitch, target_kind: str, target_booth: str | None) -> bool:
    if target_kind == FLOOR_KIND:
        return sw.kind == FLOOR_KIND
    return sw.kind == BOOTH_KIND and sw.booth == target_booth


def _port_target_segments(
    port: PortData,
    order: int,
    target_kind: str,
    target_booth: str | None,
    region_start: int,
    region_end: int,
) -> list[_Segment]:
    """本口在取段区间内实际录到目标语种的片段(节目样点)。"""
    window_start = port.start_sample
    window_end = port.start_sample + port.frames
    start = max(window_start, region_start)
    end = min(window_end, region_end)
    if start >= end:
        return []

    events = sorted(port.switches, key=lambda s: s.at_sample)

    # 取区间起点当时的状态: 首条记录前视为断开; 起点前最后一条记录生效
    current: SourceSwitch | None = None
    for sw in events:
        if sw.at_sample <= start:
            current = sw
        else:
            break

    segments: list[_Segment] = []
    cursor = start

    def flush(until: int) -> None:
        if until > cursor and current is not None and _is_target(current, target_kind, target_booth):
            if segments and segments[-1].end == cursor:
                segments[-1] = _Segment(segments[-1].start, until, port.id, order)
            else:
                segments.append(_Segment(cursor, until, port.id, order))

    for sw in events:
        if sw.at_sample <= start or sw.at_sample >= end:
            continue
        flush(sw.at_sample)
        cursor = sw.at_sample
        current = sw
    flush(end)
    return segments


def _merge_intervals(intervals: list[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for iv in sorted(intervals, key=lambda x: (x.start, x.end)):
        if merged and iv.start <= merged[-1].end:
            merged[-1] = Interval(merged[-1].start, max(merged[-1].end, iv.end))
        else:
            merged.append(iv)
    return merged


def _cover(
    a: int, b: int, segments: tuple[_Segment, ...]
) -> list[Piece]:
    """用最少的片段覆盖 [a, b); 并列时按录音口提交顺序取更靠前的。"""
    pieces: list[Piece] = []
    cursor = a
    while cursor < b:
        best: _Segment | None = None
        for seg in segments:
            if seg.start <= cursor < seg.end and (
                best is None or (seg.end, -seg.order) > (best.end, -best.order)
            ):
                best = seg
        if best is None:  # 覆盖并集保证不会发生
            raise RuntimeError(f"内部错误: 区间 [{a}, {b}) 在样点 {cursor} 处无法覆盖")
        piece_end = min(best.end, b)
        pieces.append(Piece(best.port, cursor, piece_end))
        cursor = piece_end
    return pieces


def _complement(region_start: int, region_end: int, covered: list[Interval]) -> list[Interval]:
    missing: list[Interval] = []
    cursor = region_start
    for iv in covered:
        if iv.start > cursor:
            missing.append(Interval(cursor, iv.start))
        cursor = max(cursor, iv.end)
    if cursor < region_end:
        missing.append(Interval(cursor, region_end))
    return missing


def extract(
    ports: tuple[PortData, ...],
    *,
    language: str,
    floor_language: str,
    booth_languages: dict[str, str],
    start_sample: int,
    end_sample: int,
) -> Extraction:
    """按目标语种与节目样点区间取段。

    ``booth_languages`` 为译席编号 -> 输出语种; ``language`` 已由调用方校验过
    是原声语种或某个译席的输出语种。
    """
    if language == floor_language:
        target_kind, target_booth = FLOOR_KIND, None
    else:
        target_booth = next(b for b, lang in booth_languages.items() if lang == language)
        target_kind = BOOTH_KIND

    all_segments: list[_Segment] = []
    recorded: dict[str, list[Interval]] = {p.id: [] for p in ports}
    for order, port in enumerate(ports):
        segs = _port_target_segments(
            port, order, target_kind, target_booth, start_sample, end_sample
        )
        all_segments.extend(segs)
        recorded[port.id] = [Interval(s.start, s.end) for s in segs]

    covered = _merge_intervals([Interval(s.start, s.end) for s in all_segments])
    segments_tuple = tuple(all_segments)

    used: dict[str, list[Interval]] = {p.id: [] for p in ports}
    intervals: list[CoveredInterval] = []
    for iv in covered:
        pieces = _cover(iv.start, iv.end, segments_tuple)
        intervals.append(CoveredInterval(iv.start, iv.end, tuple(pieces)))
        for piece in pieces:
            if used[piece.port] and used[piece.port][-1].end == piece.start:
                used[piece.port][-1] = Interval(used[piece.port][-1].start, piece.end)
            else:
                used[piece.port].append(Interval(piece.start, piece.end))

    # 按节目时间轴拼样点, 未覆盖处保持静音(0)
    out = bytearray((end_sample - start_sample) * 2)
    by_id = {p.id: p for p in ports}
    for iv in intervals:
        for piece in iv.pieces:
            port = by_id[piece.port]
            src_from = (piece.start - port.start_sample) * 2
            length = (piece.end - piece.start) * 2
            dst_from = (piece.start - start_sample) * 2
            chunk = port.pcm[src_from : src_from + length]
            if len(chunk) != length:
                raise RuntimeError(
                    f"内部错误: 录音口 {port.id} 的样点不足 (需要 {piece.end - piece.start} 个)"
                )
            out[dst_from : dst_from + length] = chunk

    reports = tuple(
        PortReport(
            id=p.id,
            recording_start=p.start_sample,
            recording_end=p.start_sample + p.frames,
            recorded_intervals=tuple(_merge_intervals(recorded[p.id])),
            supplied_intervals=tuple(used[p.id]),
            supplied_samples=sum(iv.end - iv.start for iv in used[p.id]),
        )
        for p in ports
    )
    return Extraction(
        pcm=bytes(out),
        intervals=tuple(intervals),
        missing_intervals=tuple(_complement(start_sample, end_sample, covered)),
        ports=reports,
    )
