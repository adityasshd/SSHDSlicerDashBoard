"""Transient review reads retry atomically; terminal failures stay observable."""
import logging
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest

from slicing_dashboard.processing.pending_review import PendingReviewCapture, fetch_items
from slicing_dashboard.processing.review_timing import ReviewInventoryChanged, recover_review_durations
from slicing_dashboard.reporting.dashboard_panels import frame_payload


def http_error(status):
    response = httpx.Response(status, request=httpx.Request('GET', 'https://source.test'))
    return httpx.HTTPStatusError('source failed', request=response.request, response=response)


@pytest.mark.parametrize('error', [
    httpx.ReadTimeout('timed out'), httpx.ConnectError('connection lost'),
    ReviewInventoryChanged('stage changed'),
    *[http_error(status) for status in (408, 429, 500, 502, 503, 504)],
])
def test_transient_failure_restarts_capture_without_leaking_partial_task_evidence(error):
    records = []

    def read(scraper, end, *, task_records):
        task_records.append({'id': 'partial' if source.call_count == 1 else 'fresh'})
        if source.call_count == 1:
            raise error
        return [{'username': 'account'}]

    with patch('slicing_dashboard.processing.pending_review._fetch_items_once', side_effect=read) as source:
        assert fetch_items(MagicMock(), '2026-11-30', task_records=records) == [{'username': 'account'}]
    assert source.call_count == 2
    assert records == [{'id': 'fresh'}]


def test_stage_overlap_reloads_all_three_queues():
    leader = {'id': 'moving', 'status': 'slice_submitted', 'slicer': 'account',
              'slicer_id': 7, 'duration_seconds': 60}
    auditor = {**leader, 'status': 'slice_pending_auditor_review'}
    records = []
    queues = {'slice_submitted': iter([[leader], []]),
              'slice_pending_auditor_review': iter([[auditor], [auditor]]),
              'slice_pending_admin_review': iter([[], []])}
    with patch('slicing_dashboard.processing.current_queue.fetch_queue',
               side_effect=lambda scraper, status: next(queues[status])) as source:
        items = fetch_items(MagicMock(is_authenticated=True), '2026-11-30', task_records=records)
    assert source.call_count == 6
    assert items[0]['leader_review_count'] == 0
    assert items[0]['auditor_review_count'] == 1
    assert items[0]['auditor_review_duration_seconds'] == 60
    assert [row['id'] for row in records] == ['moving']


def test_task_moving_during_timing_read_is_retryable():
    row = {'id': 'moving', 'status': 'slice_submitted', 'slicer_id': 7, 'duration_seconds': 0}
    source = MagicMock()
    source.request.side_effect = [
        {'id': 803},
        {'items': [{**row, 'status': 'slice_pending_auditor_review', 'start': 0, 'end': 60}],
         'total': 1, 'meta': {'has_more': False}},
    ]
    with patch('slicing_dashboard.processing.review_timing.DailyWorkSource', return_value=source):
        with pytest.raises(ReviewInventoryChanged):
            recover_review_durations(MagicMock(), [row])


@pytest.mark.parametrize('error', [ValueError('invalid timing'), http_error(400), http_error(401), http_error(403)])
def test_permanent_failures_are_not_retried(error):
    with patch('slicing_dashboard.processing.pending_review._fetch_items_once', side_effect=error) as source:
        with pytest.raises(type(error)):
            fetch_items(MagicMock(), '2026-11-30')
    source.assert_called_once()


def test_exhausted_retry_logs_original_traceback_and_does_not_cache_failure(caplog):
    cache = PendingReviewCapture()
    with patch('slicing_dashboard.processing.pending_review._fetch_items_once',
               side_effect=httpx.ReadTimeout('review queue request timed out')) as source:
        with caplog.at_level(logging.ERROR):
            result = cache.read(MagicMock())
    assert source.call_count == 2
    assert result['error'] == 'ReadTimeout' and result['items'] == []
    assert cache.saved is None
    record = next(row for row in caplog.records if row.message == 'Current review inventory capture failed')
    assert record.exc_info[0] is httpx.ReadTimeout
    assert 'review queue request timed out' in caplog.text


def test_panel_error_identifies_failed_source_without_turning_it_into_zero():
    frame = pd.DataFrame(columns=['User', 'Stage', 'Duration'])
    frame.attrs['pending_error'] = 'ReadTimeout'
    with pytest.raises(ValueError, match='pending_error: ReadTimeout'):
        frame_payload(frame, 'pending')
