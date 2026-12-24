# Demo outputs

These are synthetic examples that show output shape. They are not case studies, testimonials, or promised results.

## Mini demo: Paid Traffic Waste Triage

### Inputs

- Meta Ads export summary
- Product margin CSV
- Product page URL
- Inventory notes

### Expected output shape

#### Triage verdict

The likely leak is not only paid media. The ad export shows high spend on two products with acceptable ROAS, but the margin file suggests one product may be unprofitable after refunds and fulfillment. Treat this as a margin and product mix issue before scaling.

#### Waste table

| Segment | Evidence | Likely layer | Severity | Confidence | Business impact | Effort | Owner decision |
|---|---|---|---|---|---|---|---|
| Campaign promotes low-margin SKU A | `export`, `margin_csv` | margin/product mix | high | medium | margin | S | investigate |
| Landing page B has high clicks and low purchase rate | `export`, `url` | product page | medium | medium | conversion | M | test |
| Catalog item C has availability mismatch | `feed_diagnostics`, `needs_data` | feed/inventory | high | low | revenue/risk | S | investigate |

#### Action queue

1. Verify contribution margin and refund rate for SKU A before increasing budget.
2. Run Product Page Conversion Review on landing page B.
3. Check Merchant Center or catalog diagnostics for item C.

#### What not to do yet

- Do not scale the campaign based only on ROAS.
- Do not pause the full campaign without product-level margin and inventory confirmation.

## Mini demo: Checkout Friction Finder

### Inputs

- Cart screenshot
- Checkout screenshots
- Shipping policy
- Checkout funnel metrics

### Expected output shape

#### Checkout verdict

The largest likely friction is late disclosure of shipping cost and delivery timing. This is supported by checkout screenshots and support questions. Conversion impact is plausible but must be measured after changes.

#### Ranked friction table

| Rank | Friction point | Evidence | Severity | Confidence | Business impact | Effort | Owner decision |
|---|---|---|---|---|---|---|---|
| 1 | Shipping cost appears after email step | `screenshot`, `policy` | high | high | conversion/support_load | S | do_now |
| 2 | Delivery window unclear until final step | `screenshot`, `support_ticket` | medium | medium | conversion | S | test |
| 3 | Discount box dominates mobile checkout | `screenshot`, `hypothesis` | low | low | conversion | XS | monitor |

#### Measurement plan

- Checkout completion rate.
- Shipping-related support tickets.
- Cart to checkout step completion.
- Purchase conversion by mobile vs desktop.

## Mini demo: Review and Objection Miner

### Inputs

- 200 owned reviews
- Product page URL
- Support objections

### Expected output shape

#### Review verdict

Customers repeatedly praise ease of use and fast setup, but negative reviews cluster around sizing uncertainty and unclear compatibility. The page should answer these before the CTA.

#### Theme table

| Theme | Evidence | Customer language | Business implication | Recommended use |
|---|---|---|---|---|
| Easy first use | `review_cluster` | "took five minutes" | proof | PDP proof block |
| Compatibility confusion | `review_cluster`, `support_ticket` | "wasn't sure if it fits" | conversion/support_load | FAQ + compatibility table |
| Sizing uncertainty | `review_cluster`, `return_reason` | "runs smaller than expected" | returns | sizing guide update |

#### Guardrail

Use customer language for insight. Do not publish quotes unless review display rights and attribution rules are clear.

---

# Demos for skills 11-20

The three script-backed demos below are **real runs** against the synthetic
inputs in [`fixtures/`](fixtures/), not hand-written numbers. The commands are the
ones you would run, from the pack folder. The commentary underneath each is the
part the skill adds. The fixtures are invented: they show output shape, not a
store's results, and the fee rates are typed in, not measured.

## Mini demo: Contribution Margin Check

### Input

[`fixtures/margin-products.csv`](fixtures/margin-products.csv): a four-SKU sales
export with units, orders, gross sales, discounts, returns, cost per item,
shipping cost, shipping charged, packaging cost and attributed ad spend. The
payment and platform fee rates are not in an export, so they are passed as flags;
a fee you do not pass is reported as missing, not treated as 0%.

```bash
python3 scripts/margin_stack.py examples/fixtures/margin-products.csv --payment-fee-pct 2.9 --payment-fee-fixed 0.30 --platform-fee-pct 0
```

### Actual script output

```text
SKUs: 4   with a complete CM2 stack: 4   CM2 total (complete SKUs only): 6330.84   CM3 total (complete, with ad spend): 1220.84
negative before ad spend: 0   negative only after ad spend: 1

sku                       units  net_revenue         cm2    cm2_%    breakeven  missing
HAT-004                      60      1910.00      919.01     48.1         2.08  -
MUG-002                     180      3300.00     1163.30     35.3         2.84  -
BAG-003                      95      4810.00     1278.11     26.6         3.76  -
TEE-001                     420      9020.00     2970.42     32.9         3.04  -
```

### What the skill does with it

The whole store cleared 6330.84 before ad spend and 1220.84 after it. That gap is
the finding, not the products.

BAG-003 is the one to look at. It carries the second-highest net revenue and the
worst margin percentage in the catalog, its breakeven ROAS is 3.76 while every
other SKU sits between 2.08 and 3.04, and it is the one SKU that is positive
before ad spend and negative after it. If the media buyer is holding one blended
ROAS target across the account, this product is being scaled at a loss and the
account average is hiding it.

#### Decision summary

| Finding | Evidence | Severity | Confidence | Business impact | Effort | Owner decision |
|---|---|---|---|---|---|---|
| BAG-003 needs ROAS 3.76 to break even against an account target near 3 | `export`, `cogs_export` | high | high | margin | XS | do_now |
| One SKU is profitable before ad spend and unprofitable after it | `export` | high | high | margin | S | investigate |
| The 2.9% and 0.30 fee inputs were typed in, not read from the export | `needs_data` | medium | high | margin | XS | investigate |

#### What not to do yet

Do not cut BAG-003. Its breakeven is a pricing and shipping question first: it
cost 640 to ship and recovered 180.

## Mini demo: LTV and Cohort Read

### Input

[`fixtures/cohort-orders.csv`](fixtures/cohort-orders.csv): 102 orders from 60
customers with order id, customer id, date, value and acquisition source.

```bash
python3 scripts/cohort_read.py examples/fixtures/cohort-orders.csv --by source
```

### Actual script output

```text
orders: 102   customers: 60   skipped rows: 0   as of: 2025-02-11 (newest order in the file)
order grain: order id; value: order total, counted once per order id
median days to second order: 56   repeat customers: 39

source          customers  repeat_%           d30 (n)           d90 (n)          d180 (n)          d365 (n)
google                 19      68.4        83.07 (19)       120.16 (14)       124.64 (12)                 -
meta                   17      64.7        78.77 (17)       121.47 (16)       134.27 (10)        161.31 (2)
organic                24      62.5        83.63 (24)       115.38 (23)       115.74 (21)       117.78 (16)

Each horizon is averaged over the customers OLD ENOUGH to have reached it,
and (n) is how many that was, measured against 2025-02-11. A dash means nobody in
that group has reached the horizon yet. It is not a zero, and a small (n)
is not a comparable number: say the n whenever you quote the value.
(known of mature) means some of those customers had an order of unknown value
in the window and are not in the average; n/a means none had a known value.
repeat_% counts every customer in the group, including recent ones, so it
understates a young group; compare it only between groups of similar age.
```

### What the skill does with it

The median second order lands at day 56, which is the number the retention flows
should be built around. Anything firing at day 7 is talking to people who have
not finished the first product yet.

The source comparison looks close at day 90 (115.38 to 121.47) and it is not
decidable: those are 14, 16 and 23 customers. Meta shows 161.31 at day 365 on
two customers, which is not reportable, and google has nobody at 365 days yet.
The repeat rate counts recent customers too, so it understates the youngest
group. The honest output names the gap and asks for more history rather than
moving budget on it.

#### Decision summary

| Finding | Evidence | Severity | Confidence | Business impact | Effort | Owner decision |
|---|---|---|---|---|---|---|
| Median second order at day 56; no lifecycle flow currently targets that window | `cohort_export` | high | high | retention | S | do_now |
| Sources differ by under 6 at day 90 on 14 to 23 customers, which is not a decidable difference | `cohort_export`, `hypothesis` | low | low | retention | M | monitor |
| Only organic has more than two customers at 365 days, so no annual LTV exists for paid sources | `needs_data` | medium | high | retention | S | investigate |

#### What not to do yet

Do not set CAC targets from a 365-day LTV. The column is nearly empty for a reason.

## Mini demo: Catalog Content Audit

### Input

[`fixtures/catalog.csv`](fixtures/catalog.csv): a 220-SKU catalog export with
descriptions, category, image counts, revenue, GTIN and brand.

```bash
python3 scripts/catalog_scan.py examples/fixtures/catalog.csv
```

### Actual script output

The first block of the printed report; the work queue that follows it is cut here.

```text
products: 220   thin: 148   empty: 13   duplicate copy: 36 products in 1 clusters
attributes checked: brand, gtin
attribute gaps: gtin=61, brand=31

category                      products    thin   empty   dupes    img_gap      revenue
Accessories                         73      56       2      36         26    138424.23
Tees                                74      47       6       0         30    124154.69
Outerwear                           73      45       5       0         20    121135.01
```

### What the skill does with it

Thirty-six products share one description word for word, and all of them sit in
Accessories. One cluster, one category, one cause: supplier copy pasted in
unedited, which every other reseller of those products also has. That text is
34 words, so it is also counted among the thin descriptions.

The GTIN gap is the blocker, not the copy. Sixty-one products without an
identifier will fail a marketplace push regardless of how good their descriptions
become, so that queue runs first even though it is duller work.

#### Decision summary

| Finding | Evidence | Severity | Confidence | Business impact | Effort | Owner decision |
|---|---|---|---|---|---|---|
| 61 products have no GTIN, which blocks the planned marketplace push | `export`, `feed_diagnostics` | critical | high | revenue | M | do_now |
| 36 Accessories products share identical supplier copy | `export` | high | high | conversion/risk | M | do_now |
| 148 thin descriptions: 36 are that one supplier text, the other 112 sit in all three categories (Tees 47, Outerwear 45, Accessories 20) | `export` | medium | high | conversion | L | test |

#### What not to do yet

Do not start rewriting 148 descriptions. Close the identifier gap, then fix the
one duplicate cluster, then measure whether description length moves anything.

## Output shapes for the rest

The remaining skills follow the same contract: a verdict with confidence, a
ranked table with an evidence tag per row, a decision summary, an explicit
"what not to do yet", and a missing-data list. What differs is the middle table.

| Skill | The table that carries the finding | The line owners most often skip |
|---|---|---|
| Promo and Discount Impact Review | Promo window versus baseline, then the trough after | Whether ad spend also rose during the promo |
| Shipping Economics Review | Recovery rate by zone and order value band | Which threshold change risks conversion |
| Subscription Churn Review | Survival by cycle, split voluntary / involuntary / paused | The share that is simply failed cards |
| AI Shopping Readiness | Element by element legibility, with the date checked | What the platform already supports natively |
| Chargeback and Fraud Pattern Review | Reason family (a label from the filing, not a verified cause) versus the evidence for a store-side cause | The cost of the good orders current rules reject |
| Onsite Search and Merchandising Review | Query, volume, failure type | Whether the product already exists under another name |
| Launch Readiness Check | Eight-layer readiness board with owners | The oversell scenario |
