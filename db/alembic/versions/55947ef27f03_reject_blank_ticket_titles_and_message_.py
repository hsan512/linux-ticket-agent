"""reject blank ticket titles and message bodies

The API already rejects a blank title or question (422); these CHECKs are the backstop
for every other path that writes: the worker (an agent answer), staff replies, notices.
"Blank" means no non-whitespace character at all, so "", "   " and "\\n\\t" all fail.
The regex is used because btrim() strips only spaces, not tabs or newlines.

Revision ID: 55947ef27f03
Revises: 0fd86f60d404
Create Date: 2026-12-25 15:43:23.399410

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "55947ef27f03"
down_revision: Union[str, Sequence[str], None] = "0fd86f60d404"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_check_constraint(
        "tickets_title_check", "tickets", "title ~ '[^[:space:]]'"
    )
    op.create_check_constraint(
        "messages_body_check", "messages", "body ~ '[^[:space:]]'"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("messages_body_check", "messages", type_="check")
    op.drop_constraint("tickets_title_check", "tickets", type_="check")
