"""Exact-range settlement preview evidence for the first three completed rework tiers."""
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import logging

import httpx

from slicing_dashboard.processing.workflow_history import WorkflowStore
from slicing_dashboard.processing.source_policy import SOURCE_TTL_SECONDS, serialized_source
from slicing_dashboard.reporting.verified_duration_heatmaps import (
    TIERS, _name, _state_rows, seconds,
)

log = logging.getLogger(__name__)
KIND = "settlement-rework-preview"
ENDPOINT = "/api/settlements/preview"


def scope_key(manager):
    source = manager.scraper._base_url.rstrip("/")
    leader = manager.settings.efficiency_leader_id
    identity = sha256(f"{source}:{leader}".encode()).hexdigest()[:24]
    return f"{KIND}:{identity}"


def _key(manager, start, end):
    return f"{scope_key(manager)}:{start}:{end}"


def _preview_seconds(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError("Invalid settlement slicing duration") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError("Invalid settlement slicing duration")
    return amount


def preview_record(manager, payload, start, end, captured_at, aliases=None):
    """Retain only account-level raw slicing seconds from complete, locked batch rows."""
    if (not isinstance(payload, dict)
            or payload.get("period_start") != start or payload.get("period_end") != end
            or payload.get("root_leader_id") != manager.settings.efficiency_leader_id):
        raise ValueError("Settlement preview scope mismatch")
    quality = payload["quality"]
    batches = quality["batches"]
    if (not isinstance(batches, list) or type(quality.get("batch_total")) is not int
            or len(batches) != quality["batch_total"]):
        raise ValueError("Incomplete settlement preview batches")

    ids, accounts = set(), {}
    totals = [Decimal(0) for _ in range(3)]
    for batch in batches:
        batch_id = batch["batch_id"]
        if not isinstance(batch_id, str) or not batch_id or batch_id in ids:
            raise ValueError("Missing or duplicate settlement batch ID")
        ids.add(batch_id)
        if batch["workflow"] != "slice" or batch["status"] != "locked" or batch["applied"] is not True:
            continue
        count = batch["return_count"]
        if type(count) is not int or count < 0:
            raise ValueError("Invalid settlement batch return count")
        if count >= len(totals):
            continue
        uid, username = batch["user_id"], batch["username"]
        if type(uid) is not int or uid <= 0 or not isinstance(username, str) or not username:
            raise ValueError("Invalid settlement batch account")
        amount = _preview_seconds(batch["output"])
        account = accounts.setdefault(uid, {"user_id": uid, "username": username,
                                           "seconds": [Decimal(0) for _ in totals]})
        account["seconds"][count] += amount
        totals[count] += amount

    published = quality["slice"]["buckets"]
    if any(amount != _preview_seconds(published[str(i)]) for i, amount in enumerate(totals)):
        raise ValueError("Settlement batch rows do not match the published slicing tiers")
    for account in accounts.values():
        account["seconds"] = [seconds(value) for value in account["seconds"]]

    return {"id": _key(manager, start, end), "instance": scope_key(manager),
            "period_start": start, "period_end": end,
            "source": ENDPOINT, "sort_at": captured_at, "captured_at": captured_at,
            "aliases": aliases or {}, "accounts": list(accounts.values())}


def saved_completed_rework(manager, start, end):
    """Read one exact-range record. Renderers never call the settlement API."""
    if not getattr(getattr(manager, "settings", None), "efficiency_leader_id", None):
        return None
    try:
        store = WorkflowStore(manager.db, initialize=False)
        if store.mongo is None and store.engine is None and not store.path.is_file():
            return None
        record = store.get(_key(manager, start, end))
        if (not record or record.get("period_start") != start or record.get("period_end") != end
                or record.get("source") != ENDPOINT):
            return None
        by_person = defaultdict(lambda: [0.0, 0.0, 0.0])
        for account in record["accounts"]:
            uid = account["user_id"]
            name = record["aliases"].get(str(uid)) or _name(manager, uid, account["username"])
            if name:
                no_return, one_return, two_returns = account["seconds"]
                for i, value in enumerate((no_return, one_return, two_returns)):
                    by_person[name][i] += seconds(value)
        return {"captured_at": record["captured_at"], "seconds": dict(by_person)}
    except Exception as error:
        log.warning("Saved settlement rework tiers unavailable: %s", type(error).__name__)
        return None


@serialized_source
def capture_completed_rework(manager, start, end):
    """Refresh settlement evidence from the collector's authenticated account."""
    try:
        if date.fromisoformat(start) > date.fromisoformat(end):
            return
        store = WorkflowStore(manager.db, initialize=False)
        key = _key(manager, start, end)
        existing = (store.get(key) if store.mongo is not None or store.engine is not None
                    or store.path.is_file() else None)
        now = datetime.now(timezone.utc)
        if existing:
            age = (now - datetime.fromisoformat(existing["captured_at"])).total_seconds()
            if 0 <= age < SOURCE_TTL_SECONDS:
                return
        scraper = manager.scraper
        if not scraper.is_authenticated and not scraper.login():
            return
        response = scraper._client.get(scraper._base_url.rstrip("/") + ENDPOINT,
                                       params={"period_start": start, "period_end": end},
                                       timeout=8, follow_redirects=False)
        response.raise_for_status()
        configured_aliases = store.get(f"{scope_key(manager)}:aliases") if (
            existing or store.mongo is not None or store.engine is not None or store.path.is_file()
        ) else None
        record = preview_record(manager, response.json(), start, end, now.isoformat(),
                                aliases={**(existing or {}).get("aliases", {}),
                                         **(configured_aliases or {}).get("aliases", {})})
        WorkflowStore(manager.db).save_newer(key, KIND, record)
    except httpx.HTTPStatusError as error:
        log.warning("Settlement preview unavailable: HTTP %s", error.response.status_code)
    except Exception as error:
        log.warning("Settlement preview unavailable: %s", type(error).__name__)


def merged_completed_rework(frame, evidence, settlement):
    """Overlay exact lower tiers, preserving existing 3+ evidence and the residual."""
    legacy = {}
    for row in frame.to_dict("records"):
        if row.get("Completion State") != "Completed" or row.get("Verified Hours Available") is not True:
            continue
        amounts = row["Verified Tier Duration (hrs)"]
        legacy[row["User"]] = (seconds(amounts["3+ Reworks"]) * 3600,
                               seconds(row["Verified Total Seconds"]))
    period_totals = {row["User"]: seconds(row["seconds"]) for row in (evidence or {}).get("rows", [])}
    settled = settlement["seconds"]
    by_user = {}
    for user in legacy.keys() | period_totals.keys() | settled.keys():
        known = settled.get(user, [0.0, 0.0, 0.0])
        three_plus, legacy_total = legacy.get(user, (0.0, 0.0))
        unknown = max(0.0, max(legacy_total, period_totals.get(user, 0.0)) - sum(known) - three_plus)
        by_user[user] = dict(zip(TIERS, (*known, three_plus, unknown), strict=True))
    return list(_state_rows(by_user, "Completed")), sorted(by_user.keys() - legacy.keys())
