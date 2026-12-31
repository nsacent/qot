"""Durable Expo delivery, bounded retries, and Apple/Google handoff receipts."""
from collections import defaultdict
from datetime import timedelta
import json

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import User

from .models import Notification, PushDelivery, PushDevice

EXPO_SEND_URL = "https://exp.host/--/api/v2/push/send"
EXPO_RECEIPT_URL = "https://exp.host/--/api/v2/push/getReceipts"
MAX_ATTEMPTS = 5
RETRY_SECONDS = (60, 120, 300, 900, 1800)
TRANSIENT_ERRORS = {"MessageRateExceeded", "ExpoServerError", "ServiceUnavailable", "InternalServerError"}
PREFERENCE_KEYS = {
    Notification.TYPE_LISTING_PUBLISHED: "new_ads",
    Notification.TYPE_LISTING_ENGAGEMENT: "ad_activity",
    Notification.TYPE_MESSAGE: "messages",
    Notification.TYPE_OFFER: "messages",
    Notification.TYPE_LISTING_APPROVED: "listing_approvals",
    Notification.TYPE_LISTING_REJECTED: "listing_rejections",
    Notification.TYPE_LISTING_EXPIRED: "renewals",
    Notification.TYPE_FAVORITE: "favorites",
    Notification.TYPE_FOLLOW: "followers",
    Notification.TYPE_REVIEW: "reviews",
    Notification.TYPE_REPORT: "reports",
}


def _headers():
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    access_token = getattr(settings, "EXPO_PUSH_ACCESS_TOKEN", "")
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def queue_notifications_push(notifications, platform=None, broadcast=None):
    """Snapshot every eligible destination in the caller's transaction."""
    notification_list = [item for item in notifications if item.pk]
    if not notification_list:
        return []
    devices = PushDevice.objects.filter(
        user_id__in={item.user_id for item in notification_list},
        is_active=True,
        user__is_active=True,
        user__is_banned=False,
        user__is_frozen=False,
    )
    if platform in {PushDevice.PLATFORM_ANDROID, PushDevice.PLATFORM_IOS}:
        devices = devices.filter(platform=platform)
    by_user = defaultdict(list)
    for device in devices:
        by_user[device.user_id].append(device)
    now = timezone.now()
    rows = [
        PushDelivery(
            notification=notification, device=device, broadcast=broadcast,
            expo_push_token=device.expo_push_token, platform=device.platform,
            next_attempt_at=now,
            expires_at=notification.created_at + timedelta(hours=24),
        )
        for notification in notification_list
        for device in by_user[notification.user_id]
    ]
    PushDelivery.objects.bulk_create(rows, batch_size=500, ignore_conflicts=True)
    return list(PushDelivery.objects.filter(
        notification_id__in=[item.pk for item in notification_list],
        device_id__in=[row.device_id for row in rows],
    ))


def _cancellation_reason(delivery, now):
    notification = delivery.notification
    user = notification.user
    device = delivery.device
    if delivery.expires_at <= now:
        return "Expired"
    if not user.is_active or user.is_banned or user.is_frozen:
        return "AccountUnavailable"
    if (
        not device.is_active or device.user_id != notification.user_id
        or device.expo_push_token != delivery.expo_push_token
    ):
        return "DeviceRegistrationChanged"
    if notification.is_read:
        return "AlreadyRead"
    preferences = getattr(getattr(user, "profile", None), "notification_preferences", {}) or {}
    key = PREFERENCE_KEYS.get(notification.notification_type)
    if key and preferences.get(key, True) is False:
        return "PreferenceDisabled"
    if delivery.broadcast_id and delivery.broadcast.delivery_type == "marketing":
        if preferences.get("marketing", False) is not True:
            return "PreferenceDisabled"
    if notification.notification_type in {Notification.TYPE_LISTING_PUBLISHED, Notification.TYPE_LISTING_ENGAGEMENT}:
        listing = notification.listing
        if listing is not None and (
            listing.status != listing.STATUS_ACTIVE
            or (listing.expires_at and listing.expires_at <= now)
            or not listing.seller.is_active or listing.seller.is_banned or listing.seller.is_frozen
        ):
            return "AdUnavailable"
    return ""


def _claim_batch(delivery_ids, limit):
    now = timezone.now()
    with transaction.atomic():
        candidates = PushDelivery.objects.select_for_update(skip_locked=True, of=("self",)).filter(
            status=PushDelivery.QUEUED,
        ).filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        if delivery_ids is not None:
            candidates = candidates.filter(pk__in=delivery_ids)
        candidates = candidates.select_related(
            "notification__user__profile", "notification__listing__seller", "device", "broadcast",
        ).order_by("created_at", "pk")[:limit]
        candidates = list(candidates)
        claimed = []
        for delivery in candidates:
            reason = _cancellation_reason(delivery, now)
            if reason:
                delivery.status = PushDelivery.CANCELLED
                delivery.last_error = reason
                delivery.next_attempt_at = None
            else:
                delivery.status = PushDelivery.SENDING
                delivery.attempts += 1
                delivery.last_attempt_at = now
                claimed.append(delivery)
            delivery.save(update_fields=["status", "last_error", "next_attempt_at", "attempts", "last_attempt_at", "updated_at"])
        return claimed, len(candidates)


def _payload(delivery, unread_count):
    from .services import _notification_app_url

    notification = delivery.notification
    identifier = f"qot-notification-{notification.pk}"
    message = {
        "to": delivery.expo_push_token,
        "title": notification.title,
        "body": notification.message,
        "sound": "default", "priority": "high", "channelId": "qot-updates",
        "badge": unread_count,
        "ttl": max(1, int((delivery.expires_at - timezone.now()).total_seconds())),
        # Stable identifiers let providers coalesce retry copies where supported.
        "collapseId": identifier, "tag": identifier,
        "data": {
            "url": _notification_app_url(notification),
            "notification_id": notification.pk,
            "notification_type": notification.notification_type,
            "image_url": notification.image_url,
        },
    }
    if notification.image_url:
        message.update(richContent={"image": notification.image_url}, mutableContent=True)
    # Provider payloads are limited to 4KiB; preserve the deep link and trim copy.
    while len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > 3800 and message["body"]:
        message["body"] = message["body"][:-80]
    if len(json.dumps(message, ensure_ascii=False).encode("utf-8")) > 3800:
        message.pop("richContent", None)
        message.pop("mutableContent", None)
        message["data"]["image_url"] = ""
    return message


def _fail_or_retry(delivery, code, *, retryable=False):
    now = timezone.now()
    delivery.last_error = str(code or "ExpoError")[:100]
    delivery.receipt_due_at = None
    if retryable and delivery.attempts < MAX_ATTEMPTS and delivery.expires_at > now:
        delivery.status = PushDelivery.QUEUED
        delay = RETRY_SECONDS[min(max(delivery.attempts - 1, 0), len(RETRY_SECONDS) - 1)]
        delivery.next_attempt_at = now + timedelta(seconds=delay)
    else:
        delivery.status = PushDelivery.FAILED
        delivery.next_attempt_at = None
    delivery.save(update_fields=["status", "last_error", "receipt_due_at", "next_attempt_at", "updated_at"])
    if code == "DeviceNotRegistered":
        # A fresh registration after this attempt supersedes an old error.
        PushDevice.objects.filter(
            pk=delivery.device_id, user_id=delivery.notification.user_id,
            expo_push_token=delivery.expo_push_token,
            last_registered_at__lte=delivery.last_attempt_at,
        ).update(is_active=False)


def _send_locked_batch(batch):
    unread = dict(Notification.objects.filter(
        user_id__in={d.notification.user_id for d in batch}, is_read=False,
    ).values("user_id").annotate(total=Count("id")).values_list("user_id", "total"))
    payload = [_payload(delivery, unread.get(delivery.notification.user_id, 0)) for delivery in batch]
    try:
        response = requests.post(EXPO_SEND_URL, json=payload, headers=_headers(), timeout=12)
        response.raise_for_status()
    except requests.RequestException as error:
        response = getattr(error, "response", None)
        http_status = getattr(response, "status_code", None)
        retryable = http_status is None or http_status == 429 or http_status >= 500
        code = f"HTTP{http_status}" if http_status is not None else "NetworkError"
        for delivery in batch:
            _fail_or_retry(delivery, code, retryable=retryable)
        return
    try:
        result = response.json()
        tickets = result.get("data", []) if isinstance(result, dict) else []
        if not isinstance(tickets, list):
            tickets = []
    except ValueError:
        tickets = []
    now = timezone.now()
    for index, delivery in enumerate(batch):
        ticket = tickets[index] if index < len(tickets) else None
        if not isinstance(ticket, dict) or ticket.get("status") not in {"ok", "error"}:
            # Unknown acceptance must not be advertised as success or blindly replayed.
            delivery.status = PushDelivery.UNKNOWN
            delivery.last_error = "InvalidTicketResponse"
            delivery.next_attempt_at = None
            delivery.save(update_fields=["status", "last_error", "next_attempt_at", "updated_at"])
        elif ticket["status"] == "error":
            details = ticket.get("details") or {}
            code = details.get("error", "ExpoError") if isinstance(details, dict) else "ExpoError"
            _fail_or_retry(delivery, code, retryable=code in TRANSIENT_ERRORS)
        else:
            ticket_id = ticket.get("id")
            has_receipt_id = isinstance(ticket_id, str) and 0 < len(ticket_id) <= 255
            delivery.status = PushDelivery.TICKET_ACCEPTED if has_receipt_id else PushDelivery.UNKNOWN
            delivery.ticket_id = ticket_id if has_receipt_id else ""
            delivery.ticket_accepted_at = now
            delivery.receipt_due_at = now + timedelta(minutes=1) if has_receipt_id else None
            delivery.next_attempt_at = None
            delivery.last_error = "" if has_receipt_id else "MissingReceiptId"
            delivery.save(update_fields=["status", "ticket_id", "ticket_accepted_at", "receipt_due_at", "next_attempt_at", "last_error", "updated_at"])


def _send_batch(batch):
    # Serialize the handoff with logout/token transfer. Already queued provider
    # messages cannot be recalled, but a revoked destination is never newly sent.
    with transaction.atomic():
        list(User.objects.select_for_update().filter(
            pk__in={item.notification.user_id for item in batch},
        ).order_by("pk"))
        devices = {item.pk: item for item in PushDevice.objects.select_for_update().filter(
            pk__in={item.device_id for item in batch},
        ).order_by("pk")}
        notifications = {item.pk: item for item in Notification.objects.filter(
            pk__in={item.notification_id for item in batch},
        ).select_related("user__profile", "listing__seller")}
        eligible = []
        for candidate in batch:
            delivery = PushDelivery.objects.select_for_update().filter(pk=candidate.pk).first()
            if delivery is None or delivery.status != PushDelivery.SENDING:
                continue
            if delivery.device_id not in devices or delivery.notification_id not in notifications:
                continue
            delivery.device = devices[delivery.device_id]
            delivery.notification = notifications[delivery.notification_id]
            reason = _cancellation_reason(delivery, timezone.now())
            if reason:
                delivery.status = PushDelivery.CANCELLED
                delivery.last_error = reason
                delivery.next_attempt_at = None
                delivery.save(update_fields=["status", "last_error", "next_attempt_at", "updated_at"])
            else:
                eligible.append(delivery)
        if eligible:
            _send_locked_batch(eligible)


def process_push_deliveries(delivery_ids=None, limit=500):
    """Claim at most 100 destinations at a time; concurrent workers cannot share rows."""
    sent = scanned = 0
    while scanned < limit:
        batch, batch_size = _claim_batch(delivery_ids, min(100, limit - scanned))
        if not batch_size:
            break
        scanned += batch_size
        if batch:
            _send_batch(batch)
        sent += len(batch)
    return sent


def delivery_summary(deliveries):
    ids = [item.pk for item in deliveries]
    rows = PushDelivery.objects.filter(pk__in=ids)
    return {
        "targeted": rows.count(),
        "accepted": rows.filter(ticket_accepted_at__isnull=False).count(),
        "rejected": rows.filter(status=PushDelivery.FAILED).count(),
        "queued": rows.filter(status__in=[PushDelivery.QUEUED, PushDelivery.SENDING]).count(),
    }


def check_push_receipts(limit=1000):
    now = timezone.now()
    rows = list(PushDelivery.objects.filter(
        status=PushDelivery.TICKET_ACCEPTED, receipt_due_at__lte=now,
    ).select_related("notification").order_by("receipt_due_at", "pk")[:min(limit, 1000)])
    if not rows:
        return 0
    try:
        response = requests.post(EXPO_RECEIPT_URL, json={"ids": [d.ticket_id for d in rows]}, headers=_headers(), timeout=12)
        response.raise_for_status()
        result = response.json()
        receipts = result.get("data", {}) if isinstance(result, dict) else {}
        if not isinstance(receipts, dict):
            receipts = {}
    except (requests.RequestException, ValueError):
        receipts = {}
    checked = 0
    for candidate in rows:
        # Receipt polling may run concurrently with another poller. Recheck under
        # a row lock so an old receipt cannot revert a new retry's state.
        with transaction.atomic():
            delivery = PushDelivery.objects.select_for_update().get(pk=candidate.pk)
            if delivery.status != PushDelivery.TICKET_ACCEPTED or delivery.ticket_id != candidate.ticket_id:
                continue
            receipt = receipts.get(delivery.ticket_id)
            delivery.receipt_checked_at = now
            if isinstance(receipt, dict) and receipt.get("status") == "ok":
                delivery.status = PushDelivery.PROVIDER_ACCEPTED
                delivery.last_error = ""
                delivery.receipt_due_at = None
                checked += 1
            elif isinstance(receipt, dict) and receipt.get("status") == "error":
                details = receipt.get("details") or {}
                code = details.get("error", "ExpoError") if isinstance(details, dict) else "ExpoError"
                _fail_or_retry(delivery, code, retryable=code in TRANSIENT_ERRORS)
                checked += 1
            elif delivery.ticket_accepted_at <= now - timedelta(hours=23):
                delivery.status = PushDelivery.UNKNOWN
                delivery.last_error = "ReceiptUnavailable"
                delivery.receipt_due_at = None
            else:
                delivery.receipt_due_at = now + timedelta(minutes=5)
            delivery.save(update_fields=["status", "last_error", "receipt_due_at", "receipt_checked_at", "updated_at"])
    return checked


def recover_interrupted_deliveries():
    """Recover requests left in-flight by a restart, with stable collapse/tag IDs."""
    now = timezone.now()
    with transaction.atomic():
        rows = PushDelivery.objects.select_for_update(skip_locked=True).filter(
            status=PushDelivery.SENDING, last_attempt_at__lt=now - timedelta(minutes=5),
        )[:500]
        for row in rows:
            _fail_or_retry(row, "InterruptedSend", retryable=True)


def maintain_push_deliveries(limit=500):
    recover_missing_publications()
    recover_interrupted_deliveries()
    receipts = check_push_receipts()
    attempted = process_push_deliveries(limit=limit)
    return {"attempted": attempted, "receipts_checked": receipts}


def recover_missing_publications(limit=25):
    """Recover a committed activation if its on_commit callback was interrupted."""
    from apps.listings.models import Listing
    from .publication import announce_new_listing

    listing_ids = list(Listing.objects.filter(
        status=Listing.STATUS_ACTIVE, publication_receipt__isnull=True,
        seller__is_active=True, seller__is_banned=False, seller__is_frozen=False,
    ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .order_by("created_at", "pk").values_list("pk", flat=True)[:limit])
    for listing_id in listing_ids:
        announce_new_listing(listing_id, deliver_immediately=False)
    return len(listing_ids)
