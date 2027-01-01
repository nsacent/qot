from datetime import timedelta
from io import BytesIO
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.categories.models import Category, CategoryFilter
from apps.listings.models import Listing, ListingAttribute, ListingImage
from apps.locations.models import City, Region
from apps.adminpanel.backups import create_backup, list_backups, restore_backup
from apps.adminpanel.models import AdminActivityLog, AdminPushBroadcast
from apps.notifications.models import Notification, PushDevice
from PIL import Image


class AdminPushBroadcastTests(APITestCase):
    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.media_settings = override_settings(MEDIA_ROOT=self.media_directory.name)
        self.media_settings.enable()
        self.admin = User.objects.create_user(
            phone="+256700009001",
            email="push-admin@example.com",
            full_name="Push Admin",
            password="test-password",
            role=User.ROLE_ADMIN,
            is_staff=True,
        )
        self.user = User.objects.create_user(
            phone="+256700009002",
            email="push-user@example.com",
            full_name="Push User",
            password="test-password",
        )
        PushDevice.objects.create(
            user=self.user,
            expo_push_token="ExponentPushToken[admin-broadcast-test]",
            platform=PushDevice.PLATFORM_ANDROID,
        )

    def tearDown(self):
        self.media_settings.disable()
        self.media_directory.cleanup()
        super().tearDown()

    @staticmethod
    def make_image(name="push-image.jpg"):
        image_bytes = BytesIO()
        Image.new("RGB", (1200, 600), color=(244, 105, 22)).save(
            image_bytes,
            format="JPEG",
        )
        return SimpleUploadedFile(
            name,
            image_bytes.getvalue(),
            content_type="image/jpeg",
        )

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_admin_can_send_push_broadcast(self, deliver_push, broadcast):
        deliver_push.return_value = {
            "targeted": 1,
            "accepted": 1,
            "rejected": 0,
        }
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "Welcome to QOT",
                "message": "A new marketplace update is ready.",
                "audience": "android",
                "delivery_type": "announcement",
                "action_url": "qot://notifications",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["matched_users"], 1)
        self.assertEqual(response.data["accepted_devices"], 1)
        notification = Notification.objects.get(user=self.user)
        self.assertEqual(notification.notification_type, Notification.TYPE_ANNOUNCEMENT)
        self.assertEqual(notification.action_url, "qot://notifications")
        deliver_push.assert_called_once()
        broadcast.assert_called_once_with(notification)
        self.assertTrue(AdminPushBroadcast.objects.filter(created_by=self.admin).exists())

    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_marketing_broadcast_respects_opt_in(self, deliver_push):
        deliver_push.return_value = {
            "targeted": 0,
            "accepted": 0,
            "rejected": 0,
        }
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "Promotion",
                "message": "A marketing update.",
                "audience": "all",
                "delivery_type": "marketing",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["matched_users"], 0)
        self.assertFalse(Notification.objects.filter(user=self.user).exists())

    def test_regular_user_cannot_send_broadcast(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "Not allowed",
                "message": "This must not be delivered.",
                "audience": "all",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_selected_audience_requires_users(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "Selected users",
                "message": "Only selected users should receive this.",
                "audience": "selected",
                "user_ids": [],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_broadcast_image_is_saved_and_attached_to_notification(
        self,
        deliver_push,
        broadcast,
    ):
        deliver_push.return_value = {
            "targeted": 1,
            "accepted": 1,
            "rejected": 0,
        }
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "Picture update",
                "message": "See what is new on QOT.",
                "audience": "selected",
                "delivery_type": "announcement",
                "image": self.make_image(),
                "user_ids[0]": str(self.user.id),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("/media/admin/push-notifications/", response.data["image_url"])
        self.assertTrue(response.data["image_url"].endswith(".jpg"))
        notification = Notification.objects.get(user=self.user)
        self.assertEqual(notification.image_url, response.data["image_url"])
        broadcast.assert_called_once_with(notification)

    def make_ad_listing(self):
        seller = User.objects.create_user(
            phone="+256700009003",
            full_name="Ad Seller",
            password="test-password",
        )
        region = Region.objects.create(name="Push Central", slug="push-central")
        city = City.objects.create(region=region, name="Push Kampala", slug="push-kampala")
        category = Category.objects.create(name="Push Furniture", slug="push-furniture")
        return Listing.objects.create(
            seller=seller,
            category=category,
            city=city,
            title="A newly published furniture ad",
            slug="newly-published-furniture-ad",
            description="A public ad used to verify manual marketplace notifications.",
            price="100000.00",
            status=Listing.STATUS_ACTIVE,
            expires_at=timezone.now() + timedelta(days=30),
        )

    def make_ad_recipient(self, index, preferences=None, **flags):
        user = User.objects.create_user(
            phone=f"+256710{index:06d}",
            full_name=f"Ad recipient {index}",
            password="test-password",
            **flags,
        )
        if preferences is not None:
            user.profile.notification_preferences = preferences
            user.profile.save(update_fields=["notification_preferences"])
        return user

    def post_ad_broadcast(self, listing, **overrides):
        self.client.force_authenticate(self.admin)
        return self.client.post(
            "/api/v1/admin-panel/push-notifications/",
            {
                "title": "New on QOT",
                "message": "See this newly published ad.",
                "audience": "selected",
                "user_ids": [self.user.pk],
                "delivery_type": "announcement",
                "action_url": f"qot://ads/{listing.pk}",
                **overrides,
            },
            format="json",
        )

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_ad_alert_respects_preferences_and_account_eligibility(self, deliver_push, broadcast):
        deliver_push.return_value = {"targeted": 1, "accepted": 1, "rejected": 0}
        listing = self.make_ad_listing()
        opted_out = self.make_ad_recipient(1, {"new_ads": False})
        legacy = self.make_ad_recipient(2, {})
        frozen = self.make_ad_recipient(3, is_frozen=True)
        banned = self.make_ad_recipient(4, is_banned=True)
        inactive = self.make_ad_recipient(5, is_active=False)
        selected = [self.user, opted_out, legacy, frozen, banned, inactive]

        response = self.post_ad_broadcast(listing, user_ids=[user.pk for user in selected])

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["matched_users"], 2)
        self.assertSetEqual(
            set(Notification.objects.values_list("user_id", flat=True)),
            {self.user.pk, legacy.pk},
        )
        delivered_notifications = deliver_push.call_args.args[0]
        self.assertSetEqual(
            {notification.user_id for notification in delivered_notifications},
            {self.user.pk, legacy.pk},
        )
        self.assertEqual(broadcast.call_count, 2)

    @override_settings(PUBLIC_API_URL="https://api.qot.test")
    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_ad_alert_binds_listing_and_uses_existing_cover(self, deliver_push, broadcast):
        deliver_push.return_value = {"targeted": 1, "accepted": 1, "rejected": 0}
        listing = self.make_ad_listing()
        ListingImage.objects.create(
            listing=listing,
            image="listings/images/chair.jpg",
            social_image="listings/social/chair.jpg",
            is_primary=True,
        )

        response = self.post_ad_broadcast(listing)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        notification = Notification.objects.get(user=self.user)
        self.assertEqual(notification.notification_type, Notification.TYPE_LISTING_PUBLISHED)
        self.assertEqual(notification.listing_id, listing.pk)
        self.assertEqual(notification.action_url, f"qot://ads/{listing.pk}")
        self.assertEqual(notification.image_url, "https://api.qot.test/media/listings/social/chair.jpg")
        broadcast.assert_called_once_with(notification)

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_marketing_ad_requires_both_preferences(self, deliver_push, broadcast):
        deliver_push.return_value = {"targeted": 0, "accepted": 0, "rejected": 0}
        listing = self.make_ad_listing()
        enabled = self.make_ad_recipient(1, {"new_ads": True, "marketing": True})
        legacy = self.make_ad_recipient(2, {"marketing": True})
        ad_muted = self.make_ad_recipient(3, {"new_ads": False, "marketing": True})
        selected = [self.user, enabled, legacy, ad_muted]

        response = self.post_ad_broadcast(
            listing,
            delivery_type="marketing",
            user_ids=[user.pk for user in selected],
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["matched_users"], 2)
        self.assertSetEqual(
            set(Notification.objects.values_list("user_id", flat=True)),
            {enabled.pk, legacy.pk},
        )

    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_ad_alert_rejects_invalid_ad_ids_without_sending(self, deliver_push):
        listing = self.make_ad_listing()
        for action_url in (
            "qot://ads", "qot://ads/not-a-number", "qot://ads/0",
            "qot://ads/999999999", "qot://ads/999999999999999999999999",
            f"qot://ads/{listing.pk}/extra",
        ):
            with self.subTest(action_url=action_url):
                response = self.post_ad_broadcast(listing, action_url=action_url)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("action_url", response.data)
        self.assertFalse(AdminPushBroadcast.objects.exists())
        self.assertFalse(Notification.objects.exists())
        deliver_push.assert_not_called()

    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_ad_alert_rejects_unpublished_or_expired_ads(self, deliver_push):
        listing = self.make_ad_listing()
        statuses = [value for value, _ in Listing.STATUS_CHOICES if value != Listing.STATUS_ACTIVE]
        for listing_status in statuses:
            with self.subTest(listing_status=listing_status):
                Listing.objects.filter(pk=listing.pk).update(status=listing_status)
                response = self.post_ad_broadcast(listing)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        Listing.objects.filter(pk=listing.pk).update(
            status=Listing.STATUS_ACTIVE,
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertEqual(self.post_ad_broadcast(listing).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AdminPushBroadcast.objects.exists())
        self.assertFalse(Notification.objects.exists())
        deliver_push.assert_not_called()

    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_ad_alert_rejects_ineligible_sellers(self, deliver_push):
        listing = self.make_ad_listing()
        for field, value in (("is_active", False), ("is_banned", True), ("is_frozen", True)):
            with self.subTest(field=field):
                User.objects.filter(pk=listing.seller_id).update(
                    **{"is_active": True, "is_banned": False, "is_frozen": False, field: value}
                )
                response = self.post_ad_broadcast(listing)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AdminPushBroadcast.objects.exists())
        self.assertFalse(Notification.objects.exists())
        deliver_push.assert_not_called()

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_manual_conversation_link_keeps_existing_behavior(self, deliver_push, broadcast):
        deliver_push.return_value = {"targeted": 1, "accepted": 1, "rejected": 0}
        listing = self.make_ad_listing()
        response = self.post_ad_broadcast(listing, action_url="qot://messages/123")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        notification = Notification.objects.get(user=self.user)
        self.assertIsNone(notification.listing_id)
        self.assertEqual(notification.notification_type, Notification.TYPE_ANNOUNCEMENT)
        self.assertEqual(notification.action_url, "qot://messages/123")


class BackupServiceRoundTripTests(SimpleTestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.database_path = self.root / "source.sqlite3"
        self.backup_root = self.root / "backups"
        self.settings_override = override_settings(
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": self.database_path,
                }
            },
            ADMIN_BACKUP_ROOT=self.backup_root,
        )
        self.settings_override.enable()

        with sqlite3.connect(self.database_path) as connection:
            connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
            connection.execute("INSERT INTO sample (value) VALUES ('before')")

    def tearDown(self):
        self.settings_override.disable()
        self.temporary_directory.cleanup()

    def read_value(self):
        with sqlite3.connect(self.database_path) as connection:
            return connection.execute("SELECT value FROM sample").fetchone()[0]

    def test_create_list_and_restore_round_trip(self):
        backup = create_backup(created_by={"id": 1}, kind="manual")

        with sqlite3.connect(self.database_path) as connection:
            connection.execute("UPDATE sample SET value = 'after'")

        result = restore_backup(backup["name"], restored_by={"id": 1})

        self.assertEqual(self.read_value(), "before")
        self.assertEqual(result["backup"]["name"], backup["name"])
        self.assertEqual(result["safety_backup"]["kind"], "pre_restore_safety")
        self.assertEqual(len(list_backups()), 2)


class AdminBackupManagementTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            phone="+256700001001",
            email="backup-admin@example.com",
            full_name="Backup Admin",
            password="test-password",
            role=User.ROLE_ADMIN,
            is_staff=True,
        )
        self.moderator = User.objects.create_user(
            phone="+256700001002",
            email="backup-moderator@example.com",
            full_name="Backup Moderator",
            password="test-password",
            role=User.ROLE_MODERATOR,
            is_staff=True,
        )

    @patch("apps.adminpanel.views.list_backups")
    def test_admin_can_list_backups(self, list_backups_mock):
        list_backups_mock.return_value = [{"name": "qot-db-20260723-120000-acde1234.dump"}]
        self.client.force_authenticate(self.admin)

        response = self.client.get("/api/v1/admin-panel/backups/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    @patch("apps.adminpanel.views.create_backup")
    def test_admin_can_create_backup(self, create_backup_mock):
        create_backup_mock.return_value = {
            "name": "qot-db-20260723-120000-acde1234.dump",
            "size_bytes": 1024,
        }
        self.client.force_authenticate(self.admin)

        response = self.client.post("/api/v1/admin-panel/backups/", {}, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        create_backup_mock.assert_called_once()

    @patch("apps.adminpanel.views.restore_backup")
    def test_restore_requires_explicit_confirmation(self, restore_backup_mock):
        self.client.force_authenticate(self.admin)
        filename = "qot-db-20260723-120000-acde1234.dump"

        response = self.client.post(
            f"/api/v1/admin-panel/backups/{filename}/restore/",
            {"confirmation": "restore"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        restore_backup_mock.assert_not_called()

    @patch("apps.adminpanel.views.restore_backup")
    def test_confirmed_restore_creates_a_safety_backup(self, restore_backup_mock):
        filename = "qot-db-20260723-120000-acde1234.dump"
        restore_backup_mock.return_value = {
            "backup": {"name": filename},
            "safety_backup": {"name": "qot-db-20260723-120100-acde5678.dump"},
        }
        self.client.force_authenticate(self.admin)

        response = self.client.post(
            f"/api/v1/admin-panel/backups/{filename}/restore/",
            {"confirmation": "RESTORE"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("safety_backup", response.data)

    def test_moderator_cannot_access_database_backups(self):
        self.client.force_authenticate(self.moderator)

        response = self.client.get("/api/v1/admin-panel/backups/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AdminActivityAuditTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            phone="+256700001101",
            email="trace-admin@example.com",
            full_name="Trace Admin",
            password="test-password",
            role=User.ROLE_ADMIN,
            is_staff=True,
        )
        self.moderator = User.objects.create_user(
            phone="+256700001102",
            email="trace-moderator@example.com",
            full_name="Trace Moderator",
            password="test-password",
            role=User.ROLE_MODERATOR,
            is_staff=True,
        )
        self.user = User.objects.create_user(
            phone="+256700001103",
            email="trace-user@example.com",
            full_name="Trace User",
            password="test-password",
        )

    def test_moderator_action_is_recorded_with_actor_and_target(self):
        self.client.force_authenticate(self.moderator)

        response = self.client.post(
            f"/api/v1/admin-panel/users/{self.user.id}/ban/",
            {"banned_reason": "Repeated marketplace abuse"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        activity = AdminActivityLog.objects.get()
        self.assertEqual(activity.actor, self.moderator)
        self.assertEqual(activity.actor_role, User.ROLE_MODERATOR)
        self.assertEqual(activity.action, "user.ban")
        self.assertEqual(activity.target_id, str(self.user.id))
        self.assertEqual(activity.status_code, status.HTTP_200_OK)
        self.assertEqual(
            activity.payload["banned_reason"],
            "Repeated marketplace abuse",
        )

    def test_failed_staff_action_is_also_recorded(self):
        self.client.force_authenticate(self.moderator)

        response = self.client.post(
            f"/api/v1/admin-panel/users/{self.admin.id}/ban/",
            {"banned_reason": "Not permitted"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        activity = AdminActivityLog.objects.get()
        self.assertEqual(activity.action, "user.ban")
        self.assertEqual(activity.status_code, status.HTTP_403_FORBIDDEN)

    def test_sensitive_values_are_redacted(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            f"/api/v1/admin-panel/users/{self.user.id}/",
            {"password": "must-never-be-saved", "full_name": "Updated User"},
            format="json",
        )

        self.assertIn(response.status_code, {status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST})
        activity = AdminActivityLog.objects.get()
        self.assertEqual(activity.payload["password"], "[redacted]")

    def test_report_moderation_action_is_also_recorded(self):
        self.client.force_authenticate(self.moderator)

        response = self.client.post(
            "/api/v1/moderation/reports/999999/resolve/",
            {"resolution_note": "Reviewed by moderation"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        activity = AdminActivityLog.objects.get()
        self.assertEqual(activity.action, "report.resolve")
        self.assertEqual(activity.target_type, "listing report")
        self.assertEqual(activity.target_id, "999999")
        self.assertEqual(activity.status_code, status.HTTP_404_NOT_FOUND)

    def test_normal_android_user_action_is_recorded(self):
        self.client.force_authenticate(self.user)

        response = self.client.patch(
            "/api/v1/auth/me/",
            {"full_name": "Updated Trace User"},
            format="json",
            HTTP_X_QOT_PLATFORM="android",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        activity = AdminActivityLog.objects.get()
        self.assertEqual(activity.actor, self.user)
        self.assertEqual(activity.actor_role, User.ROLE_USER)
        self.assertEqual(activity.platform, "android")
        self.assertEqual(activity.action, "auth.me")

    def test_only_administrators_can_view_the_system_trace(self):
        AdminActivityLog.objects.create(
            actor=self.moderator,
            actor_name=self.moderator.full_name,
            actor_email=self.moderator.email,
            actor_role=self.moderator.role,
            action="user.ban",
            description="Restricted user #10",
            method="POST",
            path="/api/v1/admin-panel/users/10/ban/",
            target_type="user",
            target_id="10",
            status_code=200,
        )

        self.client.force_authenticate(self.admin)
        admin_response = self.client.get("/api/v1/admin-panel/activity/")

        self.client.force_authenticate(self.moderator)
        moderator_response = self.client.get("/api/v1/admin-panel/activity/")

        self.assertEqual(admin_response.status_code, status.HTTP_200_OK)
        self.assertEqual(admin_response.data["summary"]["total"], 1)
        self.assertEqual(admin_response.data["results"][0]["actor_name"], "Trace Moderator")
        self.assertEqual(moderator_response.status_code, status.HTTP_403_FORBIDDEN)


class AdminUserSummaryTests(APITestCase):
    url = "/api/v1/admin-panel/users/"

    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        cls.admin = User.objects.create_user(
            email="summary-admin@example.com",
            full_name="Summary Administrator",
            role=User.ROLE_ADMIN,
            is_staff=True,
            is_verified=True,
            date_joined=now - timedelta(days=10),
            email_verified_at=now,
        )
        for index in range(21):
            user = User.objects.create_user(
                email=f"recent-summary-{index}@example.com",
                full_name=f"Recent Member {index}",
                is_verified=True,
                date_joined=now - timedelta(minutes=index),
                email_verified_at=now if index < 2 else None,
                phone="+256700007001" if index == 0 else None,
                phone_verified_at=now if index == 0 else None,
            )
            if index == 0:
                cls.ordinary_user = user

        # All banned/staff accounts and some verification states fall outside
        # the first page, so page-local counts cannot satisfy these assertions.
        for index in range(7):
            User.objects.create_user(
                email=f"older-summary-{index}@example.com",
                full_name=f"Older Member {index}",
                is_verified=index < 4,
                is_banned=index in (0, 1, 4),
                date_joined=now - timedelta(days=1, minutes=index),
                email_verified_at=now if index in (0, 1, 3) else None,
                phone=f"+25670000710{index}" if index in (1, 2, 3) else None,
                phone_verified_at=now if index in (0, 1, 2, 4) else None,
            )
        User.objects.create_user(
            email="older-summary-admin@example.com",
            full_name="Older Administrator",
            role=User.ROLE_ADMIN,
            is_verified=True,
            date_joined=now - timedelta(days=2),
            email_verified_at=now,
        )
        cls.moderator = User.objects.create_user(
            email="older-summary-moderator@example.com",
            full_name="Older Moderator",
            role=User.ROLE_MODERATOR,
            date_joined=now - timedelta(days=3),
            phone="+256700007110",
            phone_verified_at=now,
        )

    def setUp(self):
        self.client.force_authenticate(self.admin)

    def test_summary_covers_all_matching_users_on_every_page(self):
        expected = {
            "total": 31, "verified": 27, "email_verified": 7,
            "phone_verified": 4, "banned": 3, "staff": 3,
        }
        for params, page_length in (({}, 20), ({"page": 2}, 11), ({"page_size": 7}, 7)):
            with self.subTest(params=params):
                response = self.client.get(self.url, params)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["count"], 31)
                self.assertEqual(response.data["summary"], expected)
                self.assertEqual(len(response.data["results"]), page_length)
                self.assertIn("next", response.data)
                self.assertIn("previous", response.data)

    def test_summary_respects_combined_filters(self):
        cases = (
            ({"search": "Older"}, {"total": 9, "verified": 5, "email_verified": 4, "phone_verified": 3, "banned": 3, "staff": 2}),
            (
                {"search": "Older", "is_verified": "true"},
                {"total": 5, "verified": 5, "email_verified": 4, "phone_verified": 2, "banned": 2, "staff": 1},
            ),
            (
                {"search": "Older", "role": "user", "is_banned": "true"},
                {"total": 3, "verified": 2, "email_verified": 2, "phone_verified": 1, "banned": 3, "staff": 0},
            ),
            (
                {"search": "Older", "role": "moderator", "is_verified": "false", "is_banned": "false"},
                {"total": 1, "verified": 0, "email_verified": 0, "phone_verified": 1, "banned": 0, "staff": 1},
            ),
            ({"is_verified": "false"}, {"total": 4, "verified": 0, "email_verified": 0, "phone_verified": 1, "banned": 1, "staff": 1}),
            ({"is_banned": "false"}, {"total": 28, "verified": 25, "email_verified": 5, "phone_verified": 3, "banned": 0, "staff": 3}),
            (
                {"search": "Older", "email_verified": "true", "phone_verified": "false"},
                {"total": 3, "verified": 3, "email_verified": 3, "phone_verified": 0, "banned": 1, "staff": 1},
            ),
            (
                {"search": "Older", "role": "user", "email_verified": "false", "phone_verified": "true", "is_banned": "false"},
                {"total": 1, "verified": 1, "email_verified": 0, "phone_verified": 1, "banned": 0, "staff": 0},
            ),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                response = self.client.get(self.url, params)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["count"], expected["total"])
                self.assertEqual(response.data["summary"], expected)

    def test_empty_results_have_zero_summary(self):
        response = self.client.get(self.url, {"search": "No matching summary account"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])
        self.assertEqual(response.data["summary"], {
            "total": 0, "verified": 0, "email_verified": 0,
            "phone_verified": 0, "banned": 0, "staff": 0,
        })

    def test_moderator_can_read_summary(self):
        self.client.force_authenticate(self.moderator)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["summary"]["staff"], 3)

    def test_ordinary_and_unauthenticated_users_cannot_read_summary(self):
        self.client.force_authenticate(self.ordinary_user)
        ordinary_response = self.client.get(self.url)
        self.client.force_authenticate(user=None)
        anonymous_response = self.client.get(self.url)

        self.assertEqual(ordinary_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(anonymous_response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn("summary", ordinary_response.data)
        self.assertNotIn("summary", anonymous_response.data)


class AdminUserManagementTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            phone="+256700002001",
            email="admin-management@example.com",
            full_name="Admin Manager",
            password="test-password",
            role=User.ROLE_ADMIN,
            is_staff=True,
            is_verified=True,
        )
        self.moderator = User.objects.create_user(
            phone="+256700002002",
            email="moderator-management@example.com",
            full_name="Moderator Manager",
            password="test-password",
            role=User.ROLE_MODERATOR,
            is_staff=True,
            is_verified=True,
        )
        self.user = User.objects.create_user(
            phone="+256700002003",
            email="member-management@example.com",
            full_name="Marketplace Member",
            password="test-password",
        )
        self.superuser = User.objects.create_superuser(
            phone="+256700002004",
            email="superuser-management@example.com",
            full_name="Protected Superuser",
            password="test-password",
        )

    def detail_url(self, user):
        return f"/api/v1/admin-panel/users/{user.id}/"

    def test_admin_can_view_user_detail_and_statistics(self):
        self.client.force_authenticate(self.admin)

        response = self.client.get(self.detail_url(self.user))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.user.id)
        self.assertIn("stats", response.data)
        self.assertIn("listing_counts", response.data)
        self.assertTrue(response.data["permissions"]["can_edit"])
        self.assertTrue(response.data["permissions"]["can_manage_access"])

    def test_admin_can_edit_identity_role_and_verification(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            self.detail_url(self.user),
            {
                "full_name": "Updated Member",
                "email": "updated-member@example.com",
                "role": User.ROLE_MODERATOR,
                "is_active": True,
                "is_verified": True,
            },
            format="json",
        )
        self.user.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.user.full_name, "Updated Member")
        self.assertEqual(self.user.email, "updated-member@example.com")
        self.assertEqual(self.user.role, User.ROLE_MODERATOR)
        self.assertTrue(self.user.is_staff)
        self.assertTrue(self.user.is_verified)

    def test_moderator_can_view_but_cannot_edit_accounts(self):
        self.client.force_authenticate(self.moderator)

        get_response = self.client.get(self.detail_url(self.user))
        patch_response = self.client.patch(
            self.detail_url(self.user),
            {"full_name": "Not Allowed"},
            format="json",
        )

        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        self.assertFalse(get_response.data["permissions"]["can_edit"])
        self.assertEqual(patch_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_moderator_cannot_ban_staff_but_can_ban_normal_user(self):
        self.client.force_authenticate(self.moderator)

        staff_response = self.client.post(
            f"/api/v1/admin-panel/users/{self.admin.id}/ban/",
            {"banned_reason": "Not permitted"},
            format="json",
        )
        user_response = self.client.post(
            f"/api/v1/admin-panel/users/{self.user.id}/ban/",
            {"banned_reason": "Repeated marketplace abuse"},
            format="json",
        )
        self.user.refresh_from_db()

        self.assertEqual(staff_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(user_response.status_code, status.HTTP_200_OK)
        self.assertTrue(self.user.is_banned)
        self.assertEqual(self.user.banned_reason, "Repeated marketplace abuse")

    def test_admin_cannot_deactivate_own_account(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            self.detail_url(self.admin),
            {"is_active": False},
            format="json",
        )
        self.admin.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self.admin.is_active)

    def test_account_must_retain_a_login_identifier(self):
        self.client.force_authenticate(self.admin)

        response = self.client.patch(
            self.detail_url(self.user),
            {"phone": "", "email": ""},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_regular_admin_cannot_edit_or_ban_a_superuser(self):
        self.client.force_authenticate(self.admin)

        detail_response = self.client.get(self.detail_url(self.superuser))
        patch_response = self.client.patch(
            self.detail_url(self.superuser),
            {"full_name": "Not Allowed"},
            format="json",
        )
        ban_response = self.client.post(
            f"/api/v1/admin-panel/users/{self.superuser.id}/ban/",
            {"banned_reason": "Not allowed"},
            format="json",
        )

        self.assertEqual(detail_response.status_code, status.HTTP_200_OK)
        self.assertFalse(detail_response.data["permissions"]["can_edit"])
        self.assertFalse(detail_response.data["permissions"]["can_manage_access"])
        self.assertEqual(patch_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(ban_response.status_code, status.HTTP_403_FORBIDDEN)


class AdminListingManagementTests(APITestCase):
    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.media_override = override_settings(
            MEDIA_ROOT=Path(self.media_directory.name)
        )
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.media_directory.cleanup)
        self.admin = User.objects.create_user(
            phone="+256700003001",
            email="listing-admin@example.com",
            full_name="Listing Admin",
            password="test-password",
            role=User.ROLE_ADMIN,
            is_staff=True,
        )
        self.seller = User.objects.create_user(
            phone="+256700003002",
            email="listing-seller@example.com",
            full_name="Listing Seller",
            password="test-password",
            is_verified=True,
        )
        self.region = Region.objects.create(name="Central Test", slug="central-test")
        self.city = City.objects.create(
            region=self.region,
            name="Kampala Test",
            slug="kampala-test",
        )
        self.category = Category.objects.create(
            name="Test Vehicles",
            slug="test-vehicles",
        )
        self.listing = Listing.objects.create(
            seller=self.seller,
            category=self.category,
            city=self.city,
            title="Test marketplace listing",
            slug="test-marketplace-listing",
            description="A listing used to verify the admin moderation workspace.",
            price="15000000.00",
            currency="UGX",
            condition=Listing.CONDITION_USED,
            status=Listing.STATUS_PENDING,
        )
        self.client.force_authenticate(self.admin)

    def detail_url(self):
        return f"/api/v1/admin-panel/listings/{self.listing.id}/"

    def make_image(self, name, colour):
        image_bytes = BytesIO()
        Image.new("RGB", (800, 600), color=colour).save(image_bytes, format="PNG")
        return SimpleUploadedFile(
            name,
            image_bytes.getvalue(),
            content_type="image/png",
        )

    def test_admin_can_view_complete_listing_detail(self):
        response = self.client.get(self.detail_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.listing.id)
        self.assertEqual(response.data["seller_email"], self.seller.email)
        self.assertEqual(response.data["region_name"], self.region.name)
        self.assertIn("images", response.data)
        self.assertIn("attributes", response.data)
        self.assertIn("open_reports_count", response.data)

    def test_only_active_listing_can_be_featured(self):
        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/feature/",
            {"days": 7},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.listing.is_featured)

    def test_admin_can_select_how_many_days_to_renew_an_expired_listing(self):
        previous_expiry = timezone.now() - timedelta(days=2)
        self.listing.status = Listing.STATUS_EXPIRED
        self.listing.expires_at = previous_expiry
        self.listing.sold_at = timezone.now() - timedelta(days=3)
        self.listing.save()

        renewal_started_at = timezone.now()
        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/renew/",
            {"days": 45},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertIsNone(self.listing.sold_at)
        self.assertGreaterEqual(
            self.listing.expires_at,
            renewal_started_at + timedelta(days=45),
        )
        self.assertLessEqual(
            self.listing.expires_at,
            timezone.now() + timedelta(days=45),
        )
        self.assertEqual(response.data["renewal_days"], 45)
        self.assertEqual(response.data["listing"]["status"], Listing.STATUS_ACTIVE)
        self.assertNotEqual(response.data["listing"]["expires_at"], previous_expiry)
        activity = AdminActivityLog.objects.get(action="listing.renew")
        self.assertEqual(activity.actor, self.admin)
        self.assertEqual(activity.target_id, str(self.listing.id))
        self.assertEqual(activity.status_code, status.HTTP_200_OK)
        self.assertEqual(activity.payload["days"], 45)

    def test_admin_renewal_duration_must_be_between_one_and_365_days(self):
        self.listing.status = Listing.STATUS_EXPIRED
        self.listing.expires_at = timezone.now() - timedelta(days=1)
        self.listing.save(update_fields=["status", "expires_at", "updated_at"])

        for invalid_days in (0, 366):
            with self.subTest(days=invalid_days):
                response = self.client.post(
                    f"/api/v1/admin-panel/listings/{self.listing.id}/renew/",
                    {"days": invalid_days},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        self.listing.refresh_from_db()
        self.assertEqual(self.listing.status, Listing.STATUS_EXPIRED)

    def test_admin_cannot_renew_an_active_listing_before_expiry(self):
        current_expiry = timezone.now() + timedelta(days=5)
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.expires_at = current_expiry
        self.listing.save(update_fields=["status", "expires_at", "updated_at"])

        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/renew/",
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertEqual(self.listing.expires_at, current_expiry)

    def test_admin_can_renew_when_expiry_passed_before_expiry_job_runs(self):
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.expires_at = timezone.now() - timedelta(minutes=1)
        self.listing.save(update_fields=["status", "expires_at", "updated_at"])

        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/renew/",
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertGreater(self.listing.expires_at, timezone.now())

    def test_rejecting_listing_removes_featured_status(self):
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.is_featured = True
        self.listing.featured_until = timezone.now() + timedelta(days=7)
        self.listing.save()

        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/reject/",
            {"rejection_reason": "The listing needs clearer ownership details."},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.status, Listing.STATUS_REJECTED)
        self.assertFalse(self.listing.is_featured)
        self.assertIsNone(self.listing.featured_until)

    @patch(
        "apps.adminpanel.views.create_listing_rejected_notification",
        side_effect=RuntimeError("Notification service unavailable"),
    )
    def test_rejection_succeeds_when_seller_notification_fails(self, _notification):
        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/reject/",
            {"rejection_reason": "The seller must correct the ad details."},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.status, Listing.STATUS_REJECTED)
        self.assertEqual(
            self.listing.rejection_reason,
            "The seller must correct the ad details.",
        )

    def test_delete_action_soft_deletes_listing(self):
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.is_featured = True
        self.listing.featured_until = timezone.now() + timedelta(days=7)
        self.listing.save()

        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/delete/",
            {"deletion_reason": "This ad violates QOT marketplace safety rules."},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.status, Listing.STATUS_DELETED)
        self.assertFalse(self.listing.is_featured)
        self.assertIsNone(self.listing.featured_until)
        self.assertEqual(response.data["listing"]["status"], Listing.STATUS_DELETED)
        notification = Notification.objects.get(
            user=self.seller,
            notification_type=Notification.TYPE_LISTING_DELETED,
        )
        self.assertIn("violates QOT marketplace safety rules", notification.message)

    def test_delete_requires_a_clear_reason_and_keeps_listing(self):
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.save(update_fields=["status", "updated_at"])

        response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/delete/",
            {"deletion_reason": "Too short"},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertFalse(
            Notification.objects.filter(
                user=self.seller,
                notification_type=Notification.TYPE_LISTING_DELETED,
            ).exists()
        )

    def test_admin_can_edit_listing_content_without_changing_status(self):
        self.listing.status = Listing.STATUS_ACTIVE
        self.listing.is_featured = True
        self.listing.featured_until = timezone.now() + timedelta(days=7)
        self.listing.save()
        category_filter = CategoryFilter.objects.create(
            category=self.category,
            name="Mileage",
            key="mileage",
            filter_type=CategoryFilter.TYPE_NUMBER,
        )

        response = self.client.patch(
            self.detail_url(),
            {
                "title": "Admin corrected marketplace listing",
                "price": "14500000.00",
                "attributes": [
                    {
                        "category_filter_id": category_filter.id,
                        "value_number": "85000",
                    }
                ],
            },
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.listing.title, "Admin corrected marketplace listing")
        self.assertEqual(str(self.listing.price), "14500000.00")
        self.assertEqual(self.listing.status, Listing.STATUS_ACTIVE)
        self.assertTrue(self.listing.is_featured)
        self.assertIsNotNone(self.listing.featured_until)
        self.assertTrue(
            ListingAttribute.objects.filter(
                listing=self.listing,
                category_filter=category_filter,
                value_number=85000,
            ).exists()
        )
        self.assertEqual(response.data["title"], self.listing.title)

    def test_normal_user_cannot_edit_another_sellers_listing_as_admin(self):
        other_user = User.objects.create_user(
            phone="+256700003003",
            email="other-listing-user@example.com",
            full_name="Other Listing User",
            password="test-password",
        )
        self.client.force_authenticate(other_user)

        response = self.client.patch(
            self.detail_url(),
            {"title": "Unauthorized edit"},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertNotEqual(self.listing.title, "Unauthorized edit")

    def test_deleted_listing_cannot_be_edited(self):
        self.listing.status = Listing.STATUS_DELETED
        self.listing.save(update_fields=["status", "updated_at"])

        response = self.client.patch(
            self.detail_url(),
            {"title": "Edited after deletion"},
            format="json",
        )
        self.listing.refresh_from_db()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["detail"], "Deleted listings cannot be edited.")
        self.assertNotEqual(self.listing.title, "Edited after deletion")

    def test_admin_can_crop_reorder_and_delete_existing_photos(self):
        first = ListingImage.objects.create(
            listing=self.listing,
            image=self.make_image("first.png", (240, 100, 50)),
            is_primary=True,
            sort_order=0,
        )
        second = ListingImage.objects.create(
            listing=self.listing,
            image=self.make_image("second.png", (50, 100, 240)),
            sort_order=1,
        )

        crop_response = self.client.patch(
            f"/api/v1/admin-panel/listings/{self.listing.id}/images/{first.id}/",
            {"crop_image": self.make_image("crop.png", (100, 220, 80))},
            format="multipart",
        )
        reorder_response = self.client.post(
            f"/api/v1/admin-panel/listings/{self.listing.id}/images/reorder/",
            {"image_ids": [second.id, first.id]},
            format="json",
        )
        delete_response = self.client.delete(
            f"/api/v1/admin-panel/listings/{self.listing.id}/images/{first.id}/"
        )
        second.refresh_from_db()

        self.assertEqual(crop_response.status_code, status.HTTP_200_OK)
        self.assertTrue(crop_response.data["card_image_url"])
        self.assertEqual(reorder_response.status_code, status.HTTP_200_OK)
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK)
        self.assertTrue(second.is_primary)
        self.assertFalse(ListingImage.objects.filter(pk=first.id).exists())
