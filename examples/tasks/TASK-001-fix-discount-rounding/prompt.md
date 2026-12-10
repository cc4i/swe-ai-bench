# Task: Fix Cent Rounding in `apply_discount`

## Problem Context
`apply_discount(amount_cents: int, discount_percent: float) -> int` in `billing.py` currently truncates fractional discount cents using `int(...)` instead of rounding to the nearest integer cent. For example, `apply_discount(199, 15.0)` computes a discount of `29.85` cents, truncates it to `29`, and returns `170` instead of `169`.

## Requirements
- Update `apply_discount` in `billing.py` so the discount amount is rounded to the nearest integer cent using `round(...)`.
- Preserve input validation for negative `amount_cents` and out-of-range `discount_percent` (`[0.0, 100.0]`).
- Keep the function signature and return type (`int`) unchanged, and make only the minimal change required.
