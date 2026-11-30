"""请求 / 响应模型。所有金额字段均为整数分。"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


def _clean_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("不能为空")
    return value


def _clean_project(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("不能为空")
    return value


class SponsorCreate(BaseModel):
    name: str = Field(..., max_length=120)
    quota_cents: int = Field(..., ge=1, description="登记额度（分）")
    projects: List[str] = Field(..., min_length=1, description="可配项目列表")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)

    @field_validator("projects")
    @classmethod
    def _projects(cls, v: List[str]) -> List[str]:
        cleaned = []
        for item in v:
            p = _clean_project(item)
            if p not in cleaned:
                cleaned.append(p)
        if not cleaned:
            raise ValueError("至少登记一个可配项目")
        return cleaned


class DonationCreate(BaseModel):
    donor_name: str = Field(..., max_length=120)
    project: str = Field(..., max_length=120)
    amount_cents: int = Field(..., ge=1, description="捐款金额（分）")

    @field_validator("donor_name")
    @classmethod
    def _donor(cls, v: str) -> str:
        return _clean_name(v)

    @field_validator("project")
    @classmethod
    def _project(cls, v: str) -> str:
        return _clean_project(v)


class RefundRequest(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class SponsorOut(BaseModel):
    id: int
    name: str
    quota_cents: int
    available_cents: int
    committed_cents: int
    released_cents: int
    projects: List[str]
    created_at: str


class DonationOut(BaseModel):
    id: int
    donor_name: str
    project: str
    amount_cents: int
    created_at: str
    status: str = Field(description="待配捐 / 已开单 / 已退捐")
    refunded_at: Optional[str] = None
    refund_reason: Optional[str] = None
    voucher_id: Optional[int] = None
    certificate_id: Optional[int] = Field(
        default=None, description="当前包含该笔的有效捐赠证明编号，无则 null"
    )


class TrialLineOut(BaseModel):
    sponsor_id: int
    sponsor_name: str
    amount_cents: int


class TrialDonationOut(BaseModel):
    donation_id: int
    donor_name: str
    project: str
    amount_cents: int
    matched_cents: int
    lines: List[TrialLineOut]


class TrialSponsorOut(BaseModel):
    sponsor_id: int
    sponsor_name: str
    available_cents: int
    used_cents: int
    remaining_cents: int


class TrialOut(BaseModel):
    id: str
    state_version: int
    created_at: str
    total_cents: int
    donations: List[TrialDonationOut]
    sponsors: List[TrialSponsorOut]


class IssueVoucherRequest(BaseModel):
    trial_id: str
    donation_id: int


class VoucherLineOut(BaseModel):
    sponsor_id: int
    sponsor_name: str
    amount_cents: int
    released: bool
    released_at: Optional[str] = None


class VoucherOut(BaseModel):
    id: int
    donation_id: int
    trial_id: str
    total_cents: int
    donor_name: str
    project: str
    donation_amount_cents: int
    created_at: str
    donation_refunded: bool
    donation_refunded_at: Optional[str] = None
    fully_released: bool
    lines: List[VoucherLineOut]


class ReleaseRequest(BaseModel):
    sponsor_id: int


class ReleaseOut(BaseModel):
    voucher_id: int
    sponsor_id: int
    released: bool
    already_released: bool
    released_at: Optional[str] = None
    sponsor_available_cents: int


class CertificateCreate(BaseModel):
    donation_ids: List[int] = Field(
        ..., min_length=1, description="合开的捐款编号列表（同一捐赠人）"
    )
    title: str = Field(..., max_length=120, description="证明抬头")

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        return _clean_name(v)

    @field_validator("donation_ids")
    @classmethod
    def _ids(cls, v: List[int]) -> List[int]:
        # 去重保序：同一笔重复提交不影响合开结果。
        return list(dict.fromkeys(v))


class CertificateLineOut(BaseModel):
    donation_id: int
    donor_name: str
    project: str
    amount_cents: int = Field(description="捐款本金（分）")
    refunded: bool
    refunded_at: Optional[str] = None


class CertificateOut(BaseModel):
    id: int
    title: str
    status: str = Field(description="valid 有效 / void 已作废")
    total_cents: int = Field(description="证明金额：明细捐款本金合计（分）")
    created_at: str
    voided_at: Optional[str] = None
    replaces_id: Optional[int] = Field(
        default=None, description="本证明换发自哪一份旧证明"
    )
    replaced_by_id: Optional[int] = Field(
        default=None, description="本证明作废后换发的新证明编号"
    )
    current_certificate_id: Optional[int] = Field(
        default=None,
        description="沿换发链找到的当前有效证明编号；无有效证明时为 null",
    )
    lines: List[CertificateLineOut]


class MessageOut(BaseModel):
    detail: str
