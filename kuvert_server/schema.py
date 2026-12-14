"""The GraphQL schema for the kuvert service.

Every field requires an authenticated caller and asks for one of kuvert's scopes
(``AuthExtension(scopes=...)``, published as ``@auth(required_scopes: ...)``): reads for
``kuvert_read``, writes for the scope of their section. Every write also asks for
``kuvert_editor`` (``kuvert_admin`` holds every role). Every read sees only the caller's active
organization and, within it, only the mailboxes the caller may see (their own, ones shared with
them, and organization-wide ones) -- ``OrgScoped`` types and the ``mail.scoping`` lookups.

A guest of the organization (``arkitekt_service.collaborations``) sees the conversations, messages
and sent mail put in their collaborations, and nothing else: every read is held to them
(``mail.scoping.held_to_guest``), and the ``CollaborationGate`` drops whatever a resolver hands
out that is in none of them. Guests only read: no mutation and no subscription is open to them,
so nothing a guest does reaches a mail server. Only
the member who linked a mailbox changes its credentials or sharing, or unlinks it. Any editor may
link a mailbox; only kuvert's admins set up the providers mailboxes are linked through
(``admin_mutation``).

* ``AuthentikateExtension`` — authenticates the request from its bearer token
  and exposes the user/organization/client on ``info.context.request``.
* ``KoherentExtension`` — attributes every model write in a request to that
  identity (provenance).
* ``DjangoOptimizerExtension`` — batches/prefetches ORM access to avoid N+1s.
"""

from typing import Any

import strawberry
import strawberry_django
from arkitekt_datalayer import mutations as datalayer_mutations
from arkitekt_datalayer import scalars as datalayer_scalars
from arkitekt_datalayer import types as datalayer_types
from arkitekt_datalayer.datalayer import load_config
from arkitekt_service.collaborations import graphql as collaboration_types
from arkitekt_service.graphql import (
    CollaborationGate,
    TelemetryExtension,
    annotate_schema,
)
from authentikate.strawberry.directives import AuthExtension, AuthSubscribeExtension
from authentikate.strawberry.extension import AuthentikateExtension
from django.db.models import Model
from kante.types import Info
from koherent.strawberry.extension import KoherentExtension
from koherent.strawberry.trash import make_purge, make_restore
from strawberry.schema.config import StrawberryConfig
from strawberry_django.fields.field import StrawberryDjangoField
from strawberry_django.optimizer import DjangoOptimizerExtension

from kuvert_server.contract import ADMIN, EDITOR
from kuvert_server.logs import QuietErrorsSchema
from kuvert_server.service import service as kuvert_service
from mail import models, retention, types
from mail.filters import MAIL_PINS, MAILBOX_PINS, without_retired
from mail.graphql import mutations, queries, subscriptions
from mail.graphql.errors import translated
from mail.scoping import for_org

#: What a member may put in a collaboration, each read as they see it (their mailboxes' mail
#: only). A mailbox and its folders hold everything in them, and a mailbox its credentials; a
#: provider holds an OAuth client's secret: none of them is ever shown to a guest.
SHAREABLE: frozenset[type[Model]] = frozenset(
    {models.Thread, models.Message, models.OutgoingMessage}
)


def _shareable(model: type[Model], id: strawberry.ID, info: Info) -> Model:
    """The object a collaboration mutation names, as the member sees it; refused unless it is shareable."""
    if model not in SHAREABLE:
        raise PermissionError(
            f"A {model.__name__} is never put in a collaboration: only conversations, messages and sent mail are"
        )
    rows = for_org(model, info)
    if model is models.Message:
        rows = rows.filter(deleted_at=None)
    found: Model = rows.get(id=id)
    return found


#: The collaborations kuvert's mail is shared in, which a guest of the organization is granted.
collaboration_api = collaboration_types.resolvers(fetch=_shareable)


def field(scope: str = "kuvert_read", **kwargs: Any) -> Any:  # noqa: ANN401 -- as strawberry_django.field: the value of `x: T = field()`
    """A query field an app needs ``scope`` for (``kuvert_read``, unless it says otherwise)."""
    return strawberry_django.field(extensions=[AuthExtension(scopes=[scope])], **kwargs)


def mutation(scope: str = "kuvert_write", **kwargs: Any) -> Any:  # noqa: ANN401 -- as strawberry_django.mutation: the value of `x: T = mutation()`
    """A write: an app needs ``scope`` for it (``kuvert_write``, unless it says otherwise), a member ``kuvert_editor``."""
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=[scope], any_role_of=[EDITOR])], **kwargs
    )


def upload_mutation(**kwargs: Any) -> Any:  # noqa: ANN401 -- as strawberry_django.mutation: the value of `x: T = upload_mutation()`
    """A mutation that hands out (or finishes) upload credentials: a write, gated by ``datalayer.upload_roles`` (``kuvert_editor`` when none are set)."""
    roles = load_config().upload_roles or [EDITOR]
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=["kuvert_write"], any_role_of=roles)], **kwargs
    )


def admin_mutation(scope: str = "kuvert_providers", **kwargs: Any) -> Any:  # noqa: ANN401 -- as strawberry_django.mutation: the value of `x: T = admin_mutation()`
    """A mutation only kuvert's admins may run: an app needs ``scope`` for it."""
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=[scope], any_role_of=[ADMIN])], **kwargs
    )


class InUseMailboxes(StrawberryDjangoField):
    """A mailbox list leaving retired ones out, unless its filters name them."""

    def get_queryset(self, queryset: Any, info: Info, **kwargs: Any) -> Any:  # noqa: ANN401
        queryset = without_retired(queryset, info, kwargs.get("filters"), MAILBOX_PINS)
        return super().get_queryset(queryset, info, **kwargs)


class InUseMail(StrawberryDjangoField):
    """A list of mail leaving retired mailboxes' out, unless its filters name a mailbox, folder or conversation."""

    def get_queryset(self, queryset: Any, info: Info, **kwargs: Any) -> Any:  # noqa: ANN401
        queryset = without_retired(
            queryset, info, kwargs.get("filters"), MAIL_PINS, "account__"
        )
        return super().get_queryset(queryset, info, **kwargs)


def subscription(**kwargs: Any) -> Any:  # noqa: ANN401 -- as strawberry.subscription: the value of `x: T = subscription()`
    """A subscription: what it streams is read, so an app needs ``kuvert_read`` for it."""
    return strawberry.subscription(
        extensions=[AuthSubscribeExtension(scopes=["kuvert_read"])], **kwargs
    )


@strawberry.type
class Query:
    """The root query type."""

    # Collaborations
    collaborations: list[collaboration_types.Collaboration] = field(
        resolver=collaboration_api.collaborations,
        description="The organization's collaborations kuvert holds mail in (a guest: the ones granted to them).",
    )
    collaboration: collaboration_types.Collaboration = field(
        resolver=collaboration_api.collaboration,
        description="What kuvert holds in a collaboration, by its key (lok's).",
    )
    collaborations_stats: collaboration_types.CollaborationStats = field(
        resolver=collaboration_api.collaborations_stats,
        description="Count the collaborations `collaborations` lists, and the objects in them.",
    )

    mail_providers: list[types.MailProvider] = field(
        description="The providers the organization set up; every mailbox is linked through one."
    )
    mail_provider: types.MailProvider = field(
        resolver=queries.mail_provider, description="A provider by id."
    )
    provider_kinds: list[types.ProviderKind] = field(
        resolver=queries.provider_kinds,
        description="The kinds of provider this server can run, each with its capabilities.",
    )
    mail_accounts: list[types.MailAccount] = field(
        field_cls=InUseMailboxes,
        description="The mailboxes the caller sees: their own, shared with them, and the organization's. Retired ones only when the filters ask (`retired`, `ids`).",
    )
    mail_account: types.MailAccount = field(
        resolver=queries.mail_account, description="A mailbox by id."
    )
    mail_folders: list[types.MailFolder] = field(
        description="Folders of the visible mailboxes (filter by `account`)."
    )
    mail_folder: types.MailFolder = field(
        resolver=queries.mail_folder, description="A folder by id."
    )
    messages: list[types.Message] = field(
        field_cls=InUseMail,
        description="Messages of the visible mailboxes (paginated, filterable — `search` also matches by meaning — and orderable). A retired mailbox's only when the filters name it, a folder or a conversation.",
    )
    message: types.Message = field(
        resolver=queries.message, description="A message by id."
    )
    threads: list[types.Thread] = field(
        field_cls=InUseMail,
        description="Conversations of the visible mailboxes (paginated, filterable, orderable). A retired mailbox's only when the filters name it, a folder or a conversation.",
    )
    thread: types.Thread = field(
        resolver=queries.thread, description="A conversation by id."
    )
    threads_count: int = field(
        resolver=queries.threads_count,
        description="How many conversations match the filters (for a list header).",
    )
    messages_count: int = field(
        resolver=queries.messages_count,
        description="How many messages match the filters.",
    )
    task_lists: list[types.TaskList] = field(description="The caller's task lists.")
    task_list: types.TaskList = field(
        resolver=queries.task_list, description="A task list by id."
    )
    tasks: list[types.Task] = field(
        description="The caller's tasks (paginated, filterable — `active` is the Inbox view — and orderable)."
    )
    task: types.Task = field(resolver=queries.task, description="A task by id.")
    tasks_count: int = field(
        resolver=queries.tasks_count,
        description="How many of the caller's tasks match the filters.",
    )
    categories: list[types.Category] = field(
        description="Categories of the visible mailboxes (filter by `account`)."
    )
    category: types.Category = field(
        resolver=queries.category, description="A category by id."
    )
    anchors: list[types.Anchor] = field(
        description="Anchors in the messages of the visible mailboxes (filter by `message`, `kind`, a port's `requires`)."
    )
    anchor: types.Anchor = field(
        resolver=queries.anchor, description="An anchor by id."
    )
    mail_changes: list[types.MailChange] = field(
        description="Changes made here that have not reached the server yet (pending or failed), oldest first."
    )
    mail_changes_count: int = field(
        resolver=queries.mail_changes_count,
        description="How many queued changes match the filters (the same as `mailChanges`), past any page.",
    )
    outbox: list[types.OutgoingMessage] = field(
        description="Mail sent through the visible mailboxes, newest first."
    )
    outgoing_message: types.OutgoingMessage = field(
        resolver=queries.outgoing_message, description="A sent message by id."
    )
    mail_presets: list[types.MailPreset] = field(
        resolver=queries.mail_presets,
        description="Server settings of well-known providers (the one for `address`, when given).",
    )
    trash: list[types.Trash] = field(
        resolver=retention.visible_trash,
        description="Categories, task lists, tasks and (admins) providers in the trash that the caller may restore, newest first.",
    )
    auth_session: types.AuthSession = field(
        resolver=mutations.auth_session, description="Where a login is. No side effect."
    )


@strawberry.type
class Mutation:
    """The root mutation type."""

    # Collaborations (view only for the guests they are granted to)
    add_to_collaboration = mutation(
        scope="kuvert_share",
        resolver=collaboration_api.add_to_collaboration,
        description="Put a conversation, a message or sent mail in a collaboration (lok's, by its key) for its guests to read: a conversation brings its messages as they are now, a message its attachments. Never a mailbox or a provider. The first thing put in makes kuvert's row of the collaboration.",
    )
    add_many_to_collaboration = mutation(
        scope="kuvert_share",
        resolver=collaboration_api.add_many_to_collaboration,
        description="Put several conversations, messages or sent mails in a collaboration at once, each with what it needs to be read; all or none.",
    )
    share_workflow = mutation(
        scope="kuvert_share",
        resolver=collaboration_api.share_workflow,
        description="Put the mail a workflow (its root task) sent, through mailboxes the caller sees, in a collaboration, as it is now. Messages and conversations come from the mail server and record no workflow: they are reported unknown. `dryRun` only says what would be put in.",
    )
    remove_from_collaboration = mutation(
        scope="kuvert_share",
        resolver=collaboration_api.remove_from_collaboration,
        description="Take mail out of a collaboration, with what it brought that nothing else there needs.",
    )
    delete_collaboration = mutation(
        scope="kuvert_share",
        resolver=collaboration_api.delete_collaboration,
        description="Take everything kuvert holds in a collaboration (by its key) out of it: its guests read none of it here any more. lok's collaboration and its grants stay.",
    )

    # Providers (admins only)
    create_server_provider = admin_mutation(
        resolver=mutations.create_server_provider,
        description="Admins: set up an IMAP provider, with fixed servers or open to any.",
    )
    update_server_provider = admin_mutation(
        resolver=mutations.update_server_provider,
        description="Admins: change an IMAP provider; its mailboxes follow new fixed servers.",
    )
    create_oauth_provider = admin_mutation(
        resolver=mutations.create_oauth_provider,
        name="createOAuthProvider",
        description="Admins: set up a Gmail or Microsoft OAuth client as a provider.",
    )
    update_oauth_provider = admin_mutation(
        resolver=mutations.update_oauth_provider,
        name="updateOAuthProvider",
        description="Admins: change a Gmail or Microsoft provider; an empty secret keeps the stored one.",
    )
    update_provider = admin_mutation(
        resolver=mutations.update_provider,
        description="Admins: rename, enable or disable any provider, or change its capabilities.",
    )
    delete_provider = admin_mutation(
        resolver=mutations.delete_provider,
        description="Admins: trash a provider no mailbox goes through.",
    )
    # Mailboxes
    create_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.create_mail_account,
        description="Link a mailbox with a username and (app) password through an IMAP provider; the login is tested first.",
    )
    update_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.update_mail_account,
        description="Change a mailbox (owner only); new servers or credentials are tested first.",
    )
    test_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.test_mail_account,
        description="Log in to a mailbox's servers now.",
    )
    delete_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.delete_mail_account,
        description="Unlink a mailbox (owner only). Mail on the server is untouched.",
    )
    retire_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.retire_mail_account,
        description="Retire a mailbox no longer used (owner only): read-only, out of lists, never synced. Not the mail Archive folder.",
    )
    reinstate_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.reinstate_mail_account,
        description="Bring a retired mailbox back into use (owner only).",
    )
    share_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.share_mail_account,
        description="Set who sees a mailbox (owner only).",
    )
    update_mail_folder = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.update_mail_folder,
        description="Turn syncing a folder on or off.",
    )
    sync_mail_account = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.sync_mail_account,
        description="Sync a mailbox now.",
    )
    # OAuth (Gmail, Microsoft)
    start_oauth_link = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.start_oauth_link,
        name="startOAuthLink",
        description="Start linking (or re-linking) a mailbox through a Gmail or Microsoft provider.",
    )
    complete_auth = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.complete_auth,
        description="REDIRECT: finish with the code. POLL: advance one step; call until not PENDING.",
    )
    resume_auth = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.resume_auth,
        description="The same login again (a fresh openUrl if the old one cannot be reused).",
    )
    cancel_auth = mutation(
        scope="kuvert_mailboxes",
        resolver=mutations.cancel_auth,
        description="Drop a login that will not be finished. Idempotent.",
    )
    # Messages
    set_message_flags = mutation(
        resolver=mutations.set_message_flags,
        description="Add and remove flags of messages.",
    )
    mark_messages_read = mutation(
        resolver=mutations.mark_messages_read,
        description="Mark messages read or unread.",
    )
    move_messages = mutation(
        resolver=mutations.move_messages,
        description="Move messages to another folder of their mailbox.",
    )
    delete_messages = mutation(
        resolver=mutations.delete_messages,
        description="Delete messages (into Trash, or for good).",
    )
    categorize_messages = mutation(
        resolver=mutations.categorize_messages,
        description="Put messages into categories and take them out.",
    )
    undo_mail_changes = mutation(
        resolver=mutations.undo_mail_changes,
        description="Take back changes that have not reached the server.",
    )
    revert_messages_to_server = mutation(
        resolver=mutations.revert_messages_to_server,
        description="Drop local-only and queued flag changes of messages: back to what the server has.",
    )
    retry_mail_changes = mutation(
        resolver=mutations.retry_mail_changes,
        description="Queue failed changes again: these, or every failed change of a mailbox.",
    )
    push_mail_changes = mutation(
        resolver=mutations.push_mail_changes,
        description="Push a mailbox's due changes now.",
    )
    push_all_mail_changes = mutation(
        resolver=mutations.push_all_mail_changes,
        description="Push the due changes of several mailboxes now: these, or every visible one with pending changes.",
    )
    # Anchors (spans of a message's text apps mark as something to act on)
    set_anchors = mutation(
        resolver=mutations.set_anchors,
        description="Put anchors on a message, replacing the ones the calling app put there before. Each quotes the message's text.",
    )
    delete_anchor = mutation(
        resolver=mutations.delete_anchor, description="Remove an anchor."
    )
    # Categories (per mailbox, shared)
    create_category = mutation(
        resolver=mutations.create_category,
        description="Create a category of a mailbox.",
    )
    update_category = mutation(
        resolver=mutations.update_category, description="Change a category."
    )
    delete_category = mutation(
        resolver=mutations.delete_category,
        description="Trash a category.",
    )
    # Tasks (personal; an app sorts conversations into them with upsertTask)
    create_task_list = mutation(
        resolver=mutations.create_task_list, description="Create a task list."
    )
    update_task_list = mutation(
        resolver=mutations.update_task_list,
        description="Rename, recolor or move a task list.",
    )
    delete_task_list = mutation(
        resolver=mutations.delete_task_list,
        description="Trash a task list; its tasks show on no list.",
    )
    create_task = mutation(
        resolver=mutations.create_task,
        description="Create a task, optionally with conversations.",
    )
    upsert_task = mutation(
        resolver=mutations.upsert_task,
        description="Create or update the caller's task with this externalKey, and add conversations to it.",
    )
    update_task = mutation(resolver=mutations.update_task, description="Change a task.")
    delete_task = mutation(
        resolver=mutations.delete_task,
        description="Trash a task.",
    )
    # Trash
    restore_trash = mutation(
        resolver=translated(make_restore(retention.may_restore)),
        description="Bring back what was trashed together; who may delete it may restore it.",
    )
    purge_trash = admin_mutation(
        scope="kuvert_write",
        resolver=translated(make_purge(lambda info, found: None)),
        description="Admins: delete what was trashed for good (a KEYWORD category's keyword leaves the server if its trashing asked).",
    )
    set_task_status = mutation(
        resolver=mutations.set_task_status,
        description="Mark tasks OPEN, DONE or DISMISSED.",
    )
    snooze_tasks = mutation(
        resolver=mutations.snooze_tasks,
        description="Snooze tasks until a time (null wakes them).",
    )
    link_threads = mutation(
        resolver=mutations.link_threads, description="Put conversations into a task."
    )
    unlink_threads = mutation(
        resolver=mutations.unlink_threads,
        description="Take conversations out of a task.",
    )
    # Sending
    send_message = mutation(
        scope="kuvert_send",
        resolver=mutations.send_message,
        description="Send a message through a mailbox's SMTP server.",
    )
    # Uploads for attachments (the datalayer): request a grant, write the file to S3, finish, then attach it.
    request_bigfile_upload = upload_mutation(
        resolver=datalayer_mutations.request_bigfile_upload,
        description="Request temporary S3 credentials to upload one file (an attachment to send).",
    )
    finish_bigfile_upload = upload_mutation(
        resolver=mutations.finish_bigfile_upload,
        description="Finalize the caller's file upload after the client has written the object.",
    )
    refresh_bigfile_upload = upload_mutation(
        description="Reissue upload credentials for a bigfile upload still in flight, to the same key, so a write that outlives its credentials carries on. Only the uploader may, never for a finished store, and never past the upload's time limit",
        resolver=datalayer_mutations.refresh_bigfile_upload,
    )


@strawberry.type
class Subscription:
    """The root subscription type."""

    mailbox_syncs = subscription(
        resolver=subscriptions.mailbox_syncs,
        description="Events whenever a visible mailbox finished syncing.",
    )
    mail_changes = subscription(
        resolver=subscriptions.mail_changes,
        description="Where a visible mailbox's queue of changes stands, whenever something queues, pushes, fails, retries or undoes a change.",
    )
    auth_session = subscription(
        resolver=subscriptions.auth_session,
        description="A login as it is now, then whenever it changes, until it is no longer PENDING. Only its starter may watch it.",
    )


# A federation schema is required because the authentikate types (User,
# Organization, …) are federated entities carrying ``@key`` directives.
class Schema(QuietErrorsSchema, strawberry.federation.Schema):
    """strawberry.federation.Schema, logging expected resolver errors as one line and bugs with a traceback (see logs.py)."""


schema = Schema(
    query=Query,
    mutation=Mutation,
    subscription=Subscription,
    types=[datalayer_types.BigFileStore],
    config=StrawberryConfig(scalar_map={**datalayer_scalars.SCALAR_MAP}),
    # A guest of the organization is handed only what is in their collaborations (CollaborationGate).
    extensions=[
        TelemetryExtension,
        DjangoOptimizerExtension,
        AuthentikateExtension,
        CollaborationGate,
        KoherentExtension,
    ],
)
# Which structure each type is (`@identified`), and, behind the gate, that kuvert lets guests in.
annotate_schema(schema, kuvert_service)
