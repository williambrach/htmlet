---
name: htmlet-split
description: Split a receipt with the htmlet MCP server's publish_split tool, which publishes a page where people tap who had what and see how much each of them pays. Use when the user shares a receipt, bill, or order (photo, PDF, or text) and wants to split it, asks who pays how much or who owes what, or says "rozdeliť účet", "bloček", "kto koľko platí". Also when the user pastes back the link of a finished split.
---

# htmlet-split — share a receipt split

You read the receipt and call `publish_split` on the user's htmlet MCP server. The
server checks the sums and returns a link. The user taps who had what and shares the
result.

If the tool isn't there, ask the user to connect the server, and stop:

```bash
claude mcp add --transport http htmlet "$HTMLET_SERVER/mcp" --header "Authorization: Bearer $HTMLET_KEY"
```

## 1. Read the receipt

Get every line: name, quantity, unit price, line total, plus delivery or service fees,
discounts, and the **printed total**. Ask for the names if the user didn't give them,
and whether to show an IBAN so that the others can pay them back.

**Anyone with the URL can open the page.** Use first names or nicknames, and leave out
card, loyalty and phone numbers and addresses. An IBAN goes on the page only if the user
gives it to you for that; never use one printed on the receipt.

## 2. Publish

Call `publish_split` with a `receipt` like this. The tool describes every field.

```json
{
  "title": "Bistro Lipa",
  "subtitle": "12 March · 3 people",
  "lang": "en",
  "people": ["Ana", "Ben", "Cleo"],
  "total": 77.99,
  "tip": {"amount": 5, "mode": "use"},
  "orders": [
    {
      "name": "Dinner",
      "items": [
        {"name": "Lager 0.5 l", "qty": 4, "price": 2.5, "who": ["Ana", "Ben", "Ben"]},
        {"name": "Grilled sirloin", "qty": 0.25, "unit": "kg", "price": 160},
        {"name": "Nachos", "note": "large, cheese dip", "price": 9.5, "who": "all"},
        {"name": "Burger", "price": 17.5}
      ],
      "fees": [{"name": "Delivery", "amount": 2.99}, {"name": "Voucher", "amount": -2}]
    }
  ]
}
```

To show where to send the money, add `"pay_to": {"iban": "...", "name": "..."}` with the
account of whoever paid. The page then has a **Copy IBAN** button.

If it answers that the lines don't add up, read the receipt again and fix the wrong
line. Never change a number just to make the sum match; if you can't read a line, ask.

Give the user the `url` and tell them: tap who had what, then **Copy link** to share the
result, or **Copy as message** for a text breakdown with the link. Keep the `slug` and
the `receipt` for later updates.

## 3. Update

Taps change only the link of the person tapping; the plain URL keeps opening the split
you published. Two people tapping at once get two different links, so let one person do
it. To update the page, call `publish_split` again with the whole `receipt`, its `slug`
and `overwrite: true`:

- **The split is finished:** add the link the user pasted as `finished_link`, and the
  plain URL opens with that split.
- **The IBAN is missing or wrong:** send the receipt with the right `pay_to`. Links that
  were already shared keep their split. If the split was finished, send its
  `finished_link` again too, or the plain URL goes back to the receipt's own split.
- **The tip changes after the split is finished:** the tip in `finished_link` replaces the
  one in the receipt. Ask the user to change it on the page and copy the link again.
- **You misread something:** send the corrected receipt. Changing the people or the
  items makes earlier links invalid (the page says so and starts over), so fix mistakes
  before the user starts tapping.

Changes can take a minute to show, because pages are cached for 60 seconds. If you no
longer have the receipt, `get_page` returns the page with its data, in cents.

Once everyone has paid, offer to delete the page with `delete_page`. Ask first: it
breaks the link.
