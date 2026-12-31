from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import User
from apps.notifications.models import Notification, PushDelivery, PushDevice

from .models import AdminPushBroadcast


class AdminPushDeliveryStatusTests(APITestCase):
    url = "/api/v1/admin-panel/push-notifications/"

    def setUp(self):
        self.admin = self.user("admin", role=User.ROLE_ADMIN, is_staff=True)
        self.member = self.user("member")
        self.user("no-device")
        disabled = self.user("disabled-device")
        frozen = self.user("frozen", is_frozen=True)
        banned = self.user("banned", is_banned=True)
        inactive = self.user("inactive", is_active=False)
        self.android = self.device(self.member, "android-main", "android")
        self.device(self.member, "android-second", "android")
        self.device(self.member, "iphone", "ios")
        self.device(disabled, "inactive-registration", "android", is_active=False)
        self.device(frozen, "frozen-android", "android")
        self.device(banned, "banned-iphone", "ios")
        self.device(inactive, "inactive-account", "android")
        self.client.force_authenticate(self.admin)

    def user(self, name, **kwargs):
        return User.objects.create_user(
            email=f"delivery-status-{name}@example.invalid",
            full_name=name,
            **kwargs,
        )

    def device(self, user, name, platform, **kwargs):
        return PushDevice.objects.create(
            user=user,
            platform=platform,
            expo_push_token=f"ExponentPushToken[{name}]",
            device_id=name,
            **kwargs,
        )

    def broadcast(self, **kwargs):
        return AdminPushBroadcast.objects.create(
            created_by=self.admin,
            title="Delivery status test",
            message="A synthetic admin notification.",
            audience=AdminPushBroadcast.AUDIENCE_ALL,
            **kwargs,
        )

    def delivery(self, delivery_status, broadcast=None):
        notification = Notification.objects.create(
            user=self.member,
            notification_type=Notification.TYPE_ANNOUNCEMENT,
            title="Delivery test",
            message="A synthetic device send.",
        )
        return PushDelivery.objects.create(
            notification=notification,
            device=self.android,
            broadcast=broadcast,
            expo_push_token=self.android.expo_push_token,
            platform=self.android.platform,
            status=delivery_status,
            ticket_id=f"test-ticket-{notification.pk}",
            expires_at=timezone.now() + timedelta(hours=24),
        )

    def test_summary_counts_account_coverage_without_duplicate_devices(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        self.assertEqual(summary["active_devices"], 6)
        self.assertEqual(summary["android_devices"], 4)
        self.assertEqual(summary["ios_devices"], 2)
        self.assertEqual(summary["eligible_users"], 4)
        self.assertEqual(summary["users_with_registered_devices"], 1)
        self.assertEqual(summary["users_without_registered_devices"], 3)
        self.assertEqual(summary["android_registered_users"], 1)
        self.assertEqual(summary["ios_registered_users"], 1)
        self.assertEqual(summary["tracked_devices"], 0)
        self.assertEqual(summary["provider_accepted_devices"], 0)

    @patch("apps.adminpanel.views.queue_notifications_push")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_refresh_reports_states_without_sending_or_exposing_tokens(self, send, queue):
        broadcast = self.broadcast(targeted_devices=7, accepted_devices=4)
        for delivery_status, _ in PushDelivery.STATUS_CHOICES:
            self.delivery(delivery_status, broadcast)
        self.delivery(PushDelivery.PROVIDER_ACCEPTED)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        summary = response.data["summary"]
        expected = {
            "tracked_devices": 8,
            "queued_devices": 2,
            "awaiting_receipts": 1,
            "provider_accepted_devices": 2,
            "failed_devices": 1,
            "unconfirmed_devices": 1,
            "cancelled_devices": 1,
        }
        for field, count in expected.items():
            self.assertEqual(summary[field], count, field)
        row = response.data["results"][0]
        self.assertEqual(row["id"], broadcast.pk)
        self.assertEqual(row["tracked_devices"], 7)
        self.assertEqual(row["provider_accepted_devices"], 1)
        self.assertEqual(row["accepted_devices"], 4)
        self.assertEqual(row["queued_devices"], 2)
        self.assertEqual(row["untracked_devices"], 0)
        send.assert_not_called()
        queue.assert_not_called()
        self.assertNotIn(self.android.expo_push_token, str(response.data))
        self.assertNotIn("test-ticket-", str(response.data))

    def test_legacy_acceptance_is_not_reported_as_provider_confirmation(self):
        self.broadcast(targeted_devices=49, accepted_devices=49)

        response = self.client.get(self.url)

        row = response.data["results"][0]
        self.assertEqual(row["accepted_devices"], 49)
        self.assertEqual(row["provider_accepted_devices"], 0)
        self.assertEqual(row["tracked_devices"], 0)
        self.assertEqual(row["untracked_devices"], 49)
        self.assertEqual(row["awaiting_receipts"], 0)

    def test_later_queue_acceptance_updates_history_without_losing_legacy_count(self):
        broadcast = self.broadcast(targeted_devices=1, accepted_devices=0)
        delivery = self.delivery(PushDelivery.TICKET_ACCEPTED, broadcast)
        delivery.ticket_accepted_at = timezone.now()
        delivery.save(update_fields=["ticket_accepted_at"])

        response = self.client.get(self.url)

        self.assertEqual(response.data["results"][0]["accepted_devices"], 1)
        self.assertEqual(response.data["results"][0]["provider_accepted_devices"], 0)
        broadcast.accepted_devices = 3
        broadcast.save(update_fields=["accepted_devices"])
        response = self.client.get(self.url)
        self.assertEqual(response.data["results"][0]["accepted_devices"], 3)

    def test_error_summary_groups_only_failed_and_unconfirmed_sends(self):
        for delivery_status in (PushDelivery.FAILED, PushDelivery.UNKNOWN):
            row = self.delivery(delivery_status)
            row.last_error = "InvalidCredentials"
            row.save(update_fields=["last_error"])
        ignored = self.delivery(PushDelivery.QUEUED)
        ignored.last_error = "RetryScheduled"
        ignored.save(update_fields=["last_error"])
        for index in range(11):
            row = self.delivery(PushDelivery.FAILED)
            row.last_error = f"OtherError{index:02d}"
            row.save(update_fields=["last_error"])

        response = self.client.get(self.url)

        errors = response.data["summary"]["delivery_errors"]
        self.assertEqual(len(errors), 10)
        self.assertEqual(errors[0], {
            "platform": "android", "last_error": "InvalidCredentials", "total": 2,
        })
        self.assertFalse(any(row["last_error"] == "RetryScheduled" for row in errors))
        self.assertTrue(all(set(row) == {"platform", "last_error", "total"} for row in errors))

    @patch("apps.adminpanel.views.broadcast_notification")
    @patch("apps.adminpanel.views.deliver_notifications_push")
    def test_created_broadcast_has_durable_delivery_rows_and_current_status(self, send, broadcast):
        send.return_value = {"targeted": 3, "accepted": 0, "rejected": 0, "queued": 3}

        response = self.client.post(self.url, {
            "title": "Queued update",
            "message": "This test does not contact the provider.",
            "audience": "selected",
            "user_ids": [self.member.pk],
        }, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        created = AdminPushBroadcast.objects.get(pk=response.data["id"])
        self.assertEqual(created.deliveries.count(), 3)
        self.assertEqual(response.data["targeted_devices"], 3)
        self.assertEqual(response.data["tracked_devices"], 3)
        self.assertEqual(response.data["queued_devices"], 3)
        self.assertEqual(response.data["accepted_devices"], 0)
        self.assertEqual(response.data["provider_accepted_devices"], 0)
        self.assertEqual(response.data["untracked_devices"], 0)
        self.assertEqual(send.call_args.kwargs["broadcast"], created)

    def test_status_dashboard_remains_administrator_only(self):
        moderator = self.user("moderator", role=User.ROLE_MODERATOR, is_staff=True)
        for user in (self.member, moderator):
            self.client.force_authenticate(user)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertNotIn("summary", response.data)
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
