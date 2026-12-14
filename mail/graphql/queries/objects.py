"""Single objects by id, counts, presets and the kinds of provider."""

import strawberry
import strawberry_django
from kante.types import Info

from mail import enums, filters, models, presets, types
from mail import filters as filters_module
from mail.graphql.utils import get_or_404
from mail.scoping import for_org

__all__ = [
    "mail_account",
    "mail_provider",
    "provider_kinds",
    "mail_folder",
    "message",
    "thread",
    "outgoing_message",
    "mail_presets",
    "threads_count",
    "messages_count",
    "mail_changes_count",
    "task",
    "task_list",
    "tasks_count",
    "category",
    "anchor",
]


def threads_count(info: Info, filters: filters.ThreadFilter | None = None) -> int:
    """How many conversations match (the same filters as `threads`), e.g. for a list header."""
    rows = filters_module.without_retired(
        for_org(models.Thread, info),
        info,
        filters,
        filters_module.MAIL_PINS,
        "account__",
    )
    if filters is not None:
        rows = strawberry_django.filters.apply(filters, rows, info)
    return rows.count()


def messages_count(info: Info, filters: filters.MessageFilter | None = None) -> int:
    """How many messages match (the same filters as `messages`)."""
    rows = filters_module.without_retired(
        for_org(models.Message, info).filter(deleted_at=None),
        info,
        filters,
        filters_module.MAIL_PINS,
        "account__",
    )
    if filters is not None:
        rows = strawberry_django.filters.apply(filters, rows, info)
    return rows.count()


def mail_changes_count(
    info: Info, filters: filters.MailChangeFilter | None = None
) -> int:
    """How many queued changes match (the same filters as `mailChanges`), e.g. for a badge or a list header."""
    rows = for_org(models.MailChange, info)
    if filters is not None:
        rows = strawberry_django.filters.apply(filters, rows, info)
    return rows.count()


def mail_account(info: Info, id: strawberry.ID) -> types.MailAccount:
    return get_or_404(models.MailAccount, info, id)  # type: ignore[return-value]


def mail_provider(info: Info, id: strawberry.ID) -> types.MailProvider:
    return get_or_404(models.MailProvider, info, id)  # type: ignore[return-value]


def provider_kinds(info: Info) -> list[types.ProviderKind]:
    """The kinds of provider this server can run, each with what it can do."""
    return [types.provider_kind(kind) for kind in models.Provider.values]


def mail_folder(info: Info, id: strawberry.ID) -> types.MailFolder:
    return get_or_404(models.MailFolder, info, id)  # type: ignore[return-value]


def message(info: Info, id: strawberry.ID) -> types.Message:
    return get_or_404(models.Message, info, id)  # type: ignore[return-value]


def thread(info: Info, id: strawberry.ID) -> types.Thread:
    return get_or_404(models.Thread, info, id)  # type: ignore[return-value]


def category(info: Info, id: strawberry.ID) -> types.Category:
    return get_or_404(models.Category, info, id)  # type: ignore[return-value]


def anchor(info: Info, id: strawberry.ID) -> types.Anchor:
    return get_or_404(models.Anchor, info, id)  # type: ignore[return-value]


def outgoing_message(info: Info, id: strawberry.ID) -> types.OutgoingMessage:
    return get_or_404(models.OutgoingMessage, info, id)  # type: ignore[return-value]


def _server(value: tuple[str, int, str] | None) -> types.ServerSettings | None:
    return (
        types.ServerSettings(
            host=value[0], port=value[1], security=enums.Security(value[2])
        )
        if value
        else None
    )


def mail_presets(
    info: Info, address: str | None = strawberry.UNSET
) -> list[types.MailPreset]:
    """Known providers' server settings; only the one matching ``address`` when it is given."""
    configured = set(
        for_org(models.MailProvider, info)
        .filter(enabled=True)
        .values_list("kind", flat=True)
    )
    chosen = presets.PRESETS
    if address:
        match = presets.for_address(address)
        chosen = (match,) if match else ()
    return [
        types.MailPreset(
            key=p.key,
            name=p.name,
            domains=list(p.domains),
            provider=enums.Provider(p.provider),
            imap=_server(p.imap),
            pop3=_server(p.pop3),
            smtp=_server(p.smtp),
            save_sent_copy=p.save_sent_copy,
            oauth=p.oauth,
            oauth_configured=p.oauth and p.provider in configured,
            note=p.note,
        )
        for p in chosen
    ]


def task(info: Info, id: strawberry.ID) -> types.Task:
    return get_or_404(models.Task, info, id)  # type: ignore[return-value]


def task_list(info: Info, id: strawberry.ID) -> types.TaskList:
    return get_or_404(models.TaskList, info, id)  # type: ignore[return-value]


def tasks_count(info: Info, filters: filters.TaskFilter | None = None) -> int:
    """How many of the caller's tasks match (the same filters as `tasks`)."""
    rows = for_org(models.Task, info)
    if filters is not None:
        rows = strawberry_django.filters.apply(filters, rows, info)
    return rows.count()
