"""Injection des ports et de la configuration.

Point unique de branchement : les mocks seront remplaces par les vrais clients ici,
sans toucher a la logique metier.
"""

import shlex
from collections.abc import Callable
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import httpx

from app.application.ports.decision import DecisionPort
from app.application.ports.hypervisor import HypervisorPort
from app.application.ports.iam import GlobalRole, IamPort, Identity
from app.application.ports.network import NetworkPort
from app.application.ports.notifications import NotificationsPort
from app.core.database import SessionLocal
from app.core.settings import get_settings
from app.core.tokens import decode_token
from app.infrastructure.hypervisor.fake_hypervisor import FakeHypervisor
from app.infrastructure.hypervisor.xcpng_hypervisor import XcpNgHypervisor
from app.infrastructure.iam.fake_iam import FakeIamClient, stable_user_id
from app.infrastructure.iam.keycloak_iam import KeycloakConfig, KeycloakIamClient
from app.infrastructure.network.agent_network import AgentNetwork
from app.infrastructure.network.annuaire_db import AnnuaireDb
from app.infrastructure.network.fake_network import FakeNetwork
from app.infrastructure.notifications.fake_notifications import FakeNotifications
from app.shared.seed.loader import load_rights_catalog


@lru_cache
def get_token_decoder() -> Callable[[str], Identity]:
    """Valide localement les jetons emis par l'IAM, sans le rappeler."""
    settings = get_settings()
    if settings.iam_backend == "keycloak":
        iam = get_iam()
        return iam.decode  # type: ignore[attr-defined]
    secret = settings.iam_jwt_secret
    return lambda token: decode_token(token, secret)


def _secret_keycloak(chemin: str) -> str:
    """Le secret du client Keycloak : une ligne, fichier lisible du seul service."""
    fichier = Path(chemin)
    if fichier.stat().st_mode & 0o077:
        raise RuntimeError(f"{chemin} est lisible par d'autres comptes : chmod 600")
    secret = fichier.read_text().strip()
    if not secret or "\n" in secret:
        raise RuntimeError(f"{chemin} doit contenir le secret seul, sur une ligne")
    return secret


@lru_cache
def get_iam() -> IamPort:
    """Point unique de branchement IAM : simulateur, ou Keycloak selon « IAM_BACKEND »."""
    settings = get_settings()
    if settings.iam_backend == "keycloak":
        return KeycloakIamClient(
            KeycloakConfig(
                url=settings.keycloak_url,
                realm=settings.keycloak_realm,
                client_id=settings.keycloak_client_id,
                client_secret=_secret_keycloak(settings.keycloak_client_secret_file),
                accepted_clients=frozenset(
                    c.strip() for c in settings.keycloak_accepted_clients.split(",") if c.strip()
                ),
                admin_role=settings.keycloak_admin_role,
                audience=settings.keycloak_audience,
                admin_acr=settings.keycloak_admin_acr,
                verify=settings.keycloak_ca_file or True,
            ),
            known_rights=load_rights_catalog().right_codes,
        )
    if settings.iam_backend != "fake":
        raise RuntimeError(f"IAM_BACKEND inconnu : {settings.iam_backend!r} (fake ou keycloak)")
    client = FakeIamClient(
        secret=settings.iam_jwt_secret,
        token_ttl=timedelta(seconds=settings.iam_token_ttl_seconds),
        known_rights=load_rights_catalog().right_codes,
    )
    if settings.iam_seed_demo_users:
        client.add_user(
            "admin@iaas.cm", "admin123", "Admin", "Root", GlobalRole.ADMIN,
            user_id=stable_user_id("admin@iaas.cm"),
        )
        client.add_user(
            "alice@iaas.cm", "alice123", "Alice", "Ngono",
            user_id=stable_user_id("alice@iaas.cm"),
        )
        client.add_user(
            "bob@iaas.cm", "bob123", "Bob", "Mbarga",
            user_id=stable_user_id("bob@iaas.cm"),
        )
    return client


def _executeur_hyperviseur(settings) -> Callable[[list[str], float], tuple[int, str, str]]:
    """L executeur de l adaptateur XCP-ng. Synchrone : il part dans un fil.

    « gandal-ctl » tourne ICI : la dom0 n a que Python 3.6. Il joint lui-meme
    les hyperviseurs par la cle filtree, que sa configuration nomme. Les « xe »
    de l adaptateur partent vers le coordinateur par la MEME cle.

    « BatchMode=yes » : jamais d invite de mot de passe. Un backend qui
    attendrait une saisie se figerait sans que rien ne le dise.
    """
    import subprocess

    epinglage = (["-o", f"UserKnownHostsFile={settings.hypervisor_known_hosts}",
                  "-o", "StrictHostKeyChecking=yes"]
                 if settings.hypervisor_known_hosts
                 else ["-o", "StrictHostKeyChecking=accept-new"])
    base = [
        "ssh", "-o", "BatchMode=yes", *epinglage,
        "-o", f"ConnectTimeout={int(settings.decision_timeout_seconds) or 5}",
        "-o", "IdentitiesOnly=yes", "-i", settings.hypervisor_cle_ssh,
        f"{settings.hypervisor_utilisateur}@{settings.hypervisor_coordinateur}",
    ]

    def lancer(argv: list[str], delai: float) -> tuple[int, str, str]:
        if argv and argv[0] == "gandal-ctl":
            # LOCAL, et sans shell : la liste part telle quelle a execve.
            commande = [settings.hypervisor_gandal_ctl,
                        "-c", settings.hypervisor_gandal_ctl_conf, *argv[1:]]
        else:
            # LES ARGUMENTS SONT CITES UN PAR UN. Sans ca, un nom de VM
            # contenant une espace ou un point-virgule deviendrait une seconde
            # commande. Le filtre de la dom0 n a pas de shell non plus, mais une
            # seule barriere n en est pas deux.
            commande = base + [shlex.join(argv)]
        r = subprocess.run(commande, capture_output=True, text=True,
                           timeout=delai)
        return r.returncode, r.stdout, r.stderr

    return lancer


@lru_cache
def get_hypervisor() -> HypervisorPort:
    """Le simulateur, ou le vrai XCP-ng selon « HYPERVISOR_BACKEND »."""
    settings = get_settings()
    if settings.hypervisor_backend == "xcpng":
        return XcpNgHypervisor(
            _executeur_hyperviseur(settings),
            hote_par_defaut=settings.hypervisor_hote_defaut,
            reseau_par_defaut=settings.hypervisor_reseau_defaut,
            autorite_ssh=settings.hypervisor_autorite_ssh,
            acces=settings.hypervisor_acces,
        )
    return FakeHypervisor()


def _jeton_agent_reseau(chemin: str) -> str:
    """Le jeton porteur de l'agent Reseau : une ligne, fichier lisible du seul service."""
    fichier = Path(chemin)
    if fichier.stat().st_mode & 0o077:
        raise RuntimeError(f"{chemin} est lisible par d'autres comptes : chmod 600")
    jeton = fichier.read_text().strip()
    if not jeton or "\n" in jeton:
        raise RuntimeError(f"{chemin} doit contenir le jeton seul, sur une ligne")
    return jeton


@lru_cache
def get_network() -> NetworkPort:
    """La memoire locale, ou l'agent du groupe Reseau selon « NETWORK_BACKEND »."""
    settings = get_settings()
    if settings.network_backend == "agent":
        if not settings.network_agent_url:
            raise RuntimeError("NETWORK_BACKEND=agent sans NETWORK_AGENT_URL")
        client = httpx.AsyncClient(
            base_url=settings.network_agent_url,
            headers={"Authorization": f"Bearer {_jeton_agent_reseau(settings.network_agent_jeton_file)}"},
            verify=settings.network_agent_ca_file or True,
            timeout=settings.network_agent_timeout_seconds,
        )
        return AgentNetwork(
            client,
            AnnuaireDb(SessionLocal),
            cible=settings.network_agent_cible,
            zone=settings.network_agent_zone,
        )
    if settings.network_backend != "fake":
        raise RuntimeError(f"NETWORK_BACKEND inconnu : {settings.network_backend!r}")
    return FakeNetwork()


@lru_cache
def get_notifications() -> NotificationsPort:
    """Mock de notifications, remplace par le canal reel au moment de l'integration."""
    return FakeNotifications()


@lru_cache
def get_decision() -> DecisionPort | None:
    """Point unique de branchement du service de DECISION et de QUOTA.

    `@lru_cache` est délibéré : le client porte une session de rôle obtenue par
    `/sts/assume-role`, et en endosser une par requête multiplierait les appels
    sans rien gagner. La session est bornée et révocable — c'est son intérêt.
    """
    settings = get_settings()
    if settings.decision_backend == "off":
        # Rien n est demande a IAM. `authorize` le voit et garde son
        # comportement d avant — la greffe est inerte, pas permissive par
        # accident : elle n a simplement pas d interlocuteur.
        return None
    if settings.decision_backend == "fake":
        from app.infrastructure.iam.fake_decision import FakeDecisionClient
        return FakeDecisionClient(plan_par_defaut=settings.decision_fake_quota)
    # L'import est ICI et non en tête de fichier : le module réel exige
    # `gandal_garde`, et un backend en mode « fake » doit démarrer sans lui.
    from gandal_garde import ClientIam

    from app.infrastructure.iam.gandal_decision import GandalDecisionClient
    return GandalDecisionClient(ClientIam(
        settings.decision_url, settings.decision_key_file,
        role=settings.decision_role, fichier_ca=settings.decision_ca_file,
        delai_s=settings.decision_timeout_seconds))
