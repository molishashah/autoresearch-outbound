"""
Metrics collection and composite scoring for outbound campaigns.
Fixed harness — do not modify (analogous to evaluate_bpb in autoresearch).

Primary signal: composite score = 0.6 × click_rate + 0.4 × reply_rate
Click data from PostHog (UTM), reply data from Instantly.

NOTE: "clicks" = UNIQUE clickers (distinct person_id), not raw pageviews.
This collapses reloads and email-security link scanners that otherwise
inflate cold-outbound click counts unevenly across content. So click_rate
here is effectively a unique click-through rate.
"""

import os

import time
from dataclasses import dataclass, field
from clients import InstantlyClient, PostHogClient


@dataclass
class VariantScore:
    """Metrics for a single variant in a campaign step."""
    campaign_id: str
    campaign_name: str
    step: int
    variant: int
    sent: int = 0
    replies: int = 0              # total replies (raw from Instantly)
    positive_replies: int = 0     # positive sentiment only
    negative_replies: int = 0     # OOO, unsubscribe, not interested
    neutral_replies: int = 0      # auto-reply, ambiguous
    clicks: int = 0               # UNIQUE clickers (distinct person_id), not pageviews
    reply_rate: float = 0.0       # positive_replies / sent
    raw_reply_rate: float = 0.0   # total replies / sent (for reference)
    click_rate: float = 0.0       # unique click-through rate: clicks / sent
    composite_score: float = 0.0
    subject: str = ""
    body: str = ""
    utm_campaign: str = ""
    utm_content: str = ""

    def compute_scores(self, click_weight: float = 0.6, reply_weight: float = 0.4):
        if self.sent > 0:
            # reply_rate uses POSITIVE replies only (filters OOO/unsubscribe)
            self.reply_rate = self.positive_replies / self.sent
            self.raw_reply_rate = self.replies / self.sent
            self.click_rate = self.clicks / self.sent
            self.composite_score = (
                click_weight * self.click_rate + reply_weight * self.reply_rate
            )
        return self


@dataclass
class CampaignSummary:
    """Aggregate metrics for a campaign."""
    campaign_id: str
    campaign_name: str
    status: int = 0
    total_sent: int = 0
    total_replies: int = 0
    total_clicks: int = 0
    reply_rate: float = 0.0
    click_rate: float = 0.0
    composite_score: float = 0.0
    variants: list[VariantScore] = field(default_factory=list)

    def compute_rates(self):
        if self.total_sent > 0:
            self.reply_rate = self.total_replies / self.total_sent
            self.click_rate = self.total_clicks / self.total_sent
            self.composite_score = 0.6 * self.click_rate + 0.4 * self.reply_rate
        return self


def classify_reply_sentiment(reply_text: str) -> str:
    """Simple keyword classifier. Returns: positive, negative, neutral."""
    text = reply_text.lower().strip()
    negative_signals = [
        "not interested", "unsubscribe", "remove me", "stop emailing",
        "stop contacting", "no thanks", "no thank you", "don't contact",
        "do not contact", "opt out", "take me off", "wrong person",
        "not relevant", "please remove", "not looking",
    ]
    positive_signals = [
        "interested", "tell me more", "let's chat", "let's talk",
        "sounds good", "send me", "schedule a call", "book a time",
        "love to learn", "set up a meeting", "when are you free",
        "can you send", "more info", "curious", "open to",
        "happy to chat", "let's connect",
    ]
    neutral_signals = [
        "out of office", "ooo", "on vacation", "auto-reply",
        "automatic reply", "i am away", "will be back",
    ]
    for sig in negative_signals:
        if sig in text:
            return "negative"
    for sig in neutral_signals:
        if sig in text:
            return "neutral"
    for sig in positive_signals:
        if sig in text:
            return "positive"
    return "neutral"


def classify_campaign_replies(
    instantly: InstantlyClient,
    campaign_id: str,
    sending_domains: list[str] | None = None,
) -> dict[str, int]:
    """Classify replies for a campaign by sentiment.

    Strategy:
    1. Try to fetch reply content via /emails API and classify text.
    2. If API doesn't return prospect replies (common limitation),
       fall back to lead-level reply counts from /leads/list.

    Future: use Instantly webhooks to capture reply content in real-time
    and store locally for classification.

    Returns: {"positive": N, "negative": N, "neutral": N, "total": N}
    """
    if sending_domains is None:
        # Substrings of your own sending domains, so replies from your own
        # outbound accounts are excluded. Populate via config or pass in.
        sending_domains = [
            s.strip() for s in os.environ.get("SENDING_DOMAIN_FILTERS", "").split(",") if s.strip()
        ]

    import re
    counts = {"positive": 0, "negative": 0, "neutral": 0, "total": 0}

    # --- Approach 1: Try to get reply emails and classify text ---
    try:
        emails = instantly.get_reply_emails(campaign_id, limit=100)
        for email in emails:
            sender = email.get("from_address_email", "")
            sender_domain = sender.split("@")[-1].lower() if "@" in sender else ""
            if any(d in sender_domain for d in sending_domains):
                continue  # skip our own outbound

            body = email.get("body", "")
            if isinstance(body, dict):
                body = body.get("html", body.get("text", str(body)))
            clean = re.sub(r"<[^>]+>", " ", str(body))
            clean = re.sub(r"\s+", " ", clean).strip()

            sentiment = classify_reply_sentiment(clean)
            counts[sentiment] += 1
            counts["total"] += 1
    except Exception as e:
        print(f"  [replies] /emails API error (expected): {e}")

    # --- Approach 2: Fall back to lead-level reply count ---
    if counts["total"] == 0:
        try:
            leads = instantly.list_leads(campaign_id, limit=100)
            items = leads if isinstance(leads, list) else leads.get("items", leads.get("data", []))
            if isinstance(items, list):
                for lead in items:
                    if lead.get("email_reply_count", 0) > 0:
                        # Can't classify without text — count as positive
                        # (conservative: assumes most real replies are genuine)
                        counts["positive"] += lead["email_reply_count"]
                        counts["total"] += lead["email_reply_count"]
        except Exception as e:
            print(f"  [replies] /leads/list fallback error: {e}")

    return counts


def collect_variant_scores(
    instantly: InstantlyClient,
    posthog: PostHogClient | None,
    campaign_id: str,
    utm_campaign: str,
    days: int = 7,
) -> list[VariantScore]:
    """Pull per-variant metrics from Instantly + PostHog clicks.

    Returns list of VariantScore with composite scores computed.
    """
    # Step analytics from Instantly (reply data)
    step_analytics = instantly.get_step_analytics(campaign_id)

    # Campaign detail for copy
    detail = instantly.get_campaign(campaign_id)
    seqs = detail.get("sequences", [])

    # Classify replies at campaign level (OOO, unsubscribe, positive)
    reply_sentiment = classify_campaign_replies(instantly, campaign_id)
    total_raw_replies = sum(e.get("replies", 0) for e in step_analytics)

    # PostHog click data (UNIQUE clickers) — try variant-level (utm_content)
    # first, fall back to campaign-level total if no variant tagging
    click_counts: dict[str, int] = {}
    campaign_total_clicks: int = 0
    if posthog and utm_campaign:
        try:
            click_counts = posthog.get_clicks_by_variant(utm_campaign, days=days)
            campaign_total_clicks = sum(click_counts.values())
        except Exception as e:
            print(f"  [PostHog] Error fetching clicks: {e}")

    scores = []
    for entry in step_analytics:
        step = entry.get("step")
        var = entry.get("variant")
        if step is None or var is None:
            continue
        step_i = int(step)
        var_i = int(var)

        # Get copy from sequences
        subject, body = "", ""
        if seqs and step_i < len(seqs[0].get("steps", [])):
            variants_copy = seqs[0]["steps"][step_i].get("variants", [])
            if var_i < len(variants_copy):
                subject = variants_copy[var_i].get("subject", "")
                body = variants_copy[var_i].get("body", "")

        utm_content = f"step{step_i}_var{var_i}"
        # If variant-level utm_content tagging exists, use it.
        # Otherwise distribute campaign-level clicks proportionally by sends.
        clicks = click_counts.get(utm_content, 0)
        if clicks == 0 and campaign_total_clicks > 0 and not click_counts:
            total_sent_all = sum(e.get("sent", 0) for e in step_analytics)
            if total_sent_all > 0:
                clicks = round(campaign_total_clicks * entry.get("sent", 0) / total_sent_all)

        # Distribute classified replies proportionally across variants
        raw_replies = entry.get("replies", 0)
        if total_raw_replies > 0 and raw_replies > 0:
            ratio = raw_replies / total_raw_replies
            pos = round(reply_sentiment["positive"] * ratio)
            neg = round(reply_sentiment["negative"] * ratio)
            neu = round(reply_sentiment["neutral"] * ratio)
        else:
            pos, neg, neu = 0, 0, 0

        vs = VariantScore(
            campaign_id=campaign_id,
            campaign_name=detail.get("name", ""),
            step=step_i,
            variant=var_i,
            sent=entry.get("sent", 0),
            replies=raw_replies,
            positive_replies=pos,
            negative_replies=neg,
            neutral_replies=neu,
            clicks=clicks,
            subject=subject,
            body=body,
            utm_campaign=utm_campaign,
            utm_content=utm_content,
        )
        vs.compute_scores()
        scores.append(vs)

    scores.sort(key=lambda v: (v.step, v.variant))
    return scores
