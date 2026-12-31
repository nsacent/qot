from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.models import User, UserSession

from .models import PushDevice
from .views import PushDeviceRegistrationThrottle


class PushRegistrationReliabilityTests(APITestCase):
    url = "/api/v1/notifications/devices/"

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            phone="+256700009101", full_name="First Owner", password="test-password",
        )
        self.other_user = User.objects.create_user(
            phone="+256700009102", full_name="Second Owner", password="test-password",
        )
        self.legacy_refresh = RefreshToken.for_user(self.user)
        self.authenticate(self.legacy_refresh)

    def authenticate(self, refresh, device_id=""):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}",
            HTTP_X_QOT_DEVICE_ID=device_id,
        )

    def tracked_session(self, user=None, device_id="phone-one", platform="ios"):
        user = user or self.user
        refresh = RefreshToken.for_user(user)
        session = UserSession.objects.create(
            user=user, refresh_jti=str(refresh["jti"]),
            device_id=device_id, platform=platform,
            expires_at=timezone.now() + timedelta(days=1),
        )
        refresh["session_id"] = str(session.pk)
        return refresh, session

    def register(self, token="first-token", device_id="phone-one", platform="ios"):
        body = {"expo_push_token": f"ExponentPushToken[{token}]", "platform": platform}
        if device_id is not None:
            body["device_id"] = device_id
        return self.client.post(self.url, body, format="json")

    def test_identical_retries_confirm_real_persisted_registration(self):
        self.authenticate(self.legacy_refresh, "phone-one")
        first = self.register()
        retry = self.register()
        self.assertEqual(first.status_code, 201)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(first.data["id"], retry.data["id"])
        self.assertEqual(retry.data["expo_push_token"], "ExponentPushToken[first-token]")
        self.assertTrue(retry.data["is_active"])
        self.assertEqual(PushDevice.objects.count(), 1)

    def test_failed_first_write_does_not_swallow_immediate_retry(self):
        self.authenticate(self.legacy_refresh, "phone-one")
        with patch(
            "apps.notifications.views.PushDevice.objects.update_or_create",
            side_effect=RuntimeError("Temporary persistence failure"),
        ):
            with self.assertRaisesMessage(RuntimeError, "Temporary persistence failure"):
                self.register()
        self.assertFalse(PushDevice.objects.exists())
        retry = self.register()
        self.assertEqual(retry.status_code, 201)
        self.assertTrue(PushDevice.objects.get().is_active)

    def test_changed_token_inside_old_cache_window_retires_only_old_installation_token(self):
        self.authenticate(self.legacy_refresh, "phone-one")
        first = self.register(token="before-rotation")
        rotated = self.register(token="after-rotation")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(rotated.status_code, 201)
        self.assertFalse(PushDevice.objects.get(pk=first.data["id"]).is_active)
        self.assertTrue(PushDevice.objects.get(pk=rotated.data["id"]).is_active)
        self.assertEqual(PushDevice.objects.filter(is_active=True).count(), 1)

    def test_different_ios_and_android_devices_remain_registered(self):
        first_ios = self.register(token="ios-old", device_id="iphone", platform="ios")
        android = self.register(token="android", device_id="android-phone", platform="android")
        second_ios = self.register(token="ipad", device_id="ipad", platform="ios")
        new_ios = self.register(token="ios-new", device_id="iphone", platform="ios")
        self.assertTrue(all(response.status_code == 201 for response in (first_ios, android, second_ios, new_ios)))
        self.assertEqual(
            set(PushDevice.objects.filter(is_active=True).values_list("expo_push_token", flat=True)),
            {"ExponentPushToken[android]", "ExponentPushToken[ipad]", "ExponentPushToken[ios-new]"},
        )

    def test_platform_change_is_not_hidden_by_same_request_headers(self):
        self.authenticate(self.legacy_refresh, "phone-one")
        self.register(platform="ios")
        changed = self.register(platform="android")
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(PushDevice.objects.get().platform, "android")

    def test_account_switch_transfers_only_supplied_token_and_stale_delete_is_harmless(self):
        original = self.register(token="shared-phone")
        other_refresh = RefreshToken.for_user(self.other_user)
        self.authenticate(other_refresh)
        transferred = self.register(token="shared-phone")
        self.assertEqual(transferred.status_code, 200)
        self.assertEqual(transferred.data["id"], original.data["id"])
        self.assertEqual(PushDevice.objects.get().user_id, self.other_user.pk)

        self.authenticate(self.legacy_refresh)
        response = self.client.delete(
            self.url, {"expo_push_token": "ExponentPushToken[shared-phone]"}, format="json",
        )
        self.assertEqual(response.status_code, 204)
        self.assertTrue(PushDevice.objects.get().is_active)
        self.assertEqual(PushDevice.objects.get().user_id, self.other_user.pk)

    def test_claimed_device_identifier_cannot_disable_another_accounts_token(self):
        original = self.register(token="first-account")
        self.authenticate(RefreshToken.for_user(self.other_user))
        response = self.register(token="second-account")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(PushDevice.objects.get(pk=original.data["id"]).is_active)
        self.assertEqual(PushDevice.objects.filter(is_active=True).count(), 2)

    def test_legacy_clients_without_device_id_keep_distinct_tokens(self):
        first = self.register(token="legacy-one", device_id=None)
        second = self.register(token="legacy-two", device_id=None)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(PushDevice.objects.filter(is_active=True).count(), 2)
        self.assertEqual(set(PushDevice.objects.values_list("device_id", flat=True)), {""})

    def test_legacy_retry_does_not_erase_known_device_identity(self):
        self.register()
        response = self.register(device_id=None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["device_id"], "phone-one")

    def test_header_identity_is_used_when_old_body_omits_it(self):
        self.authenticate(self.legacy_refresh, "header-phone")
        response = self.register(device_id=None)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["device_id"], "header-phone")

    def test_conflicting_header_and_body_identity_is_rejected(self):
        self.authenticate(self.legacy_refresh, "header-phone")
        response = self.register(device_id="different-phone")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(PushDevice.objects.exists())

    def test_tracked_session_supplies_identity_and_checks_platform(self):
        refresh, session = self.tracked_session()
        self.authenticate(refresh)
        response = self.register(device_id=None)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["device_id"], session.device_id)
        self.assertEqual(self.register(device_id="other-phone").status_code, 400)
        self.assertEqual(self.register(platform="android").status_code, 400)

    def test_revoked_session_retry_cannot_reactivate_device(self):
        refresh, session = self.tracked_session()
        self.authenticate(refresh, "phone-one")
        self.assertEqual(self.register().status_code, 201)
        session.is_active = False
        session.revoked_at = timezone.now()
        session.save(update_fields=["is_active", "revoked_at"])
        PushDevice.objects.update(is_active=False)
        self.assertEqual(self.register().status_code, 401)
        self.assertFalse(PushDevice.objects.get().is_active)

    def test_session_revoked_after_authentication_is_rechecked_before_registration(self):
        refresh, session = self.tracked_session()
        self.client.force_authenticate(self.user, token=refresh.access_token)
        session.is_active = False
        session.save(update_fields=["is_active"])
        self.assertEqual(self.register().status_code, 401)
        self.assertFalse(PushDevice.objects.exists())

    def test_expired_session_cannot_register(self):
        refresh, session = self.tracked_session()
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=["expires_at"])
        self.authenticate(refresh)
        self.assertEqual(self.register().status_code, 401)

    def test_superseded_session_cannot_overwrite_newer_device_token(self):
        old_refresh, old_session = self.tracked_session()
        new_refresh, new_session = self.tracked_session()
        UserSession.objects.filter(pk=old_session.pk).update(created_at=new_session.created_at - timedelta(minutes=1))
        self.authenticate(new_refresh)
        self.assertEqual(self.register(token="new-session-token").status_code, 201)
        self.authenticate(old_refresh)
        self.assertEqual(self.register(token="stale-session-token").status_code, 401)
        self.assertEqual(PushDevice.objects.get().expo_push_token, "ExponentPushToken[new-session-token]")

    def test_different_accounts_matching_device_ids_do_not_revoke_sessions(self):
        first_refresh, _ = self.tracked_session()
        second_refresh, _ = self.tracked_session(user=self.other_user)
        self.authenticate(first_refresh)
        self.assertEqual(self.register(token="first-account-token").status_code, 201)
        self.authenticate(second_refresh)
        self.assertEqual(self.register(token="second-account-token").status_code, 201)
        self.assertEqual(PushDevice.objects.filter(is_active=True).count(), 2)

    def test_logout_and_relogin_with_same_token_reactivates_only_after_new_login(self):
        refresh, session = self.tracked_session()
        self.authenticate(refresh, "phone-one")
        self.assertEqual(self.register().status_code, 201)
        self.assertEqual(self.client.delete(
            self.url, {"expo_push_token": "ExponentPushToken[first-token]"}, format="json",
        ).status_code, 204)
        logout = self.client.post("/api/v1/auth/logout/", {"refresh": str(refresh)}, format="json")
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(self.register().status_code, 401)
        self.assertFalse(PushDevice.objects.get().is_active)

        new_refresh, _ = self.tracked_session()
        self.authenticate(new_refresh, "phone-one")
        self.assertEqual(self.register().status_code, 200)
        self.assertTrue(PushDevice.objects.get().is_active)

    def test_disabled_accounts_cannot_register_or_reactivate_devices(self):
        self.register()
        PushDevice.objects.update(is_active=False)
        for field, value in (("is_banned", True), ("is_frozen", True), ("is_active", False)):
            original = getattr(self.user, field)
            setattr(self.user, field, value)
            self.user.save(update_fields=[field])
            response = self.register()
            self.assertIn(response.status_code, (401, 403))
            self.assertFalse(PushDevice.objects.get().is_active)
            setattr(self.user, field, original)
            self.user.save(update_fields=[field])

    @patch.object(PushDeviceRegistrationThrottle, "rate", "2/min")
    def test_excess_registrations_receive_real_throttle_and_can_still_unregister(self):
        self.assertEqual(self.register().status_code, 201)
        self.assertEqual(self.register().status_code, 200)
        self.assertEqual(self.register().status_code, 429)
        response = self.client.delete(
            self.url, {"expo_push_token": "ExponentPushToken[first-token]"}, format="json",
        )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(PushDevice.objects.get().is_active)
