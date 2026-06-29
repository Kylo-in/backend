# apps/billing/management/commands/seed_plans.py
"""
Seeds local Plan rows + provisions matching Razorpay plans.

Current tier line-up (June 2026):
    Trial                   — 7 days, internal only (Nano AI, 50 conv)
    Free                    — 1 bot, 50 conv/mo, 100K chars, Nano AI
    Launch  ₹1,499/mo       — 2 bots, 1,000 conv/mo, 2M chars, Standard AI
    Growth  ₹4,999/mo       — 5 bots, 3,000 conv/mo, 10M chars, +Advanced, White Label
    Scale   ₹14,999/mo      — 15 bots, 8,000 conv/mo, 50M chars, +Premium,
                              White Label + Team Mgmt + API + Priority Support
    Enterprise              — custom, sales-led, +Flagship, all features

Annual variants for the three paid tiers are seeded alongside at ~20% off.
They share the same display_name as their monthly counterpart — the frontend
groups by display_name and toggles between billing_period.

Legacy starter_v1 / pro_v1 rows (the previous Starter/Pro SKUs) are
soft-retired here: their `is_active` flag flips to False so the pricing
page hides them, but the rows stay in the DB so any existing subscription
keeps a valid FK target. We never delete plan rows on a running system.

Usage:
    python manage.py seed_plans              # create / update plans
    python manage.py seed_plans --dry-run    # preview without saving
    python manage.py seed_plans --force      # re-create Razorpay plans even if IDs exist
    python manage.py seed_plans --skip-razorpay   # local DB only, no Razorpay calls
"""

from decimal import Decimal

import razorpay
from django.conf import settings
from django.core.management.base import BaseCommand
from apps.billing.models import Plan


# Legacy slugs we want to retire as soon as the new tiers are in.
# Listing names rather than ids makes the operation idempotent across DBs.
LEGACY_RETIRE = ["starter_v1", "pro_v1"]


# Annual prices are 20% off the monthly × 12. We round to the nearest rupee
# for clean Razorpay amounts and customer-facing pricing.
PLANS = [
    # ── Trial (internal) ────────────────────────────────────────────────
    {
        "name":              "trial",
        "display_name":      "Trial",
        "version":           1,
        "price_inr":         "0.00",
        "sort_order":        0,
        "is_trial":          True,
        "requires_sales_call": False,
        "max_chatbots":                1,
        "max_conversations_per_month": 50,
        "max_kb_characters":           100_000,   # ~50 pages — the single KB cap (spec: Free)
        # Character-governed like every paid plan: -1 (no separate page cap) so
        # the 50K-character limit (~25 pages) is what actually binds. A hard
        # page cap of 10 here contradicted the "~25 pages" the UI derives from
        # max_kb_characters and blocked users with character headroom to spare.
        "max_pages_scraped":           -1,
        "max_documents":               1,
        "razorpay_plan_id":            "",
        "model_tier":                  "trial",
        "allowed_quality_tiers":       ["nano"],
        "max_seats":                   1,
        "billing_period":              "monthly",
    },

    # ── Free — the standing free tier new signups land on (no trial) ────
    {
        "name":              "free",
        "display_name":      "Free",
        "version":           1,
        "price_inr":         "0.00",
        "sort_order":        0,
        "is_trial":          False,
        "is_free":           True,
        "requires_sales_call": False,
        "max_chatbots":                1,
        "max_conversations_per_month": 50,
        "max_kb_characters":           100_000,   # ~50 pages
        "max_pages_scraped":           -1,
        "max_documents":               1,
        "razorpay_plan_id":            "",
        "model_tier":                  "trial",   # GPT-5 Nano only
        "allowed_quality_tiers":       ["nano"],
        "max_seats":                   1,
        # analytics + conversations intentionally omitted → default False (gated)
        "billing_period":              "monthly",
    },

    # ── Launch — solo SMB, Standard AI ──────────────────────────────────
    {
        "name":              "launch_v1",
        "display_name":      "Launch",
        "version":           1,
        "price_inr":         "1499.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        1,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                2,
        "max_conversations_per_month": 1000,
        "max_kb_characters":           2_000_000,   # Launch (2M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "mini",
        "allowed_quality_tiers":       ["standard"],
        "max_seats":                   2,
        "billing_period":              "monthly",
        "_rp_period":        "monthly",
        "_rp_interval":      1,
    },
    {
        "name":              "launch_annual_v1",
        "display_name":      "Launch",
        "version":           1,
        # 1499 × 12 = 17,988 → 20% off = 14,390 → round to 14,388 (₹1,199/mo effective)
        "price_inr":         "14388.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        1,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                2,
        "max_conversations_per_month": 1000,
        "max_kb_characters":           2_000_000,   # Launch (2M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "mini",
        "allowed_quality_tiers":       ["standard"],
        "max_seats":                   2,
        "billing_period":              "yearly",
        "_rp_period":        "yearly",
        "_rp_interval":      1,
    },

    # ── Growth — Standard + Advanced AI ─────────────────────────────────
    {
        "name":              "growth_v1",
        "display_name":      "Growth",
        "version":           1,
        "price_inr":         "4999.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        2,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                5,
        "max_conversations_per_month": 3000,
        "max_kb_characters":           10_000_000,  # Growth (10M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "mixed",
        "allowed_quality_tiers":       ["standard", "advanced"],
        "max_seats":                   7,
        "white_label":                 True,
        "billing_period":              "monthly",
        "_rp_period":        "monthly",
        "_rp_interval":      1,
    },
    {
        "name":              "growth_annual_v1",
        "display_name":      "Growth",
        "version":           1,
        # 4999 × 12 = 59,988 → 20% off = 47,988 (₹3,999/mo effective)
        "price_inr":         "47988.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        2,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                5,
        "max_conversations_per_month": 3000,
        "max_kb_characters":           10_000_000,  # Growth (10M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "mixed",
        "allowed_quality_tiers":       ["standard", "advanced"],
        "max_seats":                   7,
        "white_label":                 True,
        "billing_period":              "yearly",
        "_rp_period":        "yearly",
        "_rp_interval":      1,
    },

    # ── Scale — Standard + Advanced + Premium AI ───────────────────────
    {
        "name":              "scale_v1",
        "display_name":      "Scale",
        "version":           1,
        "price_inr":         "14999.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        3,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                15,
        "max_conversations_per_month": 8000,
        "max_kb_characters":           50_000_000,  # Scale (50M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "all",
        "allowed_quality_tiers":       ["standard", "advanced", "premium"],
        "max_seats":                   15,
        "white_label":                 True,
        "team_management":             True,
        "api_access":                  True,
        "priority_support":            True,
        "billing_period":              "monthly",
        "_rp_period":        "monthly",
        "_rp_interval":      1,
    },
    {
        "name":              "scale_annual_v1",
        "display_name":      "Scale",
        "version":           1,
        # 14999 × 12 = 1,79,988 → 20% off = 1,43,988 (₹11,999/mo effective)
        "price_inr":         "143988.00",
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "sort_order":        3,
        "is_trial":          False,
        "requires_sales_call": False,
        "max_chatbots":                15,
        "max_conversations_per_month": 8000,
        "max_kb_characters":           50_000_000,  # Scale (50M)
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "all",
        "allowed_quality_tiers":       ["standard", "advanced", "premium"],
        "max_seats":                   15,
        "white_label":                 True,
        "team_management":             True,
        "api_access":                  True,
        "priority_support":            True,
        "billing_period":              "yearly",
        "_rp_period":        "yearly",
        "_rp_interval":      1,
    },

    # ── Enterprise — Standard + Advanced + Premium + Flagship ──────────
    {
        "name":              "enterprise",
        "display_name":      "Enterprise",
        "version":           1,
        "price_inr":         "0.00",
        "sort_order":        4,
        "is_trial":          False,
        "requires_sales_call": True,
        "analytics":                   True,
        "conversations":               True,
        "leads":                       True,
        "max_chatbots":                -1,
        "max_conversations_per_month": -1,
        "max_kb_characters":           -1,
        "max_pages_scraped":           -1,
        "max_documents":               -1,
        "razorpay_plan_id":            "",
        "model_tier":                  "all",
        "allowed_quality_tiers":       ["standard", "advanced", "premium", "flagship"],
        "max_seats":                   -1,
        "white_label":                 True,
        "team_management":             True,
        "api_access":                  True,
        "priority_support":            True,
        "billing_period":              "monthly",
    },
]


class Command(BaseCommand):
    help = "Seed billing plans and create Razorpay plan IDs for paid tiers."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Preview without saving")
        parser.add_argument("--force",   action="store_true", help="Re-create Razorpay plans even if IDs exist")
        parser.add_argument(
            "--skip-razorpay", action="store_true",
            help="Skip Razorpay plan creation entirely — local Plan rows are still "
                 "written. Use in local dev / CI where no Razorpay credentials are set.",
        )

    def handle(self, *args, **options):
        dry_run        = options["dry_run"]
        force          = options["force"]
        skip_razorpay  = options["skip_razorpay"]

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN — no changes will be saved.\n"))

        client = None
        if not skip_razorpay:
            client = razorpay.Client(
                auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET)
            )

        # ── 1) Upsert current PLANS list ──────────────────────────────
        for plan_data in PLANS:
            rp_period   = plan_data.pop("_rp_period",   None)
            rp_interval = plan_data.pop("_rp_interval", None)
            name        = plan_data["name"]

            existing = Plan.objects.filter(name=name, version=plan_data["version"]).first()
            razorpay_plan_id = plan_data["razorpay_plan_id"]
            if existing and existing.razorpay_plan_id:
                # Reuse the Razorpay plan id we created previously, otherwise
                # --force will create a duplicate up at Razorpay.
                razorpay_plan_id = existing.razorpay_plan_id

            needs_rp = (
                rp_period is not None
                and not plan_data["is_trial"]
                and not plan_data["requires_sales_call"]
                and (not existing or not existing.razorpay_plan_id or force)
                and not skip_razorpay
            )

            if needs_rp:
                if dry_run:
                    self.stdout.write(f"  [DRY] Would create Razorpay plan for {name}")
                else:
                    try:
                        rp_plan = client.plan.create({
                            "period":   rp_period,
                            "interval": rp_interval,
                            "item": {
                                "name":     plan_data["display_name"],
                                "amount":   int(Decimal(plan_data["price_inr"]) * 100),
                                "currency": "INR",
                                "description": (
                                    f"Kylo {plan_data['display_name']} "
                                    f"({plan_data['billing_period']})"
                                ),
                            },
                            "notes": {
                                "plan_name":      name,
                                "billing_period": plan_data["billing_period"],
                                "max_chatbots":   plan_data["max_chatbots"],
                            },
                        })
                        razorpay_plan_id = rp_plan["id"]
                        self.stdout.write(self.style.SUCCESS(
                            f"  ✓ Created Razorpay plan {razorpay_plan_id} for {name}"
                        ))
                    except Exception as e:
                        # Never let a Razorpay failure block the local insert —
                        # devs may rerun the command later when creds are ready.
                        self.stderr.write(self.style.ERROR(
                            f"  ✗ Razorpay error for {name}: {e}"
                        ))
                        self.stderr.write(
                            "    Continuing without razorpay_plan_id. "
                            "Run seed_plans again once credentials are valid."
                        )
                        razorpay_plan_id = razorpay_plan_id or ""

            plan_data["razorpay_plan_id"] = razorpay_plan_id

            if dry_run:
                self.stdout.write(f"  [DRY] Would upsert plan: {name} v{plan_data['version']}")
                continue

            if existing:
                # Update only safe fields — limits stay frozen so existing
                # subscribers get the plan they signed up for. The metadata
                # we DO refresh is: razorpay_plan_id (if missing or forced)
                # and is_active (in case the row was soft-retired earlier).
                updated_fields = []
                if existing.razorpay_plan_id != razorpay_plan_id and razorpay_plan_id:
                    existing.razorpay_plan_id = razorpay_plan_id
                    updated_fields.append("razorpay_plan_id")
                if not existing.is_active:
                    existing.is_active = True
                    updated_fields.append("is_active")
                if existing.billing_period != plan_data["billing_period"]:
                    existing.billing_period = plan_data["billing_period"]
                    updated_fields.append("billing_period")
                # Entitlement flags are business-controlled (unlike per-subscriber
                # frozen limits), so keep them in lockstep with the seed on every
                # run. Omitted flags default to False (e.g. Free has no analytics).
                # This prevents the drift where a column added later (default
                # False) left paying customers gated out of a feature.
                for flag in ("white_label", "team_management", "api_access",
                             "priority_support", "analytics", "conversations",
                             "leads"):
                    desired = bool(plan_data.get(flag, False))
                    if getattr(existing, flag) != desired:
                        setattr(existing, flag, desired)
                        updated_fields.append(flag)
                if updated_fields:
                    existing.save(update_fields=updated_fields)
                    self.stdout.write(self.style.SUCCESS(
                        f"  ✓ Updated plan: {name} ({', '.join(updated_fields)})"
                    ))
                else:
                    self.stdout.write(f"  — Skipped (already exists): {name}")
            else:
                Plan.objects.create(**plan_data)
                self.stdout.write(self.style.SUCCESS(f"  ✓ Created plan: {name}"))

        # ── 2) Soft-retire legacy SKUs ────────────────────────────────
        # `is_active=False` hides them from /plans/ but leaves the FK valid
        # for any in-flight subscription. Razorpay-side we do NOT delete the
        # plan — Razorpay doesn't support plan deletion anyway.
        if not dry_run:
            retired = (
                Plan.objects.filter(name__in=LEGACY_RETIRE, is_active=True)
                            .update(is_active=False)
            )
            if retired:
                self.stdout.write(self.style.WARNING(
                    f"\n  ⚠ Retired {retired} legacy plan row(s): "
                    f"{', '.join(LEGACY_RETIRE)} → is_active=False"
                ))

        if not dry_run:
            self.stdout.write(self.style.SUCCESS("\nDone. Plans seeded successfully."))
            self.stdout.write(
                "\nNext steps:\n"
                "  1. Reload the pricing page in the frontend.\n"
                "  2. Webhook URL in Razorpay dashboard:\n"
                "     <your-tunnel>/api/v1/billing/webhook/razorpay/\n"
                "  3. Enable events: subscription.charged, subscription.pending,\n"
                "     subscription.halted, subscription.cancelled,\n"
                "     subscription.completed, subscription.activated,\n"
                "     subscription.paused, subscription.resumed,\n"
                "     payment.failed, refund.processed, order.paid\n"
            )
