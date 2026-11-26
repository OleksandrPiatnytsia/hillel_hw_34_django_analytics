"""The backfill: the orders the bookstore had before the events existed.

    bookstore  GET /api/analytics/orders/?created_from=&created_to=&page_size=
               (JWT of the account "analytics-service", pages by a cursor)
        --> every item checked by the event contract (events/contract.py)
        --> the same code as an event: sales.services.apply_order_event
        --> the report days from the first backfilled day to today rebuilt

Run once, by hand: python manage.py backfill_orders. Safe to repeat: an
order is found by its source_id and its lines are replaced, never added
twice. Events that come in the meantime are not lost: a snapshot older
than the one already applied doesn't overwrite it (last_event_at).

No event journal row: a backfilled order is not an event, the journal keeps
only what came through RabbitMQ.
"""

import logging
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import requests
from django.conf import settings
from django.db import transaction
from requests.adapters import HTTPAdapter
from rest_framework import serializers
from urllib3.util import Retry

from events.contract import OrderSnapshotSerializer
from events.models import EventType
from reports.aggregation import mark_dirty, rebuild_days
from reports.days import days_between, local_day, today

from .models import Order
from .services import apply_order_event

logger = logging.getLogger(__name__)  # "sales.backfill"

TOKEN_PATH = "/api/token/"
ORDERS_PATH = "/api/analytics/orders/"
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500


class BackfillError(Exception):
    """The bookstore cannot be read: the command stops with this message."""


class BackfillItemSerializer(serializers.Serializer):
    """One item of the bookstore's answer.

    "order" is exactly the snapshot of the events (the same serializer), so a
    backfilled order looks the same as one that came through RabbitMQ.
    """

    order = OrderSnapshotSerializer()
    # The last change of the order in the bookstore: plays the role of the
    # event's occurred_at (which snapshot is newer)
    updated_at = serializers.DateTimeField()
    paid_at = serializers.DateTimeField(allow_null=True, default=None)
    cancelled_at = serializers.DateTimeField(allow_null=True, default=None)


class BookstoreClient:
    """Reads the bookstore's API with a JWT of the service account.

    The token is taken once and taken again after a 401 (the access token of
    simplejwt lives only minutes, a long backfill may outlive it).
    Network errors and 502 / 503 / 504 are retried by the session itself
    (3 times, 1 s, 2 s, 4 s apart): the bookstore restarting for a moment
    must not stop the backfill.
    """

    def __init__(self, base_url=None, username=None, password=None, session=None):
        self.base_url = (base_url or settings.BOOKSTORE_API_URL).rstrip("/")
        self.username = username if username is not None else settings.BOOKSTORE_API_USERNAME
        self.password = password if password is not None else settings.BOOKSTORE_API_PASSWORD
        self.session = session or self.make_session()
        self.token = None

    @staticmethod
    def make_session():
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=(502, 503, 504),
            # POST too: getting a token changes nothing in the bookstore
            allowed_methods=frozenset({"GET", "POST"}),
        )
        session = requests.Session()
        session.mount("http://", HTTPAdapter(max_retries=retry))
        session.mount("https://", HTTPAdapter(max_retries=retry))
        return session

    def request(self, method, path, **kwargs):
        """One request; any network problem -> BackfillError with the address."""
        url = f"{self.base_url}{path}"
        try:
            return self.session.request(
                method, url, timeout=settings.BOOKSTORE_API_TIMEOUT, **kwargs
            )
        except requests.RequestException as error:
            raise BackfillError(f"The bookstore is not reachable at {url}: {error}") from error

    @staticmethod
    def json_of(response):
        try:
            return response.json()
        except ValueError as error:
            raise BackfillError(
                f"The bookstore answered {response.status_code} with something that is not JSON"
            ) from error

    def obtain_token(self):
        if not self.username or not self.password:
            raise BackfillError(
                "Set BOOKSTORE_API_USERNAME and BOOKSTORE_API_PASSWORD "
                "(the bookstore's account analytics-service)"
            )
        response = self.request(
            "POST", TOKEN_PATH, json={"username": self.username, "password": self.password}
        )
        if response.status_code != 200:
            # Not the answer's text: a login error must not repeat the password
            raise BackfillError(
                f"The bookstore refused the login of {self.username!r} "
                f"(HTTP {response.status_code}): check the username and the password"
            )
        self.token = self.json_of(response).get("access")
        if not self.token:
            raise BackfillError("The bookstore's token answer has no 'access' token")

    def get(self, path, params):
        if self.token is None:
            self.obtain_token()
        response = self.request("GET", path, params=params, headers=self.auth_header())
        if response.status_code == 401:
            # The access token has expired: one new token, one more try
            self.obtain_token()
            response = self.request("GET", path, params=params, headers=self.auth_header())
        if response.status_code == 403:
            raise BackfillError(
                f"{self.username!r} has no permission orders.export_orders_for_analytics "
                "in the bookstore (its group Services)"
            )
        if response.status_code != 200:
            raise BackfillError(
                f"The bookstore answered HTTP {response.status_code} to GET {path}: "
                f"{response.text[:300]}"
            )
        return self.json_of(response)

    def auth_header(self):
        return {"Authorization": f"Bearer {self.token}"}

    def order_pages(self, created_from=None, created_to=None, page_size=DEFAULT_PAGE_SIZE):
        """Yield the "results" of every page, the oldest orders first.

        Only the cursor is taken from the "next" link, the address stays
        ours: behind a proxy the bookstore may build "next" with a host or a
        port this container cannot reach.
        """
        params = {"page_size": page_size}
        if created_from:
            params["created_from"] = created_from.isoformat()
        if created_to:
            params["created_to"] = created_to.isoformat()
        while True:
            data = self.get(ORDERS_PATH, params)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                raise BackfillError("The bookstore's orders answer has no 'results' list")
            yield data["results"]
            cursor = next_cursor(data.get("next"))
            if cursor is None:
                return
            params = {**params, "cursor": cursor}


def next_cursor(next_url):
    """?cursor=... of the "next" link, None on the last page."""
    if not next_url:
        return None
    values = parse_qs(urlsplit(next_url).query).get("cursor")
    return values[0] if values else None


def apply_backfill_item(item):
    """Apply one checked item like an event. Returns the Order.

    The moments: paid_at / cancelled_at of the bookstore when it has them;
    an order that is paid (cancelled) without a moment gets updated_at, the
    nearest moment that is known. A moment already set by an event stays.
    """
    snapshot = item["order"]
    paid_at = item["paid_at"]
    if paid_at is None and snapshot["payment_status"] == Order.PaymentStatus.PAID:
        paid_at = item["updated_at"]
    cancelled_at = item["cancelled_at"]
    if cancelled_at is None and snapshot["status"] == Order.Status.CANCELLED:
        cancelled_at = item["updated_at"]

    with transaction.atomic():
        # ORDER_CREATED: the type that sets no moment, the moments follow
        order = apply_order_event(EventType.ORDER_CREATED, item["updated_at"], snapshot)
        changed = []
        for name, moment in (("paid_at", paid_at), ("cancelled_at", cancelled_at)):
            if moment is not None and getattr(order, name) is None:
                setattr(order, name, moment)
                changed.append(name)
        if changed:
            order.save(update_fields=changed)
        # As an event does: if the command stops before its own rebuild, the
        # periodic task still recalculates the day
        mark_dirty(order.created_at)
    return order


@dataclass
class BackfillResult:
    applied: int = 0
    skipped: int = 0
    pages: int = 0
    rebuilt_days: list = field(default_factory=list)


def backfill(client, created_from=None, created_to=None, page_size=DEFAULT_PAGE_SIZE, report=None):
    """Read every page, apply the valid items, rebuild the report days.

    An item that breaks the contract is skipped and logged (its id and the
    errors, not its body), the others go on. `report(text)` gets one line
    per page for the command's output.

    The days are rebuilt from the first backfilled day up to TODAY, not only
    the backfilled days: an old order can make a later order of the same
    customer "returning" instead of "new".
    """
    result = BackfillResult()
    first_day = None
    for results in client.order_pages(created_from, created_to, page_size):
        result.pages += 1
        applied = skipped = 0
        for raw in results:
            serializer = BackfillItemSerializer(data=raw)
            if not serializer.is_valid():
                skipped += 1
                logger.warning(
                    "Backfill: order %s skipped, it breaks the contract: %s",
                    source_id_of(raw),
                    serializer.errors,
                )
                continue
            order = apply_backfill_item(serializer.validated_data)
            applied += 1
            day = local_day(order.created_at)
            first_day = day if first_day is None else min(first_day, day)
        result.applied += applied
        result.skipped += skipped
        if report:
            report(f"Page {result.pages}: {applied} order(s) applied, {skipped} skipped")

    if first_day is not None:
        result.rebuilt_days = rebuild_days(days_between(first_day, max(first_day, today())))
    logger.info(
        "Backfill done: %d order(s) applied, %d skipped, %d page(s), %d day(s) rebuilt",
        result.applied,
        result.skipped,
        result.pages,
        len(result.rebuilt_days),
    )
    return result


def source_id_of(raw):
    """The bookstore's id of a broken item, for the log line, if readable."""
    try:
        return raw["order"]["id"]
    except (TypeError, KeyError):
        return "?"
