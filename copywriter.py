"""
LLM-powered copy generation for cold email variants.
Uses Anthropic Claude. Generates variants with enriched UTMs.
"""

import os
import json
import anthropic


def get_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])


def load_product_context() -> str:
    path = os.path.join(os.path.dirname(__file__), "product.md")
    if os.path.exists(path):
        with open(path) as f:
            return f.read()
    return ""


def load_learnings() -> str:
    path = os.path.join(os.path.dirname(__file__), "memory", "learnings.md")
    if os.path.exists(path):
        with open(path) as f:
            return f.read()
    return ""


SYSTEM_PROMPT = """\
You are an elite cold outreach copywriter for the company described in the product context.
Your job is to generate high-converting cold email copy that maximizes CLICK-THROUGH RATE
and POSITIVE REPLY RATE.

WRITING PRINCIPLES (derived from cold email best practices):
- Lead with a specific pain point the prospect already experiences
- Short, punchy sentences — reads like an engineer, not a marketer
- Subject lines: short, lowercase, curiosity-driven, avoid spammy patterns
- Body: 3-5 sentences max. One clear idea per email.
- Soft CTA (question or link, not a demand)
- No buzzwords, no fluff, no "I hope this finds you well"
- Each variant tests ONE clear hypothesis (different hook, CTA, angle)
- Personalization placeholders: {{firstName}}, {{companyName}}, {{sendingAccountFirstName}}, {{sendingAccountName}}
- HTML format the body (use <div>, <a>, <br /> tags) to match Instantly's format
- EVERY link must include UTM tags (provided in context)

Rules:
- Claims must be grounded in the product context provided. Do not invent features or numbers.
- Keep emails human and conversational.
- Each variant should test a different angle, hook, or CTA style.
"""


def generate_campaign_variants(
    offer: dict,
    utm_campaign: str,
    num_variants: int = 3,
    num_steps: int = 4,
    learnings_context: str = "",
    snapshot_context: str = "",
    intent_context: str = "",
) -> list[dict]:
    """Generate a full campaign sequence with variants per step.

    Args:
        offer: {"url": ..., "type": ..., "one_liner": ..., "context": ...}
        utm_campaign: e.g. "ai_roi_experiment_w20"
        num_variants: variants per step
        num_steps: steps in the sequence
        learnings_context: accumulated learnings
        snapshot_context: compressed snapshot for current state
        intent_context: PostHog click intent data (what pages prospects visit)

    Returns:
        List of steps, each containing variants:
        [
            {"step": 0, "variants": [{"subject": ..., "body": ..., "hypothesis": ...}, ...]},
            {"step": 1, "variants": [...]},
            ...
        ]
    """
    client = get_client()
    product = load_product_context()
    learnings = learnings_context or load_learnings()

    utm_base = (
        f"?utm_source=instantly&utm_medium=email&utm_campaign={utm_campaign}"
    )

    # Build intent section for the prompt
    intent_section = ""
    if intent_context:
        intent_section = f"""
CLICK INTENT DATA (PostHog — what prospects actually click after receiving your emails):
{intent_context[:2500]}

USE THIS DATA TO:
- Reference content/pages that get the most clicks (these topics resonate)
- Link to high-performing pages rather than underperforming ones
- Use language/angles aligned with what prospects explore (e.g. if they visit /pricing, they have buying intent)
- If prospects click customer stories, include social proof. If they click resources/guides, lead with insights.
- Avoid themes/angles that drive zero clicks
"""

    prompt = f"""PRODUCT CONTEXT:
{product[:3000]}

ACCUMULATED LEARNINGS:
{learnings[:2000] if learnings else "No learnings yet — this is the first cycle."}

{f"CURRENT PERFORMANCE DATA:{chr(10)}{snapshot_context[:2000]}" if snapshot_context else ""}
{intent_section}
THIS WEEK'S OFFER:
- Type: {offer.get('type', 'unknown')}
- URL: {offer.get('url', 'N/A')}
- Description: {offer.get('one_liner', offer.get('context', 'N/A'))}
- Context: {offer.get('context', 'N/A')}

UTM BASE: {utm_base}
For each variant, append &utm_content=stepN_varM to the URL.
Example: {offer.get('url', 'https://example.com')}{utm_base}&utm_content=step0_var0

Generate a {num_steps}-step email sequence with {num_variants} variants per step.

Step 0: Initial cold email (introduce the pain + offer)
Step 1: Follow-up (new angle, reference step 0 implicitly)
Step 2: Value-add (share insight, data, or social proof)
Step 3: Break-up email (last touch, direct ask)

For EACH step, generate {num_variants} variants testing different hypotheses:
- Different hooks (question, stat, pain point, contrarian, outcome)
- Different CTA styles (link, question, soft ask)
- Different lengths and tones

Return ONLY valid JSON (no markdown fences):
{{
  "steps": [
    {{
      "step": 0,
      "variants": [
        {{
          "subject": "short lowercase subject",
          "body": "<div>HTML body with UTM-tagged links</div>",
          "hypothesis": "what this variant tests"
        }}
      ]
    }}
  ]
}}"""

    response = client.messages.create(
        model="claude-sonnet-5",
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.9,
    )

    text = response.content[0].text.strip()
    # Strip markdown fences if present
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text[3:]
        if text.endswith("```"):
            text = text[:-3].strip()

    parsed = json.loads(text)
    return parsed.get("steps", [])
