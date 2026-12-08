"""Une erreur du groupe Reseau ne devient ni un 500, ni une suppression a moitie.

Le simulateur ne levait jamais ``NetworkError`` ; l'agent reel, si (refus,
conflit, suppression non prise en charge). Les appels qui ne l'attrapent pas
passent par le filet commun d'``app.core.errors``.
"""

from app.application.ports.network import NetworkError, NetworkUnavailable
from app.shared.models.networks import Network
from app.shared.models.projects import Project
from tests.support import login_header


def _confirm(client, path, headers):
    preview = client.post(path, headers=headers, json={})
    assert preview.status_code == 200, preview.text
    return client.post(
        path, headers=headers, json={"confirmation_text": preview.json()["confirmation_text"]}
    )


async def _projet_et_reseau(client, iam):
    headers = await login_header(iam)
    project = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    network = client.post(
        f"/api/v1/projects/{project['id']}/networks", headers=headers, json={"name": "lan"}
    ).json()
    return headers, project, network


async def test_refus_du_reseau_a_la_suppression_d_un_reseau(client, db, iam, network):
    headers, project, created = await _projet_et_reseau(client, iam)

    async def refuse(_):
        raise NetworkError("suppression non prise en charge")

    network.delete_network = refuse
    response = _confirm(
        client, f"/api/v1/projects/{project['id']}/networks/{created['id']}/deletion", headers
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    assert "non prise en charge" not in response.text
    db.expire_all()
    assert db.get(Network, created["id"]) is not None


async def test_refus_du_reseau_a_la_suppression_d_un_projet(client, db, iam, network):
    """Cet appel n'attrapait rien : c'etait un 500."""
    headers, project, created = await _projet_et_reseau(client, iam)

    async def refuse(_):
        raise NetworkError("suppression non prise en charge")

    network.delete_network = refuse
    response = _confirm(client, f"/api/v1/projects/{project['id']}/deletion", headers)
    assert response.status_code == 502
    db.expire_all()
    assert db.get(Project, project["id"]) is not None
    assert db.get(Network, created["id"]) is not None


async def test_reseau_indisponible_non_attrape_donne_503(client, db, iam, network):
    headers, project, _ = await _projet_et_reseau(client, iam)
    network.available = False
    response = _confirm(client, f"/api/v1/projects/{project['id']}/deletion", headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "upstream_unavailable"
    db.expire_all()
    assert db.get(Project, project["id"]) is not None


async def test_refus_du_reseau_a_la_creation(client, iam, network):
    headers = await login_header(iam)
    project = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()

    async def refuse(*_):
        raise NetworkError("valeur invalide: project")

    network.create_network = refuse
    response = client.post(
        f"/api/v1/projects/{project['id']}/networks", headers=headers, json={"name": "lan"}
    )
    assert response.status_code == 502


def test_le_simulateur_n_est_pas_une_erreur_reseau():
    """Garde-fou : NetworkUnavailable reste un cas particulier de NetworkError."""
    assert issubclass(NetworkUnavailable, NetworkError)
