"""
API clients for Instantly and PostHog.
Fixed harness — do not modify (analogous to prepare.py in autoresearch).
"""

import os
import requests

COMPANY_DOMAIN = os.environ.get("COMPANY_DOMAIN", "example.com")


# ---------------------------------------------------------------------------
# Instantly API Client
# ---------------------------------------------------------------------------

class InstantlyClient:
    """Wrapper for Instantly.ai API v2."""

    BASE_URL = "https://api.instantly.ai/api/v2"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ["INSTANTLY_API_KEY"]
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        })

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = self.session.get(f"{self.BASE_URL}{path}", params=params)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, json: dict | None = None) -> dict:
        r = self.session.post(f"{self.BASE_URL}{path}", json=json)
        r.raise_for_status()
        return r.json()

    def _patch(self, path: str, json: dict | None = None) -> dict:
        r = self.session.patch(f"{self.BASE_URL}{path}", json=json)
        r.raise_for_status()
        return r.json()

    # --- Campaigns ---
    def list_campaigns(self, limit: int = 100) -> list[dict]:
        resp = self._get("/campaigns", params={"limit": limit})
        return resp.get("items", resp.get("data", []))

    def get_campaign(self, campaign_id: str) -> dict:
        return self._get(f"/campaigns/{campaign_id}")

    def create_campaign(self, name: str, sequences: list[dict],
                        schedule: dict | None = None) -> dict:
        """POST /api/v2/campaigns — create a new campaign with sequences.

        Creates as DRAFT (not activated). Call activate_campaign() separately.
        """
        if schedule is None:
            schedule = {
                "schedules": [{
                    "name": "Default Schedule",
                    "timing": {"from": "09:00", "to": "17:00"},
                    "days": {"0": False, "1": True, "2": True,
                             "3": True, "4": True, "5": True, "6": False},
                    "timezone": "America/Chicago",
                }]
            }
        # Ensure each step has required fields
        for seq in sequences:
            for step in seq.get("steps", []):
                step.setdefault("type", "email")
                step.setdefault("delay", 3)
                step.setdefault("delay_unit", "days")
        return self._post("/campaigns", json={
            "name": name,
            "campaign_schedule": schedule,
            "sequences": sequences,
        })

    def get_campaign_analytics(self, campaign_id: str) -> dict:
        return self._get("/campaigns/analytics", params={"id": campaign_id})

    def get_step_analytics(self, campaign_id: str) -> list[dict]:
        resp = self._get("/campaigns/analytics/steps", params={"campaign_id": campaign_id})
        if isinstance(resp, list):
            return resp
        return resp.get("items", resp.get("data", []))

    def update_campaign_sequences(self, campaign_id: str, sequences: list[dict]) -> dict:
        return self._patch(f"/campaigns/{campaign_id}", json={"sequences": sequences})

    def activate_campaign(self, campaign_id: str) -> dict:
        """POST /api/v2/campaigns/{id}/activate — start sending."""
        return self._post(f"/campaigns/{campaign_id}/activate")

    def list_emails(self, campaign_id: str, limit: int = 100) -> list[dict]:
        params = {"campaign_id": campaign_id, "limit": limit}
        resp = self._get("/emails", params=params)
        return resp.get("items", resp.get("data", []))

    def list_leads(self, campaign_id: str, limit: int = 100, skip: int = 0) -> list[dict]:
        """POST /api/v2/leads/list — list leads in a campaign."""
        return self._post("/leads/list", json={
            "campaign_id": campaign_id, "limit": limit, "skip": skip,
        })

    def get_reply_emails(self, campaign_id: str, limit: int = 100) -> list[dict]:
        """Get reply emails (ue_type=2) for a campaign.

        Returns emails where ue_type=2 (replies in thread).
        Caller should filter by sender to distinguish prospect replies
        from your own follow-ups.
        Max limit per request is 100.
        """
        limit = min(limit, 100)
        params = {"campaign_id": campaign_id, "ue_type": 2, "limit": limit}
        resp = self._get("/emails", params=params)
        items = resp.get("items", resp.get("data", []))
        return items


# ---------------------------------------------------------------------------
# PostHog API Client
# ---------------------------------------------------------------------------

class PostHogClient:
    """Read-only client for PostHog. Pulls UNIQUE clicker data via UTM tags.

    Click signals count distinct people (person_id), not raw $pageview rows.
    In cold outbound, raw pageviews are heavily inflated by reloads and email
    security scanners (SafeLinks/Mimecast/Proofpoint) hammering tracked URLs —
    distinct persons collapses that noise and is a far more reliable gauge of
    which content actually resonates.
    """

    def __init__(self, api_key: str | None = None, host: str | None = None,
                 project_id: str | None = None):
        self.api_key = (api_key or os.environ["POSTHOG_API_KEY"]).strip()
        self.host = (host or os.environ.get("POSTHOG_HOST", "https://app.posthog.com")).strip().rstrip("/")
        self.project_id = (project_id or os.environ.get("POSTHOG_PROJECT_ID", "")).strip()
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
        })

    def _query(self, hogql: str) -> list[list]:
        """Run a HogQL query via the /query endpoint. Returns result rows.

        Aggregation happens server-side, so this avoids the legacy /events
        pagination + 1000-row truncation entirely.
        """
        url = f"{self.host}/api/projects/{self.project_id}/query/"
        payload = {"query": {"kind": "HogQLQuery", "query": hogql}}
        r = self.session.post(url, json=payload)
        r.raise_for_status()
        return r.json().get("results", [])

    @staticmethod
    def _esc(value: str) -> str:
        """Escape a single-quoted HogQL string literal."""
        return value.replace("'", "''")

    def get_clicks_by_utm(self, utm_campaign: str, utm_content: str | None = None,
                          days: int = 7) -> int:
        """Count UNIQUE people (distinct person_id) who clicked, matching UTM params.

        Counts distinct persons rather than raw pageviews, so reloads and email
        security scanners collapse to ~1 instead of inflating the figure.
        """
        where = [
            "event = '$pageview'",
            "properties.utm_source = 'instantly'",
            f"properties.utm_campaign = '{self._esc(utm_campaign)}'",
            f"timestamp > now() - INTERVAL {int(days)} DAY",
        ]
        if utm_content:
            where.append(f"properties.utm_content = '{self._esc(utm_content)}'")
        sql = "SELECT count(DISTINCT person_id) FROM events WHERE " + " AND ".join(where)
        rows = self._query(sql)
        return int(rows[0][0]) if rows and rows[0] else 0

    def get_clicks_by_variant(self, utm_campaign: str, days: int = 7) -> dict[str, int]:
        """Get UNIQUE clicker counts grouped by utm_content (step_variant).

        Returns: {"step0_var0": 5, "step0_var1": 12, ...} where each value is
        the number of DISTINCT people who clicked that variant, not pageviews.
        Untagged events are bucketed under "unknown" (preserves prior contract).
        """
        sql = (
            "SELECT properties.utm_content AS content, "
            "count(DISTINCT person_id) AS uniques "
            "FROM events "
            "WHERE event = '$pageview' "
            "AND properties.utm_source = 'instantly' "
            f"AND properties.utm_campaign = '{self._esc(utm_campaign)}' "
            f"AND timestamp > now() - INTERVAL {int(days)} DAY "
            "GROUP BY content"
        )
        rows = self._query(sql)
        counts: dict[str, int] = {}
        for row in rows:
            content = row[0] if row[0] else "unknown"
            counts[str(content)] = counts.get(str(content), 0) + int(row[1])
        return counts

    def get_intent_signals(self, days: int = 90, utm_campaign_prefix: str = "",
                           max_events: int = 10000) -> dict:
        """Pull instantly-sourced clicks and compute intent signals.

        Args:
            days: lookback window
            utm_campaign_prefix: only include events whose utm_campaign
                contains this substring. Set to "" to include all.
            max_events: hard cap on event rows fetched; a warning is printed
                if hit so truncation is never silent.

        Returns a dict with (all counts = DISTINCT persons, matching the
        unique-clicker contract in metrics.py; internal users excluded):
        - total_clicks: unique clickers overall
        - raw_pageviews: raw event rows, for reference only
        - unique_visitors: same as total_clicks (kept for compatibility)
        - by_campaign: {utm_campaign: unique_clickers}
        - by_page: {base_url: unique_clickers}
        - by_page_type: {type: unique_clickers}
        - visitors: [{person_id, page_count, pages: [{url, timestamp, utm_campaign}]}]
        """
        where = [
            "event = '$pageview'",
            "properties.utm_source = 'instantly'",
            f"timestamp > now() - INTERVAL {int(days)} DAY",
        ]
        if utm_campaign_prefix:
            where.append(f"properties.utm_campaign ILIKE '%{self._esc(utm_campaign_prefix)}%'")
        # Exclude internal users (distinct_id is often an email).
        # Comma-separated substrings, e.g. "yourcompany.com,teammate@gmail.com"
        internal = [s.strip() for s in os.environ.get("INTERNAL_TRAFFIC_FILTERS", "").split(",") if s.strip()]
        for kw in internal:
            where.append(f"distinct_id NOT ILIKE '%{self._esc(kw)}%'")

        sql = (
            "SELECT person_id, properties.$current_url, timestamp, properties.utm_campaign "
            "FROM events WHERE " + " AND ".join(where) +
            f" ORDER BY timestamp LIMIT {int(max_events)}"
        )
        rows = self._query(sql)
        if len(rows) >= max_events:
            print(f"  [PostHog] intent signals hit the {max_events}-row cap — "
                  f"counts are truncated; raise max_events or shorten the window")

        # Aggregate client-side with distinct-person semantics
        by_campaign: dict[str, set] = {}
        by_page: dict[str, set] = {}
        by_page_type: dict[str, set] = {}
        persons: dict[str, list] = {}

        def _page_type(url: str) -> str:
            if "/lp/" in url:
                return "landing_page"
            elif "/blog/" in url or "/blog" == url.split(COMPANY_DOMAIN)[-1].rstrip("/"):
                return "blog"
            elif "/customers" in url:
                return "customer_story"
            elif "/guides/" in url:
                return "guide"
            elif "/contact" in url:
                return "contact"
            elif "/pricing" in url:
                return "pricing"
            elif "/product/" in url:
                return "product_page"
            elif "/resources/" in url:
                return "resource"
            elif "/careers" in url:
                return "careers"
            elif url.rstrip("/").endswith(COMPANY_DOMAIN):
                return "homepage"
            return "other"

        for row in rows:
            person = str(row[0] or "")
            url = str(row[1] or "")
            base_url = url.split("?")[0] if url else "unknown"
            campaign = str(row[3] or "unknown")

            by_campaign.setdefault(campaign, set()).add(person)
            by_page.setdefault(base_url, set()).add(person)
            by_page_type.setdefault(_page_type(base_url), set()).add(person)

            persons.setdefault(person, []).append({
                "url": base_url,
                "timestamp": str(row[2] or "")[:19],
                "utm_campaign": campaign,
            })

        def _top(groups: dict[str, set], limit: int | None = None) -> dict[str, int]:
            counts = sorted(((k, len(v)) for k, v in groups.items()), key=lambda x: -x[1])
            return dict(counts[:limit] if limit else counts)

        return {
            "total_clicks": len(persons),
            "raw_pageviews": len(rows),
            "unique_visitors": len(persons),
            "by_campaign": _top(by_campaign),
            "by_page": _top(by_page, 20),
            "by_page_type": _top(by_page_type),
            "visitors": [
                {"person_id": pid[:12] + "...", "page_count": len(pages), "pages": pages[:10]}
                for pid, pages in sorted(persons.items(), key=lambda x: -len(x[1]))[:20]
            ],
        }
