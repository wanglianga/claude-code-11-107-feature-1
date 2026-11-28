from typing import Optional

from pydantic import BaseModel, Field


class LoginIn(BaseModel):
    username: str
    password: str


class DishOut(BaseModel):
    code: str
    name: str
    station: str
    cook_seconds: int
    max_wait_seconds: int
    daily_total: int
    reserved: int
    consumed: int
    available: int
    price: int
    spec_options: dict


class SessionIn(BaseModel):
    physical_table_no: str = Field(min_length=1, max_length=16)


class ConfirmLineIn(BaseModel):
    dish_code: str
    spec: dict
    qty: int = Field(ge=1, le=20)
    remark: str = Field(default="", max_length=256)


class ConfirmIn(BaseModel):
    dispatch_policy: str = Field(default="batch", pattern="^(batch|immediate)$")
    lines: list[ConfirmLineIn] = Field(min_length=1)


class ModifyLineIn(BaseModel):
    qty: Optional[int] = Field(default=None, ge=1, le=20)
    remark: Optional[str] = Field(default=None, max_length=256)


class ItemIdsIn(BaseModel):
    item_ids: list[int] = Field(min_length=1)


class DisposalConfirmIn(BaseModel):
    note: str = Field(default="", max_length=256)


class AdvanceIn(BaseModel):
    seconds: int = Field(ge=1, le=7200)


# ---------------- 跨工位工作区 ----------------

class JobIdsIn(BaseModel):
    job_ids: list[int] = Field(min_length=1)


class ScrapBatchIn(BaseModel):
    batch_code: str = Field(min_length=1, max_length=32)
    reason: str = Field(default="", max_length=256)


class ReworkIdIn(BaseModel):
    rework_id: int


class PlatingIn(BaseModel):
    work_item_id: int


class PlatingReturnIn(BaseModel):
    record_id: int


class DowntimeIn(BaseModel):
    station: str = Field(pattern="^(HOT|STM|CLD)$")
    start_at: int = Field(ge=0)
    end_at: int = Field(ge=1)
    reason: str = Field(default="", max_length=256)


class BatchCodeIn(BaseModel):
    batch_code: str = Field(min_length=1, max_length=32)
