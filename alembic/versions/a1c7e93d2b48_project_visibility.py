"""Visibilite publique d'un projet : « is_public » et « public_summary ».

Un projet est PRIVE par defaut, et la migration ne change la visibilite
d'aucun projet existant : « server_default » pose « false » sur toutes les
lignes deja en base. L'inverse -- rendre public par defaut -- aurait publie
d'un coup tous les projets de la plateforme sans que personne le demande.

« public_summary » est nullable : un projet peut etre rendu public avant
d'etre decrit.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1c7e93d2b48"
down_revision: Union[str, Sequence[str], None] = "6c4d2a8e1f70"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Ajoute les deux colonnes, tous les projets existants restant prives."""
    op.add_column(
        "projects",
        sa.Column(
            "is_public",
            sa.Boolean(),
            nullable=False,
            # sa.false() se rend selon le dialecte : « false » sous PostgreSQL,
            # « 0 » sous SQLite. Une chaine litterale « 0 » aurait echoue sur
            # la base de production.
            server_default=sa.false(),
        ),
    )
    op.add_column("projects", sa.Column("public_summary", sa.Text(), nullable=True))


def downgrade() -> None:
    """Retire la visibilite publique. Les projets publies redeviennent prives."""
    op.drop_column("projects", "public_summary")
    op.drop_column("projects", "is_public")
