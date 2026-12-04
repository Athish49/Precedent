from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel, model_validator


class ContractIntelligenceRow(BaseModel):
    model_config = {"from_attributes": True}
    contract_id: uuid.UUID
    title: str
    contract_type: str | None
    paper_origin: str | None
    status: str | None
    counterparty_id: uuid.UUID | None
    counterparty_name: str | None
    effective_date: datetime.date | None
    expiry_date: datetime.date | None
    governing_law: str | None
    auto_renewal: bool | None
    renewal_notice_days: int | None
    liability_cap_amount: float | None
    liability_cap_basis: str | None
    payment_terms_days: int | None
    risk_score: float | None
    max_clause_severity: str | None
    created_at: datetime.datetime
    updated_at: datetime.datetime | None


class PortfolioRiskResponse(BaseModel):
    total_contracts: int
    total_high_flags: int
    total_medium_flags: int
    total_low_flags: int
    total_flags: int
    avg_weighted_flag_score: float | None
    avg_risk_score: float | None
    contracts_high_severity: int
    contracts_medium_severity: int
    contracts_low_severity: int


class ContractValueRow(BaseModel):
    model_config = {"from_attributes": True}
    contract_id: uuid.UUID
    title: str
    contract_type: str | None
    counterparty_id: uuid.UUID | None
    counterparty_name: str | None
    total_value_amount: float | None
    currency: str | None
    liability_cap_amount: float | None
    liability_cap_basis: str | None
    payment_terms_days: int | None
    effective_date: datetime.date | None
    expiry_date: datetime.date | None
    duration_days: int | None
    status: str | None
    created_at: datetime.datetime


class TabularReviewRow(BaseModel):
    model_config = {"from_attributes": True}
    contract_id: uuid.UUID
    title: str
    contract_type: str | None
    paper_origin: str | None
    status: str | None
    counterparty_name: str | None
    effective_date: datetime.date | None
    expiry_date: datetime.date | None
    governing_law: str | None
    auto_renewal: bool | None
    renewal_notice_days: int | None
    payment_terms_days: int | None
    liability_cap_amount: float | None
    liability_cap_basis: str | None
    risk_score: float | None
    max_clause_severity: str | None
    high_flags: int
    medium_flags: int
    low_flags: int
    open_obligations: int
    overdue_obligations: int
    proposed_redlines: int | None
    accepted_redlines: int | None
    created_at: datetime.datetime
    updated_at: datetime.datetime | None


class RenewalDashboardRow(BaseModel):
    model_config = {"from_attributes": True}
    contract_id: uuid.UUID
    title: str
    contract_type: str | None
    counterparty_id: uuid.UUID | None
    counterparty_name: str | None
    expiry_date: datetime.date | None
    days_remaining: int | None = None
    auto_renewal: bool | None
    renewal_notice_days: int | None
    governing_law: str | None
    risk_score: float | None
    max_clause_severity: str | None
    renewal_recommendation: str | None
    renewal_rationale: str | None
    compliance_pass: str | None
    last_alert_at: datetime.datetime | None
    alert_acknowledged: bool | None
    contract_status: str | None

    @model_validator(mode='after')
    def compute_days_remaining(self) -> 'RenewalDashboardRow':
        if self.expiry_date is not None and self.days_remaining is None:
            self.days_remaining = (self.expiry_date - datetime.date.today()).days
        return self
