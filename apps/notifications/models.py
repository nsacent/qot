from django.conf import settings
from django.db import models


class Notification(models.Model):
    TYPE_MESSAGE = "message"
    TYPE_LISTING_APPROVED = "listing_approved"
    TYPE_LISTING_REJECTED = "listing_rejected"
    TYPE_LISTING_DELETED = "listing_deleted"
    TYPE_LISTING_EXPIRED = "listing_expired"
    TYPE_LISTING_PUBLISHED = "listing_published"
    TYPE_LISTING_ENGAGEMENT = "listing_engagement"
    TYPE_FAVORITE = "favorite"
    TYPE_FOLLOW = "follow"
    TYPE_REVIEW = "review"
    TYPE_OFFER = "offer"
    TYPE_REPORT = "report"
    TYPE_ANNOUNCEMENT = "announcement"
    TYPE_SYSTEM = "system"

    TYPE_CHOICES = [
        (TYPE_MESSAGE, "New Message"),
        (TYPE_LISTING_APPROVED, "Ad Approved"),
        (TYPE_LISTING_REJECTED, "Ad Rejected"),
        (TYPE_LISTING_DELETED, "Ad Removed"),
        (TYPE_LISTING_EXPIRED, "Ad Expired"),
        (TYPE_LISTING_PUBLISHED, "New Ad"),
        (TYPE_LISTING_ENGAGEMENT, "Ad Activity"),
        (TYPE_FAVORITE, "Ad Saved"),
        (TYPE_FOLLOW, "New Follower"),
        (TYPE_REVIEW, "New Review"),
        (TYPE_OFFER, "Offer Update"),
        (TYPE_REPORT, "Report Update"),
        (TYPE_ANNOUNCEMENT, "QOT Announcement"),
        (TYPE_SYSTEM, "System"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )

    notification_type = models.CharField(
        max_length=50,
        choices=TYPE_CHOICES,
        db_index=True,
    )

    title = models.CharField(max_length=150)
    message = models.TextField()

    listing = models.ForeignKey(
        "listings.Listing",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="notifications",
    )

    chat_thread = models.ForeignKey(
        "chats.ChatThread",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="notifications",
    )

    action_url = models.CharField(max_length=500, blank=True)
    image_url = models.URLField(max_length=1000, blank=True)
    # Null for ordinary notifications; unique keys make repeated event requests safe.
    dedupe_key = models.CharField(max_length=255, unique=True, null=True, blank=True)

    is_read = models.BooleanField(default=False, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "is_read"]),
            models.Index(fields=["user", "created_at"]),
            models.Index(fields=["notification_type"]),
        ]

    def __str__(self):
        return f"{self.user} - {self.title}"


class ListingPublication(models.Model):
    """A durable first-publication receipt independent of mutable ad fields."""

    listing = models.OneToOneField(
        "listings.Listing",
        on_delete=models.CASCADE,
        related_name="publication_receipt",
    )
    created_at = models.DateTimeField(auto_now_add=True)


class PushDevice(models.Model):
    PLATFORM_ANDROID = "android"
    PLATFORM_IOS = "ios"

    PLATFORM_CHOICES = [
        (PLATFORM_ANDROID, "Android"),
        (PLATFORM_IOS, "iOS"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_devices",
    )
    expo_push_token = models.CharField(max_length=255, unique=True)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES)
    device_id = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    last_registered_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-last_registered_at"]
        indexes = [
            models.Index(fields=["user", "is_active"]),
        ]

    def __str__(self):
        return f"{self.user} - {self.platform}"
