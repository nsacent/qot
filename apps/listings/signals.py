from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Listing


@receiver(post_save, sender=Listing, dispatch_uid="announce_first_listing_publication")
def announce_first_publication(sender, instance, raw=False, **kwargs):
    if raw or instance.status != Listing.STATUS_ACTIVE:
        return

    from apps.notifications.models import ListingPublication
    from apps.notifications.publication import announce_new_listing

    if ListingPublication.objects.filter(listing_id=instance.pk).exists():
        return

    transaction.on_commit(
        lambda listing_id=instance.pk: announce_new_listing(listing_id),
        robust=True,
    )
