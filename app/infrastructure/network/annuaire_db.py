"""L'annuaire de l'adaptateur Reseau, lu dans la base d'iaas-api.

Une session courte par question : l'adaptateur est un singleton, la session
de la requete ne lui est pas transmise. Les lignes lues (reseau, VM) sont
deja validees quand le service appelle le port, puisqu'il les a chargees.
"""

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.shared.models.networks import Network
from app.shared.models.vms import Vm


class AnnuaireDb:
    """Implementation de ``Annuaire`` sur une fabrique de sessions SQLAlchemy."""

    def __init__(self, sessions: Callable[[], Session]) -> None:
        self._sessions = sessions

    def projet_du_reseau(self, network_id: str) -> str | None:
        with self._sessions() as db:
            row = db.get(Network, network_id)
            return row.project_id if row is not None else None

    def reseaux_du_projet(self, project_id: str) -> list[str]:
        with self._sessions() as db:
            return list(db.scalars(select(Network.id).where(Network.project_id == project_id)))

    def nom_de_la_vm(self, vm_id: str) -> str | None:
        with self._sessions() as db:
            row = db.get(Vm, vm_id)
            return row.name if row is not None else None
