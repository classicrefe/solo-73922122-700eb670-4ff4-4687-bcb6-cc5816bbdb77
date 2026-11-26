#!/usr/bin/env python3
"""跨口取段演示: 生成 3 路 16 kHz 单声道 PCM16 录音, 调 POST /extract, 落盘 WAV 并打印报告。

时间线(节目样点, 16 kHz; 取 ja 的 [0, 96000), 即 0~6 秒):
  hall-1  开录 0      0~16000 接原声(ja, 440 Hz), 16000~48000 接译席 A(en, 880 Hz)
  hall-2  开录 32000  32000~40000 接译席 B(fr, 660 Hz), 40000~76000 接原声(ja, 440 Hz),
                      76000 起断开(录到 80000)
  hall-3  开录 70000  70000~96000 接原声(ja, 440 Hz)

预期:
  - 供样: hall-1 0~16000 -> hall-2 40000~76000 -> hall-3 76000~96000;
  - 缺录: 16000~40000 (期间两路都没接原声) -> 补静音;
  - 目标语种连续区间 40000~96000 内只换口 1 次 (hall-2 -> hall-3)。

用法:
  docker compose up --build -d
  python3 examples/extract_demo.py                       # 默认 http://localhost:8000
  python3 examples/extract_demo.py --base-url http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import array
import base64
import io
import json
import math
import pathlib
import sys
import urllib.error
import urllib.request
import wave

SR = 16_000
DEMO_DIR = pathlib.Path(__file__).resolve().parent
OUT_DIR = DEMO_DIR / "_demo_audio"

BOOTHS = [
    {"id": "A", "output_language": "en", "understands": ["ja"]},
    {"id": "B", "output_language": "fr", "understands": ["en"]},
    {"id": "C", "output_language": "de", "understands": ["ja"]},
]

# (口编号, 开录样点, 总样点数, [(相对开录的样点, 频率 Hz 或 None=静音)])
PORT_PLAN = [
    ("hall-1", 0, 48_000, [(0, 440.0), (16_000, 880.0)]),
    ("hall-2", 32_000, 48_000, [(0, 660.0), (8_000, 440.0)]),
    ("hall-3", 70_000, 26_000, [(0, 440.0)]),
]

# (口编号, 换源记录); 记录按节目样点, 首条前视为断开
SWITCHES = {
    "hall-1": [
        {"at_sample": 0, "source_kind": "floor"},
        {"at_sample": 16_000, "source_kind": "booth", "source_booth": "A"},
    ],
    "hall-2": [
        {"at_sample": 32_000, "source_kind": "booth", "source_booth": "B"},
        {"at_sample": 40_000, "source_kind": "floor"},
        {"at_sample": 76_000, "source_kind": "disconnected"},
    ],
    "hall-3": [{"at_sample": 70_000, "source_kind": "floor"}],
}


def tone(freq: float | None, n: int) -> array.array:
    if freq is None:
        return array.array("h", [0] * n)
    return array.array(
        "h", [int(8000 * math.sin(2 * math.pi * freq * i / SR)) for i in range(n)]
    )


def build_wav(freq_changes: list[tuple[int, float | None]], n: int) -> bytes:
    samples = array.array("h", [0] * n)
    for idx, (at, freq) in enumerate(freq_changes):
        until = freq_changes[idx + 1][0] if idx + 1 < len(freq_changes) else n
        samples[at:until] = tone(freq, until - at)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def build_demo(work_dir: pathlib.Path) -> tuple[dict, dict[str, bytes]]:
    work_dir.mkdir(parents=True, exist_ok=True)
    ports, files = [], {}
    for port_id, start, n, plan in PORT_PLAN:
        data = build_wav(plan, n)
        path = work_dir / f"{port_id}.wav"
        path.write_bytes(data)
        files[f"{port_id}.wav"] = data
        ports.append(
            {
                "id": port_id,
                "start_sample": start,
                "switches": SWITCHES[port_id],
                "wav_file": f"{port_id}.wav",
            }
        )
    body = {
        "floor_language": "ja",
        "booths": BOOTHS,
        "language": "ja",
        "start_sample": 0,
        "end_sample": 96_000,
        "ports": ports,
    }
    return body, files


def multipart_body(body: dict, files: dict[str, bytes]) -> tuple[bytes, str]:
    boundary = "----extract-demo-boundary"
    chunks: list[bytes] = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="request"\r\n'
            f"Content-Type: application/json\r\n\r\n"
            f"{json.dumps(body, ensure_ascii=False)}\r\n"
        ).encode()
    ]
    for name, data in files.items():
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{name}"\r\nContent-Type: audio/wav\r\n\r\n'
            ).encode()
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def main() -> int:
    parser = argparse.ArgumentParser(description="跨口取段演示")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument(
        "--out",
        default=None,
        help="输出 WAV 路径(默认写到 --work-dir/extract-ja.wav; Compose 演示为 /out/extract-ja.wav)",
    )
    parser.add_argument(
        "--work-dir",
        default=str(OUT_DIR),
        help=f"演示音频与 request.json 的落盘目录(默认 {OUT_DIR})",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="只生成演示音频与请求体 request.json, 不发请求",
    )
    args = parser.parse_args()

    work_dir = pathlib.Path(args.work_dir)
    body, files = build_demo(work_dir)

    if args.prepare_only:
        request_path = work_dir / "request.json"
        request_path.write_text(json.dumps(body, ensure_ascii=False, indent=2) + "\n")
        print(f"演示音频已生成在 {work_dir}")
        print(f"请求体已写入 {request_path}")
        return 0

    payload, boundary = multipart_body(body, files)
    request = urllib.request.Request(
        f"{args.base_url.rstrip('/')}/extract?format=json",
        data=payload,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as resp:
            result = json.load(resp)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode("utf-8", "replace"), file=sys.stderr)
        return 1

    report = result["report"]
    wav = base64.b64decode(result["wav_base64"])
    out_path = pathlib.Path(args.out) if args.out else work_dir / "extract-ja.wav"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(wav)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\nWAV 已写入 {out_path} ({len(wav)} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
