"""Owner alerts for lightweight ad activity, without repeated visitor alerts."""

import logging

from django.utils import timezone

from .models import Notification
from .services import create_notification


logger = logging.getLogger(__name__)

TRACKED_ENGAGEMENT_KINDS = frozenset({"view", "call", "whatsapp", "phone"})
ENGAGEMENT_COPY = {
    "view": ("Your ad is getting views", "Someone viewed your ad '{title}'."),
    "share": ("Your ad was shared", "Someone shared your ad '{title}'."),
    "call": ("Someone wants to call you", "Someone tapped Call on your ad '{title}'."),
    "whatsapp": (
        "Someone wants to contact you",
        "Someone tapped WhatsApp on your ad '{title}'.",
    ),
    "phone": (
        "Someone checked your contact details",
        "Someone tapped to show the phone number on your ad '{title}'.",
    ),
}


def is_public_listing(listing, *, now=None):
    now = now or timezone.now()
    seller = listing.seller
    return (
        listing.status == listing.STATUS_ACTIVE
        and (listing.expires_at is None or listing.expires_at > now)
        and seller.is_active
        and not seller.is_banned
        and not seller.is_frozen
    )


def notify_listing_engagement(listing, kind, *, actor=None):
    """Notify the owner at most once per activity bucket, never email them.

    Views are intentionally aggregated across all visitors for an hour. Other
    activities are limited to one alert per account and day; anonymous visitors
    share one daily bucket, without storing their IP address or device data.
    Call and messaging buttons record an intent, not a completed conversation.
    """
    try:
        now = timezone.now()
        if kind not in ENGAGEMENT_COPY or not is_public_listing(listing, now=now):
            return None

        actor_id = None
        if actor is not None and actor.is_authenticated:
            if (
                actor.pk == listing.seller_id
                or not actor.is_active
                or actor.is_banned
                or actor.is_frozen
            ):
                return None
            actor_id = actor.pk

        if kind == "view":
            dedupe_key = f"ad-activity:{listing.pk}:view:{now:%Y%m%d%H}"
        else:
            audience = f"user-{actor_id}" if actor_id is not None else "anonymous"
            dedupe_key = f"ad-activity:{listing.pk}:{kind}:{audience}:{now:%Y%m%d}"

        title, message = ENGAGEMENT_COPY[kind]
        return create_notification(
            user=listing.seller,
            notification_type=Notification.TYPE_LISTING_ENGAGEMENT,
            title=title,
            message=message.format(title=listing.title),
            listing=listing,
            preference_key="ad_activity",
            deliver_email=False,
            dedupe_key=dedupe_key,
        )
    except Exception:
        # Activity must never prevent a visitor from opening or contacting an
        # ad. Avoid writing the visitor's personal or request data to logs.
        logger.warning(
            "Unable to create %s activity notification for listing %s",
            kind,
            listing.pk,
        )
        return None
