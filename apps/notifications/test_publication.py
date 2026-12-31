from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from django.apps import apps
from django.contrib.admin.sites import AdminSite
from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.categories.models import Category
from apps.listings.admin import ListingAdmin
from apps.listings.models import Listing, ListingImage
from apps.locations.models import City, Region
from apps.searches.models import SavedSearch

from .models import ListingPublication, Notification, PushDevice
from .publication import announce_new_listing
from .services import create_saved_search_match_notification


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ListingPublicationTests(APITestCase):
    def setUp(self):
        self.admin = self.user("admin", role="admin", is_staff=True)
        self.seller = self.user("seller")
        self.buyer = self.user("buyer")
        self.browser_user = self.user("browser")
        self.opted_out = self.user("optout")
        self.opted_out.profile.notification_preferences["new_ads"] = False
        self.opted_out.profile.save(update_fields=["notification_preferences"])
        self.user("banned", is_banned=True)
        self.user("inactive", is_active=False)
        self.user("frozen", is_frozen=True)
        region = Region.objects.create(name="Central", slug="publication-central")
        self.city = City.objects.create(region=region, name="Kampala", slug="publication-kampala")
        self.category = Category.objects.create(name="Home", slug="publication-home")
        self.listing = self.ad("New dining table for sale")
        ListingImage.objects.create(listing=self.listing, image="listings/detail.jpg", card_image="listings/cover.jpg")
        self.client.force_authenticate(self.admin)
        self.device(self.seller, "seller-ios", "ios")
        self.device(self.seller, "seller-android", "android")
        self.device(self.buyer, "buyer-ios", "ios")
        self.device(self.buyer, "buyer-android", "android")
        self.device(self.buyer, "inactive-device", "ios", is_active=False)
        self.device(self.opted_out, "optout-device", "ios")
        for target in ("apps.notifications.services.broadcast_notification", "apps.notifications.publication.broadcast_notification"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        post_patcher = patch("apps.notifications.services.requests.post", side_effect=self.accept_push)
        self.post = post_patcher.start()
        self.addCleanup(post_patcher.stop)

    def user(self, name, **kwargs):
        return User.objects.create_user(email=f"{name}@example.invalid", full_name=name, password="test", **kwargs)

    def device(self, user, name, platform, **kwargs):
        return PushDevice.objects.create(user=user, expo_push_token=f"ExponentPushToken[{name}]", platform=platform, **kwargs)

    def ad(self, title, **kwargs):
        return Listing.objects.create(seller=self.seller, city=self.city, category=self.category,
                                      title=title, slug=title.lower().replace(" ", "-"),
                                      description="A complete description of this useful item for sale.", price=150000, **kwargs)

    def accept_push(self, *args, **kwargs):
        response = MagicMock()
        response.json.return_value = {"data": [{"status": "ok", "id": f"ticket-{i}"} for i in range(len(kwargs["json"]))]}
        return response

    def approve(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"/api/v1/admin-panel/listings/{self.listing.pk}/approve/")

    def test_first_publication_inboxes_all_eligible_accounts_and_pushes_every_device(self):
        response = self.approve()
        self.assertEqual(response.status_code, 200)
        alerts = Notification.objects.filter(notification_type=Notification.TYPE_LISTING_PUBLISHED)
        self.assertSetEqual(set(alerts.values_list("user_id", flat=True)), {self.admin.pk, self.buyer.pk, self.browser_user.pk})
        owner_alerts = Notification.objects.filter(user=self.seller, notification_type=Notification.TYPE_LISTING_APPROVED)
        self.assertEqual(owner_alerts.count(), 1)
        messages = [message for call in self.post.call_args_list for message in call.kwargs["json"]]
        self.assertSetEqual({m["to"] for m in messages}, {
            "ExponentPushToken[seller-ios]", "ExponentPushToken[seller-android]",
            "ExponentPushToken[buyer-ios]", "ExponentPushToken[buyer-android]",
        })
        self.assertEqual(len(messages), 4)
        self.assertTrue(all(m["data"]["url"] == f"qot://ads/{self.listing.pk}" for m in messages))
        self.assertTrue(all(m["richContent"]["image"].endswith("/listings/cover.jpg") for m in messages))
        self.listing.refresh_from_db()
        self.assertTrue(ListingPublication.objects.filter(listing=self.listing).exists())

    def test_repeat_approval_edit_and_reactivation_do_not_reannounce(self):
        self.approve()
        initial_count = Notification.objects.count()
        initial_pushes = self.post.call_count
        self.approve()
        self.assertEqual(Notification.objects.count(), initial_count)
        self.assertEqual(self.post.call_count, initial_pushes)
        self.listing.refresh_from_db()
        self.listing.status = Listing.STATUS_PENDING
        self.listing.review_submission_type = Listing.REVIEW_EDIT
        self.listing.save()
        self.approve()
        self.listing.refresh_from_db()
        self.listing.status = Listing.STATUS_EXPIRED
        self.listing.save()
        with self.captureOnCommitCallbacks(execute=True):
            self.listing.status = Listing.STATUS_ACTIVE
            self.listing.save()
        self.assertEqual(Notification.objects.filter(notification_type=Notification.TYPE_LISTING_PUBLISHED).count(), 3)

    def test_rollback_never_sends_publication(self):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.listing.status = Listing.STATUS_ACTIVE
                self.listing.save()
                transaction.set_rollback(True)
        self.post.assert_not_called()
        self.assertFalse(Notification.objects.exists())
        self.assertFalse(ListingPublication.objects.exists())

    def test_saving_same_listing_instance_cannot_erase_publication_receipt(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.listing.status = Listing.STATUS_ACTIVE
            self.listing.save()
        receipt = ListingPublication.objects.get(listing=self.listing)
        initial_count = Notification.objects.count()
        initial_pushes = self.post.call_count

        # Deliberately do not refresh the instance after the publication callback.
        with self.captureOnCommitCallbacks(execute=True):
            self.listing.title = "Updated dining table for sale"
            self.listing.save()

        self.assertEqual(ListingPublication.objects.get(listing=self.listing).pk, receipt.pk)
        self.assertEqual(Notification.objects.count(), initial_count)
        self.assertEqual(self.post.call_count, initial_pushes)
        self.assertEqual(announce_new_listing(self.listing.pk), [])

    def test_django_admin_bulk_approval_uses_same_first_publication_hook(self):
        with self.captureOnCommitCallbacks(execute=True):
            ListingAdmin(Listing, AdminSite()).approve_listings(None, Listing.objects.filter(pk=self.listing.pk))
        self.assertEqual(Notification.objects.filter(notification_type=Notification.TYPE_LISTING_PUBLISHED).count(), 3)

    def test_pending_and_expired_ads_do_not_broadcast(self):
        self.assertEqual(announce_new_listing(self.listing.pk), [])
        Listing.objects.filter(pk=self.listing.pk).update(status="active", expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(announce_new_listing(self.listing.pk), [])
        self.post.assert_not_called()

    def test_provider_failure_leaves_ad_published_and_does_not_duplicate_inbox(self):
        self.post.side_effect = requests.ConnectionError("test provider failure")
        self.assertEqual(self.approve().status_code, 200)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertTrue(ListingPublication.objects.filter(listing=self.listing).exists())
        self.assertEqual(announce_new_listing(self.listing.pk), [])
        self.assertEqual(Notification.objects.filter(notification_type=Notification.TYPE_LISTING_PUBLISHED).count(), 3)

    def test_more_than_100_devices_are_batched_without_omissions(self):
        for index in range(101):
            self.device(self.buyer, f"extra-{index}", "android")
        self.approve()
        batches = [call.kwargs["json"] for call in self.post.call_args_list]
        self.assertTrue(all(len(batch) <= 100 for batch in batches))
        self.assertEqual(sum(len(batch) for batch in batches), 105)

    def test_saved_search_does_not_duplicate_new_ad_alert(self):
        self.approve()
        search = SavedSearch.objects.create(user=self.buyer, name="Tables", query="table")
        self.assertIsNone(create_saved_search_match_notification(self.buyer, self.listing, search))

    def test_legacy_migration_marks_old_ads_but_leaves_new_submissions_eligible(self):
        active = self.ad("Existing published dining table", status="active")
        edited = self.ad("Previously published edited item", review_submission_type="edit")
        rejected = self.ad("Formerly approved rejected item", status="rejected")
        Notification.objects.create(user=self.seller, listing=rejected, notification_type="listing_approved", title="Approved", message="Approved")
        module = import_module("apps.notifications.migrations.0007_notification_dedupe_key_and_more")
        module.mark_existing_publications(apps, SimpleNamespace(connection=connection))
        for listing in (active, edited, rejected):
            self.assertTrue(ListingPublication.objects.filter(listing=listing).exists())
        self.assertFalse(ListingPublication.objects.filter(listing=self.listing).exists())
