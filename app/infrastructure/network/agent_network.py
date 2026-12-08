"""Adaptateur du port Reseau vers l'agent du groupe Reseau (depot agent_reseau).

L'agent expose des POST synchrones a corps fixe :
``{schema_version, target_id, mode, action, spec}``, authentifies par un jeton
porteur. Il deduplique lui-meme par l'empreinte du corps : rejouer un corps
identique renvoie le resultat enregistre au lieu de recommencer.

CE QUE LE PORT NE PORTE PAS, ET COMMENT ON LE RECONSTITUE
---------------------------------------------------------
* ``user_uuid`` : l'agent range chaque reseau sous un proprietaire et le
  verifie a chaque rattachement. Le cloisonnement d'iaas-api est le PROJET
  (un reseau appartient a un projet, pas a une personne, et survit au
  changement de proprietaire). On envoie donc l'identifiant du projet.
* Le projet d'un reseau, les reseaux d'un projet, le nom d'une VM : lus dans
  la base d'iaas-api par un ``Annuaire``, la ou le service les a deja.
* La VIF a debrancher : l'agent retire une VIF, pas un couple (reseau, VM).
  On la retrouve par l'inventaire XAPI (reference du reseau) croise avec les
  VIF de la VM.

ECARTS CONNUS AVEC L'AGENT (a traiter avec le groupe Reseau)
------------------------------------------------------------
* Aucune suppression d'environnement : ``xcpng.networks delete`` laisserait
  NetBox, pfSense, Kea et PowerDNS derriere lui. ``delete_network`` refuse
  donc explicitement au lieu de mentir.
* ``remove`` debranche la VIF sans la detruire : XAPI la rebranchera au
  prochain demarrage de la VM, sans reservation DHCP.
* ``update`` renomme le reseau XAPI ; le nom DNS du reseau reste l'ancien.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable
from typing import Any, Protocol

import httpx

from app.application.ports.hypervisor import VmRef
from app.application.ports.network import (
    NetworkError,
    NetworkPort,
    NetworkRef,
    NetworkUnavailable,
)

_ROUTES = {
    "environments": "/v1/environments",
    "vm-networks": "/v1/vm-networks",
    "xcpng.networks": "/v1/xcpng/networks",
    "xcpng.vifs": "/v1/xcpng/vifs",
    "xcpng.inventory": "/v1/xcpng/inventory",
}


class Annuaire(Protocol):
    """Ce qu'iaas-api sait deja et que le port ne transmet pas."""

    def projet_du_reseau(self, network_id: str) -> str | None: ...

    def reseaux_du_projet(self, project_id: str) -> list[str]: ...

    def nom_de_la_vm(self, vm_id: str) -> str | None: ...


def etiquette(texte: str, repli: str = "x") -> str:
    """Un libelle DNS (minuscules, chiffres, tirets, 1 a 40) tire d'un nom libre."""
    propre = re.sub(r"[^a-z0-9]+", "-", texte.lower()).strip("-")[:40].strip("-")
    return propre or repli


def _uuid(valeur: str, quoi: str) -> str:
    """L'agent n'accepte que l'UUID canonique en minuscules."""
    try:
        canonique = str(uuid.UUID(valeur))
    except (ValueError, TypeError, AttributeError):
        raise NetworkError(f"{quoi} n'est pas un UUID : {valeur!r}") from None
    if canonique != valeur:
        raise NetworkError(f"{quoi} n'est pas sous forme canonique : {valeur!r}")
    return canonique


def cle_projet(project_id: str) -> str:
    """Le champ ``project`` de l'agent : une lettre puis [a-z0-9_-], 64 au plus."""
    return "p" + _uuid(project_id, "project_id").replace("-", "")


class AgentNetwork(NetworkPort):
    """Client de l'agent Reseau. Toute ecriture part en ``mode: apply``."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        annuaire: Annuaire,
        *,
        cible: str,
        zone: str,
    ) -> None:
        if not cible:
            raise ValueError("network_agent_cible est vide")
        if not zone.endswith(".") or zone.startswith("."):
            raise ValueError("network_agent_zone doit finir par un point, ex. projets.gandal.lab.")
        self._http = client
        self._annuaire = annuaire
        self._cible = cible
        self._zone = zone

    # ─── transport ──────────────────────────────────────────────────────────

    async def _appel(self, domaine: str, action: str, spec: dict[str, Any], mode: str = "apply") -> Any:
        corps = {
            "schema_version": 1,
            "target_id": self._cible,
            "mode": mode,
            "action": action,
            "spec": spec,
        }
        try:
            reponse = await self._http.post(_ROUTES[domaine], json=corps)
        except httpx.TimeoutException:
            # L'agent a peut-etre agi : ne pas conclure a un echec propre.
            raise NetworkUnavailable(f"{domaine} {action} : delai depasse, etat a verifier") from None
        except httpx.HTTPError as exc:
            raise NetworkUnavailable(f"{domaine} {action} : agent injoignable ({type(exc).__name__})") from None
        try:
            donnees = reponse.json()
        except ValueError:
            donnees = {}
        if not isinstance(donnees, dict):
            donnees = {}
        if reponse.status_code == 200 and donnees.get("state") == "SUCCEEDED":
            resultat = (donnees.get("result") or {}).get("data") or {}
            return resultat.get("data")
        raise self._erreur(domaine, action, reponse.status_code, donnees)

    @staticmethod
    def _erreur(domaine: str, action: str, statut: int, donnees: dict[str, Any]) -> NetworkError:
        resultat = donnees.get("result") or {}
        detail = (
            donnees.get("error")
            or (resultat.get("data") or {}).get("error")
            or resultat.get("error")
            or donnees.get("state")
            or "sans detail"
        )
        execution = donnees.get("execution_id")
        suffixe = f" (execution {execution})" if execution is not None else ""
        message = f"{domaine} {action} : HTTP {statut}, {detail}{suffixe}"
        # 503 : script ou prerequis absent. 504 : delai cote agent.
        # 409 « en cours » : l'agent n'execute qu'une action a la fois, sans file.
        if statut in (503, 504) or (statut == 409 and "en cours" in str(detail)):
            return NetworkUnavailable(message)
        return NetworkError(message)

    # ─── resolution ─────────────────────────────────────────────────────────

    def _projet(self, network: NetworkRef) -> str:
        projet = self._annuaire.projet_du_reseau(network.network_id)
        if projet is None:
            raise NetworkError(f"reseau inconnu d'iaas-api : {network.network_id}")
        return projet

    async def _vifs(self, vm_uuid: str, reseaux: Iterable[str]) -> list[str]:
        """Les VIF de la VM posees sur l'un des reseaux donnes."""
        voulus = set(reseaux)
        if not voulus:
            return []
        inventaire = await self._appel("xcpng.inventory", "list", {}, mode="check") or {}
        refs = {n["ref"] for n in inventaire.get("network", []) if n.get("uuid") in voulus}
        if not refs:
            return []
        vifs = await self._appel("xcpng.vifs", "list", {"vm_uuid": vm_uuid}, mode="check") or {}
        return [v["uuid"] for v in vifs.get("items", []) if v.get("network") in refs]

    async def _retirer(self, project_id: str, vif_uuid: str) -> None:
        # Cle stable : retirer deux fois la meme VIF rejoue le premier retrait.
        cle = "r" + hashlib.sha256(vif_uuid.encode()).hexdigest()[:40]
        await self._appel(
            "vm-networks",
            "remove",
            {"resource_key": cle, "user_uuid": project_id, "vif_uuid": vif_uuid},
        )

    # ─── port ───────────────────────────────────────────────────────────────

    async def create_network(self, project_id: str, name: str) -> NetworkRef:
        """Cree l'environnement (VLAN, sous-reseau, DHCP, DNS) d'un reseau de projet.

        La cle est tiree au hasard : une cle derivee du nom ferait rejouer, apres
        un renommage, la creation d'un AUTRE reseau et rendrait son UUID.
        """
        projet = cle_projet(project_id)
        donnees = await self._appel(
            "environments",
            "create_network",
            {
                "resource_key": "n" + uuid.uuid4().hex[:24],
                "user_uuid": project_id,
                "project": projet,
                "network_hostname": f"{etiquette(name, 'reseau')}.{projet}.{self._zone}",
            },
        ) or {}
        network_uuid = donnees.get("network_uuid")
        if not network_uuid:
            raise NetworkError("environments create_network : succes sans network_uuid")
        return NetworkRef(_uuid(network_uuid, "network_uuid"))

    async def rename_network(self, network: NetworkRef, name: str) -> None:
        """Renomme le reseau XAPI. Le nom DNS pose a la creation ne suit pas."""
        projet = self._projet(network)
        libelle = "".join(c if 32 <= ord(c) < 127 else "?" for c in name)[:96] or "reseau"
        await self._appel(
            "xcpng.networks",
            "update",
            {
                "network_uuid": _uuid(network.network_id, "network_id"),
                "name": libelle,
                "description": f"iaas-api projet {projet}"[:256],
            },
        )

    async def attach_vm(self, network: NetworkRef, vm: VmRef) -> None:
        """Pose une VIF (non branchee : la VM la branche a son demarrage) et sa reservation.

        Cle tiree au hasard : ``remove`` laisse la VIF en place, et rejouer la
        cle d'un ancien rattachement rendrait l'ancien resultat sans rien poser.
        """
        project_id = self._projet(network)
        vm_uuid = _uuid(vm.vm_id, "vm_id")
        nom = etiquette(self._annuaire.nom_de_la_vm(vm.vm_id) or "", "vm")[:30].strip("-") or "vm"
        await self._appel(
            "vm-networks",
            "add",
            {
                "resource_key": "a" + uuid.uuid4().hex[:24],
                "user_uuid": project_id,
                "vm_uuid": vm_uuid,
                "network_uuid": _uuid(network.network_id, "network_id"),
                "hostname": f"{nom}-{vm_uuid[:8]}.{cle_projet(project_id)}.{self._zone}",
            },
        )

    async def detach_vm(self, network: NetworkRef, vm: VmRef) -> None:
        """Debranche les VIF de la VM sur ce reseau. Sans effet s'il n'y en a pas."""
        project_id = self._projet(network)
        for vif in await self._vifs(_uuid(vm.vm_id, "vm_id"), [network.network_id]):
            await self._retirer(project_id, vif)

    async def detach_vm_from_project(self, vm: VmRef, project_id: str) -> None:
        """Debranche la VM de tous les reseaux du projet, en un seul inventaire."""
        reseaux = self._annuaire.reseaux_du_projet(project_id)
        for vif in await self._vifs(_uuid(vm.vm_id, "vm_id"), reseaux):
            await self._retirer(project_id, vif)

    async def delete_network(self, network: NetworkRef) -> None:
        """L'agent ne sait pas defaire un environnement : on refuse, on ne masque pas."""
        raise NetworkError(
            "suppression d'un reseau non prise en charge par l'agent Reseau "
            f"(reseau {network.network_id}) : NetBox, pfSense, Kea et DNS resteraient en place"
        )
