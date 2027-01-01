"""Bill-splitting pages: the receipt checks, and the page's own arithmetic."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app import split
from app.security import is_valid_slug

_SKILL = Path(__file__).parent.parent / "skills" / "htmlet-split" / "SKILL.md"
_example = re.search(r"```json\n(.*?)```", _SKILL.read_text(encoding="utf-8"), re.S)
assert _example
# The example agents copy from, so these tests also keep it valid.
RECEIPT: dict[str, Any] = json.loads(_example[1])

# The page's script above its rendering code, run on given links and random splits.
NODE = """
const [data, js, links] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const page = new Function('document', 'location', 'history',
  js + '; return {calc, encode, decode, IT, P, get: () => S, set: s => { S = s; }};')(
  {getElementById: () => ({textContent: data})}, {hash: ''}, {});
const sum = a => a.reduce((x, y) => x + y, 0);
const first = page.calc().pay, accepted = links.map(l => page.decode(l) !== null);
let seed = 7, wrong = 0;
const rnd = n => (seed = seed * 48271 % 2147483647) % n;
for (let i = 0; i < 2000; i++) {
  const a = page.IT.map(() => page.P.map(() => rnd(4)));
  page.set({a, t: rnd(3000), m: i % 2 ? 'eq' : 'use', p: {3: rnd(5000)}});
  const {pay, target, lines, fee, tip} = page.calc();
  const listed = lines.map((l, g) => sum(l.map(x => x[2])) + fee[g] + tip[g]);
  const same = JSON.stringify(page.decode(page.encode())) === JSON.stringify(page.get());
  if (sum(pay) !== target || pay.some(c => c < 0) || !same) wrong++;
  if (listed.some((c, g) => c !== pay[g])) wrong++;
}
console.log(JSON.stringify({first, accepted, wrong}));
"""


def data_of(page: bytes) -> dict[str, Any]:
    block = re.search(r'id="data">(.*?)</script>', page.decode(), re.S)
    assert block
    return json.loads(block[1])


def with_item(**item: Any) -> split.Receipt:  # noqa: ANN401
    """A receipt with one item and a matching total."""
    item = {"name": "x", "price": 1} | item
    order = {"name": "o", "items": [item]}
    total = item.get("qty", 1) * item["price"]
    return split.Receipt.model_validate(RECEIPT | {"total": total, "orders": [order]})


def test_the_documented_example() -> None:
    items = data_of(split.render(split.Receipt.model_validate(RECEIPT)))["orders"][0][
        "items"
    ]

    assert [i["total"] for i in items] == [1000, 4000, 950, 1750]
    assert [i["split"] for i in items] == [[1, 2, 0], [0, 0, 0], [1, 1, 1], [0, 0, 0]]


@pytest.mark.parametrize(
    ("item", "shares"),
    [
        ({}, [1, 1, 1]),
        ({"qty": 10}, [4, 4, 4]),  # covers all ten pieces
        ({"qty": 2, "unit": "kg"}, [1, 1, 1]),  # a weighed item is one piece
    ],
)
def test_all_means_everyone_equally(item: dict, shares: list[int]) -> None:
    data = split.page_data(with_item(who="all", **item))
    assert data["orders"][0]["items"][0]["split"] == shares


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"total": 78}, "add up to 77.99, but the receipt's total is 78.00"),
        ({"people": ["Ana", "Ben", "Cleo", "Ana"]}, "different names"),
        ({"people": ["Ana", "Ben"] + ["x"] * 7}, "at most 8"),
        ({"currency": "€"}, "currency"),
        ({"orders": []}, "orders"),
        ({"totl": 1}, "totl"),
    ],
)
def test_bad_receipts_are_refused(change: dict, message: str) -> None:
    with pytest.raises((split.ReceiptError, ValidationError), match=message):
        split.render(split.Receipt.model_validate(RECEIPT | change))


@pytest.mark.parametrize(
    ("item", "fee", "message"),
    [
        ({"qty": 0.5}, 0, "needs a unit"),
        ({"qty": 100}, 0, "at most 99 pieces"),
        ({"who": ["Zoe"]}, 0, "'Zoe' is not in people"),
        ({"price": 1}, -2, "discounts exceed"),
        ({"price": 0}, 2, "cost 0"),
    ],
)
def test_bad_items_are_refused(item: dict, fee: float, message: str) -> None:
    receipt = with_item(**item)
    receipt.orders[0].fees = [split.Fee(name="f", amount=fee)]
    with pytest.raises(split.ReceiptError, match=message):
        split.page_data(receipt)


def test_iban_is_checked_and_can_be_added_later() -> None:
    page = split.render(split.Receipt.model_validate(RECEIPT))
    link = f"#r={data_of(page)['rev']}&a=1-0.1-1.1.1-0"
    pay_to = {"iban": "sk31 1200 0000 1987 4263 7541", "name": "Ana N."}
    receipt = split.Receipt.model_validate(RECEIPT | {"pay_to": pay_to})

    data = data_of(split.render(receipt, link))  # the older link still fits
    assert data["pay_to"] == {"iban": "SK3112000000198742637541", "name": "Ana N."}

    for typo in ("SK3112000000198742637514", "SK31", "12345", ""):
        with pytest.raises(ValidationError, match="not a valid IBAN"):
            split.PayTo(iban=typo)


def test_receipt_text_cannot_become_markup() -> None:
    evil = "</script><script>alert(1)</script>"
    page = split.render(
        split.Receipt.model_validate(RECEIPT | {"title": evil, "subtitle": evil})
    )

    assert data_of(page)["title"] == evil
    assert evil.encode() not in page


def test_slugs_are_readable_and_unguessable() -> None:
    slugs = {
        split.new_slug(t) for t in ("Kačica v šípkach", "Kačica v šípkach", "寿司")
    }

    assert len(slugs) == 3 and all(is_valid_slug(s) for s in slugs)
    assert sum(s.startswith("split-kacica-v-sipkach-") for s in slugs) == 2
    assert is_valid_slug(split.new_slug("a long name " * 16))


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_page_arithmetic_and_links() -> None:
    receipt = split.Receipt.model_validate(RECEIPT)
    receipt.orders[0].items[3].editable = True
    page = split.render(receipt)
    data = data_of(page)
    script = re.search(r"<script>\n(.*?)// --- rendering", page.decode(), re.S)
    assert script
    good, bad = (
        [
            "1-0.1-1.1.1-0",
            "1-0.1-1.1.1-0&t=500&m=eq",
            "99-0-0-0&t=500&m=use&p=3:1250",
            # not how the page writes them, but it opens them
            "001-0-0-0&m=eq&t=0500&p=03:1250",
            "1-0-0-0&p=3%3A1250&",
            "1-0-0-0&utm=x&a=9",
        ],
        [
            "1-0.1-1.1.1",  # a line short
            "1-0.1-1.1.1-0.0.0.1",  # a fourth person
            "100-0-0-0",  # over the share limit
            "1--0-0",
            "1-0-0-0&t=500&m=half",
            "1-0-0-0&t=500",
            "1-0-0-0&t=9999999999&m=eq",
            "1-0-0-0&p=0:100",  # not an editable price
            "1-0-0-0&p=3:100.",
            "1-0-0-0&p=3",
            "1-0-0-0&p=",
            "1-0-0-0&m=eq",
            f"1-0-0-0&t={'0' * 5000}x&m=eq",
        ],
    )
    links = [f"r={data['rev']}&a={rest}" for rest in good + bad]
    links.append("r=00000000&a=1-0-0-0")  # another receipt
    expected = [True] * len(good) + [False] * (len(bad) + 1)
    result = subprocess.run(
        ["node", "-e", NODE],
        input=json.dumps([json.dumps(data), script[1], links]),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    ran = json.loads(result.stdout)

    assert ran["first"] == [741, 1067, 414, 6077]  # Ana, Ben, Cleo, unassigned
    assert ran["wrong"] == 0
    assert ran["accepted"] == expected
    assert [split.valid_state(link, data) for link in links] == expected
    # a lone surrogate in an ignored field would break saving the page
    assert not split.valid_state(links[0] + "&x=\ud800", data)
