"""Narrow ``User`` / ``Organization`` types (as mikro's), and koherent's trash and archive in them.

authentikate's own strawberry types expose ``activeOrganization`` — a user's organization
outside the one the request acts in — so they are not used here.
"""

import datetime

import kante
import strawberry
import strawberry_django
from authentikate import models as amodels
from koherent import models as kmodels
from strawberry.scalars import JSON


@kante.django_type(
    amodels.Organization,
    description="An organization (tenant). Every mailbox belongs to exactly one, and queries only see the current one's data.",
)
class Organization:
    id: strawberry.ID
    identifier: str = strawberry.field(
        description="The organization across issuers and services: `<issuer>#<org>`."
    )


@kante.django_type(
    amodels.User,
    description="A user account; sub is the stable subject identifier from the identity provider.",
)
class User:
    id: strawberry.ID
    sub: str
    preferred_username: str


@kante.django_type(
    kmodels.Trash,
    pagination=True,
    description="Rows trashed together: restorable until purged.",
)
class Trash:
    id: strawberry.ID
    user: User | None = strawberry_django.field(description="Who trashed them.")
    root_id: strawberry.ID = strawberry_django.field(
        description="The id of the row that was trashed."
    )
    contents: JSON = strawberry_django.field(
        description="How many rows of each model went with it: {'app.Model': 3}."
    )
    created_at: datetime.datetime = strawberry_django.field(
        description="When they were trashed."
    )

    @strawberry_django.field(
        description="What was trashed: `mail.Category`, `mail.TaskList`, `mail.Task` or `mail.MailProvider`.",
        only=["root_type"],
    )
    def root_model(self) -> str:
        return self.root_type.model_class()._meta.label  # type: ignore[attr-defined]


@kante.django_type(
    kmodels.Archive,
    description="A mailbox's retirement: read-only and out of lists until reinstated.",
)
class Retirement:
    id: strawberry.ID
    user: User | None = strawberry_django.field(description="Who retired it.")
    reason: str = strawberry_django.field(description="Why it was retired.")
    created_at: datetime.datetime = strawberry_django.field(
        description="When it was retired."
    )
