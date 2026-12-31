"""Announce an ad's first publication without replaying edits or renewals."""
import logging

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.listings.models import Listing

from .models import ListingPublication, Notification
from .delivery import queue_notifications_push
from .services import (
    _listing_cover_url,
    broadcast_notification,
    create_notification,
    deliver_notifications_push,
)

logger = logging.getLogger(__name__)


def deliver_publication_notifications(notification_ids, *, send_push=True):
    notifications = list(Notification.objects.filter(pk__in=notification_ids))
    for notification in notifications:
        try:
            broadcast_notification(notification)
        except Exception:
            logger.exception("Unable to broadcast new-ad notification %s", notification.pk)
    if not send_push:
        return
    result = deliver_notifications_push(notifications)
    logger.info(
        "New-ad push: accounts=%s targeted=%s accepted=%s rejected=%s",
        len(notifications), result["targeted"], result["accepted"], result["rejected"],
    )


def announce_new_listing(listing_id, *, deliver_immediately=True):
    """One inbox alert per eligible account, then push to all its active devices."""
    with transaction.atomic():
        listing = (
            Listing.objects.select_for_update(of=("self",))
            .select_related("seller", "seller__profile")
            .filter(pk=listing_id)
            .first()
        )
        if (
            listing is None
            or listing.status != Listing.STATUS_ACTIVE
            or (listing.expires_at and listing.expires_at <= timezone.now())
            or not listing.seller.is_active
            or listing.seller.is_banned
            or listing.seller.is_frozen
        ):
            return []

        # Locking the ad serializes simultaneous approvals. The separate receipt
        # survives later saves of a Listing instance fetched before publication.
        if ListingPublication.objects.filter(listing=listing).exists():
            return []

        users = (
            User.objects.filter(is_active=True, is_banned=False, is_frozen=False)
            .exclude(pk=listing.seller_id)
            .select_related("profile")
            .order_by("id")
        )
        cover_url = _listing_cover_url(listing)
        notifications = Notification.objects.bulk_create([
            Notification(
                user=user,
                notification_type=Notification.TYPE_LISTING_PUBLISHED,
                title="New ad on QOT",
                message=f"{listing.title} · {listing.currency} {listing.price:,.0f}. Tap to view.",
                listing=listing,
                image_url=cover_url,
                dedupe_key=f"listing-published:{listing.pk}:{user.pk}",
            )
            for user in users
            if (getattr(getattr(user, "profile", None), "notification_preferences", {}) or {})
            .get("new_ads", True) is not False
        ], batch_size=500)

        # The owner receives the existing approval alert instead of two pushes.
        create_notification(
            user=listing.seller,
            notification_type=Notification.TYPE_LISTING_APPROVED,
            title="Ad approved",
            message=f"Your ad '{listing.title}' has been approved and is now live.",
            listing=listing,
            image_url=cover_url,
            preference_key="listing_approvals",
            dedupe_key=f"listing-first-approval:{listing.pk}",
            send_push_immediately=deliver_immediately,
            deliver_email=deliver_immediately,
        )
        ListingPublication.objects.create(listing=listing)
        queue_notifications_push(notifications)
        notification_ids = [notification.pk for notification in notifications]
        transaction.on_commit(
            lambda: deliver_publication_notifications(notification_ids, send_push=deliver_immediately),
            robust=True,
        )
    return notifications
