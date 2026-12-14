"""Anchors: spans of a message's text an app marked as something to act on."""

import json
import re

import strawberry
from channels.db import database_sync_to_async
from django.db import transaction
from kante.errors import ValidationError
from kante.types import Info
from strawberry.scalars import JSON

from kuvert_server.service import service
from mail import models, types
from mail.graphql.errors import translated
from mail.graphql.utils import get_or_404

__all__ = ["AnchorInput", "SetAnchorsInput", "set_anchors", "delete_anchor"]

#: A kind is a slug: what an action's `requires` names.
KIND = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
MAX_ANCHORS = 200
MAX_EXACT = 1000
MAX_VALUE_BYTES = 8192


@strawberry.input(description="A span of the message's text, and what it is.")
class AnchorInput:
    kind: str = strawberry.field(
        description="What the span is, a slug (address, date, person…): what actions match on."
    )
    exact: str = strawberry.field(
        description="The quoted text, as it is in the message's `textBody` (whitespace may differ)."
    )
    prefix: str = strawberry.field(
        default="", description="Some text just before it, to tell repeats apart."
    )
    suffix: str = strawberry.field(default="", description="Some text just after it.")
    label: str = strawberry.field(default="", description="How to show it.")
    value: JSON | None = strawberry.field(
        default=None, description="The params an action is handed with it (none: {})."
    )
    confidence: float | None = strawberry.field(
        default=None, description="How sure the app is (0–1)."
    )


@strawberry.input(
    description="The anchors the calling app puts on a message, replacing the ones it put there before."
)
class SetAnchorsInput:
    message: strawberry.ID
    anchors: list[AnchorInput]


def _squash(text: str) -> str:
    return " ".join(text.split())


def _check(anchor: AnchorInput, text: str) -> None:
    if not KIND.match(anchor.kind):
        raise ValidationError(
            f"An anchor's kind is a lowercase slug (a-z, 0-9, _), not {anchor.kind!r}."
        )
    exact = _squash(anchor.exact)
    if not exact or len(anchor.exact) > MAX_EXACT:
        raise ValidationError(f"An anchor quotes between 1 and {MAX_EXACT} characters.")
    if exact not in text:
        raise ValidationError(f"The message's text does not contain {exact[:60]!r}.")
    value = {} if anchor.value is None else anchor.value
    if not isinstance(value, dict):
        raise ValidationError("An anchor's value is a JSON object.")
    if len(json.dumps(value)) > MAX_VALUE_BYTES:
        raise ValidationError(
            f"An anchor's value is at most {MAX_VALUE_BYTES} bytes of JSON."
        )
    if anchor.confidence is not None and not 0 <= anchor.confidence <= 1:
        raise ValidationError("A confidence is between 0 and 1.")


def _set(info: Info, input: SetAnchorsInput) -> list[models.Anchor]:
    message = get_or_404(models.Message, info, input.message)
    if not message.message_key:
        raise ValidationError("This message has no key to keep anchors under.")
    if len(input.anchors) > MAX_ANCHORS:
        raise ValidationError(f"A message holds at most {MAX_ANCHORS} anchors.")
    text = _squash(message.text_body)
    for anchor in input.anchors:
        _check(anchor, text)

    request = info.context.request
    client = getattr(request, "client", None)
    mine = models.Anchor.objects.filter(
        account=message.account, message_key=message.message_key, client=client
    )
    if client is None:
        mine = mine.filter(created_by=request.user)
    rows = [
        models.Anchor(
            account=message.account,
            message_key=message.message_key,
            kind=anchor.kind,
            label=anchor.label[:200],
            exact=anchor.exact,
            prefix=anchor.prefix[-200:],
            suffix=anchor.suffix[:200],
            value=anchor.value or {},
            confidence=anchor.confidence,
            client=client,
            created_by=request.user,
        )
        for anchor in input.anchors
    ]
    service.stamp(rows)  # bulk_create sends no pre_save
    with transaction.atomic():
        mine.delete()
        return models.Anchor.objects.bulk_create(rows)


@translated
async def set_anchors(info: Info, input: SetAnchorsInput) -> list[types.Anchor]:
    """Put anchors on a message, replacing the ones the calling app (a member: they) put there before."""
    return await database_sync_to_async(_set)(info, input)  # type: ignore[return-value]


def _delete(info: Info, id: strawberry.ID) -> None:
    get_or_404(models.Anchor, info, id).delete()


@translated
async def delete_anchor(info: Info, id: strawberry.ID) -> strawberry.ID:
    """Remove an anchor."""
    await database_sync_to_async(_delete)(info, id)
    return id
