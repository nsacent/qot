from types import SimpleNamespace

from django.http import JsonResponse
from django.test import RequestFactory, SimpleTestCase

from .middleware import PushDeviceRegistrationDedupeMiddleware
from .permissions import IsVerifiedUser


class PrimaryVerificationPermissionTests(SimpleTestCase):
    def setUp(self):
        self.permission = IsVerifiedUser()

    def test_email_or_legacy_verification_is_not_enough(self):
        request = SimpleNamespace(
            user=SimpleNamespace(
                is_authenticated=True,
                is_verified=True,
                phone_verified=False,
            )
        )

        self.assertFalse(self.permission.has_permission(request, None))

    def test_verified_phone_allows_protected_actions(self):
        request = SimpleNamespace(
            user=SimpleNamespace(
                is_authenticated=True,
                is_verified=True,
                phone_verified=True,
            )
        )

        self.assertTrue(self.permission.has_permission(request, None))


class PushDeviceRegistrationDedupeMiddlewareTests(SimpleTestCase):
    def setUp(self):
        PushDeviceRegistrationDedupeMiddleware.reset()
        self.factory = RequestFactory()
        self.calls = 0

        def response(request):
            self.calls += 1
            return JsonResponse({"registered": True}, status=201)

        self.middleware = PushDeviceRegistrationDedupeMiddleware(response)

    def request(self, device_id="qot-test-device", token="access-token"):
        return self.factory.post(
            "/api/v1/notifications/devices/",
            data="{}",
            content_type="application/json",
            HTTP_X_QOT_DEVICE_ID=device_id,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_repeated_registration_always_reaches_authenticated_endpoint(self):
        first = self.middleware(self.request())
        duplicate = self.middleware(self.request())

        self.assertEqual(first.status_code, 201)
        self.assertEqual(duplicate.status_code, 201)
        self.assertEqual(self.calls, 2)

    def test_different_authenticated_device_is_not_deduplicated(self):
        self.middleware(self.request(device_id="first-device"))
        second = self.middleware(self.request(device_id="second-device"))

        self.assertEqual(second.status_code, 201)
        self.assertEqual(self.calls, 2)

    def test_failed_registration_is_not_cached_as_a_success(self):
        responses = iter([
            JsonResponse({"detail": "Temporarily unavailable"}, status=503),
            JsonResponse({"registered": True}, status=201),
        ])
        middleware = PushDeviceRegistrationDedupeMiddleware(lambda request: next(responses))
        self.assertEqual(middleware(self.request()).status_code, 503)
        self.assertEqual(middleware(self.request()).status_code, 201)

    def test_success_does_not_bypass_later_authentication_failure(self):
        responses = iter([
            JsonResponse({"registered": True}, status=201),
            JsonResponse({"detail": "Session revoked"}, status=401),
        ])
        middleware = PushDeviceRegistrationDedupeMiddleware(lambda request: next(responses))
        self.assertEqual(middleware(self.request()).status_code, 201)
        self.assertEqual(middleware(self.request()).status_code, 401)
