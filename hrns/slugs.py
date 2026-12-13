"""PRD names: the slug made from a PRD's title, unique within its project (PRD-14)."""

import re
from collections.abc import Collection

LENGTH = 40
OTHER = re.compile(r"[^a-z0-9]+")


def slug(title: str) -> str:
    """The title lowercased, each run of other characters one `-`, none at either end, cut to 40 characters.

    Never all digits, so it can't be read as a PRD's number: `2026` gives `prd-2026`; nothing left gives `prd`.
    """
    text = OTHER.sub("-", title.lower()).strip("-")[:LENGTH].strip("-")
    if not text:
        return "prd"
    if text.isdigit():
        return f"prd-{text}"[:LENGTH]
    return text


def unique(title: str, taken: Collection[str]) -> str:
    """The title's slug, or on a clash with one already taken in the project, the first free `-2`, `-3`..."""
    base = slug(title)
    if base not in taken:
        return base
    number = 2
    while f"{base}-{number}" in taken:
        number += 1
    return f"{base}-{number}"


def label(prd_id: int, slug_text: str | None, title: str) -> str:
    """How the owner sees a PRD named: `PRD 12 checkout`, or `PRD 12 checkout-flow "Checkout flow"` when the
    title says more than the slug does."""
    name = f"PRD {prd_id} {slug_text}" if slug_text else f"PRD {prd_id}"
    return name if slug(title) == title else f'{name} "{title}"'
