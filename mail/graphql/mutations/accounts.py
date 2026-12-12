"""Linking mailboxes with a password (through an IMAP provider), changing, testing, sharing, syncing and removing them."""

import strawberry
from authentikate.models import Membership
from channels.db import database_sync_to_async
from django.db import transaction
from kante.errors import ValidationError
from kante.types import Info
from koherent.archive import archive, unarchive

from mail import changes, crypto, enums, models, presets, providers, storage, types
from mail.accounts import (
    ensure_writable,
    incoming_credentials,
    incoming_endpoint,
    smtp_credentials,
    smtp_endpoint,
)
from mail.channels import announce_changes
from mail.graphql.errors import translated
from mail.graphql.utils import aget_or_404, get_many, get_or_404, require_owner
from mail.protocols import net
from mail.protocols.clients import open_imap, open_pop3, open_smtp, pop3_capabilities
from mail.sync import in_worker, sync_account

__all__ = [
    "ServerInput",
    "check_server",
    "CreateMailAccountInput",
    "UpdateMailAccountInput",
    "ShareMailAccountInput",
    "UpdateMailFolderInput",
    "create_mail_account",
    "update_mail_account",
    "test_mail_account",
    "delete_mail_account",
    "share_mail_account",
    "update_mail_folder",
    "sync_mail_account",
    "retire_mail_account",
    "reinstate_mail_account",
]


@strawberry.input(description="Where a server is reached.")
class ServerInput:
    host: str
    port: int
    security: enums.Security = enums.Security.TLS


@strawberry.input(
    description="A mailbox to link with a username and (app) password, through one of the organization's IMAP providers. A provider with fixed servers takes only the login; otherwise servers default to the preset of the address's provider when there is one (`mailPresets`)."
)
class CreateMailAccountInput:
    provider: strawberry.ID = strawberry.field(
        description="The IMAP provider to link through (see `mailProviders`)."
    )
    email_address: str
    password: str = strawberry.field(
        description="The (app) password. Stored encrypted, never returned."
    )
    name: str | None = strawberry.field(
        default=None,
        description="A display name for the mailbox; the address by default.",
    )
    display_name: str | None = strawberry.field(
        default=None, description="The sender name of sent mail."
    )
    protocol: enums.Protocol | None = strawberry.field(
        default=None,
        description="How incoming mail is read: the provider's when it fixes the servers, else IMAP by default.",
    )
    incoming: ServerInput | None = strawberry.field(
        default=None,
        description="The IMAP or POP3 server; the preset's by default. Not with a provider that fixes the servers.",
    )
    smtp: ServerInput | None = strawberry.field(
        default=None,
        description="The SMTP server; the preset's by default. Without one the mailbox cannot send. Not with a provider that fixes the servers.",
    )
    username: str | None = strawberry.field(
        default=None, description="The login; the address by default."
    )
    smtp_username: str | None = strawberry.field(
        default=None, description="A separate SMTP login, if the server wants one."
    )
    smtp_password: str | None = strawberry.field(
        default=None, description="The separate SMTP password."
    )
    save_sent_copy: bool | None = strawberry.field(
        default=None,
        description="Append sent mail to the Sent folder; the provider's choice with fixed servers, else the preset's (off for Gmail/Microsoft).",
    )
    pop_leave_on_server: bool = strawberry.field(
        default=True, description="POP3: keep downloaded mail on the server."
    )
    visibility: enums.Visibility = enums.Visibility.PRIVATE


@strawberry.input(
    description="Changes to a mailbox; omitted fields stay as they are. Changing servers or credentials tests the login first. A mailbox whose provider fixes the servers keeps them (an admin changes them on the provider)."
)
class UpdateMailAccountInput:
    id: strawberry.ID
    name: str | None = strawberry.UNSET
    display_name: str | None = strawberry.UNSET
    password: str | None = strawberry.UNSET
    username: str | None = strawberry.UNSET
    incoming: ServerInput | None = strawberry.UNSET
    smtp: ServerInput | None = strawberry.UNSET
    smtp_username: str | None = strawberry.UNSET
    smtp_password: str | None = strawberry.UNSET
    save_sent_copy: bool | None = strawberry.UNSET
    pop_leave_on_server: bool | None = strawberry.UNSET
    enabled: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="False pauses the mailbox (DISABLED); true makes it ACTIVE again (after a successful login).",
    )
    push_seen: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="Push read/unread to the server. Off keeps it here; turning it on pushes what was kept.",
    )
    push_flagged: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="Push flagging to the server. Off keeps it here.",
    )
    push_keywords: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="Push keywords (KEYWORD categories) to the server. Off keeps them here.",
    )
    push_moves: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="Push moves and archiving. Off refuses moves (a folder only exists on the server).",
    )
    push_deletes: bool | None = strawberry.field(
        default=strawberry.UNSET,
        description="Push deletes. Off only hides deleted mail here.",
    )


PUSH_TOGGLES = (
    "push_seen",
    "push_flagged",
    "push_keywords",
    "push_moves",
    "push_deletes",
)


@strawberry.input(description="Who sees a mailbox.")
class ShareMailAccountInput:
    id: strawberry.ID
    visibility: enums.Visibility
    users: list[strawberry.ID] | None = strawberry.field(
        default=None,
        description="The members a SHARED mailbox is shared with (replaces the list). Must be members of the organization.",
    )


@strawberry.input(description="Changes to a folder.")
class UpdateMailFolderInput:
    id: strawberry.ID
    sync_enabled: bool = strawberry.field(
        description="Whether syncs read the folder. Turning it off keeps what is stored."
    )


def check_server(value: ServerInput) -> None:
    """Refuse a server that is malformed, plain without the deployment allowing it, or not a public host (blocking: DNS)."""
    if not value.host.strip() or not 0 < value.port < 65536:
        raise ValidationError("A server needs a host and a port between 1 and 65535.")
    net.require_security(value.security.value)
    net.check_host(value.host.strip(), value.port)


def _test_login(account: models.MailAccount) -> list[str]:
    """Log in to the incoming (and SMTP) server of an unsaved or saved mailbox; returns the capabilities (blocking)."""
    net.check_host(account.incoming_host, account.incoming_port)
    if account.smtp_host:
        net.check_host(account.smtp_host, account.smtp_port or 0)
    endpoint, credentials = incoming_endpoint(account), incoming_credentials(account)
    if account.protocol == models.Protocol.POP3:
        pop = open_pop3(endpoint, credentials)
        try:
            capabilities = pop3_capabilities(pop)
        finally:
            pop.quit()
    else:
        imap = open_imap(endpoint, credentials)
        try:
            capabilities = sorted(
                c.decode() if isinstance(c, bytes) else c for c in imap.capabilities()
            )
        finally:
            imap.logout()
    if account.smtp_host and account.smtp_port:
        smtp = open_smtp(smtp_endpoint(account), smtp_credentials(account))
        smtp.quit()
    return capabilities


def _server_input(value: object) -> ServerInput | None:
    """A provider's fixed server (``mail.providers.Server``) as the input a member would give."""
    if not isinstance(value, providers.Server):
        return None
    return ServerInput(
        host=value.host, port=value.port, security=enums.Security(value.security.value)
    )


@translated
async def create_mail_account(
    info: Info, input: CreateMailAccountInput
) -> types.MailAccount:
    """Link a mailbox with a password through an IMAP provider: the login is tested before anything is stored."""
    request = info.context.request
    address = input.email_address.strip()
    if "@" not in address:
        raise ValidationError("emailAddress is not an email address.")
    provider = providers.usable(
        await aget_or_404(models.MailProvider, info, input.provider), "This link"
    )
    if providers.kind_of(provider.kind).auth_method != models.AuthMethod.PASSWORD:
        raise ValidationError(
            f"The provider {provider.name!r} links mailboxes through OAuth: use `startOAuthLink`."
        )
    server = providers.server_settings(provider)
    preset = presets.for_address(address)
    if server.fixed:
        assert server.protocol is not None
        if input.incoming is not None or input.smtp is not None:
            raise ValidationError(
                f"The provider {provider.name!r} fixes the servers: give only the login."
            )
        if input.protocol is not None and input.protocol.value != server.protocol.value:
            raise ValidationError(
                f"The provider {provider.name!r} reads mail with {server.protocol.value}."
            )
        protocol = enums.Protocol(server.protocol.value)
        incoming, smtp = _server_input(server.incoming), _server_input(server.smtp)
        save_sent_copy = server.save_sent_copy
    else:
        protocol = input.protocol or enums.Protocol.IMAP
        incoming = input.incoming
        if incoming is None and preset is not None:
            known = preset.pop3 if protocol == enums.Protocol.POP3 else preset.imap
            incoming = (
                ServerInput(
                    host=known[0], port=known[1], security=enums.Security(known[2])
                )
                if known
                else None
            )
        if incoming is None:
            raise ValidationError("No known server for this address: give `incoming`.")
        smtp = input.smtp
        if smtp is None and preset is not None and preset.smtp:
            smtp = ServerInput(
                host=preset.smtp[0],
                port=preset.smtp[1],
                security=enums.Security(preset.smtp[2]),
            )
        await in_worker(check_server, incoming)
        if smtp is not None:
            await in_worker(check_server, smtp)
        save_sent_copy = preset.save_sent_copy if preset else server.save_sent_copy
    assert incoming is not None

    account = models.MailAccount(
        organization=request.organization,
        creator=request.user,
        mail_provider=provider,
        name=(input.name or address)[:200],
        email_address=address,
        display_name=(input.display_name or "")[:200],
        provider=preset.provider if preset else models.Provider.GENERIC,
        protocol=protocol.value,
        incoming_host=incoming.host.strip(),
        incoming_port=incoming.port,
        incoming_security=incoming.security.value,
        smtp_host=smtp.host.strip() if smtp else None,
        smtp_port=smtp.port if smtp else None,
        smtp_security=smtp.security.value if smtp else models.Security.TLS,
        username=(input.username or address).strip(),
        auth_method=models.AuthMethod.PASSWORD,
        secret=crypto.encrypt(input.password),
        smtp_username=input.smtp_username or None,
        smtp_secret=crypto.encrypt_optional(input.smtp_password),
        save_sent_copy=input.save_sent_copy
        if input.save_sent_copy is not None
        else save_sent_copy,
        pop_leave_on_server=input.pop_leave_on_server,
        visibility=input.visibility.value,
    )
    if await models.MailAccount.objects.filter(
        organization=request.organization,
        creator=request.user,
        email_address=address,
        protocol=account.protocol,
    ).aexists():
        raise ValidationError("You already linked this mailbox.")
    account.capabilities = await in_worker(_test_login, account)
    await account.asave()
    return account  # type: ignore[return-value]


def _fixed_servers(account: models.MailAccount) -> bool:
    provider = account.mail_provider
    return (
        provider is not None
        and provider.kind == models.Provider.GENERIC
        and providers.server_settings(provider).fixed
    )


@translated
async def update_mail_account(
    info: Info, input: UpdateMailAccountInput
) -> types.MailAccount:
    """Change a mailbox (owner only). New servers or credentials are tested before they are stored."""
    account = await models.MailAccount.objects.select_related("mail_provider").aget(
        pk=(await aget_or_404(models.MailAccount, info, input.id)).pk
    )
    require_owner(account, info)
    ensure_writable(account)
    if (
        input.incoming is not strawberry.UNSET or input.smtp is not strawberry.UNSET
    ) and _fixed_servers(account):
        raise ValidationError(
            "This mailbox's provider fixes its servers: an admin changes them on the provider."
        )
    retest = False
    before = {toggle: getattr(account, toggle) for toggle in PUSH_TOGGLES}
    for toggle in PUSH_TOGGLES:
        value = getattr(input, toggle)
        if value is not strawberry.UNSET and value is not None:
            setattr(account, toggle, value)
    if input.name is not strawberry.UNSET and input.name:
        account.name = input.name[:200]
    if input.display_name is not strawberry.UNSET:
        account.display_name = (input.display_name or "")[:200]
    if input.password is not strawberry.UNSET and input.password:
        if account.auth_method != models.AuthMethod.PASSWORD:
            raise ValidationError(
                "This mailbox logs in with OAuth; link it again instead."
            )
        account.secret, retest = crypto.encrypt(input.password), True
    if input.username is not strawberry.UNSET and input.username:
        account.username, retest = input.username.strip(), True
    if input.incoming is not strawberry.UNSET and input.incoming is not None:
        await in_worker(check_server, input.incoming)
        account.incoming_host, account.incoming_port, account.incoming_security = (
            input.incoming.host.strip(),
            input.incoming.port,
            input.incoming.security.value,
        )
        retest = True
    if input.smtp is not strawberry.UNSET:
        if input.smtp is None:
            account.smtp_host = account.smtp_port = None
        else:
            await in_worker(check_server, input.smtp)
            account.smtp_host, account.smtp_port, account.smtp_security = (
                input.smtp.host.strip(),
                input.smtp.port,
                input.smtp.security.value,
            )
            retest = True
    if input.smtp_username is not strawberry.UNSET:
        account.smtp_username, retest = input.smtp_username or None, True
    if input.smtp_password is not strawberry.UNSET:
        account.smtp_secret, retest = crypto.encrypt_optional(input.smtp_password), True
    if (
        input.save_sent_copy is not strawberry.UNSET
        and input.save_sent_copy is not None
    ):
        account.save_sent_copy = input.save_sent_copy
    if (
        input.pop_leave_on_server is not strawberry.UNSET
        and input.pop_leave_on_server is not None
    ):
        account.pop_leave_on_server = input.pop_leave_on_server
    if input.enabled is not strawberry.UNSET and input.enabled is not None:
        if not input.enabled:
            account.status = models.MailAccountStatus.DISABLED
        elif account.status != models.MailAccountStatus.ACTIVE:
            retest = True
    if retest:
        account.capabilities = await in_worker(_test_login, account)
        account.status, account.last_error, account.last_error_code = (
            models.MailAccountStatus.ACTIVE,
            None,
            None,
        )
    await account.asave()
    await database_sync_to_async(changes.apply_policy)(
        account, before, info.context.request.user
    )
    await database_sync_to_async(announce_changes)(
        account.id
    )  # a policy change can drop or queue changes
    return account  # type: ignore[return-value]


@translated
async def test_mail_account(info: Info, id: strawberry.ID) -> types.MailAccount:
    """Log in to the mailbox's servers now. A failure is recorded (`lastError`) and raised; success clears it."""
    account = await aget_or_404(models.MailAccount, info, id)
    ensure_writable(account)
    try:
        capabilities = await in_worker(_test_login, account)
    except Exception as error:
        from mail.sync import record_failure

        await database_sync_to_async(record_failure)(account.id, error)
        raise
    fields = {"capabilities": capabilities, "last_error": None, "last_error_code": None}
    if account.status == models.MailAccountStatus.NEEDS_REAUTH:
        fields["status"] = models.MailAccountStatus.ACTIVE
    await models.MailAccount.objects.filter(pk=account.pk).aupdate(**fields)
    return await models.MailAccount.objects.aget(pk=account.pk)  # type: ignore[return-value]


def _delete_account(account: models.MailAccount) -> None:
    store_ids = list(
        account.messages.exclude(raw=None).values_list("raw_id", flat=True)
    )
    store_ids += list(
        models.Attachment.objects.filter(message__account=account)
        .exclude(store=None)
        .values_list("store_id", flat=True)
    )
    with transaction.atomic():
        account.delete()
        storage.orphan(store_ids)


@translated
async def delete_mail_account(info: Info, id: strawberry.ID) -> strawberry.ID:
    """Unlink a mailbox (owner only): its stored mail is deleted here, never on the server."""
    account = await aget_or_404(models.MailAccount, info, id)
    require_owner(account, info)
    await database_sync_to_async(_delete_account)(account)
    return id


def _share(info: Info, input: ShareMailAccountInput) -> models.MailAccount:
    account = get_or_404(models.MailAccount, info, input.id)
    require_owner(account, info)
    request = info.context.request
    with transaction.atomic():
        account.visibility = input.visibility.value
        account.save(update_fields=["visibility"])
        if input.users is not None:
            members = list(
                Membership.objects.filter(
                    organization=request.organization, user_id__in=input.users
                ).values_list("user_id", flat=True)
            )
            if len(set(members)) != len({str(u) for u in input.users}):
                raise ValidationError(
                    "Mailboxes can only be shared with members of the organization."
                )
            account.shared_with.set(members)
    return account


@translated
async def share_mail_account(
    info: Info, input: ShareMailAccountInput
) -> types.MailAccount:
    """Set who sees a mailbox (owner only): PRIVATE, SHARED with `users`, or the whole ORGANIZATION."""
    return await database_sync_to_async(_share)(info, input)  # type: ignore[return-value]


@translated
def update_mail_folder(info: Info, input: UpdateMailFolderInput) -> types.MailFolder:
    """Turn syncing a folder on or off."""
    folder = get_or_404(models.MailFolder, info, input.id)
    ensure_writable(folder.account)
    folder.sync_enabled = input.sync_enabled
    folder.save(update_fields=["sync_enabled"])
    return folder  # type: ignore[return-value]


@translated
async def sync_mail_account(
    info: Info, id: strawberry.ID, folders: list[strawberry.ID] | None = None
) -> types.SyncResult:
    """Sync a mailbox now (or only some of its folders): new mail, flags, deletions, and the next part of the backfill."""
    account = await aget_or_404(models.MailAccount, info, id)
    folder_ids = None
    if folders:
        folder_ids = [
            f.id
            for f in await database_sync_to_async(get_many)(
                models.MailFolder, info, folders
            )
        ]
    result = await sync_account(account.id, folder_ids)
    account = await models.MailAccount.objects.aget(pk=account.pk)
    return types.SyncResult(
        account=account,  # type: ignore[arg-type]
        created=result.created,
        updated=result.updated,
        deleted=result.deleted,
        folders=result.folders,
        more=result.more,
    )


@translated
def retire_mail_account(
    info: Info, id: strawberry.ID, reason: str = ""
) -> types.MailAccount:
    """Retire a mailbox (owner only): read-only, out of lists, never synced; its stored mail goes cold."""
    account = get_or_404(models.MailAccount, info, id)
    require_owner(account, info)
    archive(account, reason=reason)
    account.refresh_from_db()
    return account  # type: ignore[return-value]


@translated
def reinstate_mail_account(info: Info, id: strawberry.ID) -> types.MailAccount:
    """Reinstate a retired mailbox (owner only): back in lists and synced, its stored mail hot again."""
    account = get_or_404(models.MailAccount, info, id)
    require_owner(account, info)
    if account.archive is None:  # type: ignore[attr-defined]
        raise ValidationError("This mailbox is not retired.")
    unarchive(account.archive)  # type: ignore[attr-defined]
    account.refresh_from_db()
    return account  # type: ignore[return-value]
