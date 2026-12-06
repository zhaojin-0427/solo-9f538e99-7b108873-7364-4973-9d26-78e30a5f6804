from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _StrippedModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class VolumeCreate(_StrippedModel):
    volume_no: str = Field(
        min_length=1,
        max_length=64,
        description="卷号；一经使用永不重用",
        examples=["A"],
    )
    page_count: int = Field(
        ge=1,
        le=100_000,
        description="该卷总页数（登记时确定，之后不随之改变）",
        examples=[10],
    )


class VolumeOut(BaseModel):
    volume_no: str
    page_count: int
    is_current: bool = Field(
        description="该卷的全部页是否仍完整地留在本卷中（未被拆并）"
    )
    created_at: datetime


class RebuildPieceIn(_StrippedModel):
    volume_no: str = Field(min_length=1, max_length=64, examples=["A"])
    start: int = Field(ge=1, examples=[6], description="原卷起始页（含）")
    end: int = Field(ge=1, examples=[10], description="原卷结束页（含）")

    @model_validator(mode="after")
    def _check(self) -> "RebuildPieceIn":
        if self.end < self.start:
            raise ValueError("end must be >= start")
        return self


class RebuildRequest(_StrippedModel):
    model_config = ConfigDict(
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "new_volume_no": "C",
                "pieces": [
                    {"volume_no": "A", "start": 6, "end": 10},
                    {"volume_no": "B", "start": 1, "end": 10},
                    {"volume_no": "A", "start": 1, "end": 5},
                ],
            }
        },
    )

    new_volume_no: str = Field(
        min_length=1,
        max_length=64,
        description="新卷号；必须从未使用过。新卷从第 1 页起连续编号",
        examples=["C"],
    )
    pieces: list[RebuildPieceIn] = Field(
        min_length=1,
        description=(
            "按新卷输出顺序排列的页段。若干现行卷的页段可以任意穿插；"
            "每个原卷的每一页必须且只能出现一次。"
        ),
    )


class RebuildPieceOut(BaseModel):
    source_volume_no: str
    source_start: int
    source_end: int
    new_start: int
    new_end: int


class RebuildOut(BaseModel):
    rebuild_id: int
    new_volume_no: str
    page_count: int
    created_at: datetime
    pieces: list[RebuildPieceOut]


class CurrentSegment(BaseModel):
    """原页序上一段连续的原页，及其在现行卷中的连续落点。"""

    source_start: int = Field(description="原卷页号（含）")
    source_end: int = Field(description="原卷页号（含）")
    current_volume_no: str
    current_start: int
    current_end: int


class PageLookupResponse(BaseModel):
    volume_no: str
    start: int
    end: int
    as_of_rebuild_id: int = Field(
        description=(
            "本次查询看到的最近一次已提交重编编号。查询与重编并发时，"
            "整个响应固定在同一时点，不会混入未提交批次或半批次的去向。"
        )
    )
    segments: list[CurrentSegment]


class HealthOut(BaseModel):
    status: str
