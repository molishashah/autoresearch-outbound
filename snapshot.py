"""
Snapshot compression for autoresearch-outbound.
Reads campaign data from Instantly + PostHog clicks, compresses into
a single JSON that fits in LLM context for analysis and copy generation.

Usage: python snapshot.py
"""

import json
import os
import time
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
OUTPUT = os.path.join(DATA_DIR, "snapshot.json")
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
LEARNINGS_PATH = os.path.join(ROOT, "memory", "learnings.md")
OFFERS_PATH = os.path.join(ROOT, "offers.json")


def load_config():
    try:
        import yaml
        with open(CONFIG_PATH) as f:
            return yaml.safe_load(f) or {}
    except Exception as e:
        print(f"WARNING: failed to load config.yaml: {e}")
        return {}


def safe_div(a, b, default=0.0):
    return a / b if b else default


def build_snapshot():
    from clients import InstantlyClient, PostHogClient
    from metrics import collect_variant_scores

    config = load_config()
    instantly = InstantlyClient()

    # Try PostHog — may not be configured yet
    posthog = None
    try:
        posthog = PostHogClient()
    except Exception:
        print("[snapshot] PostHog not configured — skipping click data.")

    lookback = config.get("cycle", {}).get("lookback_days", 7)

    # Pull reference campaigns (existing ones we learn from)
    ref_campaigns = config.get("reference_campaigns", [])
    active_campaigns = config.get("active_campaigns", [])
    all_campaigns = ref_campaigns + active_campaigns

    campaign_data = []
    for camp in all_campaigns:
        cid = camp["id"]
        name = camp.get("name", "")
        utm = camp.get("utm_campaign", "")
        print(f"  📡 Pulling: {name}")

        try:
            analytics = instantly.get_campaign_analytics(cid)
            if isinstance(analytics, list) and analytics:
                a = analytics[0]
            elif isinstance(analytics, dict):
                a = analytics
            else:
                a = {}

            sent = a.get("emails_sent_count", a.get("sent", 0))
            replies = a.get("reply_count", a.get("replies", 0))

            # Variant-level scores
            variants = collect_variant_scores(instantly, posthog, cid, utm, days=lookback)

            campaign_data.append({
                "id": cid,
                "name": name,
                "utm_campaign": utm,
                "is_reference": camp in ref_campaigns,
                "total_sent": sent,
                "total_replies": replies,
                "reply_rate": round(safe_div(replies, sent), 4),
                "variants": [
                    {
                        "step": v.step,
                        "variant": v.variant,
                        "sent": v.sent,
                        "replies": v.replies,
                        "positive_replies": v.positive_replies,
                        "negative_replies": v.negative_replies,
                        "neutral_replies": v.neutral_replies,
                        "clicks": v.clicks,
                        "reply_rate": round(v.reply_rate, 4),
                        "raw_reply_rate": round(v.raw_reply_rate, 4),
                        "click_rate": round(v.click_rate, 4),
                        "composite_score": round(v.composite_score, 4),
                        "subject": v.subject[:100],
                        "body_preview": v.body[:200].replace("\n", " ") if v.body else "",
                    }
                    for v in variants
                ],
            })
        except Exception as e:
            print(f"  ❌ Error for {name}: {e}")
            campaign_data.append({"id": cid, "name": name, "error": str(e)})
        time.sleep(0.3)

    # Load current offers
    offers = {}
    if os.path.exists(OFFERS_PATH):
        with open(OFFERS_PATH) as f:
            offers = json.load(f)

    # Load learnings summary
    learnings = ""
    if os.path.exists(LEARNINGS_PATH):
        with open(LEARNINGS_PATH) as f:
            learnings = f.read().strip()

    # Pull intent signals from PostHog
    intent_signals = {}
    if posthog:
        try:
            intent_signals = posthog.get_intent_signals(days=max(lookback, 90))
            print(f"  PostHog intent: {intent_signals.get('total_clicks', 0)} clicks, "
                  f"{intent_signals.get('unique_visitors', 0)} unique visitors")
        except Exception as e:
            print(f"  ⚠ PostHog intent signals error: {e}")

    # Compute aggregate stats
    total_sent = sum(c.get("total_sent", 0) for c in campaign_data if "error" not in c)
    total_replies = sum(c.get("total_replies", 0) for c in campaign_data if "error" not in c)
    total_clicks = intent_signals.get("total_clicks", 0)

    # Find best/worst variants across all campaigns
    all_variants = []
    for c in campaign_data:
        for v in c.get("variants", []):
            v["campaign_name"] = c["name"]
            all_variants.append(v)

    scored = [v for v in all_variants if v["sent"] >= 50]
    best_variants = sorted(scored, key=lambda v: v["composite_score"], reverse=True)[:10]
    worst_variants = sorted(scored, key=lambda v: v["composite_score"])[:10]

    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "lookback_days": lookback,
        "summary": {
            "total_campaigns": len(campaign_data),
            "total_sent": total_sent,
            "total_replies": total_replies,
            "total_clicks": total_clicks,
            "overall_reply_rate": round(safe_div(total_replies, total_sent), 4),
            "overall_click_rate": round(safe_div(total_clicks, total_sent), 4),
        },
        "intent_signals": {
            "by_campaign": intent_signals.get("by_campaign", {}),
            "by_page_type": intent_signals.get("by_page_type", {}),
            "by_page": intent_signals.get("by_page", {}),
            "unique_visitors": intent_signals.get("unique_visitors", 0),
            "visitor_journeys": intent_signals.get("visitors", []),
        },
        "best_variants": best_variants,
        "worst_variants": worst_variants,
        "campaigns": campaign_data,
        "current_offers": offers,
        "learnings_summary": learnings[:2000] if learnings else "",
    }

    os.makedirs(DATA_DIR, exist_ok=True)
    with open(OUTPUT, "w") as f:
        json.dump(snapshot, f, indent=2)

    print(f"\n--- Snapshot Complete ---")
    print(f"Campaigns: {len(campaign_data)} | Sent: {total_sent} | Replies: {total_replies}")
    print(f"Scored variants (>={50} sends): {len(scored)}")
    print(f"Output: {OUTPUT}")
    return snapshot


if __name__ == "__main__":
    build_snapshot()
