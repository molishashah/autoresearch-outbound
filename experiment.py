"""
Autoresearch-outbound weekly experiment loop.

Each cycle:
1. Pull data (Instantly replies + PostHog clicks)
2. Score previous week's campaigns
3. Extract learnings → append to learnings.md
4. Read this week's offers from offers.json
5. Generate new campaign variants (LLM)
6. Human review gate
7. Deploy to Instantly as new campaigns
8. Log everything

Usage: python experiment.py [--dry-run] [--score-only] [--generate-only]
"""

import os
import sys
import json
import time
from datetime import datetime, timezone
from dotenv import load_dotenv

SITE_URL = os.environ.get("COMPANY_SITE_URL", "https://www.example.com").rstrip("/")

load_dotenv()

ROOT = os.path.dirname(os.path.abspath(__file__))
RESULTS_FILE = os.path.join(ROOT, "results.tsv")
EXPERIMENTS_FILE = os.path.join(ROOT, "memory", "experiments.jsonl")
LEARNINGS_FILE = os.path.join(ROOT, "memory", "learnings.md")
OFFERS_FILE = os.path.join(ROOT, "offers.json")
SNAPSHOT_FILE = os.path.join(ROOT, "data", "snapshot.json")
CONFIG_FILE = os.path.join(ROOT, "config.yaml")


def load_config():
    import yaml
    with open(CONFIG_FILE) as f:
        return yaml.safe_load(f) or {}


def load_experiments() -> list[dict]:
    if not os.path.exists(EXPERIMENTS_FILE):
        return []
    entries = []
    with open(EXPERIMENTS_FILE) as f:
        for line in f:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def save_experiments(entries: list[dict]):
    import tempfile
    fd, temp_path = tempfile.mkstemp(
        prefix="experiments-", suffix=".jsonl.tmp",
        dir=os.path.dirname(EXPERIMENTS_FILE),
    )
    with os.fdopen(fd, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry) + "\n")
    os.replace(temp_path, EXPERIMENTS_FILE)


def append_experiment(entry: dict):
    with open(EXPERIMENTS_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")


def init_results_tsv():
    if not os.path.exists(RESULTS_FILE):
        with open(RESULTS_FILE, "w") as f:
            f.write("cycle\tweek\tcomposite_score\treply_rate\tclick_rate\t"
                    "campaigns_created\tvariants_scored\twinners\tlosers\tstatus\tdescription\n")


def log_result(cycle, week, composite, reply_rate, click_rate,
               created, scored, winners, losers, status, desc):
    with open(RESULTS_FILE, "a") as f:
        f.write(f"{cycle}\t{week}\t{composite:.4f}\t{reply_rate:.4f}\t{click_rate:.4f}\t"
                f"{created}\t{scored}\t{winners}\t{losers}\t{status}\t{desc}\n")


def get_cycle_number() -> int:
    if not os.path.exists(RESULTS_FILE):
        return 1
    with open(RESULTS_FILE) as f:
        lines = f.readlines()
    if len(lines) <= 1:
        return 1
    last = lines[-1].strip().split("\t")
    return int(last[0]) + 1


def load_offers() -> dict:
    if not os.path.exists(OFFERS_FILE):
        return {"week": None, "locked": False, "offers": []}
    with open(OFFERS_FILE) as f:
        return json.load(f)


def load_snapshot() -> dict:
    if not os.path.exists(SNAPSHOT_FILE):
        return {}
    with open(SNAPSHOT_FILE) as f:
        return json.load(f)


def run_score_phase(config: dict, cycle: int):
    """Score previous week's campaigns using snapshot data."""
    print("\n=== PHASE 1: SCORE PREVIOUS CAMPAIGNS ===")
    experiments = load_experiments()
    launched = [e for e in experiments if e.get("status") == "launched"]

    if not launched:
        print("  No launched experiments to score.")
        return 0, 0, 0

    snapshot = load_snapshot()
    campaigns_by_id = {c["id"]: c for c in snapshot.get("campaigns", [])}
    thresholds = config.get("thresholds", {})
    min_sends = thresholds.get("min_sends", 50)
    winner_thresh = thresholds.get("winner", 0.20)
    loser_thresh = thresholds.get("loser", -0.20)

    winners, losers, scored_count = 0, 0, 0

    for exp in launched:
        cid = exp.get("campaign_id")
        camp = campaigns_by_id.get(cid)
        if not camp:
            continue

        variants = camp.get("variants", [])
        total_sent = sum(v.get("sent", 0) for v in variants)
        if total_sent < min_sends:
            print(f"  {exp.get('campaign_name', cid)}: not enough data ({total_sent} sent)")
            continue

        avg_composite = sum(v.get("composite_score", 0) for v in variants) / max(len(variants), 1)
        baseline = exp.get("baseline_composite", 0)

        if baseline > 0:
            lift = (avg_composite - baseline) / baseline
        else:
            lift = 1.0 if avg_composite > 0 else 0.0

        if lift >= winner_thresh:
            outcome = "winner"
            winners += 1
        elif lift <= loser_thresh:
            outcome = "loser"
            losers += 1
        else:
            outcome = "inconclusive"

        exp["status"] = "scored"
        exp["outcome"] = outcome
        exp["result_composite"] = round(avg_composite, 4)
        exp["lift"] = round(lift, 4)
        scored_count += 1
        print(f"  {exp.get('campaign_name', cid)}: {outcome} (lift={lift:.1%})")

    save_experiments(experiments)
    return scored_count, winners, losers


def run_learn_phase(experiments: list[dict], snapshot: dict | None = None):
    """Extract patterns from scored experiments + intent signals into learnings.md."""
    print("\n=== PHASE 2: EXTRACT LEARNINGS ===")
    scored = [e for e in experiments if e.get("status") == "scored"]

    winners = [e for e in scored if e.get("outcome") == "winner"]
    losers = [e for e in scored if e.get("outcome") == "loser"]

    lines = [
        "# Accumulated Learnings",
        f"\nLast updated: {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        f"\nTotal experiments scored: {len(scored)}",
        f"Winners: {len(winners)} | Losers: {len(losers)}",
    ]

    # --- Intent signal learnings (from PostHog clicks) ---
    intent = (snapshot or {}).get("intent_signals", {})
    if intent.get("by_campaign") or intent.get("by_page_type"):
        lines.append("\n## Click Intent Signals (PostHog)\n")
        lines.append(f"Unique visitors from outreach: {intent.get('unique_visitors', 0)}")

        by_campaign = intent.get("by_campaign", {})
        if by_campaign:
            lines.append("\n### Clicks by campaign:")
            for camp, count in list(by_campaign.items())[:10]:
                lines.append(f"- {camp}: {count} clicks")

        by_page_type = intent.get("by_page_type", {})
        if by_page_type:
            lines.append("\n### Clicks by page type:")
            for ptype, count in by_page_type.items():
                lines.append(f"- {ptype}: {count} clicks")

        by_page = intent.get("by_page", {})
        if by_page:
            lines.append("\n### Top pages (what prospects explore after clicking):")
            for page, count in list(by_page.items())[:10]:
                short = page.replace(SITE_URL, "")
                lines.append(f"- {short}: {count} clicks")

        # Extract actionable patterns from intent
        lines.append("\n### Key intent patterns:")
        if by_page_type:
            top_type = max(by_page_type.items(), key=lambda x: x[1])
            lines.append(f"- Highest-traffic page type: **{top_type[0]}** ({top_type[1]} clicks)")
        if by_page:
            top_page = list(by_page.items())[0] if by_page else None
            if top_page:
                short = top_page[0].replace(SITE_URL, "")
                lines.append(f"- Most visited page: **{short}** ({top_page[1]} clicks)")
        if intent.get("by_page", {}).get(f"{SITE_URL}/contact", 0) > 0:
            lines.append("- ⚡ Contact page visits detected — some prospects have BOFU intent")

    # --- Experiment learnings ---
    if scored:
        lines.append("\n## Winning Patterns\n")
        for w in winners:
            lines.append(f"- **{w.get('campaign_name', '?')}** (lift={w.get('lift', 0):.1%})")
            lines.append(f"  - Offer: {w.get('offer_type', '?')} — {w.get('offer_url', '?')}")
            lines.append(f"  - Theme: {w.get('theme', '?')}")
            lines.append("")

        lines.append("\n## Losing Patterns\n")
        for l in losers:
            lines.append(f"- **{l.get('campaign_name', '?')}** (lift={l.get('lift', 0):.1%})")
            lines.append(f"  - Offer: {l.get('offer_type', '?')} — {l.get('offer_url', '?')}")
            lines.append(f"  - Theme: {l.get('theme', '?')}")
            lines.append("")
    elif not intent:
        print("  No scored experiments or intent signals to learn from.")
        return

    with open(LEARNINGS_FILE, "w") as f:
        f.write("\n".join(lines))
    print(f"  Updated {LEARNINGS_FILE}")


def run_generate_phase(config: dict, offers: dict, snapshot: dict) -> list[dict]:
    """Generate new campaign variants for this week's offers."""
    print("\n=== PHASE 3: GENERATE VARIANTS ===")
    from copywriter import generate_campaign_variants

    offer_list = offers.get("offers", [])
    if not offer_list:
        print("  No offers in offers.json. Add offers before generating.")
        return []

    week = offers.get("week", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    snapshot_summary = json.dumps(snapshot.get("best_variants", [])[:5], indent=2)
    intent_summary = json.dumps(snapshot.get("intent_signals", {}), indent=2)
    learnings = ""
    if os.path.exists(LEARNINGS_FILE):
        with open(LEARNINGS_FILE) as f:
            learnings = f.read()

    generated = []
    for i, offer in enumerate(offer_list):
        theme = offer.get("type", "general")
        prefix = config.get("utm", {}).get("campaign_prefix", "outbound")
        utm_campaign = f"{prefix}_{theme}_{week.replace('-', '')}_exp{i}"
        print(f"  Generating for: {offer.get('url', 'N/A')} ({theme})")

        try:
            steps = generate_campaign_variants(
                offer=offer,
                utm_campaign=utm_campaign,
                num_variants=config.get("constraints", {}).get("num_variants_per_step", 3),
                num_steps=config.get("constraints", {}).get("num_steps", 4),
                learnings_context=learnings,
                snapshot_context=snapshot_summary,
                intent_context=intent_summary,
            )
            generated.append({
                "offer": offer,
                "utm_campaign": utm_campaign,
                "week": week,
                "steps": steps,
            })
            print(f"    ✓ Generated {len(steps)} steps")
        except Exception as e:
            print(f"    ❌ Error: {e}")

    return generated


def present_for_review(generated: list[dict], cycle: int):
    """Print proposals for human review."""
    print(f"\n{'═' * 60}")
    print(f"  PROPOSALS READY FOR REVIEW — Cycle {cycle}")
    print(f"{'═' * 60}")

    for g in generated:
        offer = g["offer"]
        print(f"\n  OFFER: {offer.get('type', '?')} — {offer.get('url', '?')}")
        print(f"  UTM CAMPAIGN: {g['utm_campaign']}")
        print(f"  {'─' * 50}")

        for step_data in g.get("steps", []):
            step_num = step_data.get("step", "?")
            variants = step_data.get("variants", [])
            for vi, v in enumerate(variants):
                print(f"  Step {step_num} / Var {vi}:")
                print(f"    Subject: {v.get('subject', 'N/A')}")
                print(f"    Hypothesis: {v.get('hypothesis', 'N/A')}")
                body_preview = v.get("body", "")[:100].replace("\n", " ")
                print(f"    Body: {body_preview}...")
                print()

    print(f"{'─' * 60}")
    print(f"  Campaigns to create: {len(generated)}")
    total_variants = sum(
        len(v.get("variants", []))
        for g in generated
        for v in g.get("steps", [])
    )
    print(f"  Total variants: {total_variants}")
    print(f"{'═' * 60}")


def run_deploy_phase(generated: list[dict], config: dict, dry_run: bool = False) -> list[dict]:
    """Deploy generated campaigns to Instantly."""
    print("\n=== PHASE 5: DEPLOY TO INSTANTLY ===")
    from clients import InstantlyClient

    if dry_run:
        print("  [DRY RUN] Skipping deployment.")
        return []

    client = InstantlyClient()
    deployed = []

    for g in generated:
        campaign_name = f"[EXP] {g['offer'].get('type', 'gen')} — {g['week']}"
        steps_data = g.get("steps", [])

        # Build Instantly sequence format
        sequence_steps = []
        for step_data in steps_data:
            variants = []
            for vi, v in enumerate(step_data.get("variants", [])):
                variants.append({
                    "subject": v.get("subject", ""),
                    "body": v.get("body", ""),
                })
            sequence_steps.append({"variants": variants})

        sequences = [{"steps": sequence_steps}]

        try:
            result = client.create_campaign(name=campaign_name, sequences=sequences)
            cid = result.get("id", "")
            print(f"  ✅ Created: {campaign_name} (id={cid})")
            deployed.append({
                "campaign_id": cid,
                "campaign_name": campaign_name,
                "utm_campaign": g["utm_campaign"],
                "offer": g["offer"],
                "week": g["week"],
                "steps": steps_data,
            })
        except Exception as e:
            print(f"  ❌ Failed to create {campaign_name}: {e}")

    return deployed


def compute_baseline_composite(snapshot: dict, config: dict) -> float:
    """Baseline for lift scoring: mean variant composite_score across
    reference campaigns — the same statistic run_score_phase computes for
    experiment campaigns, so lift compares composite against composite.
    Only variants with >= min_sends count. Falls back to a composite of
    summary-level rates if no reference variant has enough sends.
    """
    min_sends = config.get("thresholds", {}).get("min_sends", 50)
    ref_scores = [
        v.get("composite_score", 0)
        for c in snapshot.get("campaigns", [])
        if c.get("is_reference") and "error" not in c
        for v in c.get("variants", [])
        if v.get("sent", 0) >= min_sends
    ]
    if ref_scores:
        return sum(ref_scores) / len(ref_scores)
    metrics = config.get("metrics", {})
    summary = snapshot.get("summary", {})
    return (metrics.get("click_weight", 0.6) * summary.get("overall_click_rate", 0)
            + metrics.get("reply_weight", 0.4) * summary.get("overall_reply_rate", 0))


def run_log_phase(cycle: int, week: str, scored: int, winners: int,
                  losers: int, deployed: list[dict], snapshot: dict,
                  config: dict):
    """Log results and experiments."""
    print("\n=== PHASE 6: LOG ===")
    baseline = compute_baseline_composite(snapshot, config)

    # Log each deployed campaign as an experiment
    for d in deployed:
        entry = {
            "id": f"{week}-{d['campaign_id'][:8]}",
            "cycle": cycle,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "campaign_id": d["campaign_id"],
            "campaign_name": d["campaign_name"],
            "utm_campaign": d["utm_campaign"],
            "offer_type": d["offer"].get("type", ""),
            "offer_url": d["offer"].get("url", ""),
            "theme": d["offer"].get("type", ""),
            "week": week,
            "baseline_composite": round(baseline, 4),
            "status": "launched",
            "outcome": None,
            "result_composite": None,
            "lift": None,
        }
        append_experiment(entry)

    # Log to results.tsv
    summary = snapshot.get("summary", {})
    metrics = config.get("metrics", {})
    reply_rate = summary.get("overall_reply_rate", 0)
    click_rate = summary.get("overall_click_rate", 0)
    composite = (metrics.get("click_weight", 0.6) * click_rate
                 + metrics.get("reply_weight", 0.4) * reply_rate)
    init_results_tsv()
    log_result(
        cycle, week, composite, reply_rate, click_rate,
        len(deployed), scored, winners, losers,
        "baseline" if cycle == 1 else "keep",
        f"Created {len(deployed)} campaigns, scored {scored}",
    )
    print(f"  Logged cycle {cycle} to results.tsv and experiments.jsonl")


def run_experiment(dry_run: bool = False, score_only: bool = False,
                   generate_only: bool = False):
    """Full weekly cycle."""
    ts = datetime.now(timezone.utc)
    print(f"[{ts.isoformat()}] Starting experiment run"
          f"{'  (DRY RUN)' if dry_run else ''}...")

    config = load_config()
    cycle = get_cycle_number()
    week = ts.strftime("%Y-%m-%d")
    print(f"Cycle: {cycle} | Week: {week}")

    # Phase 1: Score
    scored, winners, losers = run_score_phase(config, cycle)

    # Phase 2: Learn
    snapshot = load_snapshot()
    experiments = load_experiments()
    run_learn_phase(experiments, snapshot)

    if score_only:
        print("\n[score-only] Stopping after scoring.")
        return

    # Phase 3: Generate
    offers = load_offers()
    generated = run_generate_phase(config, offers, snapshot)

    if not generated:
        print("\nNo campaigns generated. Add offers to offers.json and retry.")
        return

    # Phase 4: Review Gate
    present_for_review(generated, cycle)
    print("\n⏸️  WAITING FOR HUMAN APPROVAL")
    print("   Run with --deploy to proceed after review.")

    if generate_only:
        return

    # Phase 5: Deploy
    deployed = run_deploy_phase(generated, config, dry_run=dry_run)

    # Phase 6: Log
    run_log_phase(cycle, week, scored, winners, losers, deployed, snapshot, config)

    print(f"\n--- Cycle {cycle} Complete ---")
    print(f"Campaigns created: {len(deployed)}")
    print(f"Experiments scored: {scored} ({winners} winners, {losers} losers)")


if __name__ == "__main__":
    dry_run = "--dry-run" in sys.argv
    score_only = "--score-only" in sys.argv
    generate_only = "--generate-only" in sys.argv
    run_experiment(dry_run=dry_run, score_only=score_only, generate_only=generate_only)
