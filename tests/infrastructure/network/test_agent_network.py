"""L'adaptateur de l'agent Reseau, contre un agent simule par httpx.MockTransport.

Chaque corps envoye est confronte aux regles de validation de l'agent
(gandal_agent/network/contracts.py, fonction ``valid``) : un champ refuse la-bas
doit echouer ici, pas sur le banc.
"""

import json
import re
import uuid

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.ports.hypervisor import VmRef
from app.application.ports.network import NetworkError, NetworkRef, NetworkUnavailable
from app.infrastructure.network.agent_network import AgentNetwork
from app.infrastructure.network.annuaire_db import AnnuaireDb
from app.shared.models.base import Base

PROJET = "0b6f2c1e-9a51-4c7e-8f3d-2a1b4c5d6e7f"
AUTRE_PROJET = "7d1e8f2a-3b4c-4d5e-9f6a-1b2c3d4e5f60"
RESEAU = "11111111-1111-4111-8111-111111111111"
RESEAU_AUTRE = "22222222-2222-4222-8222-222222222222"
VM = "33333333-3333-4333-8333-333333333333"
ZONE = "projets.gandal.lab."

# Regles recopiees de l'agent (branche refactor/decouple-overlay).
_DNS = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
REGLES = {
    "uuid": lambda v: isinstance(v, str) and str(uuid.UUID(v)) == v,
    "key": lambda v: bool(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", v)),
    "fqdn": lambda v: len(v) <= 253 and v.endswith(".") and all(re.fullmatch(_DNS, p) for p in v[:-1].split(".")),
    "name": lambda v: 1 <= len(v) <= 96 and v.isascii() and all(ord(c) >= 32 for c in v),
    "text": lambda v: len(v) <= 256 and all(ord(c) >= 32 for c in v),
}
CONTRATS = {
    ("/v1/environments", "create_network"): {
        "resource_key": "key", "user_uuid": "uuid", "project": "key", "network_hostname": "fqdn"},
    ("/v1/vm-networks", "add"): {
        "resource_key": "key", "user_uuid": "uuid", "vm_uuid": "uuid", "network_uuid": "uuid", "hostname": "fqdn"},
    ("/v1/vm-networks", "remove"): {"resource_key": "key", "user_uuid": "uuid", "vif_uuid": "uuid"},
    ("/v1/xcpng/networks", "update"): {"network_uuid": "uuid", "name": "name", "description": "text"},
    ("/v1/xcpng/vifs", "list"): {"vm_uuid": "uuid"},
    ("/v1/xcpng/inventory", "list"): {},
}


class Annuaire:
    def __init__(self):
        self.reseaux = {RESEAU: PROJET, RESEAU_AUTRE: AUTRE_PROJET}
        self.vms = {VM: "Serveur Web #1"}

    def projet_du_reseau(self, network_id):
        return self.reseaux.get(network_id)

    def reseaux_du_projet(self, project_id):
        return [n for n, p in self.reseaux.items() if p == project_id]

    def nom_de_la_vm(self, vm_id):
        return self.vms.get(vm_id)


class Agent:
    """Agent simule : valide le contrat, enregistre, repond ce qu'on lui dit."""

    def __init__(self):
        self.appels = []
        self.reponses = {}
        self.vifs = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer jeton-test"
        corps = json.loads(request.content)
        assert set(corps) == {"schema_version", "target_id", "mode", "action", "spec"}
        assert corps["schema_version"] == 1 and corps["target_id"] == "cluster-lab"
        contrat = CONTRATS[(request.url.path, corps["action"])]
        assert set(corps["spec"]) == set(contrat), corps["spec"]
        for champ, regle in contrat.items():
            assert REGLES[regle](corps["spec"][champ]), (champ, corps["spec"][champ])
        self.appels.append((request.url.path, corps))
        cle = (request.url.path, corps["action"])
        if cle in self.reponses:
            statut, donnees = self.reponses[cle]
            return httpx.Response(statut, json=donnees)
        return httpx.Response(200, json=self._succes(cle))

    def _succes(self, cle):
        data = {}
        if cle == ("/v1/environments", "create_network"):
            data = {"network_uuid": RESEAU, "prefix": "10.80.0.0/24"}
        elif cle == ("/v1/xcpng/inventory", "list"):
            data = {"network": [{"ref": "OpaqueRef:n1", "uuid": RESEAU}, {"ref": "OpaqueRef:n2", "uuid": RESEAU_AUTRE}]}
        elif cle == ("/v1/xcpng/vifs", "list"):
            data = {"items": self.vifs}
        return {"execution_id": 42, "state": "SUCCEEDED",
                "result": {"returncode": 0, "data": {"changed": True, "verified": True, "data": data}}}

    def actions(self):
        return [(chemin, c["mode"], c["action"]) for chemin, c in self.appels]


@pytest.fixture
def agent():
    return Agent()


@pytest.fixture
def reseau(agent):
    client = httpx.AsyncClient(
        base_url="https://agent.test:8444",
        transport=httpx.MockTransport(agent),
        headers={"Authorization": "Bearer jeton-test"},
    )
    return AgentNetwork(client, Annuaire(), cible="cluster-lab", zone=ZONE)


async def test_create_network_rend_l_uuid_de_l_agent(reseau, agent):
    ref = await reseau.create_network(PROJET, "Front Office")
    assert ref == NetworkRef(RESEAU)
    (chemin, corps), = agent.appels
    assert chemin == "/v1/environments" and corps["mode"] == "apply"
    spec = corps["spec"]
    assert spec["user_uuid"] == PROJET
    assert spec["project"] == "p" + PROJET.replace("-", "")
    assert spec["network_hostname"] == f"front-office.{spec['project']}.{ZONE}"


async def test_deux_creations_n_ont_pas_la_meme_cle(reseau, agent):
    """Une cle derivee du nom rejouerait un ancien reseau apres un renommage."""
    await reseau.create_network(PROJET, "a")
    await reseau.create_network(PROJET, "a")
    cles = {c["spec"]["resource_key"] for _, c in agent.appels}
    assert len(cles) == 2


async def test_create_network_refuse_un_projet_non_uuid(reseau, agent):
    with pytest.raises(NetworkError):
        await reseau.create_network("p1", "a")
    assert agent.appels == []


async def test_succes_sans_network_uuid_est_une_erreur(reseau, agent):
    agent.reponses[("/v1/environments", "create_network")] = (
        200, {"state": "SUCCEEDED", "result": {"data": {"data": {}}}})
    with pytest.raises(NetworkError):
        await reseau.create_network(PROJET, "a")


async def test_attach_vm_porte_le_projet_et_un_nom_dns_valide(reseau, agent):
    await reseau.attach_vm(NetworkRef(RESEAU), VmRef(VM))
    (chemin, corps), = agent.appels
    assert chemin == "/v1/vm-networks" and corps["action"] == "add"
    spec = corps["spec"]
    assert spec["user_uuid"] == PROJET and spec["vm_uuid"] == VM and spec["network_uuid"] == RESEAU
    assert spec["hostname"].startswith("serveur-web-1-33333333.")


async def test_attach_vm_sur_un_reseau_inconnu(reseau, agent):
    with pytest.raises(NetworkError):
        await reseau.attach_vm(NetworkRef("44444444-4444-4444-8444-444444444444"), VmRef(VM))
    assert agent.appels == []


async def test_detach_vm_ne_retire_que_la_vif_de_ce_reseau(reseau, agent):
    agent.vifs = [
        {"uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "network": "OpaqueRef:n1"},
        {"uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "network": "OpaqueRef:n2"},
        {"uuid": "cccccccc-cccc-4ccc-8ccc-cccccccccccc", "network": "OpaqueRef:gestion"},
    ]
    await reseau.detach_vm(NetworkRef(RESEAU), VmRef(VM))
    assert agent.actions() == [
        ("/v1/xcpng/inventory", "check", "list"),
        ("/v1/xcpng/vifs", "check", "list"),
        ("/v1/vm-networks", "apply", "remove"),
    ]
    spec = agent.appels[-1][1]["spec"]
    assert spec["vif_uuid"] == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert spec["user_uuid"] == PROJET


async def test_detach_vm_deux_fois_envoie_le_meme_corps(reseau, agent):
    """Meme corps, meme empreinte : l'agent rejoue le premier retrait."""
    agent.vifs = [{"uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "network": "OpaqueRef:n1"}]
    await reseau.detach_vm(NetworkRef(RESEAU), VmRef(VM))
    await reseau.detach_vm(NetworkRef(RESEAU), VmRef(VM))
    retraits = [c for _, c in agent.appels if c["action"] == "remove"]
    assert retraits[0] == retraits[1]


async def test_detach_vm_sans_vif_ne_retire_rien(reseau, agent):
    await reseau.detach_vm(NetworkRef(RESEAU), VmRef(VM))
    assert ("/v1/vm-networks", "apply", "remove") not in agent.actions()


async def test_detach_vm_from_project_garde_les_autres_projets(reseau, agent):
    agent.vifs = [
        {"uuid": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "network": "OpaqueRef:n1"},
        {"uuid": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "network": "OpaqueRef:n2"},
    ]
    await reseau.detach_vm_from_project(VmRef(VM), AUTRE_PROJET)
    retraits = [c["spec"] for _, c in agent.appels if c["action"] == "remove"]
    assert len(retraits) == 1
    assert retraits[0]["user_uuid"] == AUTRE_PROJET
    assert retraits[0]["vif_uuid"] == "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


async def test_detach_vm_from_project_sans_reseau_n_appelle_pas_l_agent(reseau, agent):
    await reseau.detach_vm_from_project(VmRef(VM), "99999999-9999-4999-8999-999999999999")
    assert agent.appels == []


async def test_rename_network(reseau, agent):
    await reseau.rename_network(NetworkRef(RESEAU), "Réseau élève")
    (chemin, corps), = agent.appels
    assert chemin == "/v1/xcpng/networks" and corps["action"] == "update"
    assert corps["spec"]["name"] == "R?seau ?l?ve"


async def test_delete_network_refuse_sans_appeler_l_agent(reseau, agent):
    with pytest.raises(NetworkError) as exc:
        await reseau.delete_network(NetworkRef(RESEAU))
    assert not isinstance(exc.value, NetworkUnavailable)
    assert agent.appels == []


@pytest.mark.parametrize(
    ("statut", "donnees", "attendue"),
    [
        (504, {"state": "UNKNOWN", "result": {"code": "execution_timeout"}}, NetworkUnavailable),
        (503, {"error": "script configure indisponible"}, NetworkUnavailable),
        (409, {"error": "une action est deja en cours; aucune mise en file"}, NetworkUnavailable),
        (409, {"state": "FAILED", "result": {"data": {"error": "conflit"}}}, NetworkError),
        (502, {"state": "FAILED", "result": {"data": {"error": "pfSense refuse"}}}, NetworkError),
        (422, {"error": "valeur invalide: project"}, NetworkError),
        (403, {"error": "operation interdite pour ce compte"}, NetworkError),
        (401, {"error": "authentification requise"}, NetworkError),
    ],
)
async def test_codes_http(reseau, agent, statut, donnees, attendue):
    agent.reponses[("/v1/environments", "create_network")] = (statut, donnees)
    with pytest.raises(NetworkError) as exc:
        await reseau.create_network(PROJET, "a")
    assert type(exc.value) is attendue


async def test_agent_injoignable():
    def refuse(request):
        raise httpx.ConnectError("refuse", request=request)

    client = httpx.AsyncClient(base_url="https://agent.test", transport=httpx.MockTransport(refuse))
    reseau = AgentNetwork(client, Annuaire(), cible="cluster-lab", zone=ZONE)
    with pytest.raises(NetworkUnavailable):
        await reseau.create_network(PROJET, "a")


def test_zone_sans_point_final_refusee():
    with pytest.raises(ValueError):
        AgentNetwork(httpx.AsyncClient(), Annuaire(), cible="c", zone="projets.gandal.lab")


def test_annuaire_db():
    from app.shared.models.networks import Network
    from app.shared.models.projects import Project
    from app.shared.models.vms import Vm

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions() as db:
        db.add(Project(id=PROJET, name="p", owner_id="u"))
        db.add(Network(id=RESEAU, project_id=PROJET, name="a"))
        db.add(Vm(id=VM, origin_project_id=PROJET, name="web", ram_gb=1, vcpu=1, vram_gb=0, ssd_gb=10))
        db.commit()
    annuaire = AnnuaireDb(sessions)
    assert annuaire.projet_du_reseau(RESEAU) == PROJET
    assert annuaire.projet_du_reseau(RESEAU_AUTRE) is None
    assert annuaire.reseaux_du_projet(PROJET) == [RESEAU]
    assert annuaire.nom_de_la_vm(VM) == "web"
