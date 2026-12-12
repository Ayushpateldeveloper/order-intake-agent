"""Pydantic v2 schemas: webhook payloads, tool arguments, tool results and the draft order.

Everything that crosses a boundary (HTTP in, model tool call in, ERP response in)
is parsed into one of these models first. Unknown fields are rejected, so a model
that invents an argument gets a validation error, not silent acceptance.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Money = Decimal


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------- webhook in


class Attachment(Strict):
    filename: str = Field(min_length=1, max_length=200)
    # Text already extracted by the mail gateway (OCR is out of scope here).
    # An empty string means the attachment could not be read.
    text: str = Field(default="", max_length=50_000)


class InboundEmail(Strict):
    message_id: str = Field(min_length=3, max_length=300)
    sender: str = Field(alias="from", min_length=3, max_length=320)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=50_000)
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)
    received_at: dt.datetime | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)

    @field_validator("sender")
    @classmethod
    def _email_like(cls, v: str) -> str:
        if "@" not in v or v.startswith("@") or v.endswith("@") or " " in v:
            raise ValueError("sender must be an email address")
        return v.lower()

    @property
    def sender_domain(self) -> str:
        return self.sender.rsplit("@", 1)[1]


# ---------------------------------------------------------------- tool args


class FindCustomerArgs(Strict):
    email_domain: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)


class SearchProductsArgs(Strict):
    query: str = Field(min_length=1, max_length=200)


class GetProductArgs(Strict):
    product_code: str = Field(min_length=1, max_length=40)


class CheckStockArgs(Strict):
    product_code: str = Field(min_length=1, max_length=40)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)


class GetPriceArgs(Strict):
    customer_id: str = Field(min_length=1, max_length=40)
    product_code: str = Field(min_length=1, max_length=40)


class DraftLine(Strict):
    product_code: str = Field(min_length=1, max_length=40)
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    unit: Literal["m", "coil", "pcs"]
    unit_price: Money = Field(gt=0, max_digits=12, decimal_places=2)
    line_total: Money = Field(gt=0, max_digits=14, decimal_places=2)


class DraftOrder(Strict):
    customer_id: str = Field(min_length=1, max_length=40)
    customer_po_ref: str = Field(min_length=1, max_length=60)
    ship_to_address_id: str = Field(min_length=1, max_length=40)
    requested_delivery: dt.date | None = None
    lines: list[DraftLine] = Field(min_length=1, max_length=50)
    subtotal: Money = Field(gt=0, max_digits=14, decimal_places=2)
    notes: str = Field(default="", max_length=1000)


EscalationCategory = Literal[
    "unknown_customer",
    "unknown_product",
    "missing_quantity",
    "unreadable_attachment",
    "ambiguous_unit",
    "not_a_purchase_order",
    "suspicious_instructions",
    "duplicate_po",
    "other",
]


class EscalateArgs(Strict):
    category: EscalationCategory
    reason: str = Field(min_length=3, max_length=1000)


# ---------------------------------------------------------------- ERP shapes


class Address(BaseModel):
    id: str
    label: str


class Customer(BaseModel):
    id: str
    name: str
    email_domains: list[str]
    addresses: list[Address]


class Product(BaseModel):
    code: str
    name: str
    unit: Literal["m", "coil", "pcs"]


class Stock(BaseModel):
    product_code: str
    available: Decimal


class Price(BaseModel):
    customer_id: str
    product_code: str
    unit_price: Money


# ---------------------------------------------------------------- outcomes


Outcome = Literal["draft", "escalated", "dead_letter"]


class RunResult(BaseModel):
    outcome: Outcome
    reason_category: str = ""
    reason: str = ""
    draft: DraftOrder | None = None
    warnings: list[str] = Field(default_factory=list)
    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal("0")
    models_used: list[str] = Field(default_factory=list)
    trace: list[dict] = Field(default_factory=list)
