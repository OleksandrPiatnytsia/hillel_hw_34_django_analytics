"""The backfill from the bookstore's REST API (sales/backfill.py) and the
command backfill_orders. The bookstore is replaced by FakeSession: the
answers are written here, no network."""

from datetime import date, timedelta
from io import StringIO
from unittest import mock

import pytest
import requests
from django.core.management import CommandError, call_command

from reports.models import DailySales, DirtyDay
from sales import backfill as backfill_module
from sales.backfill import BackfillError, BookstoreClient, backfill, next_cursor
from sales.models import Order, OrderLine

from ..events_data import BASE_TIME, make_event

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 18)


class FakeResponse:
    def __init__(self, status_code=200, data=None, text=""):
        self.status_code = status_code
        self.data = data
        self.text = text

    def json(self):
        if self.data is None:
            raise ValueError("no JSON")
        return self.data


class FakeSession:
    """Answers the token request and the order pages in turn.

    `pages`: the answers of GET /api/analytics/orders/, one per request.
    Every request is remembered in `calls` to check the parameters.
    """

    def __init__(self, pages=(), token_response=None):
        self.pages = list(pages)
        self.token_response = token_response or FakeResponse(data={"access": "token-1"})
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.endswith("/api/token/"):
            return self.token_response
        return self.pages.pop(0)


def page(results, next_url=None):
    return FakeResponse(data={"next": next_url, "previous": None, "results": results})


def item(order_id=1, minutes=0, paid_at=None, cancelled_at=None, **order_changes):
    """One item of the bookstore's answer: the snapshot of the event contract."""
    snapshot = make_event(order_id=order_id, **order_changes)["order"]
    return {
        "order": snapshot,
        "updated_at": (BASE_TIME + timedelta(minutes=minutes)).isoformat(),
        "paid_at": paid_at,
        "cancelled_at": cancelled_at,
    }


def client_with(session):
    return BookstoreClient(
        base_url="http://bookstore:8000/",
        username="analytics-service",
        password="secret",
        session=session,
    )


@pytest.fixture(autouse=True)
def _fixed_today():
    # The days are rebuilt up to "today": a fixed one keeps the tests exact
    with mock.patch.object(backfill_module, "today", return_value=DAY + timedelta(days=1)):
        yield


def test_backfill_applies_orders_and_rebuilds_days():
    session = FakeSession(
        [
            page([item(1), item(2)], next_url="http://elsewhere/api/analytics/orders/?cursor=abc"),
            page([item(3, payment_status="paid", status="processing")]),
        ]
    )
    result = backfill(client_with(session), page_size=2)

    assert (result.applied, result.skipped, result.pages) == (3, 0, 2)
    assert Order.objects.count() == 3
    assert OrderLine.objects.count() == 3
    # From the first backfilled day up to "today"
    assert result.rebuilt_days == [DAY, DAY + timedelta(days=1)]
    assert DailySales.objects.get(day=DAY).orders == 3

    first_get, second_get = (call for call in session.calls if call[0] == "GET")
    # Our address, only the cursor taken from "next"
    assert second_get[1] == "http://bookstore:8000/api/analytics/orders/"
    assert second_get[2]["params"] == {"page_size": 2, "cursor": "abc"}
    assert first_get[2]["headers"] == {"Authorization": "Bearer token-1"}


def test_moments_from_the_bookstore_or_updated_at():
    paid_at = (BASE_TIME + timedelta(minutes=5)).isoformat()
    session = FakeSession(
        [
            page(
                [
                    item(1, paid_at=paid_at, payment_status="paid"),
                    # Paid without a moment: updated_at
                    item(2, minutes=30, payment_status="paid"),
                    item(3, minutes=40, status="cancelled"),
                ]
            )
        ]
    )
    backfill(client_with(session))

    assert Order.objects.get(source_id=1).paid_at == BASE_TIME + timedelta(minutes=5)
    assert Order.objects.get(source_id=2).paid_at == BASE_TIME + timedelta(minutes=30)
    cancelled = Order.objects.get(source_id=3)
    assert cancelled.cancelled_at == BASE_TIME + timedelta(minutes=40)
    assert cancelled.paid_at is None


def test_repeated_backfill_doubles_nothing_and_keeps_newer_events():
    backfill(client_with(FakeSession([page([item(1)])])))
    # A newer event has come since: the old snapshot must not overwrite it
    order = Order.objects.get(source_id=1)
    order.status = Order.Status.SHIPPED
    order.last_event_at = BASE_TIME + timedelta(hours=1)
    order.save()

    backfill(client_with(FakeSession([page([item(1)])])))

    order.refresh_from_db()
    assert order.status == Order.Status.SHIPPED
    assert Order.objects.count() == 1
    assert OrderLine.objects.count() == 1


def test_moment_set_by_an_event_stays():
    event_moment = BASE_TIME + timedelta(minutes=1)
    backfill(client_with(FakeSession([page([item(1, payment_status="paid")])])))
    Order.objects.filter(source_id=1).update(paid_at=event_moment)

    later = (BASE_TIME + timedelta(minutes=50)).isoformat()
    backfill(client_with(FakeSession([page([item(1, paid_at=later, payment_status="paid")])])))

    assert Order.objects.get(source_id=1).paid_at == event_moment


def test_invalid_item_is_skipped_and_logged(caplog):
    broken = item(2)
    broken["order"]["items"] = []
    session = FakeSession([page([item(1), broken, {"order": None}])])

    result = backfill(client_with(session))

    assert (result.applied, result.skipped) == (1, 2)
    assert "order 2 skipped" in caplog.text
    assert "order ? skipped" in caplog.text


def test_no_orders_rebuilds_nothing():
    result = backfill(client_with(FakeSession([page([])])))
    assert result.applied == 0
    assert result.rebuilt_days == []
    assert not DirtyDay.objects.exists()


def test_date_filters_are_sent():
    session = FakeSession([page([])])
    backfill(client_with(session), date(2026, 1, 1), date(2026, 11, 19))
    get = next(call for call in session.calls if call[0] == "GET")
    assert get[2]["params"] == {
        "page_size": 100,
        "created_from": "2026-01-01",
        "created_to": "2026-11-19",
    }


def test_expired_token_is_taken_again():
    session = FakeSession([FakeResponse(401, data={"detail": "expired"}), page([item(1)])])
    result = backfill(client_with(session))
    assert result.applied == 1
    assert [call[0] for call in session.calls] == ["POST", "GET", "POST", "GET"]


@pytest.mark.parametrize(
    "session, message",
    [
        (FakeSession(token_response=FakeResponse(401, data={})), "refused the login"),
        (FakeSession(token_response=FakeResponse(200, data={})), "no 'access' token"),
        (FakeSession(token_response=FakeResponse(502, text="<html>")), "refused the login"),
        (FakeSession([FakeResponse(403, data={})]), "no permission"),
        (FakeSession([FakeResponse(500, text="Server Error")]), "HTTP 500"),
        (FakeSession([FakeResponse(200, text="<html>")]), "not JSON"),
        (FakeSession([FakeResponse(200, data={"detail": "x"})]), "no 'results' list"),
    ],
)
def test_bookstore_errors(session, message):
    with pytest.raises(BackfillError, match=message):
        backfill(client_with(session))


def test_no_credentials():
    client = BookstoreClient(username="", password="", session=FakeSession())
    with pytest.raises(BackfillError, match="BOOKSTORE_API_USERNAME"):
        backfill(client)


def test_network_error():
    session = mock.Mock()
    session.request.side_effect = requests.ConnectionError("refused")
    with pytest.raises(BackfillError, match="not reachable at http://bookstore:8000/api/token/"):
        backfill(client_with(session))


def test_default_session_retries_server_errors(settings):
    settings.BOOKSTORE_API_URL = "http://bookstore.test:8000/"
    client = BookstoreClient()
    adapter = client.session.get_adapter("http://bookstore.test:8000/api/token/")
    assert client.base_url == "http://bookstore.test:8000"
    assert adapter.max_retries.total == 3
    assert 503 in adapter.max_retries.status_forcelist


@pytest.mark.parametrize(
    "url, cursor",
    [(None, None), ("", None), ("http://x/?page_size=5", None), ("http://x/?cursor=c%3D1", "c=1")],
)
def test_next_cursor(url, cursor):
    assert next_cursor(url) == cursor


def test_command(settings):
    settings.BOOKSTORE_API_USERNAME = "analytics-service"
    settings.BOOKSTORE_API_PASSWORD = "secret"
    output = StringIO()
    session = FakeSession([page([item(1)])])
    with mock.patch.object(BookstoreClient, "make_session", return_value=session):
        call_command("backfill_orders", "--from", "2026-11-01", "--page-size", "50", stdout=output)
    text = output.getvalue()
    assert "Page 1: 1 order(s) applied, 0 skipped" in text
    assert "Done: 1 order(s) applied, 0 skipped" in text
    assert "2 day(s) rebuilt: 2026-11-18 .. 2026-11-19" in text


def test_command_errors(settings):
    settings.BOOKSTORE_API_USERNAME = ""
    with pytest.raises(CommandError, match="BOOKSTORE_API_USERNAME"):
        call_command("backfill_orders", stdout=StringIO())
    with pytest.raises(CommandError, match="must not be later"):
        call_command("backfill_orders", "--from", "2026-11-19", "--to", "2026-11-01")
    with pytest.raises(CommandError, match="page_size"):
        call_command("backfill_orders", "--page-size", "501")
