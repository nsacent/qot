from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.categories.models import Category
from apps.listings.models import Listing
from apps.listings.views import ListingEngagementThrottle
from apps.locations.models import City, Region

from .engagement import notify_listing_engagement
from .models import Notification, PushDevice


class ListingEngagementTests(APITestCase):
    def setUp(self):
        cache.clear()
        broadcast_patcher = patch("apps.notifications.services.broadcast_notification")
        self.broadcast = broadcast_patcher.start()
        self.addCleanup(broadcast_patcher.stop)
        self.owner = User.objects.create_user(
            phone="+256700006001", full_name="Ad Owner", password="test-password",
        )
        self.visitor = User.objects.create_user(
            phone="+256700006002", full_name="Ad Visitor", password="test-password",
        )
        self.other_visitor = User.objects.create_user(
            phone="+256700006003", full_name="Second Visitor", password="test-password",
        )
        region = Region.objects.create(name="Central", slug="engagement-central")
        city = City.objects.create(name="Kampala", slug="engagement-kampala", region=region)
        category = Category.objects.create(name="Electronics", slug="engagement-electronics")
        self.listing = Listing.objects.create(
            seller=self.owner,
            category=category,
            city=city,
            title="A complete test advert",
            slug="complete-test-advert",
            description="A complete test description of the item being advertised.",
            price=150000,
            status=Listing.STATUS_ACTIVE,
        )
        self.detail_url = f"/api/v1/listings/{self.listing.pk}/"
        self.share_url = f"{self.detail_url}share/"
        self.engagement_url = f"{self.detail_url}engagement/"

    def activity_notifications(self):
        return Notification.objects.filter(
            notification_type=Notification.TYPE_LISTING_ENGAGEMENT,
        )

    def test_views_are_aggregated_across_visitors_for_each_hour(self):
        first_hour = datetime(2027, 1, 5, 12, 10, tzinfo=datetime_timezone.utc)
        with patch("apps.notifications.engagement.timezone.now", return_value=first_hour):
            notify_listing_engagement(self.listing, "view", actor=self.visitor)
            notify_listing_engagement(self.listing, "view", actor=self.other_visitor)
            notify_listing_engagement(self.listing, "view", actor=AnonymousUser())

        self.assertEqual(self.activity_notifications().count(), 1)
        notification = self.activity_notifications().get()
        self.assertEqual(notification.user_id, self.owner.pk)
        self.assertNotIn(self.visitor.full_name, notification.message)
        self.assertNotIn(self.other_visitor.full_name, notification.message)

        with patch(
            "apps.notifications.engagement.timezone.now",
            return_value=first_hour + timedelta(hours=1),
        ):
            notify_listing_engagement(self.listing, "view", actor=self.visitor)
        self.assertEqual(self.activity_notifications().count(), 2)

    def test_shares_and_contacts_are_deduplicated_per_actor_kind_and_day(self):
        first_day = datetime(2027, 1, 5, 12, 10, tzinfo=datetime_timezone.utc)
        with patch("apps.notifications.engagement.timezone.now", return_value=first_day):
            for kind in ("share", "call", "whatsapp", "phone"):
                notify_listing_engagement(self.listing, kind, actor=self.visitor)
                notify_listing_engagement(self.listing, kind, actor=self.visitor)
            notify_listing_engagement(self.listing, "call", actor=self.other_visitor)
        self.assertEqual(self.activity_notifications().count(), 5)

        with patch(
            "apps.notifications.engagement.timezone.now",
            return_value=first_day + timedelta(days=1),
        ):
            notify_listing_engagement(self.listing, "call", actor=self.visitor)
        self.assertEqual(self.activity_notifications().count(), 6)

    def test_anonymous_contacts_share_one_bucket_without_visitor_identifiers(self):
        self.client.post(self.engagement_url, {"kind": "call"}, REMOTE_ADDR="192.0.2.10")
        self.client.post(self.engagement_url, {"kind": "call"}, REMOTE_ADDR="192.0.2.11")
        self.assertEqual(self.activity_notifications().count(), 1)
        notification = self.activity_notifications().get()
        self.assertIn(":anonymous:", notification.dedupe_key)
        self.assertNotIn("192.0.2", notification.dedupe_key)
        self.assertIn("tapped Call", notification.message)

    def test_owner_activity_never_alerts_the_owner(self):
        for kind in ("view", "share", "call", "whatsapp", "phone"):
            notify_listing_engagement(self.listing, kind, actor=self.owner)
        self.assertFalse(self.activity_notifications().exists())

    def test_nonpublic_ads_and_disabled_owners_are_suppressed(self):
        for listing_status in (Listing.STATUS_PENDING, Listing.STATUS_SOLD, Listing.STATUS_EXPIRED):
            self.listing.status = listing_status
            notify_listing_engagement(self.listing, "view", actor=self.visitor)
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.expires_at = timezone.now() - timedelta(seconds=1)
        notify_listing_engagement(self.listing, "view", actor=self.visitor)
        self.listing.expires_at = None
        for field, value in (("is_active", False), ("is_banned", True), ("is_frozen", True)):
            original = getattr(self.owner, field)
            setattr(self.owner, field, value)
            notify_listing_engagement(self.listing, "view", actor=self.visitor)
            setattr(self.owner, field, original)
        self.assertFalse(self.activity_notifications().exists())

    def test_disabled_visitors_do_not_generate_alerts(self):
        for field, value in (("is_active", False), ("is_banned", True), ("is_frozen", True)):
            original = getattr(self.visitor, field)
            setattr(self.visitor, field, value)
            notify_listing_engagement(self.listing, "call", actor=self.visitor)
            setattr(self.visitor, field, original)
        self.assertFalse(self.activity_notifications().exists())

    def test_owner_can_opt_out_of_ad_activity(self):
        self.owner.profile.notification_preferences = {"ad_activity": False}
        self.owner.profile.save(update_fields=["notification_preferences"])
        notify_listing_engagement(self.listing, "call", actor=self.visitor)
        self.assertFalse(self.activity_notifications().exists())

    @patch("apps.notifications.services.deliver_notification_email")
    @patch("apps.notifications.services.requests.post")
    def test_alert_reaches_all_active_owner_devices_without_email(self, post, email):
        for suffix, platform, is_active, user in (
            ("owner-ios", "ios", True, self.owner),
            ("owner-android", "android", True, self.owner),
            ("owner-inactive", "ios", False, self.owner),
            ("visitor-ios", "ios", True, self.visitor),
        ):
            PushDevice.objects.create(
                user=user, platform=platform, is_active=is_active,
                expo_push_token=f"ExponentPushToken[{suffix}]",
            )
        response = MagicMock()
        response.json.return_value = {"data": [{"status": "ok"}, {"status": "ok"}]}
        post.return_value = response
        with self.captureOnCommitCallbacks(execute=True):
            notify_listing_engagement(self.listing, "call", actor=self.visitor)
            notify_listing_engagement(self.listing, "call", actor=self.visitor)

        post.assert_called_once()
        messages = post.call_args.kwargs["json"]
        self.assertEqual(
            {message["to"] for message in messages},
            {"ExponentPushToken[owner-ios]", "ExponentPushToken[owner-android]"},
        )
        self.assertTrue(all(
            message["data"]["url"] == f"qot://ads/{self.listing.pk}"
            for message in messages
        ))
        email.assert_not_called()

    def test_detail_view_notifies_but_own_view_does_not(self):
        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get(self.detail_url).status_code, 200)
        self.assertFalse(self.activity_notifications().exists())
        self.client.force_authenticate(self.visitor)
        self.assertEqual(self.client.get(self.detail_url).status_code, 200)
        self.assertEqual(self.client.get(self.detail_url).status_code, 200)
        self.assertEqual(self.activity_notifications().count(), 1)

    def test_untracked_detail_fetch_does_not_increment_views_or_alert(self):
        response = self.client.get(self.detail_url, {"track_view": "0"})
        self.assertEqual(response.status_code, 200)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.views_count, 0)
        self.assertFalse(self.activity_notifications().exists())

    def test_explicit_view_endpoint_counts_views_and_suppresses_own_alerts(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(self.engagement_url, {"kind": "view"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["views_count"], 1)
        self.assertFalse(self.activity_notifications().exists())

        self.client.force_authenticate(self.visitor)
        response = self.client.post(self.engagement_url, {"kind": "view"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["views_count"], 2)
        self.assertEqual(self.activity_notifications().count(), 1)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.views_count, 2)

    def test_share_updates_counter_and_sends_one_owner_alert(self):
        self.client.force_authenticate(self.visitor)
        first = self.client.post(self.share_url)
        second = self.client.post(self.share_url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.data["shares_count"], 1)
        self.assertEqual(second.data["shares_count"], 2)
        self.assertEqual(self.activity_notifications().count(), 1)

    def test_contact_endpoint_validates_intent_and_describes_taps(self):
        self.assertEqual(
            self.client.post(self.engagement_url, ["call"], format="json").status_code,
            400,
        )
        for invalid_kind in (None, "message", ["call"]):
            response = self.client.post(self.engagement_url, {"kind": invalid_kind}, format="json")
            self.assertEqual(response.status_code, 400)
        self.assertFalse(self.activity_notifications().exists())
        for kind, phrase in (
            ("call", "tapped Call"),
            ("whatsapp", "tapped WhatsApp"),
            ("phone", "tapped to show the phone number"),
        ):
            response = self.client.post(self.engagement_url, {"kind": kind})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(self.activity_notifications().filter(message__contains=phrase).exists())

    def test_tracking_endpoints_reject_nonpublic_ads_and_owners(self):
        for listing_status in (Listing.STATUS_PENDING, Listing.STATUS_REJECTED, Listing.STATUS_DELETED):
            self.listing.status = listing_status
            self.listing.save(update_fields=["status"])
            self.assertEqual(self.client.post(self.share_url).status_code, 404)
            self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 404)
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.expires_at = timezone.now() - timedelta(seconds=1)
        self.listing.save(update_fields=["status", "expires_at"])
        self.assertEqual(self.client.post(self.share_url).status_code, 404)
        self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 404)
        self.listing.expires_at = None
        self.listing.save(update_fields=["expires_at"])
        for field, value in (("is_active", False), ("is_banned", True), ("is_frozen", True)):
            original = getattr(self.owner, field)
            setattr(self.owner, field, value)
            self.owner.save(update_fields=[field])
            self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 404)
            setattr(self.owner, field, original)
            self.owner.save(update_fields=[field])
        self.assertFalse(self.activity_notifications().exists())

    @patch.object(ListingEngagementThrottle, "rate", "2/min")
    def test_tracking_is_throttled(self):
        self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 200)
        self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 200)
        self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 429)

    @patch("apps.notifications.engagement.create_notification", side_effect=RuntimeError("Unavailable"))
    def test_notification_failure_does_not_break_detail_or_tracking(self, create):
        self.assertEqual(self.client.get(self.detail_url).status_code, 200)
        self.assertEqual(self.client.post(self.share_url).status_code, 200)
        self.assertEqual(self.client.post(self.engagement_url, {"kind": "call"}).status_code, 200)
        self.assertEqual(create.call_count, 3)

    @patch("apps.notifications.services.requests.post", side_effect=requests.RequestException("Unavailable"))
    def test_provider_failure_does_not_break_contact_tracking(self, post):
        PushDevice.objects.create(
            user=self.owner, platform="ios", expo_push_token="ExponentPushToken[owner-failure]",
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.engagement_url, {"kind": "call"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.activity_notifications().count(), 1)
        post.assert_called_once()
