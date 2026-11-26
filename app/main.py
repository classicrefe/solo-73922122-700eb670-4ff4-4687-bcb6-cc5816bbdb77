"""FastAPI 入口。

- POST /plan: 按原声语种、现有接线和锁定监听源, 算出各译席应接的信号;
- POST /extract: 剪辑取段 —— 沿用同一张原声/译席表, 把最多 4 路录音口的
  目标语种样点按节目时间轴拼成一段 WAV, 缺录补静音;
- GET  /health。
"""
from __future__ import annotations

import base64
import binascii
import json
import urllib.parse
from dataclasses import asdict

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from .audio import (
    MAX_SECONDS,
    SAMPLE_RATE,
    PcmWav,
    WavError,
    read_pcm16_wav,
    write_pcm16_wav,
)
from .extract import PortData, SourceSwitch, extract
from .models import MAX_PORTS, ExtractRequest, PlanRequest
from .solver import BoothSpec, LockConflictError, Problem, solve

MAX_REPORT_HEADER_BYTES = 7_000

app = FastAPI(
    title="同传接线规划与剪辑取段",
    version="1.1.0",
    description=(
        "会议试音用: 按原声语种、现有接线和锁定监听源, 算出各译席应接的信号。"
        "规则: 每席只接一路听得懂的信号; 一路信号可供多席; 译声从原声数起最多经过两席(含发声席); "
        "先让供声语种数最多, 再让拆掉的原接线最少。"
        "剪辑取段沿用同一张原声/译席表, 从最多 4 路 16 kHz 单声道 PCM16 录音里"
        "按节目样点取目标语种, 换口最少, 缺录补静音。"
    ),
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/plan")
def make_plan(req: PlanRequest) -> dict:
    problem = Problem(
        floor_language=req.floor_language,
        booths=tuple(BoothSpec(b.id, b.output_language, frozenset(b.understands)) for b in req.booths),
        existing={c.booth: c.source for c in req.existing},
        locks={c.booth: c.source for c in req.locks},
    )
    try:
        plan = solve(problem)
    except LockConflictError as exc:
        # 锁定无法同时满足: 只报冲突, 不出方案
        raise HTTPException(
            status_code=409,
            detail={
                "status": "conflict",
                "message": "锁定监听源无法同时满足, 未生成方案",
                "conflicts": [asdict(c) for c in exc.conflicts],
            },
        ) from exc

    assignments = [asdict(a) for a in plan.assignments]
    return {
        "status": "ok",
        "floor_language": req.floor_language,
        "assignments": assignments,
        "supplied_languages": list(plan.supplied_languages),
        "unsupplied_languages": list(plan.unsupplied_languages),
        "kept_connections": [{"booth": b, "source": s} for b, s in plan.kept_connections],
        "removed_connections": [{"booth": b, "previous_source": s} for b, s in plan.removed_connections],
        "summary": {
            "booths": len(req.booths),
            "supplied": len(plan.supplied_languages),
            "unsupplied": len(plan.unsupplied_languages),
            "kept": len(plan.kept_connections),
            "removed": len(plan.removed_connections),
        },
    }


def _validation_422(exc: ValidationError) -> RequestValidationError:
    return RequestValidationError(exc.errors())


def _decode_wavs(req: ExtractRequest, files: dict[str, bytes]) -> tuple[PortData, ...]:
    """校验每口 WAV 并转成 PortData; 校验失败抛 422。"""
    ports: list[PortData] = []
    for port in req.ports:
        if port.wav_base64 is not None:
            try:
                raw = base64.b64decode(port.wav_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"录音口 {port.id} 的 wav_base64 不是合法的 base64: {exc}",
                ) from exc
        else:
            if port.wav_file is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"录音口 {port.id} 没有提供 WAV (wav_file 或 wav_base64)",
                )
            raw = files.get(port.wav_file)
            if raw is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"录音口 {port.id} 声明的文件 {port.wav_file} 未在上传中出现",
                )

        try:
            wav: PcmWav = read_pcm16_wav(raw)
        except WavError as exc:
            raise HTTPException(status_code=422, detail=f"录音口 {port.id}: {exc}") from exc

        ports.append(
            PortData(
                id=port.id,
                start_sample=port.start_sample,
                frames=wav.frames,
                pcm=wav.pcm,
                switches=tuple(
                    SourceSwitch(s.at_sample, s.source_kind, s.source_booth)
                    for s in port.switches
                ),
            )
        )
    return tuple(ports)


def _report(req: ExtractRequest, result) -> dict:
    def sec(sample: int) -> float:
        return round(sample / SAMPLE_RATE, 6)

    def iv_dict(iv) -> dict:
        return {"start": iv.start, "end": iv.end, "start_seconds": sec(iv.start), "end_seconds": sec(iv.end)}

    return {
        "status": "ok",
        "language": req.language,
        "start_sample": req.start_sample,
        "end_sample": req.end_sample,
        "duration_samples": req.end_sample - req.start_sample,
        "max_seconds": MAX_SECONDS,
        "sample_rate": SAMPLE_RATE,
        "channels": 1,
        "bits_per_sample": 16,
        "switch_count": result.switch_count,
        "intervals": [
            {
                **iv_dict(iv),
                "pieces": [
                    {
                        "port": p.port,
                        "start": p.start,
                        "end": p.end,
                        "start_seconds": sec(p.start),
                        "end_seconds": sec(p.end),
                    }
                    for p in iv.pieces
                ],
                "port_switches": iv.port_switches,
            }
            for iv in result.intervals
        ],
        "missing_intervals": [iv_dict(iv) for iv in result.missing_intervals],
        "ports": [
            {
                "id": p.id,
                "recording_start": p.recording_start,
                "recording_end": p.recording_end,
                "recording_start_seconds": sec(p.recording_start),
                "recording_end_seconds": sec(p.recording_end),
                "recorded_intervals": [iv_dict(iv) for iv in p.recorded_intervals],
                "supplied_intervals": [iv_dict(iv) for iv in p.supplied_intervals],
                "supplied_samples": p.supplied_samples,
            }
            for p in result.ports
        ],
    }


@app.post(
    "/extract",
    response_class=Response,
    responses={
        200: {
            "content": {"audio/wav": {}, "application/json": {}},
            "description": "默认返回 WAV, 取段报告同时写入 WAV 的 LIST/INFO/ICMT 注释"
            "(以及响应头 X-Extract-Report, 报告过大时省略)。"
            " `?format=json` 返回 {report, wav_base64}。",
        }
    },
)
async def extract_segment(request: Request, format: str = "wav") -> Response:
    """剪辑取段: 多路录音口按节目样点拼出目标语种, 缺录补静音, 换口最少。

    请求有两种提交方式:

    - ``multipart/form-data``: ``request`` 字段放 JSON 文本(结构同 JSON 模式),
      每个录音口的 ``wav_file`` 指向一个上传文件;
    - ``application/json``: 每个录音口用 ``wav_base64`` 内联 WAV(适合小样例)。
    """
    if format not in ("wav", "json"):
        raise HTTPException(status_code=422, detail="format 只能是 wav 或 json")

    content_type = request.headers.get("content-type", "")
    files: dict[str, bytes] = {}

    if content_type.startswith("multipart/form-data"):
        # request 字段是 JSON 文本; 文件部分不受 max_part_size 限制(Starlette 按 spool 处理),
        # 但把文本上限放宽, 避免调用方在 multipart 里内联 base64 时被 1 MiB 误拒。
        try:
            form = await request.form(max_part_size=8 * 1024 * 1024)
        except TypeError:  # 旧版 Starlette 没有该参数
            form = await request.form()
        raw_request = form.get("request")
        if hasattr(raw_request, "read"):  # curl -F 'request=@request.json' 会按文件上传
            raw_request = (await raw_request.read()).decode("utf-8", errors="replace")
        if not isinstance(raw_request, str):
            raise HTTPException(
                status_code=422,
                detail="multipart 请求必须带 request 字段(JSON 文本或 request.json 文件), "
                "每口 WAV 用 wav_file 指向对应文件",
            )
        try:
            req = ExtractRequest.model_validate_json(raw_request)
        except ValidationError as exc:
            raise _validation_422(exc) from exc
        for port in req.ports:
            if port.wav_file:
                uploaded = form.get(port.wav_file)
                if uploaded is None:
                    continue  # 交给 _decode_wavs 报 "文件未出现"
                if isinstance(uploaded, str):
                    raise HTTPException(
                        status_code=422,
                        detail=f"录音口 {port.id} 的 {port.wav_file} 必须是文件上传",
                    )
                files[port.wav_file] = await uploaded.read()
    else:
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="请求体必须是 JSON 对象")
        try:
            req = ExtractRequest.model_validate(payload)
        except ValidationError as exc:
            raise _validation_422(exc) from exc

    ports = _decode_wavs(req, files)
    result = extract(
        ports,
        language=req.language,
        floor_language=req.floor_language,
        booth_languages={b.id: b.output_language for b in req.booths},
        start_sample=req.start_sample,
        end_sample=req.end_sample,
    )
    report = _report(req, result)
    wav_bytes = write_pcm16_wav(
        result.pcm, comment=json.dumps(report, ensure_ascii=False)
    )

    if format == "json":
        return Response(
            content=json.dumps(
                {"report": report, "wav_base64": base64.b64encode(wav_bytes).decode("ascii")},
                ensure_ascii=False,
            ),
            media_type="application/json",
        )

    encoded = base64.urlsafe_b64encode(
        json.dumps(report, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    filename = f"extract-{req.language}-{req.start_sample}-{req.end_sample}.wav"
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    utf8_name = urllib.parse.quote(filename, safe="")
    headers = {
        # RFC 5987: 非 ASCII 语种(如 "中文")走 filename*, 避免响应头 latin-1 编码失败
        "Content-Disposition": (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'
        ),
        "X-Extract-Max-Ports": str(MAX_PORTS),
    }
    # 报告同时放在 WAV 的 LIST/INFO/ICMT 里; 只有响应头放得下(<~8 KB)时才重复一份,
    # 换口极多时避免超长响应头。
    if len(encoded) <= MAX_REPORT_HEADER_BYTES:
        headers["X-Extract-Report"] = encoded
    return Response(content=wav_bytes, media_type="audio/wav", headers=headers)
