"""取段逻辑与 WAV 校验的单元测试。"""
from __future__ import annotations

import array
import io
import wave

import pytest

from app.audio import (
    MAX_RECORDING_SAMPLES,
    SAMPLE_RATE,
    WavError,
    read_pcm16_wav,
    write_pcm16_wav,
)
from app.extract import PortData, SourceSwitch, extract


def pcm(values: list[int]) -> bytes:
    return array.array("h", values).tobytes()


def ramp(n: int, base: int = 0) -> list[int]:
    """可辨认的样点序列: 每口用一个 base 区分, 数值都在 int16 范围内。"""
    return [base + i for i in range(n)]


def make_wav(samples: list[int], rate: int = SAMPLE_RATE, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        if width == 2:
            wf.writeframes(array.array("h", samples).tobytes() * channels)
    return buf.getvalue()


def port(pid: str, start: int, samples: list[int], switches: list[tuple[int, str, str | None]]) -> PortData:
    data = pcm(samples)
    return PortData(
        id=pid,
        start_sample=start,
        frames=len(samples),
        pcm=data,
        switches=tuple(SourceSwitch(at, kind, booth) for at, kind, booth in switches),
    )


def run(ports, language="ja", floor="ja", booth_languages=None, start=0, end=1000):
    return extract(
        tuple(ports),
        language=language,
        floor_language=floor,
        booth_languages=booth_languages or {},
        start_sample=start,
        end_sample=end,
    )


def out_samples(result) -> array.array:
    a = array.array("h")
    a.frombytes(result.pcm)
    return a


# ---------------- WAV 校验 ----------------

def test_read_valid_wav():
    wav = make_wav([1, -2, 3])
    got = read_pcm16_wav(wav)
    assert got.frames == 3
    assert array.array("h", got.pcm) == array.array("h", [1, -2, 3])


def test_write_roundtrip():
    raw = make_wav(ramp(100))
    embedded = write_pcm16_wav(read_pcm16_wav(raw).pcm)
    assert embedded == raw
    assert read_pcm16_wav(embedded).frames == 100


@pytest.mark.parametrize(
    "wav, message",
    [
        (b"", "为空"),
        (make_wav([0], rate=8000), "16000"),
        (make_wav([0], channels=2), "单声道"),
        (make_wav([0], width=1), "16 位"),
        (b"not a wav", "无法解析"),
    ],
)
def test_read_rejects_bad_wav(wav, message):
    with pytest.raises(WavError) as err:
        read_pcm16_wav(wav)
    assert message in str(err.value)


def test_read_rejects_over_120_seconds():
    samples = [0] * (MAX_RECORDING_SAMPLES + 1)
    with pytest.raises(WavError, match="120"):
        read_pcm16_wav(make_wav(samples))


def test_read_accepts_exactly_120_seconds():
    assert read_pcm16_wav(make_wav([0] * MAX_RECORDING_SAMPLES)).frames == MAX_RECORDING_SAMPLES


# ---------------- 取段核心 ----------------

def test_single_port_exact_slice():
    p = port("p1", 100, ramp(300, base=1000), [(0, "floor", None)])
    r = run([p], start=100, end=250)
    got = out_samples(r)
    assert len(got) == 150
    assert got[0] == 1000
    assert got[149] == 1000 + 149
    assert r.intervals[0].start == 100 and r.intervals[0].end == 250
    assert r.missing_intervals == ()


def test_first_record_means_disconnected():
    # 第一条记录在 200: 200 之前即使 WAV 有信号也算断开
    p = port("p1", 0, ramp(500, base=1000), [(200, "floor", None)])
    r = run([p], start=0, end=400)
    got = out_samples(r)
    assert got[:200] == array.array("h", [0] * 200)
    assert got[200:] == array.array("h", ramp(200, base=1200))
    assert [(iv.start, iv.end) for iv in r.missing_intervals] == [(0, 200)]
    assert [(iv.start, iv.end) for iv in r.intervals] == [(200, 400)]


def test_switch_to_other_source_breaks_target_coverage():
    p = port(
        "p1",
        0,
        ramp(300),
        [(0, "floor", None), (100, "booth", "A"), (200, "disconnected", None)],
    )
    r = run([p], language="en", floor="ja", booth_languages={"A": "en"}, start=0, end=300)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(100, 200)]
    assert [(iv.start, iv.end) for iv in r.missing_intervals] == [(0, 100), (200, 300)]
    assert out_samples(r)[100] == 100


def test_target_is_booth_language_not_just_relay():
    p = port("p1", 0, ramp(200), [(0, "booth", "B")])
    r = run([p], language="fr", floor="ja", booth_languages={"A": "en", "B": "fr"}, start=0, end=200)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(0, 200)]


def test_records_can_be_submitted_out_of_order():
    p = port(
        "p1",
        0,
        ramp(300),
        [(200, "disconnected", None), (0, "floor", None), (100, "booth", "A")],
    )
    r = run([p], language="en", floor="ja", booth_languages={"A": "en"}, start=0, end=300)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(100, 200)]


def test_record_before_recording_start_applies():
    # 开录前就接原声(记录在节目样点 0), 到 1000 才开始录: WAV 从头就是原声
    p = port("p1", 1000, ramp(200), [(0, "floor", None)])
    r = run([p], start=1000, end=1200)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(1000, 1200)]


def test_record_after_range_end_ignored():
    p = port("p1", 0, ramp(100), [(0, "floor", None), (5000, "disconnected", None)])
    r = run([p], start=0, end=100)
    assert r.missing_intervals == ()
    assert r.intervals[0].pieces[0].end == 100


def test_gap_filled_with_silence_and_later_audio_keeps_program_position():
    # p1 录 0-400 后断, p2 从 600 起录; 区间 0-1000 中 400-600 补静音
    p1 = port("p1", 0, ramp(400, base=100), [(0, "floor", None), (300, "disconnected", None)])
    p2 = port("p2", 600, ramp(400, base=5000), [(600, "floor", None)])
    r = run([p1, p2], start=0, end=1000)
    got = out_samples(r)
    assert got[299] == 100 + 299
    assert got[300] == 0 and got[399] == 0 and got[599] == 0
    assert got[600] == 5000  # 后续声音仍在原节目样点
    assert [(iv.start, iv.end) for iv in r.missing_intervals] == [(300, 600)]
    assert [(iv.start, iv.end) for iv in r.intervals] == [(0, 300), (600, 1000)]


def test_minimum_port_switches_prefers_longest_reach():
    # 两条连续片段: p1 只能到 200, p2 能到 400, p3 也覆盖 200-300。
    # 最省换口: p1(0-100) -> p2(100-400), 共 1 次; 不该 p1->p3->p2 换 2 次。
    p1 = port("p1", 0, ramp(200), [(0, "floor", None), (200, "disconnected", None)])
    p2 = port("p2", 100, ramp(300), [(100, "floor", None)])
    p3 = port("p3", 200, ramp(100), [(200, "floor", None)])
    r = run([p1, p2, p3], start=0, end=400)
    pieces = [p.port for iv in r.intervals for p in iv.pieces]
    assert pieces == ["p1", "p2"]
    assert r.switch_count == 1


def test_switch_count_is_measured_per_continuous_region():
    # 两个分离区间各只由一口覆盖 -> 各 0 次换口, 合计 0
    p1 = port("p1", 0, ramp(100), [(0, "floor", None), (100, "disconnected", None)])
    p2 = port("p2", 300, ramp(100), [(300, "floor", None), (400, "disconnected", None)])
    r = run([p1, p2], start=0, end=400)
    assert len(r.intervals) == 2
    assert all(iv.port_switches == 0 for iv in r.intervals)
    assert r.switch_count == 0


def test_overlapping_ports_merge_into_one_region():
    p1 = port("p1", 0, ramp(200), [(0, "floor", None)])
    p2 = port("p2", 150, ramp(200), [(150, "floor", None)])
    r = run([p1, p2], start=0, end=300)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(0, 300)]
    assert [(iv.start, iv.end) for iv in r.missing_intervals] == []


def test_tie_break_prefers_earlier_port():
    # 两口的可达范围完全相同 -> 按提交顺序用前一口
    p1 = port("p1", 0, ramp(100), [(0, "floor", None)])
    p2 = port("p2", 0, ramp(100), [(0, "floor", None)])
    r = run([p1, p2], start=0, end=100)
    assert [p.port for p in r.intervals[0].pieces] == ["p1"]


def test_port_report_lists_recorded_and_supplied_intervals():
    p1 = port("p1", 0, ramp(400), [(0, "floor", None), (300, "disconnected", None)])
    p2 = port("p2", 600, ramp(400), [(600, "floor", None)])
    r = run([p1, p2], start=0, end=1000)
    by_id = {p.id: p for p in r.ports}
    assert [(iv.start, iv.end) for iv in by_id["p1"].recorded_intervals] == [(0, 300)]
    assert [(iv.start, iv.end) for iv in by_id["p1"].supplied_intervals] == [(0, 300)]
    assert [(iv.start, iv.end) for iv in by_id["p2"].supplied_intervals] == [(600, 1000)]
    assert by_id["p1"].supplied_samples == 300
    assert by_id["p2"].recording_start == 600 and by_id["p2"].recording_end == 1000


def test_no_ports_yields_all_silence():
    r = run([], start=0, end=100)
    assert out_samples(r) == array.array("h", [0] * 100)
    assert [(iv.start, iv.end) for iv in r.missing_intervals] == [(0, 100)]
    assert r.intervals == ()


def test_output_length_always_matches_requested_range():
    p = port("p1", 500, ramp(100), [(500, "floor", None)])
    r = run([p], start=0, end=1000)
    assert len(out_samples(r)) == 1000
    assert [p.port for iv in r.intervals for p in iv.pieces] == ["p1"]
    assert r.intervals[0].pieces[0].start == 500


def test_greedy_cover_matches_brute_force_minimum():
    """随机小案例: 逐区间贪心取最远可达, 与暴力枚举的最小片段数一致。"""
    import itertools
    import random

    from app.extract import Interval, _cover, _merge_intervals, _Segment

    rng = random.Random(20261126)
    for _ in range(400):
        pieces = []
        for idx in range(rng.randint(1, 5)):
            a = rng.randint(0, 18)
            b = rng.randint(a + 1, 20)
            pieces.append(_Segment(a, b, f"p{idx}", idx))
        covered = _merge_intervals([Interval(s.start, s.end) for s in pieces])
        for region in covered:
            best = None
            # 暴力: 枚举片段的所有子集, 找出恰好覆盖该区间的子集里片段数最少的
            for r in range(1, len(pieces) + 1):
                for combo in itertools.combinations(pieces, r):
                    spans = sorted((s.start, s.end) for s in combo)
                    reach = region.start
                    ok = True
                    for s, e in spans:
                        if s > reach or e < reach:
                            ok = False
                            break
                        reach = max(reach, e)
                    if ok and reach >= region.end:
                        best = r
                        break
                if best is not None:
                    break
            got = _cover(region.start, region.end, tuple(pieces))
            assert len(got) == best, (region, pieces, got)


def test_audio_clipped_at_both_range_edges():
    p1 = port("p1", 0, ramp(150), [(0, "floor", None)])
    p2 = port("p2", 180, ramp(100, base=1000), [(180, "floor", None)])
    r = run([p1, p2], start=100, end=200)
    assert [(iv.start, iv.end) for iv in r.intervals] == [(100, 150), (180, 200)]
    got = out_samples(r)
    assert len(got) == 100
    assert got[0] == 100 and got[49] == 149  # 区间起点裁剪
    assert got[50] == 0 and got[79] == 0     # 150~180 缺录
    assert got[80] == 1000 and got[99] == 1019  # 区间终点裁剪, 且按节目样点对齐
