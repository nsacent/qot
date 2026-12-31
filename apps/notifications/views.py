import hashlib

from django.db import connection, transaction
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.accounts.models import User, UserSession

from .models import Notification, PushDevice
from .serializers import NotificationSerializer, PushDeviceSerializer


class NotificationListAPIView(generics.ListAPIView):
    serializer_class = NotificationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = (
            Notification.objects
            .filter(user=self.request.user)
            .select_related("listing", "chat_thread")
            .order_by("-created_at")
        )

        is_read = self.request.query_params.get("is_read")

        if is_read == "true":
            queryset = queryset.filter(is_read=True)

        if is_read == "false":
            queryset = queryset.filter(is_read=False)

        return queryset


class NotificationMarkReadAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        try:
            notification = Notification.objects.get(
                pk=pk,
                user=request.user,
            )
        except Notification.DoesNotExist:
            return Response(
                {"detail": "Notification not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        notification.is_read = True
        notification.save(update_fields=["is_read"])

        return Response(
            {"message": "Notification marked as read."},
            status=status.HTTP_200_OK,
        )


class NotificationMarkAllReadAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        Notification.objects.filter(
            user=request.user,
            is_read=False,
        ).update(is_read=True)

        return Response(
            {"message": "All notifications marked as read."},
            status=status.HTTP_200_OK,
        )


def _lock_push_registration(*identities):
    """Serialize token/installation changes even before a device row exists.

    Production uses PostgreSQL. SQLite serializes writes itself and does not
    implement advisory locks. Lock values never contain raw tokens or IDs.
    """
    if connection.vendor != "postgresql":
        return
    lock_ids = sorted({
        int.from_bytes(
            hashlib.sha256(f"qot-push-registration:{identity}".encode()).digest()[:8],
            byteorder="big", signed=True,
        )
        for identity in identities if identity
    })
    with connection.cursor() as cursor:
        for lock_id in lock_ids:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


class PushDeviceRegistrationThrottle(UserRateThrottle):
    scope = "push_device_registration"
    rate = "60/min"

    def allow_request(self, request, view):
        # Unregistration should remain possible after a noisy client exhausts
        # its registration budget.
        return request.method != "POST" or super().allow_request(request, view)


class PushDeviceAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [PushDeviceRegistrationThrottle]

    def post(self, request):
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["expo_push_token"]
        platform = serializer.validated_data["platform"]
        body_device_id = serializer.validated_data.get("device_id", "").strip()
        header_device_id = str(request.headers.get("X-QOT-Device-ID") or "").strip()
        if len(header_device_id) > 255:
            raise ValidationError({"device_id": "Use a device identifier of at most 255 characters."})
        if body_device_id and header_device_id and body_device_id != header_device_id:
            raise ValidationError({"device_id": "Device identifiers do not match."})
        device_id = body_device_id or header_device_id

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=request.user.pk)
            if not user.is_active or user.is_banned or user.is_frozen:
                raise PermissionDenied("This account cannot register for device alerts.")

            session_id = request.auth.get("session_id") if request.auth else None
            session = None
            if session_id:
                session = UserSession.objects.select_for_update().filter(
                    pk=session_id, user=user, is_active=True, expires_at__gt=timezone.now(),
                ).first()
                if session is None:
                    raise AuthenticationFailed("This device has been signed out. Please sign in again.")
                if session.device_id:
                    if device_id and device_id != session.device_id:
                        raise ValidationError({"device_id": "Use the device for the current sign-in session."})
                    device_id = session.device_id
                if session.platform in {PushDevice.PLATFORM_ANDROID, PushDevice.PLATFORM_IOS}:
                    if platform != session.platform:
                        raise ValidationError({"platform": "Use the platform for the current sign-in session."})

            _lock_push_registration(
                f"token:{token}",
                f"user:{user.pk}:device:{platform}:{device_id}" if device_id else None,
            )
            if session is not None and device_id and UserSession.objects.filter(
                user=user, device_id=device_id, is_active=True,
                expires_at__gt=timezone.now(), created_at__gt=session.created_at,
            ).exists():
                raise AuthenticationFailed("This device has a newer sign-in. Please use that session.")

            existing = PushDevice.objects.select_for_update().filter(expo_push_token=token).first()
            preserved_device_id = (
                existing.device_id
                if existing and existing.user_id == user.pk and existing.platform == platform
                else ""
            )
            device, created = PushDevice.objects.update_or_create(
                expo_push_token=token,
                defaults={
                    "user": user,
                    "platform": platform,
                    "device_id": device_id or preserved_device_id,
                    "is_active": True,
                },
            )
            if device_id:
                # The identifier is client supplied, so it can only retire
                # this account's tokens. Other accounts are never touched by
                # an identifier match; only the supplied token may transfer.
                PushDevice.objects.filter(
                    user=user, platform=platform, device_id=device_id, is_active=True,
                ).exclude(pk=device.pk).update(is_active=False)
        return Response(
            PushDeviceSerializer(device).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def delete(self, request):
        token = str(request.data.get("expo_push_token", "")).strip() if hasattr(request.data, "get") else ""
        if not token:
            return Response(
                {"expo_push_token": ["This field is required."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            _lock_push_registration(f"token:{token}")
            PushDevice.objects.filter(
                user=request.user,
                expo_push_token=token,
            ).update(is_active=False)
        return Response(status=status.HTTP_204_NO_CONTENT)
