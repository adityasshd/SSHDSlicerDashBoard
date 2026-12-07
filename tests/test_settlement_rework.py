from copy import deepcopy
from types import SimpleNamespace

import pandas as pd
import pytest

from slicing_dashboard.pages.dashboard_panels import render_panel, with_settlement_rework
from slicing_dashboard.reporting.dashboard_panels import frame_payload
from slicing_dashboard.reporting import settlement_rework
from slicing_dashboard.reporting.settlement_rework import preview_record
from slicing_dashboard.reporting.verified_duration_heatmaps import TIERS, _state_rows


START, END = "2026-12-01", "2026-12-07"
STAMP = "2026-12-07T09:00:00+00:00"


def batch(batch_id, returns, output):
    return {
        "batch_id": batch_id, "return_count": returns, "output": output, "payable": "90000",
        "workflow": "slice", "status": "locked", "applied": True,
        "user_id": 202, "username": "Account",
    }


def test_preview_retains_raw_locked_slicing_seconds_for_lower_tiers():
    manager = SimpleNamespace(
        scraper=SimpleNamespace(_base_url="https://upstream.example"),
        settings=SimpleNamespace(efficiency_leader_id=101),
    )
    payload = {
        "period_start": START, "period_end": END, "root_leader_id": 101,
        "quality": {"batch_total": 4,
                    "batches": [batch("one", 0, "10.50"), batch("two", 1, "20"),
                                batch("three", 2, "30"), batch("four", 3, "100")],
                    "slice": {"buckets": {"0": "10.50", "1": "20", "2": "30"}}},
    }
    record = preview_record(manager, payload, START, END, STAMP)
    assert record["accounts"] == [{"user_id": 202, "username": "Account",
                                   "seconds": [10.5, 20, 30]}]
    with pytest.raises(ValueError, match="scope mismatch"):
        preview_record(manager, payload, START, "2026-12-06", STAMP)
    incomplete = deepcopy(payload)
    incomplete["quality"]["batches"].pop()
    with pytest.raises(ValueError, match="Incomplete"):
        preview_record(manager, incomplete, START, END, STAMP)


def test_completed_view_preserves_legacy_three_plus_and_rebalances_unknown():
    request = {"id": "one", "start": START, "end": END, "settlement_rework": {
        "captured_at": STAMP, "seconds": {"A": [15, 30, 20], "B": [20, 0, 0]},
        "approved_seconds": {"A": 100, "Inactive": 0},
    }}
    amounts = {"A": dict(zip(TIERS, (10, 0, 30, 7, 50), strict=True))}
    frame = pd.DataFrame(_state_rows(amounts, "Completed"))
    saved = {"available": True, "request_id": "one", "captured_at": STAMP,
             "data": frame_payload(frame, "rework")}
    merged, live = with_settlement_rework(request, saved, None)
    chart, _ = render_panel("rework", request, merged, live, None, 0, [],
                            completion_state="Completed")
    assert chart.layout.meta["attribution"] == "settlement_preview_0_to_2"
    assert chart.layout.meta["tier_duration_seconds"] == pytest.approx([35, 30, 20, 7, 28])
    assert chart.layout.meta["verified_total_seconds"] == pytest.approx(120)
    assert chart.data[0].customdata[1][3][-1] is None
    assert list(chart.data[0].y) == ["A", "B", "<b>Total</b>"]

    stale = {**saved, "fallback": {"as_of_date": "2026-12-06", "requested_end": END}}
    unavailable = deepcopy(request)
    del unavailable["settlement_rework"]["approved_seconds"]
    merged, live = with_settlement_rework(unavailable, stale, None)
    chart, _ = render_panel("rework", request, merged, live, None, 0, [],
                            completion_state="Completed")
    assert chart.layout.meta["verified_total_seconds"] == pytest.approx(85)
    assert chart.data[0].customdata[-1][3][-1] is None
    assert chart.layout.meta["unknown_duration_seconds"] is None


def test_approved_slicing_source_excludes_confirmed_errors_and_duplicate_account_rows():
    manager = SimpleNamespace(settings=SimpleNamespace(efficiency_leader_id=101))
    approved = {
        "range": {"start_date": START, "end_date": END},
        "scope": {"type": "group", "group_id": 101},
        "summary": {"normal_completed_duration_seconds": 65, "error_confirmed_duration_seconds": 200},
        "breakdowns": {"user_breakdown": [
            {"user_id": 202, "normal_completed_duration_seconds": 65,
             "error_confirmed_duration_seconds": 200},
        ]},
    }
    assert settlement_rework.approved_completion_accounts(manager, approved, START, END, {202: "A"}) == [
        {"user_id": 202, "username": "A", "seconds": 65},
    ]
    legacy = pd.DataFrame(_state_rows({"A": dict(zip(TIERS, (15, 30, 20, 0, 200), strict=True))}, "Completed"))
    rows, _ = settlement_rework.merged_completed_rework(
        legacy, {"seconds": {"A": [15, 30, 20]}, "approved_seconds": {"A": 65}})
    assert rows[0]["Verified Tier Duration (hrs)"]["Unknown"] == 0
    approved["breakdowns"]["user_breakdown"] *= 2
    with pytest.raises(ValueError, match="Invalid approved slicing account"):
        settlement_rework.approved_completion_accounts(manager, approved, START, END, {202: "A"})


def test_saved_preview_uses_shared_roster_even_for_older_override_records(monkeypatch):
    manager = SimpleNamespace(
        db=object(),
        scraper=SimpleNamespace(_base_url="https://upstream.example"),
        settings=SimpleNamespace(efficiency_leader_id=101),
        _get_reporting_name=lambda uid, username: "Roster Name",
    )
    record = {
        "period_start": START, "period_end": END, "captured_at": STAMP,
        "source": settlement_rework.ENDPOINT, "aliases": {"202": "Old override"},
        "accounts": [{"user_id": 202, "username": "Account", "seconds": [3600, 30, 0]}],
    }
    monkeypatch.setattr(settlement_rework, "WorkflowStore",
                        lambda *args, **kwargs: SimpleNamespace(mongo=object(), get=lambda key: record))
    assert settlement_rework.saved_completed_rework(manager, START, END) == {
        "captured_at": STAMP, "seconds": {"Roster Name": [3600, 30, 0]},
    }
