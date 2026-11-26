"""请求 / 响应的数据模型与录入校验。

音控录入: 原声语种、各译席(输出语种互异、能听懂的语种)、现有接线、要锁定的监听源。
剪辑取段沿用同一张原声/译席表, 另附每口录音的 WAV、开录样点号和换源记录。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .audio import MAX_RECORDING_SAMPLES

MAX_BOOTHS = 16
MAX_PORTS = 4


class Booth(BaseModel):
    """一个译席: 输出语种全场互异, 另报自己能听懂的语种。"""

    id: str = Field(min_length=1, max_length=64, description="译席编号")
    output_language: str = Field(min_length=1, max_length=64, description="本席输出语种")
    understands: list[str] = Field(default_factory=list, description="本席能听懂的语种")


class Connection(BaseModel):
    """一条接线: 某译席监听某语种信号(原声语种或某席输出语种)。"""

    booth: str = Field(min_length=1, description="译席编号")
    source: str = Field(min_length=1, description="监听信号所承载的语种")


def validate_booth_table(floor_language: str, booths: list[Booth]) -> None:
    """原声 / 译席表的公共校验, /plan 与取段共用。"""
    ids = [b.id for b in booths]
    if len(ids) != len(set(ids)):
        raise ValueError("译席编号重复")

    outputs = [b.output_language for b in booths]
    if len(outputs) != len(set(outputs)):
        raise ValueError("各译席的输出语种必须互异")
    if floor_language in outputs:
        raise ValueError("译席输出语种不能与原声语种相同, 否则信号无法区分")


class PlanRequest(BaseModel):
    floor_language: str = Field(min_length=1, max_length=64, description="原声语种")
    booths: list[Booth] = Field(default_factory=list, max_length=MAX_BOOTHS)
    existing: list[Connection] = Field(default_factory=list, description="现有接线")
    locks: list[Connection] = Field(default_factory=list, description="要锁定的监听源")

    @model_validator(mode="after")
    def _check(self) -> PlanRequest:
        validate_booth_table(self.floor_language, self.booths)

        known = {b.id for b in self.booths}
        for conn in (*self.existing, *self.locks):
            if conn.booth not in known:
                raise ValueError(f"接线指向了未录入的译席: {conn.booth}")

        for label, conns in (("现有接线", self.existing), ("锁定", self.locks)):
            seen = [c.booth for c in conns]
            if len(seen) != len(set(seen)):
                raise ValueError(f"{label}中同一译席出现多次(每席只接一路信号)")
        return self


class SwitchRecord(BaseModel):
    """一路录音口的一条换源记录: 从 at_sample 起接原声 / 某译席 / 断开。"""

    at_sample: int = Field(ge=0, description="节目样点号, 从该样点起生效(含)")
    source_kind: Literal["floor", "booth", "disconnected"] = Field(
        description="floor=接原声, booth=接某译席, disconnected=断开"
    )
    source_booth: str | None = Field(
        default=None, description="source_kind=booth 时必填, 译席编号"
    )

    @model_validator(mode="after")
    def _check(self) -> SwitchRecord:
        if self.source_kind == "booth" and not self.source_booth:
            raise ValueError("接译席时必须填写 source_booth")
        if self.source_kind != "booth" and self.source_booth is not None:
            raise ValueError("接原声或断开时不要填写 source_booth")
        return self


class RecordingPort(BaseModel):
    """一个录音口: 一段 WAV、开录的节目样点号、换源记录。

    WAV 随请求附件上传(multipart 的 ``wav_file`` 指明文件名), 或在纯 JSON
    请求里用 ``wav_base64`` 内联; 两种方式二选一。
    """

    id: str = Field(min_length=1, max_length=64, description="录音口编号")
    start_sample: int = Field(
        ge=0, description="开录的节目样点号, WAV 第 0 个样点对应的节目位置"
    )
    switches: list[SwitchRecord] = Field(
        default_factory=list,
        description="换源记录; 首条记录前视为断开, 记录可按任意顺序提交",
    )
    wav_file: str | None = Field(
        default=None, description="multipart 上传时该口 WAV 的文件名"
    )
    wav_base64: str | None = Field(
        default=None, description="纯 JSON 请求时内联的 WAV base64"
    )

    @model_validator(mode="after")
    def _check(self) -> RecordingPort:
        positions = [s.at_sample for s in self.switches]
        if len(positions) != len(set(positions)):
            raise ValueError(f"录音口 {self.id} 的换源记录在同一节目样点出现多次")
        if self.wav_file and self.wav_base64:
            raise ValueError(f"录音口 {self.id} 的 WAV 只能提供一次(文件或 base64 二选一)")
        return self


class ExtractRequest(BaseModel):
    """跨口取段: 沿用 /plan 的原声语种与译席表, 指定语种和节目样点区间。"""

    floor_language: str = Field(min_length=1, max_length=64, description="原声语种")
    booths: list[Booth] = Field(default_factory=list, max_length=MAX_BOOTHS)
    language: str = Field(min_length=1, max_length=64, description="要抽取的语种")
    start_sample: int = Field(ge=0, description="区间起点(含), 节目样点号")
    end_sample: int = Field(ge=0, description="区间终点(不含), 节目样点号")
    ports: list[RecordingPort] = Field(
        default_factory=list, max_length=MAX_PORTS, description="最多 4 个录音口"
    )

    @model_validator(mode="after")
    def _check(self) -> ExtractRequest:
        validate_booth_table(self.floor_language, self.booths)

        languages = {self.floor_language} | {b.output_language for b in self.booths}
        if self.language not in languages:
            raise ValueError(
                f"语种 {self.language} 既不是原声语种, 也不是任何译席的输出语种"
            )

        if self.end_sample <= self.start_sample:
            raise ValueError("取段区间必须满足 start_sample < end_sample (含起点、不含终点)")
        if self.end_sample - self.start_sample > MAX_RECORDING_SAMPLES:
            raise ValueError("取段区间不得超过 120 秒")

        port_ids = [p.id for p in self.ports]
        if len(port_ids) != len(set(port_ids)):
            raise ValueError("录音口编号重复")

        known_booths = {b.id for b in self.booths}
        for port in self.ports:
            for sw in port.switches:
                if sw.source_kind == "booth" and sw.source_booth not in known_booths:
                    raise ValueError(
                        f"录音口 {port.id} 的换源记录指向了未录入的译席: {sw.source_booth}"
                    )
        return self
