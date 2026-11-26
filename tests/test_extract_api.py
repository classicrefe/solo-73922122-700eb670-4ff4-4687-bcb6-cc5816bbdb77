"""取段 API 测试: multipart / JSON 两种提交、WAV 输出、报告、422 校验。"""
from __future__ import annotations

import array
import base64
import io
import json
import urllib.parse
import wave

import pytest
from fastapi.testclient import TestClient

from app.audio import MAX_RECORDING_SAMPLES, read_wav_comment
from app.main import app

client = TestClient(app)

SR = 16_000


def wav_bytes(n: int, base: int = 0, rate: int = SR, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(width)
        wf.setframerate(rate)
        if width == 2:
            values = [(base + i) % 20000 for i in range(n)]
            wf.writeframes(array.array("h", values).tobytes() * channels)
    return buf.getvalue()


BASE_BOOTHS = [
    {"id": "A", "output_language": "en", "understands": ["ja"]},
    {"id": "B", "output_language": "fr", "understands": ["en"]},
]


def extract_request(**overrides) -> dict:
    body = {
        "floor_language": "ja",
        "booths": BASE_BOOTHS,
        "language": "ja",
        "start_sample": 0,
        "end_sample": 10_000,
        "ports": [],
    }
    body.update(overrides)
    return body


def parse_wav(content: bytes) -> tuple[list[int], int]:
    with wave.open(io.BytesIO(content), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        rate = wf.getframerate()
        samples = array.array("h", wf.readframes(wf.getnframes()))
    return list(samples), rate


def decode_report(resp) -> dict:
    header = resp.headers["X-Extract-Report"]
    padded = header + "=" * (-len(header) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


# ---------------- multipart ----------------

DEMO_PORTS = [
    {
        "id": "hall-1",
        "start_sample": 0,
        "switches": [
            {"at_sample": 0, "source_kind": "floor"},
            {"at_sample": 6000, "source_kind": "disconnected"},
        ],
        "wav_file": "hall-1.wav",
    },
    {
        "id": "hall-2",
        "start_sample": 4000,
        "switches": [{"at_sample": 4000, "source_kind": "floor"}],
        "wav_file": "hall-2.wav",
    },
]


def multipart_payload(body: dict, files: dict[str, bytes]) -> dict:
    """httpx 的 files= 里, 没有文件名的字段按普通表单字段发送。"""
    return {"request": (None, json.dumps(body), "application/json")} | {
        name: (name, data, "audio/wav") for name, data in files.items()
    }


def post_multipart(body: dict, files: dict[str, bytes]):
    return client.post("/extract", files=multipart_payload(body, files))


def test_multipart_returns_wav_and_report_header():
    body = extract_request(ports=DEMO_PORTS)
    files = {"hall-1.wav": wav_bytes(8000, base=100), "hall-2.wav": wav_bytes(6000, base=5000)}
    resp = post_multipart(body, files)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "audio/wav"
    assert "attachment" in resp.headers["content-disposition"]

    samples, rate = parse_wav(resp.content)
    assert rate == SR and len(samples) == 10_000
    assert samples[0] == 100
    assert samples[3999] == 100 + 3999
    assert samples[4000] == 100 + 4000  # hall-1 一直录到 6000, 贪心取更远的一段
    assert samples[5999] == 100 + 5999
    assert samples[6000] == 5000 + 2000  # hall-1 在 6000 断开, 换到 hall-2
    assert samples[6999] == 5000 + 2999
    report = decode_report(resp)
    assert report["language"] == "ja"
    assert report["switch_count"] == 1
    assert [(p["port"], p["start"], p["end"]) for p in report["intervals"][0]["pieces"]] == [
        ("hall-1", 0, 6000),
        ("hall-2", 6000, 10_000),
    ]
    assert report["missing_intervals"] == []

    # 报告也写进了 WAV 的 LIST/INFO/ICMT 元数据块
    assert json.loads(read_wav_comment(resp.content)) == report


def test_multipart_gap_is_silence_and_later_audio_keeps_position():
    body = extract_request(
        end_sample=8000,
        ports=[
            {
                "id": "p1",
                "start_sample": 0,
                "switches": [{"at_sample": 0, "source_kind": "floor"}],
                "wav_file": "p1.wav",
            },
            {
                "id": "p2",
                "start_sample": 6000,
                "switches": [{"at_sample": 6000, "source_kind": "floor"}],
                "wav_file": "p2.wav",
            },
        ],
    )
    files = {"p1.wav": wav_bytes(2000, base=100), "p2.wav": wav_bytes(2000, base=7000)}
    resp = post_multipart(body, files)
    assert resp.status_code == 200, resp.text
    samples, _ = parse_wav(resp.content)
    assert samples[1999] == 100 + 1999
    assert samples[2000:6000] == [0] * 4000
    assert samples[6000] == 7000
    report = decode_report(resp)
    assert [(iv["start"], iv["end"]) for iv in report["missing_intervals"]] == [(2000, 6000)]
    ports = {p["id"]: p for p in report["ports"]}
    assert [(iv["start"], iv["end"]) for iv in ports["p1"]["supplied_intervals"]] == [(0, 2000)]
    assert [(iv["start"], iv["end"]) for iv in ports["p2"]["supplied_intervals"]] == [(6000, 8000)]


def test_booth_language_target():
    body = extract_request(
        language="fr",
        end_sample=4000,
        booths=[{"id": "B", "output_language": "fr", "understands": ["en"]}],
        ports=[
            {
                "id": "p1",
                "start_sample": 0,
                "switches": [
                    {"at_sample": 0, "source_kind": "booth", "source_booth": "B"},
                    {"at_sample": 2000, "source_kind": "floor"},
                ],
                "wav_file": "p1.wav",
            }
        ],
    )
    files = {"p1.wav": wav_bytes(4000, base=10)}
    resp = post_multipart(body, files)
    assert resp.status_code == 200, resp.text
    samples, _ = parse_wav(resp.content)
    assert samples[:2000] == [10 + i for i in range(2000)]
    assert samples[2000:] == [0] * 2000
    report = decode_report(resp)
    assert [(iv["start"], iv["end"]) for iv in report["missing_intervals"]] == [(2000, 4000)]


# ---------------- 纯 JSON + base64 ----------------

def test_json_base64_request_returns_report_and_wav():
    body = extract_request(
        end_sample=1000,
        ports=[
            {
                "id": "p1",
                "start_sample": 0,
                "switches": [{"at_sample": 0, "source_kind": "floor"}],
                "wav_base64": base64.b64encode(wav_bytes(1000, base=42)).decode(),
            }
        ],
    )
    resp = client.post("/extract?format=json", json=body)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["report"]["switch_count"] == 0
    samples, _ = parse_wav(base64.b64decode(payload["wav_base64"]))
    assert samples[:5] == [42, 43, 44, 45, 46]


def test_negative_start_sample_422():
    body = extract_request(ports=[])
    body["start_sample"] = -1
    assert client.post("/extract", json=body).status_code == 422


def test_end_not_after_start_422():
    body = extract_request(start_sample=100, end_sample=100)
    assert client.post("/extract", json=body).status_code == 422


def test_range_over_120_seconds_422():
    body = extract_request(start_sample=0, end_sample=MAX_RECORDING_SAMPLES + 1)
    assert client.post("/extract", json=body).status_code == 422


def test_more_than_4_ports_422():
    ports = [
        {
            "id": f"p{i}",
            "start_sample": 0,
            "wav_base64": base64.b64encode(wav_bytes(10)).decode(),
        }
        for i in range(5)
    ]
    assert client.post("/extract", json=extract_request(ports=ports)).status_code == 422


def test_unknown_language_422():
    assert client.post("/extract", json=extract_request(language="de")).status_code == 422


def test_duplicate_port_id_422():
    ports = [
        {"id": "p", "start_sample": 0, "wav_base64": base64.b64encode(wav_bytes(10)).decode()},
        {"id": "p", "start_sample": 20, "wav_base64": base64.b64encode(wav_bytes(10)).decode()},
    ]
    assert client.post("/extract", json=extract_request(ports=ports)).status_code == 422


def test_duplicate_switch_position_422():
    ports = [
        {
            "id": "p",
            "start_sample": 0,
            "switches": [
                {"at_sample": 0, "source_kind": "floor"},
                {"at_sample": 0, "source_kind": "disconnected"},
            ],
            "wav_base64": base64.b64encode(wav_bytes(10)).decode(),
        }
    ]
    assert client.post("/extract", json=extract_request(ports=ports)).status_code == 422


def test_switch_to_unknown_booth_422():
    ports = [
        {
            "id": "p",
            "start_sample": 0,
            "switches": [{"at_sample": 0, "source_kind": "booth", "source_booth": "ZZ"}],
            "wav_base64": base64.b64encode(wav_bytes(10)).decode(),
        }
    ]
    assert client.post("/extract", json=extract_request(ports=ports)).status_code == 422


def test_booth_switch_without_booth_id_422():
    ports = [
        {
            "id": "p",
            "start_sample": 0,
            "switches": [{"at_sample": 0, "source_kind": "booth"}],
            "wav_base64": base64.b64encode(wav_bytes(10)).decode(),
        }
    ]
    assert client.post("/extract", json=extract_request(ports=ports)).status_code == 422


def test_wav_wrong_rate_422():
    body = extract_request(
        end_sample=100,
        ports=[
            {"id": "p", "start_sample": 0, "wav_base64": base64.b64encode(wav_bytes(100, rate=8000)).decode()}
        ],
    )
    resp = client.post("/extract", json=body)
    assert resp.status_code == 422
    assert "16000" in resp.json()["detail"]


def test_wav_stereo_422():
    body = extract_request(
        end_sample=100,
        ports=[
            {"id": "p", "start_sample": 0, "wav_base64": base64.b64encode(wav_bytes(100, channels=2)).decode()}
        ],
    )
    assert client.post("/extract", json=body).status_code == 422


def test_wav_too_long_422():
    body = extract_request(
        end_sample=100,
        ports=[
            {
                "id": "p",
                "start_sample": 0,
                "wav_base64": base64.b64encode(wav_bytes(MAX_RECORDING_SAMPLES + 1)).decode(),
            }
        ],
    )
    assert client.post("/extract", json=body).status_code == 422


def test_bad_base64_422():
    body = extract_request(
        ports=[{"id": "p", "start_sample": 0, "wav_base64": "!!!notbase64!!!"}]
    )
    assert client.post("/extract", json=body).status_code == 422


def test_missing_wav_422():
    body = extract_request(ports=[{"id": "p", "start_sample": 0}])
    assert client.post("/extract", json=body).status_code == 422


def test_multipart_without_request_field_422():
    resp = client.post("/extract", files={"x": (None, "y")})
    assert resp.status_code == 422


def test_multipart_missing_declared_file_422():
    body = extract_request(ports=DEMO_PORTS)
    files = {"hall-1.wav": wav_bytes(8000)}
    resp = post_multipart(body, files)
    assert resp.status_code == 422
    assert "hall-2.wav" in resp.json()["detail"]


def test_bad_format_422():
    assert client.post("/extract?format=mp3", json=extract_request()).status_code == 422


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_ports_limit_boundary(count):
    ports = [
        {
            "id": f"p{i}",
            "start_sample": 0,
            "switches": [{"at_sample": 0, "source_kind": "floor"}],
            "wav_base64": base64.b64encode(wav_bytes(10)).decode(),
        }
        for i in range(count)
    ]
    assert client.post("/extract", json=extract_request(end_sample=10, ports=ports)).status_code == 200


def test_non_ascii_language_filename_is_rfc5987():
    body = extract_request(
        floor_language="中文",
        booths=[{"id": "A", "output_language": "en", "understands": ["中文"]}],
        language="中文",
        end_sample=5,
        ports=[
            {
                "id": "p",
                "start_sample": 0,
                "switches": [{"at_sample": 0, "source_kind": "floor"}],
                "wav_base64": base64.b64encode(wav_bytes(5)).decode(),
            }
        ],
    )
    resp = client.post("/extract", json=body)
    assert resp.status_code == 200, resp.text
    disposition = resp.headers["content-disposition"]
    assert 'filename="extract-_' in disposition
    assert "filename*=UTF-8''" in disposition
    assert urllib.parse.quote("extract-中文-0-5.wav", safe="") in disposition


def test_checked_in_example_request():
    """examples/04_extract/ 的现成演示素材: 跨口 + 换口 + 缺录。"""
    import pathlib

    demo = pathlib.Path(__file__).resolve().parent.parent / "examples" / "04_extract"
    body = (demo / "request.json").read_text()
    files = {"request": (None, body, "application/json")}
    for port in json.loads(body)["ports"]:
        files[port["wav_file"]] = (
            port["wav_file"],
            (demo / port["wav_file"]).read_bytes(),
            "audio/wav",
        )
    resp = client.post("/extract?format=json", files=files)
    assert resp.status_code == 200, resp.text
    report = resp.json()["report"]
    assert report["switch_count"] == 1
    assert [(m["start"], m["end"]) for m in report["missing_intervals"]] == [(16000, 40000)]
    assert [
        (iv["start"], iv["end"], [(p["port"], p["start"], p["end"]) for p in iv["pieces"]])
        for iv in report["intervals"]
    ] == [
        (0, 16000, [("hall-1", 0, 16000)]),
        (40000, 96000, [("hall-2", 40000, 76000), ("hall-3", 76000, 96000)]),
    ]


def test_multipart_request_can_be_uploaded_as_file():
    """curl -F 'request=@request.json' 会把 JSON 按文件上传, 服务端同样接受。"""
    body = extract_request(
        end_sample=1000,
        ports=[
            {
                "id": "p",
                "start_sample": 0,
                "switches": [{"at_sample": 0, "source_kind": "floor"}],
                "wav_file": "p.wav",
            }
        ],
    )
    resp = client.post(
        "/extract?format=json",
        files={
            "request": ("request.json", json.dumps(body).encode(), "application/json"),
            "p.wav": ("p.wav", wav_bytes(1000), "audio/wav"),
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["report"]["duration_samples"] == 1000
