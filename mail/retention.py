"""Trash and retirement: koherent's soft delete and archive, as kuvert uses them.

Trashed is a member's own setup: categories, task lists, tasks, and (admins) providers. Mail
never is: a message has its undo window and the server's Trash. A KEYWORD category reaches the
server only at its purge (:func:`mail.changes.purge_category`), so a restore has nothing to undo.
Links (a category's assignments, a task's conversations) stay until the purge; reads skip those
of a trashed parent.

A retired mailbox is archived: read-only (:func:`mail.accounts.ensure_writable`), out of lists,
never synced or pushed; its synced mail's stores go to the archive tier, and back when it is
reinstated.
"""

from typing import Any

from arkitekt_datalayer.tiers import StorageTier
from authentikate.strawberry.directives import AuthExtension, has_role
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Model, Q, QuerySet
from django.db.models.functions import Cast
from django.dispatch import receiver
from kante.errors import NotFound
from kante.types import Info
from koherent.archive import post_archive, post_unarchive
from koherent.models import Trash
from koherent.trash import post_restore, register_purger

from kuvert_server.contract import ADMIN
from mail import accounts, changes, models, overlay, storage
from mail.scoping import scope_queryset

#: What kuvert trashes; a provider only its admins.
TRASHABLE: tuple[type[Model], ...] = (
    models.Category,
    models.TaskList,
    models.Task,
    models.MailProvider,
)

#: deleteProvider's gate, which a provider's restore passes too.
_PROVIDER_ADMIN = AuthExtension(scopes=["kuvert_providers"], any_role_of=[ADMIN])

register_purger(models.Category, changes.purge_category)  # pyright: ignore[reportArgumentType] -- given Category rows only


@receiver(post_restore, sender=models.Category)
def _categories_back(rows: list[models.Category], **kwargs: Any) -> None:
    for category in rows:
        overlay.materialize_category(category)


def _synced_stores(retired: list[models.MailAccount]) -> Q:
    """The stores a sync wrote for ``retired`` (raw messages, attachments), but those mail of a mailbox in use sent."""
    ids = [a.pk for a in retired]
    sent = models.OutgoingMessage.attachments.through.objects.filter(
        outgoingmessage__account__archive__isnull=True
    ).values("bigfilestore_id")
    return (
        Q(id__in=models.Message.objects.filter(account_id__in=ids).values("raw_id"))
        | Q(
            id__in=models.Attachment.objects.filter(message__account_id__in=ids).values(
                "store_id"
            )
        )
    ) & ~Q(id__in=sent)


@receiver(post_archive, sender=models.MailAccount)
def _retired(rows: list[models.MailAccount], **kwargs: Any) -> None:
    storage.set_tier(_synced_stores(rows), StorageTier.ARCHIVE)


@receiver(post_unarchive, sender=models.MailAccount)
def _reinstated(rows: list[models.MailAccount], **kwargs: Any) -> None:
    storage.set_tier(_synced_stores(rows), StorageTier.HOT)


def _restorable(model: type[Model], info: Info) -> QuerySet:
    """Ids (as text, like a trash's ``root_id``) of ``model``'s rows, trashed too, the caller may delete."""
    rows = scope_queryset(model.all_objects.all(), info)  # type: ignore[attr-defined]
    return rows.annotate(key=Cast("pk", CharField())).values("key")


def may_restore(info: Info, found: Trash) -> None:
    """Who may delete a row may restore it: a provider its admins, the rest whoever sees it."""
    model = found.root_type.model_class()  # type: ignore[attr-defined]
    if model is models.MailProvider:
        _PROVIDER_ADMIN.check(info)
    if (
        model not in TRASHABLE
        or not _restorable(model, info).filter(key=found.root_id).exists()
    ):
        raise NotFound(f"Trash {found.pk} does not exist.")
    if model is models.Category:
        category = models.Category.all_objects.select_related("account")
        accounts.ensure_writable(category.get(pk=found.root_id).account)


def visible_trash(info: Info) -> QuerySet[Trash]:
    """The organization's trash the caller may restore, newest first."""
    q = Q()
    for model in TRASHABLE:
        if model is models.MailProvider and not has_role(info, ADMIN):
            continue
        q |= Q(
            root_type=ContentType.objects.get_for_model(model),
            root_id__in=_restorable(model, info),
        )
    return Trash.objects.filter(
        q, organization=info.context.request.organization
    ).order_by("-created_at")
