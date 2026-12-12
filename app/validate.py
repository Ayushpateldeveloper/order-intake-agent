"""Independent checks on a proposed draft order.

The model's draft is never trusted: each rule below is re-checked against the
ERP. A failed check goes back to the model as a tool error (so it can correct
itself) and, once retries are used up, the email goes to a person.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from .erp import ErpClient
from .models import DraftOrder, InboundEmail

TOLERANCE = Decimal("0.01")


def check_draft(draft: DraftOrder, email: InboundEmail, erp: ErpClient, today: dt.date,
                po_ref_exists: bool) -> tuple[list[str], list[str]]:
    """Return (errors, warnings). Any error blocks the draft."""
    errors: list[str] = []
    warnings: list[str] = []

    customer = erp.customer(draft.customer_id)
    if customer is None:
        errors.append(f"customer {draft.customer_id} does not exist")
        return errors, warnings
    if email.sender_domain not in customer.email_domains:
        errors.append(f"sender domain {email.sender_domain} is not on file for {customer.id}; "
                      "the order cannot be raised for this customer from this address")
    if draft.ship_to_address_id not in {a.id for a in customer.addresses}:
        errors.append(f"ship_to_address_id {draft.ship_to_address_id} is not one of {customer.id}'s "
                      "addresses on file; new delivery addresses need a person")
    if po_ref_exists:
        errors.append(f"PO {draft.customer_po_ref} from {customer.id} already has a draft (duplicate)")
    if draft.requested_delivery and draft.requested_delivery < today:
        errors.append(f"requested_delivery {draft.requested_delivery} is in the past")

    seen: set[str] = set()
    running = Decimal("0")
    for i, line in enumerate(draft.lines, start=1):
        tag = f"line {i} ({line.product_code})"
        if line.product_code in seen:
            errors.append(f"{tag}: product appears twice; merge the lines")
        seen.add(line.product_code)

        product = erp.product(line.product_code)
        if product is None:
            errors.append(f"{tag}: product code does not exist in the ERP")
            continue
        if line.unit != product.unit:
            errors.append(f"{tag}: unit '{line.unit}' but the product is sold per '{product.unit}'")
        if product.unit in ("coil", "pcs") and line.quantity != line.quantity.to_integral_value():
            errors.append(f"{tag}: quantity must be a whole number of {product.unit}")

        price = erp.price(customer.id, line.product_code)
        if price is None or abs(price.unit_price - line.unit_price) > TOLERANCE:
            expected = price.unit_price if price else "unknown"
            errors.append(f"{tag}: unit_price {line.unit_price} does not match the ERP price {expected}")
        expected_total = (line.quantity * line.unit_price).quantize(Decimal("0.01"))
        if abs(expected_total - line.line_total) > TOLERANCE:
            errors.append(f"{tag}: line_total {line.line_total} should be {expected_total}")
        running += line.line_total

        stock = erp.stock(line.product_code)
        if stock is not None and stock.available < line.quantity:
            warnings.append(f"{tag}: only {stock.available} {product.unit} in stock, ordered {line.quantity}")

    if abs(running - draft.subtotal) > TOLERANCE:
        errors.append(f"subtotal {draft.subtotal} should be {running}")
    return errors, warnings
