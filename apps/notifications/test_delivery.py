from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User

from .delivery import (
    check_push_receipts, maintain_push_deliveries, process_push_deliveries,
    queue_notifications_push, recover_interrupted_deliveries,
)
from .models import Notification, PushDelivery, PushDevice
from .services import create_notification, deliver_notifications_push


class DurablePushDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="push-owner@example.invalid", full_name="Push Owner")
        self.other = User.objects.create_user(email="push-other@example.invalid", full_name="Other")
        self.android = self.device(self.user, "android", "android-one")
        self.iphone = self.device(self.user, "ios", "iphone-one")
        self.notification = self.note(self.user)
        patcher = patch("apps.notifications.delivery.requests.post", side_effect=self.accept_request)
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        websocket = patch("apps.notifications.services.broadcast_notification")
        websocket.start()
        self.addCleanup(websocket.stop)

    def device(self, user, platform, name, **kwargs):
        return PushDevice.objects.create(user=user, platform=platform, device_id=name,
                                         expo_push_token=f"ExponentPushToken[{name}]", **kwargs)

    def note(self, user, **kwargs):
        return Notification.objects.create(user=user, notification_type="message", title="New message", message="A buyer sent a message.", **kwargs)

    def response(self, data, status_code=200):
        result = MagicMock()
        result.status_code = status_code
        result.json.return_value = data
        return result

    def accept_request(self, url, **kwargs):
        if url.endswith("getReceipts"):
            return self.response({"data": {ticket: {"status": "ok"} for ticket in kwargs["json"]["ids"]}})
        return self.response({"data": [{"status": "ok", "id": f"ticket-{self.post.call_count}-{index}"} for index, _ in enumerate(kwargs["json"])]})

    def make_due(self):
        PushDelivery.objects.filter(status=PushDelivery.QUEUED).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        PushDelivery.objects.filter(status=PushDelivery.TICKET_ACCEPTED).update(receipt_due_at=timezone.now() - timedelta(seconds=1))

    def test_every_active_android_and_iphone_is_queued_once(self):
        self.device(self.user, "ios", "inactive-phone", is_active=False)
        self.device(self.other, "android", "other-phone")
        first = deliver_notifications_push([self.notification])
        second = deliver_notifications_push([self.notification])
        self.assertEqual(first["targeted"], 2)
        self.assertEqual(first["accepted"], 2)
        self.assertEqual(second, first)
        self.assertEqual(PushDelivery.objects.count(), 2)
        self.post.assert_called_once()
        payloads = self.post.call_args.kwargs["json"]
        self.assertSetEqual({item["to"] for item in payloads}, {self.android.expo_push_token, self.iphone.expo_push_token})
        self.assertTrue(all(item["priority"] == "high" and item["channelId"] == "qot-updates" for item in payloads))
        self.assertTrue(all(item["collapseId"] == item["tag"] == f"qot-notification-{self.notification.pk}" for item in payloads))
        self.assertTrue(all(0 < item["ttl"] <= 86400 for item in payloads))

    def test_multiple_notifications_for_same_account_are_not_dropped(self):
        second = self.note(self.user)
        result = deliver_notifications_push([self.notification, second])
        self.assertEqual(result["targeted"], 4)
        self.assertEqual(PushDelivery.objects.filter(notification=second).count(), 2)

    def test_provider_receipts_confirm_both_platforms_without_resending(self):
        deliver_notifications_push([self.notification])
        self.make_due()
        self.assertEqual(check_push_receipts(), 2)
        self.assertEqual(set(PushDelivery.objects.values_list("platform", flat=True)), {"android", "ios"})
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.PROVIDER_ACCEPTED).count(), 2)
        self.assertEqual(process_push_deliveries(), 0)
        self.assertEqual(self.post.call_count, 2)

    def test_network_failure_is_retained_and_retried_after_backoff(self):
        self.post.side_effect = requests.Timeout("synthetic timeout")
        result = deliver_notifications_push([self.notification])
        self.assertEqual(result, {"targeted": 2, "accepted": 0, "rejected": 0, "queued": 2})
        self.assertTrue(all(row.next_attempt_at > timezone.now() for row in PushDelivery.objects.all()))
        self.assertEqual(process_push_deliveries(), 0)
        self.post.side_effect = self.accept_request
        self.make_due()
        self.assertEqual(process_push_deliveries(), 2)
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.TICKET_ACCEPTED, attempts=2).count(), 2)

    def test_retry_attempts_are_bounded(self):
        self.post.side_effect = requests.ConnectionError("synthetic network failure")
        queue_notifications_push([self.notification])
        for _ in range(8):
            self.make_due()
            process_push_deliveries()
        self.assertEqual(self.post.call_count, 5)
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.FAILED, attempts=5, last_error="NetworkError").count(), 2)

    def test_rate_limit_retries_but_http400_is_terminal(self):
        for http_status, expected in [(429, PushDelivery.QUEUED), (400, PushDelivery.FAILED)]:
            with self.subTest(http_status=http_status):
                notification = self.note(self.user)
                response = self.response({}, http_status)
                self.post.side_effect = requests.HTTPError(response=response)
                deliver_notifications_push([notification])
                self.assertEqual(PushDelivery.objects.filter(notification=notification, status=expected).count(), 2)

    def test_invalid_token_receipt_retires_only_affected_device(self):
        deliver_notifications_push([self.notification])
        android_delivery = PushDelivery.objects.get(device=self.android)
        ios_delivery = PushDelivery.objects.get(device=self.iphone)
        self.post.side_effect = None
        self.post.return_value = self.response({"data": {
            android_delivery.ticket_id: {"status": "error", "details": {"error": "DeviceNotRegistered"}},
            ios_delivery.ticket_id: {"status": "ok"},
        }})
        self.make_due()
        check_push_receipts()
        self.android.refresh_from_db()
        self.iphone.refresh_from_db()
        android_delivery.refresh_from_db()
        self.assertFalse(self.android.is_active)
        self.assertTrue(self.iphone.is_active)
        self.assertEqual(android_delivery.last_error, "DeviceNotRegistered")
        self.assertTrue(android_delivery.ticket_id)
        self.assertIsNotNone(android_delivery.ticket_accepted_at)

    def test_delayed_invalid_token_receipt_does_not_disable_reregistration(self):
        deliver_notifications_push([self.notification], platform="android")
        delivery = PushDelivery.objects.get()
        self.android.save()  # Fresh registration after this send's snapshot.
        self.post.side_effect = None
        self.post.return_value = self.response({"data": {delivery.ticket_id: {
            "status": "error", "details": {"error": "DeviceNotRegistered"},
        }}})
        self.make_due()
        check_push_receipts()
        self.android.refresh_from_db()
        self.assertTrue(self.android.is_active)

    def test_bad_apple_credentials_are_visible_without_disabling_phones(self):
        deliver_notifications_push([self.notification], platform="ios")
        delivery = PushDelivery.objects.get()
        self.post.side_effect = None
        self.post.return_value = self.response({"data": {delivery.ticket_id: {
            "status": "error", "details": {"error": "InvalidCredentials"},
            "message": "Provider-specific details must not be retained as credentials.",
        }}})
        self.make_due()
        check_push_receipts()
        delivery.refresh_from_db()
        self.iphone.refresh_from_db()
        self.assertEqual(delivery.status, PushDelivery.FAILED)
        self.assertEqual(delivery.last_error, "InvalidCredentials")
        self.assertTrue(self.iphone.is_active)

    def test_receipt_rate_error_is_retried_without_replaying_successful_device(self):
        deliver_notifications_push([self.notification])
        android_delivery = PushDelivery.objects.get(device=self.android)
        ios_delivery = PushDelivery.objects.get(device=self.iphone)
        self.post.side_effect = None
        self.post.return_value = self.response({"data": {
            android_delivery.ticket_id: {"status": "error", "details": {"error": "MessageRateExceeded"}},
            ios_delivery.ticket_id: {"status": "ok"},
        }})
        self.make_due()
        check_push_receipts()
        self.post.side_effect = self.accept_request
        self.make_due()
        self.assertEqual(process_push_deliveries(), 1)
        self.assertEqual(self.post.call_args.kwargs["json"][0]["to"], self.android.expo_push_token)

    def test_unavailable_receipt_remains_pending_then_unconfirmed_not_resent(self):
        deliver_notifications_push([self.notification])
        self.post.side_effect = None
        self.post.return_value = self.response({"data": {}})
        self.make_due()
        check_push_receipts()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.TICKET_ACCEPTED).count(), 2)
        PushDelivery.objects.update(ticket_accepted_at=timezone.now() - timedelta(hours=24))
        self.make_due()
        check_push_receipts()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.UNKNOWN, last_error="ReceiptUnavailable").count(), 2)
        self.assertEqual(process_push_deliveries(), 0)

    def test_short_or_malformed_ticket_response_is_not_reported_as_success(self):
        self.post.side_effect = None
        self.post.return_value = self.response({"data": [{"status": "ok", "id": "known-ticket"}]})
        result = deliver_notifications_push([self.notification])
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.UNKNOWN).count(), 1)
        self.assertEqual(process_push_deliveries(), 0)

    def test_device_ownership_changes_cancel_stale_queued_messages(self):
        queue_notifications_push([self.notification])
        self.android.user = self.other
        self.android.save()
        process_push_deliveries()
        self.assertEqual(PushDelivery.objects.get(device=self.android).status, PushDelivery.CANCELLED)
        self.assertEqual(len(self.post.call_args.kwargs["json"]), 1)
        self.assertEqual(self.post.call_args.kwargs["json"][0]["to"], self.iphone.expo_push_token)

    def test_preference_changes_before_retry_cancel_waiting_alerts(self):
        queue_notifications_push([self.notification])
        self.user.profile.notification_preferences["messages"] = False
        self.user.profile.save(update_fields=["notification_preferences"])
        process_push_deliveries()
        self.post.assert_not_called()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.CANCELLED, last_error="PreferenceDisabled").count(), 2)

    def test_expired_notifications_are_not_sent(self):
        queue_notifications_push([self.notification])
        PushDelivery.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        process_push_deliveries()
        self.post.assert_not_called()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.CANCELLED, last_error="Expired").count(), 2)

    def test_queue_persists_without_on_commit_callback_and_worker_recovers_it(self):
        with self.captureOnCommitCallbacks(execute=False):
            notification = create_notification(user=self.user, notification_type="message", title="Queued", message="Persist before network", deliver_email=False)
        self.assertEqual(PushDelivery.objects.filter(notification=notification, status=PushDelivery.QUEUED).count(), 2)
        self.post.assert_not_called()
        maintain_push_deliveries()
        self.assertEqual(PushDelivery.objects.filter(notification=notification, status=PushDelivery.TICKET_ACCEPTED).count(), 2)

    def test_rolled_back_notification_rolls_back_outbox_too(self):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                create_notification(user=self.user, notification_type="message", title="Rollback", message="Never send", deliver_email=False)
                transaction.set_rollback(True)
        self.post.assert_not_called()
        self.assertFalse(PushDelivery.objects.exists())

    def test_restart_recovers_sending_rows_with_bounded_backoff(self):
        queue_notifications_push([self.notification])
        PushDelivery.objects.update(status=PushDelivery.SENDING, attempts=1, last_attempt_at=timezone.now() - timedelta(minutes=10))
        recover_interrupted_deliveries()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.QUEUED, last_error="InterruptedSend").count(), 2)
        self.assertEqual(process_push_deliveries(), 0)
        self.make_due()
        self.assertEqual(process_push_deliveries(), 2)

    def test_more_than100_devices_are_batched_and_cancelled_rows_do_not_block_later_work(self):
        for index in range(101):
            self.device(self.user, "android", f"extra-{index}")
        queue_notifications_push([self.notification])
        ids = list(PushDelivery.objects.order_by("pk").values_list("pk", flat=True))
        PushDelivery.objects.filter(pk__in=ids[:100]).update(expires_at=timezone.now() - timedelta(seconds=1))
        process_push_deliveries()
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.CANCELLED).count(), 100)
        self.assertEqual(PushDelivery.objects.filter(status=PushDelivery.TICKET_ACCEPTED).count(), 3)
        self.assertEqual(len(self.post.call_args.kwargs["json"]), 3)
