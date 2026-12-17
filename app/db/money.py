"""Decimal-only monetary calculation helpers for BHD precision."""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

THREE_PLACES = Decimal("0.001")


def quantize_money(value: Decimal) -> Decimal:
    """Round a Decimal amount to BHD's three fractional digits."""
    if not isinstance(value, Decimal):
        raise TypeError("Money values must be Decimal; floating-point values are not accepted")
    if not value.is_finite():
        raise ValueError("Money values must be finite")
    try:
        return value.quantize(THREE_PLACES, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError("Money value exceeds supported precision") from exc


def calculate_line_total(quantity: Decimal, unit_price: Decimal) -> Decimal:
    """Multiply a positive Decimal quantity by a Decimal unit price."""
    if not isinstance(quantity, Decimal) or not isinstance(unit_price, Decimal):
        raise TypeError("Quantity and unit price must be Decimal values")
    if not quantity.is_finite() or quantity <= 0:
        raise ValueError("Quantity must be finite and greater than zero")
    if not unit_price.is_finite() or unit_price < 0:
        raise ValueError("Unit price must be finite and nonnegative")
    return quantize_money(quantity * unit_price)


def calculate_order_total(subtotal: Decimal, tax: Decimal, discount: Decimal) -> Decimal:
    """Calculate and quantize a nonnegative order total using Decimal values."""
    values = (subtotal, tax, discount)
    if any(not isinstance(value, Decimal) for value in values):
        raise TypeError("Order totals must use Decimal values")
    if any(not value.is_finite() or value < 0 for value in values):
        raise ValueError("Subtotal, tax, and discount must be finite and nonnegative")
    total = subtotal + tax - discount
    if total < 0:
        raise ValueError("Discount cannot exceed subtotal plus tax")
    return quantize_money(total)
