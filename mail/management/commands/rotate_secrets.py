"""Re-encrypt every stored credential (of mailboxes, logins and providers) with the first key of ``secrets.key_path``.

Put a new key on the first line of the key file, restart, run this, then drop the old key:

    python manage.py rotate_secrets
"""

from typing import Any

from django.core.management.base import BaseCommand
from django.db import transaction

from mail import crypto, models

FIELDS = {
    models.MailAccount: ("secret", "access_token", "smtp_secret"),
    models.OAuthLink: ("code_verifier",),
    models.MailProvider: ("secret",),
}


class Command(BaseCommand):
    help = "Re-encrypt stored mailbox and provider credentials with the newest key."

    def handle(self, *args: Any, **options: Any) -> None:
        rotated = 0
        with transaction.atomic():
            for model, fields in FIELDS.items():
                # Trashed and retired rows too, by update: a retired mailbox refuses save().
                rows = model._base_manager.select_for_update().only("id", *fields)
                for row in rows:
                    values = {f: getattr(row, f) for f in fields}
                    rows.filter(pk=row.pk).update(
                        **{f: crypto.rotate(v) if v else v for f, v in values.items()}
                    )
                    rotated += 1
        self.stdout.write(self.style.SUCCESS(f"Re-encrypted {rotated} rows."))
