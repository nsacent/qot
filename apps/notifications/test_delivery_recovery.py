from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.accounts.models import User
from apps.categories.models import Category
from apps.listings.models import Listing
from apps.locations.models import City, Region

from .delivery import _claim_batch, _send_batch, maintain_push_deliveries, queue_notifications_push
from .models import ListingPublication, Notification, PushDelivery, PushDevice


class PushDeliveryRecoveryTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            phone="+256700009201", full_name="Delivery Owner", password="test-password",
        )
        self.visitor = User.objects.create_user(
            phone="+256700009202", full_name="Delivery Visitor", password="test-password",
        )
        self.device = PushDevice.objects.create(
            user=self.owner, platform="ios", device_id="owner-iphone",
            expo_push_token="ExponentPushToken[recovery-owner]",
        )
        self.visitor_device = PushDevice.objects.create(
            user=self.visitor, platform="android", device_id="visitor-android",
            expo_push_token="ExponentPushToken[recovery-visitor]",
        )
        region = Region.objects.create(name="Central", slug="recovery-central")
        city = City.objects.create(region=region, name="Kampala", slug="recovery-kampala")
        category = Category.objects.create(name="Electronics", slug="recovery-electronics")
        self.listing = Listing.objects.create(
            seller=self.owner, category=category, city=city,
            title="A complete recovery test advert", slug="recovery-test-advert",
            description="A complete test description for the notification recovery scenario.",
            price=150000, status=Listing.STATUS_PENDING,
        )

    def claimed_message(self):
        notification = Notification.objects.create(
            user=self.owner, notification_type=Notification.TYPE_MESSAGE,
            title="New message", message="A private reply for the original owner.",
        )
        deliveries = queue_notifications_push([notification])
        batch, _ = _claim_batch([delivery.pk for delivery in deliveries], 100)
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0].status, PushDelivery.SENDING)
        return batch

    @patch("apps.notifications.delivery.requests.post")
    def test_claimed_message_is_not_sent_after_token_changes_account(self, post):
        batch = self.claimed_message()
        PushDevice.objects.filter(pk=self.device.pk).update(user=self.visitor)
        _send_batch(batch)
        post.assert_not_called()
        delivery = PushDelivery.objects.get(pk=batch[0].pk)
        self.assertEqual(delivery.status, PushDelivery.CANCELLED)
        self.assertEqual(delivery.last_error, "DeviceRegistrationChanged")

    @patch("apps.notifications.delivery.requests.post")
    def test_claimed_message_is_not_sent_after_unregistration(self, post):
        batch = self.claimed_message()
        PushDevice.objects.filter(pk=self.device.pk).update(is_active=False)
        _send_batch(batch)
        post.assert_not_called()
        delivery = PushDelivery.objects.get(pk=batch[0].pk)
        self.assertEqual(delivery.status, PushDelivery.CANCELLED)
        self.assertEqual(delivery.last_error, "DeviceRegistrationChanged")

    @patch("apps.notifications.delivery.requests.post")
    def test_claimed_message_observes_latest_notification_preference(self, post):
        batch = self.claimed_message()
        self.owner.profile.notification_preferences = {"messages": False}
        self.owner.profile.save(update_fields=["notification_preferences"])
        _send_batch(batch)
        post.assert_not_called()
        delivery = PushDelivery.objects.get(pk=batch[0].pk)
        self.assertEqual(delivery.status, PushDelivery.CANCELLED)
        self.assertEqual(delivery.last_error, "PreferenceDisabled")

    @patch("apps.notifications.delivery.requests.post")
    def test_claimed_message_observes_latest_account_restriction(self, post):
        batch = self.claimed_message()
        User.objects.filter(pk=self.owner.pk).update(is_banned=True)
        _send_batch(batch)
        post.assert_not_called()
        delivery = PushDelivery.objects.get(pk=batch[0].pk)
        self.assertEqual(delivery.status, PushDelivery.CANCELLED)
        self.assertEqual(delivery.last_error, "AccountUnavailable")

    @patch("apps.notifications.delivery.requests.post")
    def test_worker_recovers_dropped_publication_callback_once(self, post):
        self.listing.status = Listing.STATUS_ACTIVE
        with self.captureOnCommitCallbacks(execute=False) as dropped_callbacks:
            self.listing.save(update_fields=["status"])
        self.assertTrue(dropped_callbacks)
        self.assertFalse(ListingPublication.objects.filter(listing=self.listing).exists())
        self.assertFalse(Notification.objects.filter(listing=self.listing).exists())

        response = MagicMock()
        response.json.return_value = {
            "data": [{"status": "ok", "id": "receipt-owner"}, {"status": "ok", "id": "receipt-visitor"}],
        }
        post.return_value = response
        maintain_push_deliveries(limit=100)

        self.assertEqual(ListingPublication.objects.filter(listing=self.listing).count(), 1)
        self.assertEqual(Notification.objects.filter(
            listing=self.listing, user=self.visitor,
            notification_type=Notification.TYPE_LISTING_PUBLISHED,
        ).count(), 1)
        self.assertEqual(Notification.objects.filter(
            listing=self.listing, user=self.owner,
            notification_type=Notification.TYPE_LISTING_APPROVED,
        ).count(), 1)
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.TICKET_ACCEPTED).count(), 2)
        post.assert_called_once()
        self.assertEqual(
            {message["to"] for message in post.call_args.kwargs["json"]},
            {self.device.expo_push_token, self.visitor_device.expo_push_token},
        )

        maintain_push_deliveries(limit=100)
        post.assert_called_once()
        self.assertEqual(Notification.objects.filter(listing=self.listing).count(), 2)
        self.assertEqual(PushDelivery.objects.count(), 2)

    @patch("apps.notifications.delivery.requests.post")
    def test_worker_does_not_reannounce_historical_publication(self, post):
        ListingPublication.objects.create(listing=self.listing)
        Listing.objects.filter(pk=self.listing.pk).update(status=Listing.STATUS_ACTIVE)
        maintain_push_deliveries(limit=100)
        post.assert_not_called()
        self.assertFalse(Notification.objects.filter(listing=self.listing).exists())
        self.assertFalse(PushDelivery.objects.exists())
