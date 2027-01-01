"""Bill-splitting pages: a receipt in, a self-contained HTML page out.

People tap who had what, and the page shows what each of them pays. The split is
kept in the page's URL fragment, because hosted pages have no storage (see the
sandbox CSP in ``config.py``) and so that sharing the link shares the split.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import secrets
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

_TEMPLATE = Path(__file__).parent / "templates" / "split.html"
MAX_SHARES = 99  # per person and item; the page refuses links with more
MAX_AMOUNT = 10_000_000  # the page's limit for typed amounts

Text = Annotated[str, Field(min_length=1, max_length=200)]
Amount = Annotated[float, Field(ge=0, le=MAX_AMOUNT, allow_inf_nan=False)]


class ReceiptError(ValueError):
    """The receipt or link can't be used; the message says why."""


def _iban(value: str) -> str:
    """Compact form. The checksum matters: a typo would send the money elsewhere."""
    iban = "".join(value.split()).upper()
    if re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", iban):
        # The standard check: country and check digits go last, letters become numbers.
        rearranged = iban[4:] + iban[:4]
        digits = "".join(str(int(char, 36)) for char in rearranged)
        checksum = int(digits) % 97
        if checksum == 1:
            return iban
    raise ValueError("not a valid IBAN; ask the user to check it")


# --- input: these descriptions are what MCP clients see ------------------- #
class _Input(BaseModel):
    # Unknown fields are refused so that a misspelled one isn't silently ignored.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Item(_Input):
    name: Text
    price: Annotated[Amount, Field(description="Price of one piece, or of one unit.")]
    qty: Annotated[float, Field(gt=0, le=MAX_AMOUNT, allow_inf_nan=False)] = 1
    unit: Annotated[
        str,
        Field(max_length=10, description="Only for weighed items, e.g. 'kg'."),
    ] = ""
    total: Annotated[
        Amount | None,
        Field(description="Only if the line total isn't qty × price."),
    ] = None
    note: Annotated[str, Field(max_length=200)] = ""
    who: Annotated[
        Literal["all"] | list[str] | None,
        Field(
            description="Who had it, if the user said so: 'all', or names from "
            "`people`, repeated for more pieces. Otherwise leave it out."
        ),
    ] = None
    editable: Annotated[
        bool, Field(description="Show a price field, for a price you estimated.")
    ] = False


class Fee(_Input):
    name: Text
    amount: Annotated[
        float,
        Field(
            ge=-MAX_AMOUNT,
            le=MAX_AMOUNT,
            allow_inf_nan=False,
            description="Negative for a discount.",
        ),
    ]


class Order(_Input):
    name: Text
    items: Annotated[list[Item], Field(min_length=1)]
    fees: Annotated[
        list[Fee],
        Field(
            description="Delivery, service, discounts. Spread over this order by what "
            "each person had."
        ),
    ] = []


class Tip(_Input):
    amount: Amount = 0
    mode: Annotated[
        Literal["use", "eq"],
        Field(description="'use' splits it by consumption, 'eq' equally."),
    ] = "use"


class PayTo(_Input):
    iban: Annotated[
        str,
        Field(
            max_length=50,
            description="Only one the user gave you for this, never one printed on "
            "the receipt. Everyone who opens the page sees it.",
        ),
        AfterValidator(_iban),
    ]
    name: Annotated[
        str,
        Field(max_length=70, description="Account holder, as the bank knows them."),
    ] = ""


class Receipt(_Input):
    title: Annotated[Text, Field(description="E.g. the restaurant's name.")]
    subtitle: Annotated[str, Field(max_length=200)] = ""
    lang: Annotated[
        Literal["sk", "en"], Field(description="Page language. Match the user's.")
    ]
    currency: Annotated[
        str, Field(pattern=r"^[A-Z]{3}$", description="Three-letter code.")
    ] = "EUR"
    people: Annotated[
        list[Text],
        Field(
            min_length=2,
            max_length=8,
            description="Who is paying. First names only: the page is public. A couple "
            "paying together can be one name.",
        ),
    ]
    total: Annotated[
        Amount,
        Field(
            description="The total printed on the receipt, without the tip. Items and "
            "fees must add up to it."
        ),
    ]
    tip: Annotated[
        Tip | None, Field(description="Leave it out to hide the tip box.")
    ] = None
    pay_to: Annotated[
        PayTo | None,
        Field(description="The account of whoever paid the bill, to be paid back."),
    ] = None
    orders: Annotated[
        list[Order], Field(min_length=1, description="One per receipt or order.")
    ]
    accent: Annotated[
        str,
        Field(
            pattern=r"^#[0-9a-fA-F]{6}$",
            description="Header colour, dark enough for white text.",
        ),
    ] = "#7a1521"


# --- receipt -> page ------------------------------------------------------ #
def _cents(*factors: float) -> int:
    product = Decimal(100)
    for factor in factors:
        product *= Decimal(str(factor))  # str: 0.406 * 152 must not pick up noise
    return int(product.quantize(Decimal(1), ROUND_HALF_UP))


def _money(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


def _item_data(item: Item, people: list[str]) -> dict[str, Any]:
    if not item.unit and not item.qty.is_integer():
        raise ReceiptError(f"{item.name!r}: a fractional qty needs a unit, e.g. 'kg'")
    # A weighed item is one thing to share, however many kg it is.
    pieces = 1 if item.unit else int(item.qty)
    if item.who == "all":  # enough shares to cover every piece, like the page's button
        shares_each = -(-pieces // len(people))  # rounded up
        split = [shares_each] * len(people)
    else:
        who = item.who or []
        if unknown := [name for name in who if name not in people]:
            raise ReceiptError(f"{item.name!r}: {unknown[0]!r} is not in people")
        split = [who.count(name) for name in people]
    if max(pieces, *split) > MAX_SHARES:
        raise ReceiptError(
            f"{item.name!r}: at most {MAX_SHARES} pieces per item; split it into more"
        )
    total = _cents(item.qty, item.price) if item.total is None else _cents(item.total)
    return {
        "name": item.name,
        "note": item.note,
        "qty": item.qty if item.unit else pieces,
        "unit": item.unit,
        "price": _cents(item.price),
        "total": total,
        "editable": item.editable,
        "split": split,
    }


def _order_data(order: Order, people: list[str]) -> dict[str, Any]:
    items = [_item_data(item, people) for item in order.items]
    fees = [{"name": fee.name, "amount": _cents(fee.amount)} for fee in order.fees]
    ordered = sum(item["total"] for item in items)
    charged = sum(fee["amount"] for fee in fees)
    total = ordered + charged
    if total < 0:
        raise ReceiptError(f"{order.name!r}: its discounts exceed what was ordered")
    if charged and not ordered:
        raise ReceiptError(
            f"{order.name!r}: its fees can't be spread over items that cost 0"
        )
    return {
        "name": order.name,
        "items": items,
        "fees": fees,
        "total": total,
    }


def page_data(receipt: Receipt) -> dict[str, Any]:
    """Check the receipt and turn it into the page's data block, in cents."""
    people = receipt.people
    if len(set(people)) != len(people):
        raise ReceiptError("people must be different names")
    orders = [_order_data(order, people) for order in receipt.orders]
    added = sum(order["total"] for order in orders)
    printed = _cents(receipt.total)
    if added != printed:
        raise ReceiptError(
            f"items and fees add up to {_money(added)}, but the receipt's total is "
            f"{_money(printed)}. Read the receipt again and fix the wrong line; don't "
            "change a number only to make the sum match."
        )
    # Identifies what a link's split refers to: who, and which items in which order.
    # Changing any of it makes old links invalid instead of wrong.
    items = [item for order in orders for item in order["items"]]
    lines = [[item["name"], item["qty"], item["total"]] for item in items]
    identity = json.dumps([people, lines])
    revision = hashlib.sha256(identity.encode()).hexdigest()[:8]
    tip = receipt.tip
    tip_data = {"amount": _cents(tip.amount), "mode": tip.mode} if tip else None
    return {
        "title": receipt.title,
        "subtitle": receipt.subtitle,
        "lang": receipt.lang,
        "currency": receipt.currency,
        "people": people,
        "orders": orders,
        "tip": tip_data,
        "pay_to": receipt.pay_to and receipt.pay_to.model_dump(),
        "rev": revision,
    }


def _in_range(text: str, most: int) -> bool:
    """The page's int(): digits only, leading zeros allowed, at most ``most``."""
    digits = text.lstrip("0")  # int() itself refuses very long strings
    return (
        text.isdecimal()
        and len(digits) <= len(str(most))
        and int(digits or "0") <= most
    )


def valid_state(state: str, data: dict[str, Any]) -> bool:
    """Whether the page would accept this fragment: the same rules as its decode()."""
    if not state.isascii():  # a browser's link is; a lone surrogate can't be saved
        return False
    # Parsed like URLSearchParams: any order, %-escapes, the first of a repeated field.
    query = parse_qs(state.removeprefix("?"), keep_blank_values=True)
    fields = {name: values[0] for name, values in query.items()}
    items = [item for order in data["orders"] for item in order["items"]]
    assignments = fields.get("a", "")
    rows = [row.split(".") for row in assignments.split("-")]
    if fields.get("r") != data["rev"] or len(rows) != len(items):
        return False
    people_count = len(data["people"])
    for row in rows:
        if len(row) > people_count:
            return False
        if not all(_in_range(shares, MAX_SHARES) for shares in row):
            return False
    max_cents = MAX_AMOUNT * 100
    if "t" in fields or "m" in fields:
        tip_ok = _in_range(fields.get("t", ""), max_cents)
        if not tip_ok or fields.get("m") not in ("use", "eq"):
            return False
    price_entries = fields["p"].split(".") if "p" in fields else []
    last_index = len(items) - 1
    for entry in price_entries:
        index, _, price = entry.partition(":")
        if not _in_range(index, last_index) or not items[int(index)]["editable"]:
            return False
        if not _in_range(price, max_cents):
            return False
    return True


def render(receipt: Receipt, finished_link: str | None = None) -> bytes:
    """The page; ``finished_link``'s split becomes what the plain URL opens with."""
    data = page_data(receipt)
    if finished_link:
        state = finished_link.strip().rpartition("#")[2]
        if not valid_state(state, data):
            raise ReceiptError(
                "finished_link doesn't fit this receipt: it was cut off, or the people "
                "or items have changed since it was copied"
            )
        data["state"] = state
    data_json = json.dumps(data, ensure_ascii=False)
    values = {
        "LANG": receipt.lang,
        "TITLE": html.escape(receipt.title),
        "ACCENT": receipt.accent,
        # A raw "<" could end the <script> block that holds the data.
        "DATA": data_json.replace("<", "\\u003c"),
    }
    template = _TEMPLATE.read_text(encoding="utf-8")
    page = re.sub(
        r"__(LANG|TITLE|ACCENT|DATA)__",
        lambda match: values[match[1]],
        template,
    )
    return page.encode("utf-8")


def new_slug(title: str) -> str:
    """A readable slug nobody can guess: these pages name real people."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore")
    words = re.findall(r"[a-z0-9]+", ascii_title.decode().lower())
    readable_part = "-".join(["split", *words])[:40].rstrip("-")
    random_part = secrets.token_hex(5)
    return f"{readable_part}-{random_part}"
