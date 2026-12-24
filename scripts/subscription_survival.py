#!/usr/bin/env python3
"""Build subscription survival by cycle, split by churn type.

Used by: subscription-churn-review-ecommerce

Why this exists: this is cohort maths wearing a different hat, and it has the
same failure mode. A single churn percentage tells you nothing, because failed
cards and deliberate cancellations have different fixes. This splits them
mechanically and applies the same maturity guard the cohort script uses: a
subscriber who is still active has not had the chance to leave at the next
renewal yet, so they are not counted as having survived it.

Input: one CSV with a row per SUBSCRIBER.

  status                 required (active / cancelled / paused / past_due ...)
  cycles                 required, whole billing cycles completed
  subscriber or id       optional; a repeated id is counted once, with the most cycles
  reason                 optional, cancellation reason
  churn_type             optional, voluntary / involuntary if your platform says

Status buckets (the mapping is printed so it can be checked):
  active    status starts with active, current, live, trial(ing), pending, onboarding or
            scheduled. "Inactive", "Deactivated" and "Delivered" are NOT active.
  paused    status starts with paus, skip, hold or snooze. A pause is still open: it is
            shown in its own column and is not counted as churn.
  ended     anything else (cancelled, expired, churned, past_due, unpaid ...).
Look at the printed mapping: a status the script does not know is treated as ended.

When churn_type is absent it is inferred from the status and reason text, and
only from clear billing wording: payment failed, declined, dunning, expired card,
insufficient funds, billing error, past due, unpaid. A reason such as "card budget"
or "too expensive" is NOT billing. That inference is printed so it can be
checked, because it is the number the whole analysis turns on.

usage:
  python3 scripts/subscription_survival.py subscribers.csv
  python3 scripts/subscription_survival.py subscribers.csv --max-cycle 12 --json

exit 0 = ran, 2 = could not run.
"""
import argparse
import csv
import json
import re
import sys

ALIASES = {
    "subscriber": ["subscriber", "subscriber id", "id", "customer", "customer id", "email"],
    "status": ["status", "state", "subscription status"],
    "cycles": ["cycles", "cycle", "billing cycles", "cycles completed", "charge count"],
    "reason": ["reason", "cancellation reason", "cancel reason", "churn reason"],
    "churn_type": ["churn type", "churn_type", "cancellation type"],
}
INVOLUNTARY = re.compile(
    r"payment (failed|failure|declined)|failed payment|declin|dunning|expired card|card expired"
    r"|insufficient (funds|balance)|billing error|past due|unpaid", re.I)
PAUSED = re.compile(r"^(paus|skip|hold|snooz)", re.I)
ACTIVE = re.compile(r"^(active|current|live|trial|trialing|pending|onboarding|scheduled)\b", re.I)


TOTAL_LABELS = {"total", "totals", "grand total"}


def is_total_row(row, *name_cols):
    """True for an export's own totals line. Counting it next to the rows it
    sums would add a subscriber who does not exist."""
    for cell in [next(iter(row.values()), "")] + [row.get(c) for c in name_cols]:
        label = str(cell or "").strip().casefold()
        if label in TOTAL_LABELS or label.startswith("total:"):
            print("NOTE: totals row left out: %s" % cell, file=sys.stderr)
            return True
    return False


def norm(s):
    return " ".join(str(s or "").strip().lower().replace("_", " ").split())


def to_cycles(raw):
    """A whole number of cycles, or None. 1,5 and 3.5 are not cycle counts."""
    s = str(raw or "").strip().replace(" ", "")
    if re.fullmatch(r"\d+(\.0+)?", s):
        return int(float(s))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv_path")
    ap.add_argument("--max-cycle", type=int, default=12)
    ap.add_argument("--billing-share-pct", type=float, default=25.0,
                    help="share of endings from failed billing above which the billing read is "
                         "printed (a working threshold, default 25)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if args.max_cycle < 1:
        print("--max-cycle must be at least 1", file=sys.stderr)
        return 2

    try:
        with open(args.csv_path, newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
    except OSError as exc:
        print("could not read %s: %s" % (args.csv_path, exc), file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        print("could not read %s as UTF-8 text; save the export as CSV UTF-8" % args.csv_path,
              file=sys.stderr)
        return 2
    if not rows:
        print("no rows", file=sys.stderr)
        return 2

    header = {norm(h): h for h in rows[0].keys() if h}
    cm = {}
    for key, aliases in ALIASES.items():
        for alias in aliases:
            if alias in header:
                cm[key] = header[alias]
                break
    missing = [k for k in ("status", "cycles") if k not in cm]
    if missing:
        print("missing required columns: %s" % ", ".join(missing), file=sys.stderr)
        print("columns found: %s" % ", ".join(h for h in rows[0].keys() if h), file=sys.stderr)
        return 2

    subs, skipped_status, skipped_cycles, inferred, never_billed, duplicates = [], 0, 0, 0, 0, 0
    seen = {}
    mapping = {}
    for row in rows:
        if is_total_row(row, cm["status"], cm.get("subscriber")):
            continue
        cycles = to_cycles(row.get(cm["cycles"]))
        status = str(row.get(cm["status"]) or "").strip()
        if not status:
            skipped_status += 1
            continue
        if cycles is None:
            skipped_cycles += 1
            continue
        reason = str(row.get(cm["reason"]) or "") if cm.get("reason") else ""
        declared = str(row.get(cm["churn_type"]) or "").strip().lower() if cm.get("churn_type") else ""
        sid = str(row.get(cm["subscriber"]) or "").strip().lower() if cm.get("subscriber") else ""

        was_inferred = False
        if ACTIVE.search(status):
            kind = "active"
        elif PAUSED.search(status):
            kind = "paused"
        elif cycles < 1:
            # Nobody who never completed a cycle can have churned out of one.
            # Counting them inflates the voluntary bucket, which is the number
            # the involuntary share is measured against.
            kind = "never_billed"
        elif declared in ("voluntary", "involuntary"):
            kind = declared
        else:
            kind = "involuntary" if INVOLUNTARY.search(status + " " + reason) else "voluntary"
            was_inferred = True
        mapping.setdefault(status, {"bucket": kind if kind in ("active", "paused", "never_billed") else "ended", "rows": 0})
        mapping[status]["rows"] += 1
        rec = {"cycles": cycles, "kind": kind, "reason": reason.strip(), "inferred": was_inferred}
        if sid:
            if sid in seen:
                duplicates += 1
                if cycles <= seen[sid]["cycles"]:
                    continue
                subs.remove(seen[sid])
            seen[sid] = rec
        subs.append(rec)
    inferred = sum(1 for s in subs if s["inferred"])
    never_billed = sum(1 for s in subs if s["kind"] == "never_billed")
    subs = [s for s in subs if s["kind"] != "never_billed"]

    if not subs:
        print("no usable subscriber rows (%d without a status, %d without a whole-number cycle count)"
              % (skipped_status, skipped_cycles), file=sys.stderr)
        return 2

    total = len(subs)
    max_cycle = min(args.max_cycle, max(s["cycles"] for s in subs) + 1)

    table = []
    for c in range(1, max_cycle + 1):
        # Only subscribers who reached this cycle can be judged at it. Someone
        # who left right after cycle c counts as churn at c. Someone who went on
        # to cycle c+1 or later survived c. Someone still active, or paused, at
        # exactly c has not reached the next renewal yet: no verdict either
        # way, so they are left out of the churn denominator.
        reached = [s for s in subs if s["cycles"] >= c]
        if not reached:
            continue
        left = [s for s in subs if s["cycles"] == c and s["kind"] in ("voluntary", "involuntary")]
        survived = sum(1 for s in subs if s["cycles"] > c)
        open_here = sum(1 for s in subs if s["cycles"] == c and s["kind"] in ("active", "paused"))
        decided = len(left) + survived
        row = {
            "cycle": c,
            "reached": len(reached),
            "share_of_all_pct": round(len(reached) / total * 100.0, 1),
            "open_at_this_cycle": open_here,
            "decided": decided,
            "left_at_this_cycle": len(left),
            "voluntary": sum(1 for s in left if s["kind"] == "voluntary"),
            "involuntary": sum(1 for s in left if s["kind"] == "involuntary"),
            "churn_at_cycle_pct": round(len(left) / decided * 100.0, 1) if decided else None,
        }
        table.append(row)

    ended = [s for s in subs if s["kind"] in ("voluntary", "involuntary")]
    paused_now = sum(1 for s in subs if s["kind"] == "paused")
    split = {
        "voluntary": sum(1 for s in ended if s["kind"] == "voluntary"),
        "involuntary": sum(1 for s in ended if s["kind"] == "involuntary"),
    }

    reasons = {}
    for s in ended:
        if s["reason"]:
            reasons[s["reason"].lower()] = reasons.get(s["reason"].lower(), 0) + 1
    top_reasons = sorted(reasons.items(), key=lambda kv: -kv[1])[:10]

    result = {
        "subscribers": total, "rows_skipped": skipped_status + skipped_cycles,
        "rows_skipped_detail": {"no_status": skipped_status, "cycles_not_a_whole_number": skipped_cycles},
        "duplicate_ids_collapsed": duplicates,
        "churn_type_inferred_for": inferred,
        "rows_never_billed_excluded_from_churn": never_billed,
        "paused_now": paused_now,
        "ended": len(ended), "split": split,
        "status_mapping": mapping,
        "survival": table, "top_reasons": top_reasons,
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print("subscribers: %d   ended: %d   paused now: %d   skipped rows: %d"
          % (total, len(ended), paused_now, skipped_status + skipped_cycles))
    if skipped_status or skipped_cycles:
        print("NOTE: skipped %d rows without a status and %d whose cycle count is not a whole number."
              % (skipped_status, skipped_cycles))
    if duplicates:
        print("NOTE: %d repeated subscriber ids were collapsed to the row with the most cycles."
              % duplicates)
    if ended:
        inv_share = split["involuntary"] / len(ended) * 100.0
        print("voluntary %d   involuntary %d (%.1f%% of all endings)"
              % (split["voluntary"], split["involuntary"], inv_share))
    print("status mapping (check it; an unknown status is treated as ended):")
    for status, m in sorted(mapping.items(), key=lambda kv: -kv[1]["rows"]):
        print("  %-28s -> %-12s %d rows" % (status[:28], m["bucket"], m["rows"]))
    if never_billed:
        print("NOTE: %d subscribers had completed 0 cycles (trial, not yet billed, or cancelled "
              "before the first charge) and are left out of churn." % never_billed)
    if paused_now:
        print("NOTE: %d paused subscribers are not counted as churn; a pause may still resume. "
              "Watch them separately." % paused_now)
    if inferred:
        print("NOTE: churn type was INFERRED from status/reason text for %d rows. "
              "The involuntary share is the number this whole analysis turns on, "
              "so confirm it against the billing platform before acting." % inferred)
    print()
    print("%7s %9s %8s %7s %9s %9s %11s %9s %9s"
          % ("cycle", "reached", "%of all", "open", "decided", "left here", "churn at %",
             "volunt.", "involunt."))
    for r in table:
        print("%7d %9d %7.1f%% %7d %9d %9d %11s %9d %9d"
              % (r["cycle"], r["reached"], r["share_of_all_pct"], r["open_at_this_cycle"],
                 r["decided"], r["left_at_this_cycle"],
                 "-" if r["churn_at_cycle_pct"] is None else "%.1f%%" % r["churn_at_cycle_pct"],
                 r["voluntary"], r["involuntary"]))
    print()
    print("'reached' = subscribers who got that far. 'decided' = those who left right after")
    print("that cycle plus those who went on past it. 'open' = still active or paused at")
    print("exactly that cycle: they have not hit the next renewal, so they are not in 'decided'.")

    if top_reasons:
        print()
        print("stated reasons (self-reported, treat as signal not proof):")
        for reason, n in top_reasons:
            print("  %-44s %d" % (reason[:44], n))

    if ended and split["involuntary"] / len(ended) * 100.0 > args.billing_share_pct:
        print()
        print("READ: %.0f%% of endings are failed payments%s. If that split is right, billing "
              "recovery (retries, card updater, payment reminders) targets those endings; "
              "an offer change does not reach them."
              % (split["involuntary"] / len(ended) * 100.0,
                 " (inferred from text for %d rows, confirm first)" % inferred if inferred else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
