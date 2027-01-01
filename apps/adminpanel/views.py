import logging

from django.db import transaction
from django.db.models import Count, Sum, Q
from django.http import FileResponse
from django.core.files.storage import default_storage
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.listings.models import Listing, ListingImage
from apps.listings.serializers import ListingImageSerializer
from apps.listings.image_processing import (
    delete_listing_image_files,
    generate_listing_crop_variants,
)
from apps.moderation.models import ListingReport
from apps.accounts.trust import calculate_user_trust_score
from apps.searches.alerts import notify_saved_search_matches_for_listing

from datetime import timedelta
from django.utils import timezone

from .permissions import IsAdministrator, IsAdminOrModerator
from .models import AdminActivityLog, AdminPushBroadcast
from .push_images import optimize_push_image
from .backups import (
    BackupBusyError,
    BackupError,
    BackupNotFoundError,
    create_backup,
    get_backup_path,
    list_backups,
    restore_backup,
)

from apps.payments.models import Payment, PromotionPackage

from apps.reviews.models import SellerReview

from apps.chats.models import ChatReport, ChatBlock

from .serializers import (
    AdminUserSerializer,
    AdminUserDetailSerializer,
    AdminUserUpdateSerializer,
    AdminListingSerializer,
    AdminListingDetailSerializer,
    AdminListingUpdateSerializer,
    ListingRejectSerializer,
    ListingDeleteSerializer,
    UserBanSerializer,
    FeatureListingSerializer,
    RenewListingSerializer,
    AdminPaymentSerializer,
    AdminMarkPaymentPaidSerializer,
    AdminMarkPaymentFailedSerializer,
    AdminPromotionPackageSerializer,
    AdminDashboardSerializer,
    AdminCancelPaymentSerializer,
    AdminSellerReviewSerializer,
    AdminChatReportSerializer,
    ResolveChatReportSerializer,
    AdminChatBlockSerializer,
    AdminActivityLogSerializer,
    AdminPushBroadcastSerializer,
    AdminPushBroadcastCreateSerializer,
)

from apps.notifications.services import (
    _listing_cover_url,
    create_listing_approved_notification,
    create_listing_rejected_notification,
    create_listing_deleted_notification,
    create_payment_paid_notification,
    create_payment_failed_notification,
    create_chat_report_resolved_notification,
    broadcast_notification,
    deliver_notifications_push,
)
from apps.notifications.models import ListingPublication, Notification, PushDelivery, PushDevice
from apps.notifications.delivery import queue_notifications_push


logger = logging.getLogger(__name__)


def _finish_listing_rejection(listing):
    """Run non-critical rejection follow-ups without undoing moderation."""
    try:
        create_listing_rejected_notification(listing)
    except Exception:
        logger.exception(
            "Unable to notify seller about rejected listing %s",
            listing.pk,
        )

    try:
        calculate_user_trust_score(listing.seller)
    except Exception:
        logger.exception(
            "Unable to recalculate trust score after rejecting listing %s",
            listing.pk,
        )


def _backup_actor(user):
    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
    }


class AdminActivityLogListAPIView(generics.ListAPIView):
    serializer_class = AdminActivityLogSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdministrator]

    def get_queryset(self):
        queryset = AdminActivityLog.objects.select_related("actor").order_by(
            "-created_at",
            "-id",
        )
        search = self.request.query_params.get("search", "").strip()
        actor = self.request.query_params.get("actor")
        role = self.request.query_params.get("role")
        result = self.request.query_params.get("result")
        action = self.request.query_params.get("action")
        target_type = self.request.query_params.get("target_type")
        platform = self.request.query_params.get("platform")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(actor_name__icontains=search)
                | Q(actor_email__icontains=search)
                | Q(description__icontains=search)
                | Q(path__icontains=search)
                | Q(target_id__icontains=search)
            )

        if actor:
            queryset = queryset.filter(actor_id=actor)

        if role:
            queryset = queryset.filter(actor_role=role)

        if platform in {"web", "android", "ios", "unknown"}:
            queryset = queryset.filter(platform=platform)

        if result == "success":
            queryset = queryset.filter(status_code__lt=400)
        elif result == "failed":
            queryset = queryset.filter(status_code__gte=400)

        if action:
            queryset = queryset.filter(action=action)

        if target_type:
            queryset = queryset.filter(target_type=target_type)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        summary = queryset.aggregate(
            total=Count("id"),
            successful=Count("id", filter=Q(status_code__lt=400)),
            failed=Count("id", filter=Q(status_code__gte=400)),
            administrators=Count("id", filter=Q(actor_role=User.ROLE_ADMIN)),
            moderators=Count("id", filter=Q(actor_role=User.ROLE_MODERATOR)),
            users=Count(
                "id",
                filter=~Q(actor_role__in=[User.ROLE_ADMIN, User.ROLE_MODERATOR, "anonymous"]),
            ),
            web=Count("id", filter=Q(platform="web")),
            android=Count("id", filter=Q(platform="android")),
        )
        page = self.paginate_queryset(queryset)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data["summary"] = summary
            return response

        serializer = self.get_serializer(queryset, many=True)
        return Response({"results": serializer.data, "summary": summary})


class AdminPushBroadcastListCreateAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdministrator]

    @staticmethod
    def _delivery_counts(relation=""):
        row_id = f"{relation}id"
        status_field = f"{relation}status"
        return {
            "tracked_devices": Count(row_id),
            "queued_devices": Count(
                row_id, filter=Q(**{f"{status_field}__in": ["queued", "sending"]}),
            ),
            "awaiting_receipts": Count(
                row_id, filter=Q(**{status_field: "ticket_accepted"}),
            ),
            "provider_accepted_devices": Count(
                row_id, filter=Q(**{status_field: "provider_accepted"}),
            ),
            "failed_devices": Count(row_id, filter=Q(**{status_field: "failed"})),
            "unconfirmed_devices": Count(row_id, filter=Q(**{status_field: "unknown"})),
            "cancelled_devices": Count(row_id, filter=Q(**{status_field: "cancelled"})),
        }

    def _broadcasts_with_delivery_counts(self):
        return (
            AdminPushBroadcast.objects.select_related("created_by")
            .annotate(
                **self._delivery_counts("deliveries__"),
                expo_accepted_devices=Count(
                    "deliveries", filter=Q(deliveries__ticket_accepted_at__isnull=False),
                ),
            )
        )

    def get(self, request):
        broadcasts = (
            self._broadcasts_with_delivery_counts()
            .order_by("-created_at", "-id")[:30]
        )
        registrations = PushDevice.objects.filter(is_active=True).aggregate(
            active_devices=Count("id"),
            android_devices=Count("id", filter=Q(platform=PushDevice.PLATFORM_ANDROID)),
            ios_devices=Count("id", filter=Q(platform=PushDevice.PLATFORM_IOS)),
        )
        coverage = User.objects.filter(
            is_active=True, is_banned=False, is_frozen=False,
        ).aggregate(
            eligible_users=Count("id", distinct=True),
            users_with_registered_devices=Count(
                "id", filter=Q(push_devices__is_active=True), distinct=True,
            ),
            android_registered_users=Count(
                "id", filter=Q(
                    push_devices__is_active=True,
                    push_devices__platform=PushDevice.PLATFORM_ANDROID,
                ), distinct=True,
            ),
            ios_registered_users=Count(
                "id", filter=Q(
                    push_devices__is_active=True,
                    push_devices__platform=PushDevice.PLATFORM_IOS,
                ), distinct=True,
            ),
        )
        coverage["users_without_registered_devices"] = (
            coverage["eligible_users"] - coverage["users_with_registered_devices"]
        )
        return Response(
            {
                "summary": {
                    **registrations,
                    **coverage,
                    **PushDelivery.objects.aggregate(**self._delivery_counts()),
                    "delivery_errors": list(
                        PushDelivery.objects.filter(status__in=["failed", "unknown"])
                        .exclude(last_error="")
                        .values("platform", "last_error")
                        .annotate(total=Count("id"))
                        .order_by("-total", "platform", "last_error")[:10]
                    ),
                },
                "results": AdminPushBroadcastSerializer(
                    broadcasts,
                    many=True,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        serializer = AdminPushBroadcastCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        audience = payload["audience"]
        delivery_type = payload["delivery_type"]
        selected_user_ids = payload.get("user_ids", [])
        listing = payload.get("listing")

        users = (
            User.objects
            .filter(is_active=True, is_banned=False)
            .select_related("profile")
            .order_by("id")
        )
        push_platform = None
        if audience == AdminPushBroadcast.AUDIENCE_ANDROID:
            push_platform = PushDevice.PLATFORM_ANDROID
            users = users.filter(
                push_devices__is_active=True,
                push_devices__platform=push_platform,
            ).distinct()
        elif audience == AdminPushBroadcast.AUDIENCE_IOS:
            push_platform = PushDevice.PLATFORM_IOS
            users = users.filter(
                push_devices__is_active=True,
                push_devices__platform=push_platform,
            ).distinct()
        elif audience == AdminPushBroadcast.AUDIENCE_SELECTED:
            users = users.filter(id__in=selected_user_ids)

        user_list = list(users)
        if listing is not None:
            user_list = [
                user for user in user_list
                if not user.is_frozen and (
                    getattr(getattr(user, "profile", None), "notification_preferences", {}) or {}
                ).get("new_ads", True) is not False
            ]
        if delivery_type == AdminPushBroadcast.DELIVERY_MARKETING:
            user_list = [
                user
                for user in user_list
                if (
                    getattr(user.profile, "notification_preferences", {}) or {}
                ).get("marketing", False)
            ]

        action_url = payload.get("action_url") or "qot://notifications"
        with transaction.atomic():
            admin_broadcast = AdminPushBroadcast.objects.create(
                created_by=request.user,
                title=payload["title"],
                message=payload["message"],
                audience=audience,
                delivery_type=delivery_type,
                action_url=action_url,
                image=(
                    optimize_push_image(payload["image"])
                    if payload.get("image")
                    else None
                ),
                selected_user_ids=selected_user_ids,
                matched_users=len(user_list),
            )
            image_url = (
                request.build_absolute_uri(admin_broadcast.image.url)
                if admin_broadcast.image
                else _listing_cover_url(listing)
            )
            notifications = Notification.objects.bulk_create(
                [
                    Notification(
                        user=user,
                        notification_type=(
                            Notification.TYPE_LISTING_PUBLISHED
                            if listing is not None
                            else Notification.TYPE_ANNOUNCEMENT
                        ),
                        title=admin_broadcast.title,
                        message=admin_broadcast.message,
                        action_url=admin_broadcast.action_url,
                        image_url=image_url,
                        listing=listing,
                    )
                    for user in user_list
                ],
                batch_size=500,
            )
            deliveries = queue_notifications_push(
                notifications,
                platform=push_platform,
                broadcast=admin_broadcast,
            )
            admin_broadcast.targeted_devices = len(deliveries)
            admin_broadcast.save(update_fields=["targeted_devices"])

        for notification in notifications:
            try:
                broadcast_notification(notification)
            except Exception:
                logger.exception(
                    "Unable to broadcast admin push notification %s",
                    notification.pk,
                )

        result = deliver_notifications_push(
            notifications,
            platform=push_platform,
            broadcast=admin_broadcast,
        )
        admin_broadcast.targeted_devices = result["targeted"]
        admin_broadcast.accepted_devices = result["accepted"]
        admin_broadcast.rejected_devices = result["rejected"]
        admin_broadcast.save(update_fields=[
            "targeted_devices",
            "accepted_devices",
            "rejected_devices",
        ])

        return Response(
            AdminPushBroadcastSerializer(
                self._broadcasts_with_delivery_counts().get(pk=admin_broadcast.pk),
                context={"request": request},
            ).data,
            status=status.HTTP_201_CREATED,
        )

class AdminBackupListCreateAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdministrator]

    def get(self, request):
        backups = list_backups()
        return Response(
            {"count": len(backups), "results": backups},
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        try:
            backup = create_backup(created_by=_backup_actor(request.user))
        except BackupBusyError as error:
            return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
        except BackupError:
            return Response(
                {"detail": "The database backup could not be created."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {"message": "Database backup created successfully.", "backup": backup},
            status=status.HTTP_201_CREATED,
        )


class AdminBackupDownloadAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdministrator]

    def get(self, request, filename):
        try:
            path = get_backup_path(filename)
        except BackupNotFoundError as error:
            return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)

        return FileResponse(
            path.open("rb"),
            as_attachment=True,
            filename=path.name,
            content_type="application/octet-stream",
        )


class AdminBackupRestoreAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdministrator]

    def post(self, request, filename):
        if request.data.get("confirmation") != "RESTORE":
            return Response(
                {"detail": 'Enter "RESTORE" to confirm this operation.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = restore_backup(
                filename,
                restored_by=_backup_actor(request.user),
            )
        except BackupNotFoundError as error:
            return Response({"detail": str(error)}, status=status.HTTP_404_NOT_FOUND)
        except BackupBusyError as error:
            return Response({"detail": str(error)}, status=status.HTTP_409_CONFLICT)
        except BackupError:
            return Response(
                {
                    "detail": (
                        "The restore operation failed. A safety backup was created "
                        "before restoration was attempted."
                    )
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "message": "Database restored successfully.",
                **result,
            },
            status=status.HTTP_200_OK,
        )

class AdminDashboardAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get(self, request):
        users = User.objects.all()
        listings = Listing.objects.exclude(status=Listing.STATUS_DELETED)
        reports = ListingReport.objects.all()
        payments = Payment.objects.all()

        paid_payments = payments.filter(status=Payment.STATUS_PAID)

        now = timezone.now()
        today = now.date()
        week_start = today - timezone.timedelta(days=today.weekday())
        month_start = today.replace(day=1)

        today_paid = paid_payments.filter(
            paid_at__date=today,
        )

        this_week_paid = paid_payments.filter(
            paid_at__date__gte=week_start,
        )

        this_month_paid = paid_payments.filter(
            paid_at__date__gte=month_start,
        )

        total_revenue = paid_payments.aggregate(
            total=Sum("amount"),
        )["total"] or 0

        featured_listing_revenue = paid_payments.filter(
            purpose=Payment.PURPOSE_FEATURED_LISTING,
        ).aggregate(
            total=Sum("amount"),
        )["total"] or 0

        boost_listing_revenue = paid_payments.filter(
            purpose=Payment.PURPOSE_BOOST_LISTING,
        ).aggregate(
            total=Sum("amount"),
        )["total"] or 0

        today_revenue = today_paid.aggregate(
            total=Sum("amount"),
        )["total"] or 0

        this_week_revenue = this_week_paid.aggregate(
            total=Sum("amount"),
        )["total"] or 0

        this_month_revenue = this_month_paid.aggregate(
            total=Sum("amount"),
        )["total"] or 0

        data = {
            "total_users": users.count(),
            "normal_users": users.filter(role=User.ROLE_USER).count(),
            "admin_users": users.filter(role=User.ROLE_ADMIN).count(),
            "moderator_users": users.filter(role=User.ROLE_MODERATOR).count(),
            "banned_users": users.filter(is_banned=True).count(),

            "total_listings": listings.count(),
            "active_listings": listings.filter(
                status=Listing.STATUS_ACTIVE,
            ).count(),
            
            "pending_listings": listings.filter(
                status=Listing.STATUS_PENDING,
            ).count(),
            "rejected_listings": listings.filter(
                status=Listing.STATUS_REJECTED,
            ).count(),
            "sold_listings": listings.filter(
                status=Listing.STATUS_SOLD,
            ).count(),
            "expired_listings": listings.filter(
                status=Listing.STATUS_EXPIRED,
            ).count(),
            "unavailable_listings": listings.filter(
                status=Listing.STATUS_UNAVAILABLE,
            ).count(),

            "total_reports": reports.count(),
            "unresolved_reports": reports.filter(
                is_resolved=False,
            ).count(),
            "resolved_reports": reports.filter(
                is_resolved=True,
            ).count(),

            "total_payments": payments.count(),
            "pending_payments": payments.filter(
                status=Payment.STATUS_PENDING,
            ).count(),
            "paid_payments": payments.filter(
                status=Payment.STATUS_PAID,
            ).count(),
            "failed_payments": payments.filter(
                status=Payment.STATUS_FAILED,
            ).count(),

            "total_revenue": total_revenue,
            "featured_listing_revenue": featured_listing_revenue,
            "boost_listing_revenue": boost_listing_revenue,

            "today_revenue": today_revenue,
            "this_week_revenue": this_week_revenue,
            "this_month_revenue": this_month_revenue,

            "today_paid_payments": today_paid.count(),
            "this_week_paid_payments": this_week_paid.count(),
            "this_month_paid_payments": this_month_paid.count(),
        }

        serializer = AdminDashboardSerializer(data)

        return Response(serializer.data, status=status.HTTP_200_OK)
    


class PendingListingListAPIView(generics.ListAPIView):
    serializer_class = AdminListingSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            Listing.objects
            .filter(status=Listing.STATUS_PENDING)
            .select_related(
                "seller",
                "category",
                "category__parent",
                "city",
                "city__region",
                "area",
            )
            .prefetch_related("images")
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        seller = self.request.query_params.get("seller")
        category = self.request.query_params.get("category")
        city = self.request.query_params.get("city")
        area = self.request.query_params.get("area")

        if search:
            queryset = queryset.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(seller__full_name__icontains=search)
                | Q(seller__phone__icontains=search)
                | Q(city__name__icontains=search)
                | Q(area__name__icontains=search)
            )

        if seller:
            queryset = queryset.filter(seller_id=seller)

        if category:
            queryset = queryset.filter(
                Q(category__slug=category)
                | Q(category__parent__slug=category)
            )

        if city:
            queryset = queryset.filter(city__slug=city)

        if area:
            queryset = queryset.filter(area__slug=area)

        return queryset.distinct()


class AdminListingListAPIView(generics.ListAPIView):
    serializer_class = AdminListingSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            Listing.objects
            .exclude(status=Listing.STATUS_DELETED)
            .select_related(
                "seller",
                "category",
                "category__parent",
                "city",
                "city__region",
                "area",
            )
            .prefetch_related("images")
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        status_param = self.request.query_params.get("status")
        seller = self.request.query_params.get("seller")
        category = self.request.query_params.get("category")
        city = self.request.query_params.get("city")
        area = self.request.query_params.get("area")
        is_featured = self.request.query_params.get("is_featured")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(seller__full_name__icontains=search)
                | Q(seller__phone__icontains=search)
                | Q(city__name__icontains=search)
                | Q(area__name__icontains=search)
            )

        if status_param:
            queryset = queryset.filter(status=status_param)

        if seller:
            queryset = queryset.filter(seller_id=seller)

        if category:
            queryset = queryset.filter(
                Q(category__slug=category)
                | Q(category__parent__slug=category)
            )

        if city:
            queryset = queryset.filter(city__slug=city)

        if area:
            queryset = queryset.filter(area__slug=area)

        if is_featured == "true":
            queryset = queryset.filter(is_featured=True)

        if is_featured == "false":
            queryset = queryset.filter(is_featured=False)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset.distinct()


class AdminListingDetailAPIView(generics.RetrieveUpdateAPIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def get_serializer_class(self):
        if self.request.method in {"PUT", "PATCH"}:
            return AdminListingUpdateSerializer

        return AdminListingDetailSerializer

    def get_queryset(self):
        return (
            Listing.objects
            .select_related(
                "seller",
                "seller__profile",
                "category",
                "category__parent",
                "city",
                "city__region",
                "area",
            )
            .prefetch_related(
                "images",
                "attributes",
                "attributes__category_filter__options",
                "reports",
            )
        )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        listing = self.get_object()

        if listing.status == Listing.STATUS_DELETED:
            return Response(
                {"detail": "Deleted listings cannot be edited."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(
            listing,
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        listing.refresh_from_db()

        return Response(
            AdminListingDetailSerializer(
                listing,
                context={"request": request},
            ).data,
            status=status.HTTP_200_OK,
        )

class ApproveListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if listing.status == Listing.STATUS_ACTIVE:
            return Response({
                "message": "Listing is already approved.",
                "listing": AdminListingSerializer(listing).data,
            })

        previously_announced = ListingPublication.objects.filter(listing=listing).exists()
        listing.status = Listing.STATUS_ACTIVE
        listing.rejection_reason = ""
        listing.review_submission_type = Listing.REVIEW_NEW
        listing.review_original_snapshot = {}
        listing.save(update_fields=[
            "status",
            "rejection_reason",
            "review_submission_type",
            "review_original_snapshot",
            "updated_at",
        ])

        if previously_announced:
            create_listing_approved_notification(listing)
        calculate_user_trust_score(listing.seller)
        transaction.on_commit(
            lambda: notify_saved_search_matches_for_listing(listing),
            robust=True,
        )

        return Response(
            {
                "message": "Listing approved successfully.",
                "listing": AdminListingSerializer(listing).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminRenewListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = RenewListingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        days = serializer.validated_data["days"]

        now = timezone.now()
        has_expired = (
            listing.status == Listing.STATUS_EXPIRED
            or (
                listing.status == Listing.STATUS_ACTIVE
                and listing.expires_at is not None
                and listing.expires_at <= now
            )
        )

        if not has_expired:
            return Response(
                {
                    "detail": (
                        "Only an expired ad can be renewed. Active ads must reach "
                        "their expiry time first."
                    ),
                    "expires_at": listing.expires_at,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        listing.status = Listing.STATUS_ACTIVE
        listing.expires_at = now + timedelta(days=days)
        listing.sold_at = None
        listing.save(
            update_fields=[
                "status",
                "expires_at",
                "sold_at",
                "updated_at",
            ]
        )

        notify_saved_search_matches_for_listing(listing)

        return Response(
            {
                "message": (
                    f"Listing renewed successfully for {days} "
                    f"day{'s' if days != 1 else ''}."
                ),
                "renewal_days": days,
                "listing": AdminListingSerializer(
                    listing,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


class RejectListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ListingRejectSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        listing.status = Listing.STATUS_REJECTED
        listing.rejection_reason = serializer.validated_data["rejection_reason"]
        listing.is_featured = False
        listing.featured_until = None
        listing.save(
            update_fields=[
                "status",
                "rejection_reason",
                "is_featured",
                "featured_until",
                "updated_at",
            ]
        )

        _finish_listing_rejection(listing)

        return Response(
            {
                "message": "Listing rejected successfully.",
                "listing": AdminListingSerializer(listing).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminListingImageDetailAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def _objects(self, pk, image_id):
        listing = Listing.objects.get(pk=pk)
        image = listing.images.get(pk=image_id)
        return listing, image

    def patch(self, request, pk, image_id):
        try:
            _, image = self._objects(pk, image_id)
        except (Listing.DoesNotExist, ListingImage.DoesNotExist):
            return Response(
                {"detail": "Ad photo not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        crop_upload = request.FILES.get("crop_image")
        if not crop_upload:
            return Response(
                {"detail": "Admins may crop an existing photo but cannot replace or upload one."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ListingImageSerializer(
            data={"image": crop_upload},
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        variants = generate_listing_crop_variants(
            serializer.validated_data["image"]
        )
        old_names = [
            field.name
            for field in (image.card_image, image.social_image)
            if field and field.name
        ]
        image.card_image = variants.card
        image.social_image = variants.social
        image.is_watermarked = True
        image.save(update_fields=["card_image", "social_image", "is_watermarked"])

        retained = {image.card_image.name, image.social_image.name}
        for name in old_names:
            if name and name not in retained:
                default_storage.delete(name)

        return Response(
            ListingImageSerializer(image, context={"request": request}).data
        )

    def delete(self, request, pk, image_id):
        try:
            listing, image = self._objects(pk, image_id)
        except (Listing.DoesNotExist, ListingImage.DoesNotExist):
            return Response(
                {"detail": "Ad photo not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        was_primary = image.is_primary
        delete_listing_image_files(image)
        image.delete()

        remaining = list(listing.images.order_by("sort_order", "id"))
        if remaining:
            for index, item in enumerate(remaining):
                item.sort_order = index
                item.is_primary = item.is_primary or (was_primary and index == 0)
            if not any(item.is_primary for item in remaining):
                remaining[0].is_primary = True
            ListingImage.objects.bulk_update(remaining, ["sort_order", "is_primary"])

        return Response({"message": "Ad photo deleted successfully."})


class AdminListingImageReorderAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Ad not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        image_ids = request.data.get("image_ids")
        try:
            normalized_ids = [int(image_id) for image_id in image_ids]
        except (TypeError, ValueError):
            return Response(
                {"detail": "Provide the complete photo order."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        current_ids = list(listing.images.values_list("id", flat=True))
        if (
            not normalized_ids
            or len(normalized_ids) != len(set(normalized_ids))
            or set(normalized_ids) != set(current_ids)
        ):
            return Response(
                {"detail": "Photo order must include every ad photo exactly once."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        images = {image.id: image for image in listing.images.all()}
        for index, image_id in enumerate(normalized_ids):
            images[image_id].sort_order = index
            images[image_id].is_primary = index == 0
        ListingImage.objects.bulk_update(images.values(), ["sort_order", "is_primary"])

        return Response(
            {
                "message": "Photo order updated successfully.",
                "image_ids": normalized_ids,
                "primary_image_id": normalized_ids[0],
            }
        )

class FeatureListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = FeatureListingSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        if listing.status != Listing.STATUS_ACTIVE:
            return Response(
                {"detail": "Only approved active listings can be featured."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        days = serializer.validated_data["days"]

        listing.is_featured = True
        listing.featured_until = timezone.now() + timedelta(days=days)
        listing.save(update_fields=["is_featured", "featured_until", "updated_at"])

        return Response(
            {
                "message": "Listing featured successfully.",
                "listing": AdminListingSerializer(listing).data,
            },
            status=status.HTTP_200_OK,
        )


class DeleteListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if listing.status == Listing.STATUS_DELETED:
            return Response(
                {"detail": "This listing has already been deleted."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ListingDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        deletion_reason = serializer.validated_data["deletion_reason"]

        with transaction.atomic():
            listing.status = Listing.STATUS_DELETED
            listing.is_featured = False
            listing.featured_until = None
            listing.save(
                update_fields=[
                    "status",
                    "is_featured",
                    "featured_until",
                    "updated_at",
                ]
            )
            create_listing_deleted_notification(listing, deletion_reason)

        calculate_user_trust_score(listing.seller)

        return Response(
            {
                "message": "Listing deleted and the seller was notified.",
                "listing": AdminListingDetailSerializer(
                    listing,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


class UnfeatureListingAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            listing = Listing.objects.get(pk=pk)
        except Listing.DoesNotExist:
            return Response(
                {"detail": "Listing not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        listing.is_featured = False
        listing.featured_until = None
        listing.save(update_fields=["is_featured", "featured_until", "updated_at"])

        return Response(
            {
                "message": "Listing unfeatured successfully.",
                "listing": AdminListingSerializer(listing).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminUserListAPIView(generics.ListAPIView):
    serializer_class = AdminUserSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    @staticmethod
    def contact_verification_queries():
        # Match User.email_verified / User.phone_verified exactly: timestamps
        # alone do not verify a missing or empty contact value.
        return {
            "email_verified": Q(email__isnull=False, email_verified_at__isnull=False) & ~Q(email=""),
            "phone_verified": Q(phone__isnull=False, phone_verified_at__isnull=False) & ~Q(phone=""),
        }

    def get_queryset(self):
        queryset = User.objects.select_related("profile").order_by("-date_joined")

        search = self.request.query_params.get("search")
        role = self.request.query_params.get("role")
        is_banned = self.request.query_params.get("is_banned")
        is_verified = self.request.query_params.get("is_verified")

        if search:
            queryset = queryset.filter(
                Q(full_name__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
            )

        if role:
            queryset = queryset.filter(role=role)

        if is_banned == "true":
            queryset = queryset.filter(is_banned=True)

        if is_banned == "false":
            queryset = queryset.filter(is_banned=False)

        if is_verified == "true":
            queryset = queryset.filter(is_verified=True)

        if is_verified == "false":
            queryset = queryset.filter(is_verified=False)

        for field, verified_query in self.contact_verification_queries().items():
            selected = self.request.query_params.get(field)
            if selected == "true":
                queryset = queryset.filter(verified_query)
            elif selected == "false":
                queryset = queryset.exclude(verified_query)

        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        contact_queries = self.contact_verification_queries()
        summary = queryset.aggregate(
            total=Count("id"),
            verified=Count("id", filter=Q(is_verified=True)),
            email_verified=Count("id", filter=contact_queries["email_verified"]),
            phone_verified=Count("id", filter=contact_queries["phone_verified"]),
            banned=Count("id", filter=Q(is_banned=True)),
            staff=Count(
                "id",
                filter=Q(role__in=[User.ROLE_ADMIN, User.ROLE_MODERATOR]),
            ),
        )
        page = self.paginate_queryset(queryset)

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data["summary"] = summary
            return response

        serializer = self.get_serializer(queryset, many=True)
        return Response({"results": serializer.data, "summary": summary})


class AdminUserDetailAPIView(generics.RetrieveAPIView):
    serializer_class = AdminUserDetailSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def get_queryset(self):
        return User.objects.select_related("profile")

    def patch(self, request, *args, **kwargs):
        if not (
            request.user.is_superuser
            or request.user.role == User.ROLE_ADMIN
        ):
            return Response(
                {"detail": "Only administrators can edit user accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user = self.get_object()

        if user.is_superuser and not request.user.is_superuser:
            return Response(
                {"detail": "Only a superuser can edit another superuser account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = AdminUserUpdateSerializer(
            user,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        calculate_user_trust_score(user)

        return Response(
            {
                "message": "User account updated successfully.",
                "user": AdminUserDetailSerializer(
                    user,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )
    

class BanUserAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response(
                {"detail": "User not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user == request.user:
            return Response(
                {"detail": "You cannot ban your own account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        requester_is_admin = (
            request.user.is_superuser
            or request.user.role == User.ROLE_ADMIN
        )

        if user.is_superuser and not request.user.is_superuser:
            return Response(
                {"detail": "Only a superuser can restrict a superuser account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if (
            user.role in {User.ROLE_ADMIN, User.ROLE_MODERATOR}
            and not requester_is_admin
        ):
            return Response(
                {"detail": "Only administrators can restrict staff accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if (
            user.role == User.ROLE_ADMIN
            and user.is_active
            and not user.is_banned
            and User.objects.filter(
                role=User.ROLE_ADMIN,
                is_active=True,
                is_banned=False,
            ).count() <= 1
        ):
            return Response(
                {"detail": "The platform must retain at least one active administrator."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = UserBanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user.is_banned = True
        user.banned_reason = serializer.validated_data.get("banned_reason", "")
        user.save(update_fields=["is_banned", "banned_reason", "updated_at"])
        calculate_user_trust_score(user)

        return Response(
            {
                "message": "User banned successfully.",
                "user": AdminUserSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


class UnbanUserAPIView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsAdminOrModerator]

    def post(self, request, pk):
        try:
            user = User.objects.get(pk=pk)
        except User.DoesNotExist:
            return Response(
                {"detail": "User not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if (
            user.is_superuser
            and not request.user.is_superuser
        ):
            return Response(
                {"detail": "Only a superuser can restore a superuser account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if (
            user.role in {User.ROLE_ADMIN, User.ROLE_MODERATOR}
            and not (
                request.user.is_superuser
                or request.user.role == User.ROLE_ADMIN
            )
        ):
            return Response(
                {"detail": "Only administrators can restore staff accounts."},
                status=status.HTTP_403_FORBIDDEN,
            )

        user.is_banned = False
        user.banned_reason = ""
        user.save(update_fields=["is_banned", "banned_reason", "updated_at"])

        return Response(
            {
                "message": "User unbanned successfully.",
                "user": AdminUserSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )

class AdminPaymentListAPIView(generics.ListAPIView):
    serializer_class = AdminPaymentSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            Payment.objects
            .select_related("user", "listing", "package")
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        status_param = self.request.query_params.get("status")
        purpose = self.request.query_params.get("purpose")
        user = self.request.query_params.get("user")
        listing = self.request.query_params.get("listing")
        payment_method = self.request.query_params.get("payment_method")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(provider_reference__icontains=search)
                | Q(user__full_name__icontains=search)
                | Q(user__phone__icontains=search)
                | Q(user__email__icontains=search)
                | Q(listing__title__icontains=search)
            )

        if status_param:
            queryset = queryset.filter(status=status_param)

        if purpose:
            queryset = queryset.filter(purpose=purpose)

        if user:
            queryset = queryset.filter(user_id=user)

        if listing:
            queryset = queryset.filter(listing_id=listing)

        if payment_method:
            queryset = queryset.filter(payment_method=payment_method)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset.distinct()

class AdminMarkPaymentPaidAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            payment = Payment.objects.select_related(
                "listing",
                "package",
                "user",
            ).get(pk=pk)
        except Payment.DoesNotExist:
            return Response(
                {"detail": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if payment.status == Payment.STATUS_PAID:
            return Response(
                {"detail": "This payment is already marked as paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if payment.status == Payment.STATUS_CANCELLED:
            return Response(
                {"detail": "Cancelled payments cannot be marked as paid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AdminMarkPaymentPaidSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        payment.status = Payment.STATUS_PAID
        payment.provider_reference = serializer.validated_data.get(
            "provider_reference",
            "",
        )
        payment.notes = serializer.validated_data.get("notes", "")
        payment.paid_at = timezone.now()
        payment.save(
            update_fields=[
                "status",
                "provider_reference",
                "notes",
                "paid_at",
                "updated_at",
            ]
        )

        if (
            payment.purpose == Payment.PURPOSE_FEATURED_LISTING
            and payment.listing is not None
        ):
            duration_days = 7

            if payment.package:
                duration_days = payment.package.duration_days

            payment.listing.is_featured = True
            payment.listing.featured_until = timezone.now() + timedelta(
                days=duration_days,
            )
            payment.listing.save(
                update_fields=[
                    "is_featured",
                    "featured_until",
                    "updated_at",
                ]
            )

        create_payment_paid_notification(payment)

        return Response(
            {
                "message": "Payment marked as paid successfully.",
                "payment": AdminPaymentSerializer(payment).data,
            },
            status=status.HTTP_200_OK,
        )





class AdminMarkPaymentFailedAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            payment = Payment.objects.select_related(
                "user",
                "listing",
            ).get(pk=pk)
        except Payment.DoesNotExist:
            return Response(
                {"detail": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if payment.status == Payment.STATUS_PAID:
            return Response(
                {"detail": "Paid payments cannot be marked as failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if payment.status == Payment.STATUS_CANCELLED:
            return Response(
                {"detail": "Cancelled payments cannot be marked as failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AdminMarkPaymentFailedSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        payment.status = Payment.STATUS_FAILED
        payment.notes = serializer.validated_data.get("notes", "")
        payment.save(update_fields=["status", "notes", "updated_at"])

        create_payment_failed_notification(payment)

        return Response(
            {
                "message": "Payment marked as failed.",
                "payment": AdminPaymentSerializer(payment).data,
            },
            status=status.HTTP_200_OK,
        )





class AdminCancelPaymentAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            payment = Payment.objects.select_related(
                "user",
                "listing",
            ).get(pk=pk)
        except Payment.DoesNotExist:
            return Response(
                {"detail": "Payment not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if payment.status == Payment.STATUS_PAID:
            return Response(
                {"detail": "Paid payments cannot be cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if payment.status == Payment.STATUS_CANCELLED:
            return Response(
                {"detail": "This payment is already cancelled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = AdminCancelPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        payment.status = Payment.STATUS_CANCELLED
        payment.notes = serializer.validated_data.get("notes", "")
        payment.save(update_fields=["status", "notes", "updated_at"])

        return Response(
            {
                "message": "Payment cancelled successfully.",
                "payment": AdminPaymentSerializer(payment).data,
            },
            status=status.HTTP_200_OK,
        ) 
    
    

class AdminPromotionPackageListCreateAPIView(generics.ListCreateAPIView):
    serializer_class = AdminPromotionPackageSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = PromotionPackage.objects.all().order_by(
            "sort_order",
            "price",
            "name",
        )

        package_type = self.request.query_params.get("package_type")
        is_active = self.request.query_params.get("is_active")

        if package_type:
            queryset = queryset.filter(package_type=package_type)

        if is_active == "true":
            queryset = queryset.filter(is_active=True)

        if is_active == "false":
            queryset = queryset.filter(is_active=False)

        return queryset


class AdminPromotionPackageDetailAPIView(generics.RetrieveUpdateAPIView):
    serializer_class = AdminPromotionPackageSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    queryset = PromotionPackage.objects.all()



class AdminSellerReviewListAPIView(generics.ListAPIView):
    serializer_class = AdminSellerReviewSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            SellerReview.objects
            .select_related(
                "reviewer",
                "seller",
                "listing",
            )
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        rating = self.request.query_params.get("rating")
        seller = self.request.query_params.get("seller")
        reviewer = self.request.query_params.get("reviewer")
        listing = self.request.query_params.get("listing")
        is_visible = self.request.query_params.get("is_visible")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(comment__icontains=search)
                | Q(seller__full_name__icontains=search)
                | Q(seller__phone__icontains=search)
                | Q(reviewer__full_name__icontains=search)
                | Q(reviewer__phone__icontains=search)
                | Q(listing__title__icontains=search)
            )

        if rating:
            queryset = queryset.filter(rating=rating)

        if seller:
            queryset = queryset.filter(seller_id=seller)

        if reviewer:
            queryset = queryset.filter(reviewer_id=reviewer)

        if listing:
            queryset = queryset.filter(listing_id=listing)

        if is_visible == "true":
            queryset = queryset.filter(is_visible=True)

        if is_visible == "false":
            queryset = queryset.filter(is_visible=False)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset.distinct()


class AdminHideSellerReviewAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            review = SellerReview.objects.select_related("seller").get(pk=pk)
        except SellerReview.DoesNotExist:
            return Response(
                {"detail": "Review not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not review.is_visible:
            return Response(
                {"detail": "This review is already hidden."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        review.is_visible = False
        review.save(update_fields=["is_visible", "updated_at"])

        calculate_user_trust_score(review.seller)

        return Response(
            {
                "message": "Review hidden successfully.",
                "review": AdminSellerReviewSerializer(review).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminShowSellerReviewAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            review = SellerReview.objects.select_related("seller").get(pk=pk)
        except SellerReview.DoesNotExist:
            return Response(
                {"detail": "Review not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if review.is_visible:
            return Response(
                {"detail": "This review is already visible."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        review.is_visible = True
        review.save(update_fields=["is_visible", "updated_at"])

        calculate_user_trust_score(review.seller)

        return Response(
            {
                "message": "Review shown successfully.",
                "review": AdminSellerReviewSerializer(review).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminChatReportListAPIView(generics.ListAPIView):
    serializer_class = AdminChatReportSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            ChatReport.objects
            .select_related(
                "thread",
                "thread__listing",
                "reporter",
                "reported_user",
                "resolved_by",
            )
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        reason = self.request.query_params.get("reason")
        is_resolved = self.request.query_params.get("is_resolved")
        reporter = self.request.query_params.get("reporter")
        reported_user = self.request.query_params.get("reported_user")
        thread = self.request.query_params.get("thread")
        listing = self.request.query_params.get("listing")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(description__icontains=search)
                | Q(reporter__full_name__icontains=search)
                | Q(reporter__phone__icontains=search)
                | Q(reported_user__full_name__icontains=search)
                | Q(reported_user__phone__icontains=search)
                | Q(thread__listing__title__icontains=search)
            )

        if reason:
            queryset = queryset.filter(reason=reason)

        if is_resolved == "true":
            queryset = queryset.filter(is_resolved=True)

        if is_resolved == "false":
            queryset = queryset.filter(is_resolved=False)

        if reporter:
            queryset = queryset.filter(reporter_id=reporter)

        if reported_user:
            queryset = queryset.filter(reported_user_id=reported_user)

        if thread:
            queryset = queryset.filter(thread_id=thread)

        if listing:
            queryset = queryset.filter(thread__listing_id=listing)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset.distinct()


class AdminChatReportDetailAPIView(generics.RetrieveAPIView):
    serializer_class = AdminChatReportSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    queryset = (
        ChatReport.objects
        .select_related(
            "thread",
            "thread__listing",
            "reporter",
            "reported_user",
            "resolved_by",
        )
    )


class ResolveChatReportAPIView(APIView):
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def post(self, request, pk):
        try:
            report = ChatReport.objects.select_related(
                "thread",
                "thread__listing",
                "reporter",
                "reported_user",
                "resolved_by",
            ).get(pk=pk)
        except ChatReport.DoesNotExist:
            return Response(
                {"detail": "Chat report not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if report.is_resolved:
            return Response(
                {"detail": "This chat report is already resolved."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = ResolveChatReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        note = serializer.validated_data.get("note", "")

        if note:
            if report.description:
                report.description = f"{report.description}\n\nAdmin note: {note}"
            else:
                report.description = f"Admin note: {note}"

        report.is_resolved = True
        report.resolved_by = request.user
        report.resolved_at = timezone.now()

        report.save(
            update_fields=[
                "description",
                "is_resolved",
                "resolved_by",
                "resolved_at",
            ]
        )
        create_chat_report_resolved_notification(report, note)

        return Response(
            {
                "message": "Chat report resolved successfully.",
                "report": AdminChatReportSerializer(report).data,
            },
            status=status.HTTP_200_OK,
        )


class AdminChatBlockListAPIView(generics.ListAPIView):
    serializer_class = AdminChatBlockSerializer
    permission_classes = [
        permissions.IsAuthenticated,
        IsAdminOrModerator,
    ]

    def get_queryset(self):
        queryset = (
            ChatBlock.objects
            .select_related(
                "blocker",
                "blocked_user",
                "thread",
                "thread__listing",
            )
            .order_by("-created_at")
        )

        search = self.request.query_params.get("search")
        blocker = self.request.query_params.get("blocker")
        blocked_user = self.request.query_params.get("blocked_user")
        thread = self.request.query_params.get("thread")
        listing = self.request.query_params.get("listing")
        is_active = self.request.query_params.get("is_active")
        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        if search:
            queryset = queryset.filter(
                Q(reason__icontains=search)
                | Q(blocker__full_name__icontains=search)
                | Q(blocker__phone__icontains=search)
                | Q(blocked_user__full_name__icontains=search)
                | Q(blocked_user__phone__icontains=search)
                | Q(thread__listing__title__icontains=search)
            )

        if blocker:
            queryset = queryset.filter(blocker_id=blocker)

        if blocked_user:
            queryset = queryset.filter(blocked_user_id=blocked_user)

        if thread:
            queryset = queryset.filter(thread_id=thread)

        if listing:
            queryset = queryset.filter(thread__listing_id=listing)

        if is_active == "true":
            queryset = queryset.filter(is_active=True)

        if is_active == "false":
            queryset = queryset.filter(is_active=False)

        if date_from:
            queryset = queryset.filter(created_at__date__gte=date_from)

        if date_to:
            queryset = queryset.filter(created_at__date__lte=date_to)

        return queryset.distinct()
