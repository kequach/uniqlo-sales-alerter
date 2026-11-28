---
description: Python coding standards for source files
applyTo: "src/**/*.py"
---

# Python Standards

## Naming

- Avoid single-letter variables outside list comprehensions and lambdas.
- Use descriptive names: `safe_title` not `t`, `color_display_code` not `cd`.
- Abbreviations `pid` (product ID), `pg` (price group), `wv` (watched variant) are acceptable as they are domain-standard in this codebase.

## Constants

- Extract magic strings and numbers into module-level constants (e.g. `_SMTP_TIMEOUT`, `_MAX_STOCK_CONCURRENCY`). A value shared across modules gets one public definition (e.g. `DEFAULT_PRICE_GROUP` in `models/products.py`), never a copy per module.
- Use `frozenset` for immutable sets of valid values.

## Lint

- `ruff` enforces pycodestyle, pyflakes, isort, bugbear, pyupgrade, simplify and ruff-specific rules (`select` in `pyproject.toml`). Fix findings instead of silencing them; a necessary `noqa` names the rule and says why.

## Documentation

- All public classes and functions must have docstrings.
- Private helpers (`_name`) should have docstrings if their purpose isn't obvious from the name.
- Do NOT add comments that narrate what the code does. Comments should explain *why*.

## Logging

- Use `logger` for diagnostic output, not `print()`.
- Exception: `print()` is acceptable for intentional user-facing console output (rate-limit warnings, CLI preview).

## Error handling

- Prefer specific exception types over bare `except Exception`.
- Notification libraries (python-telegram-bot, aiosmtplib) are hard dependencies: import them at module level, without `ImportError` fallbacks.
- A notification channel that fails for a known reason raises `NotificationError` with a clear diagnosis (the dispatcher logs it on one line); unexpected exceptions propagate and are logged with a traceback.
- Broad `except Exception` is only for isolation boundaries (background jobs, one channel among many, the settings API's JSON errors) and needs a comment saying why.

## Pydantic models

- All model classes need a class docstring.
- Use `Field(default_factory=...)` for mutable defaults, never `= []` or `= {}`.
