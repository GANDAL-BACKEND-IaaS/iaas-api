"""Le port IAM tenu par Keycloak.

CE QUI VIENT DE KEYCLOAK. L'identite : qui tu es, ton role global, et la
preuve qu'on ne te l'a pas invente. Un jeton est accepte seulement s'il est
signe par une cle publiee par le realm (RS256), emis par ce realm, encore
valide, et demande par un client que l'on a nomme.

CE QUI RESTE ICI. L'appartenance aux projets et les droits des invites. Ils
vivent deja dans la base metier et sont recharges au demarrage
(« restore_project ») : on reprend exactement la mecanique du simulateur, pour
ne pas inventer une seconde facon de compter les membres.

CE QUI EST REFUSE. Inscription, mot de passe, suppression de compte : c'est
Keycloak qui les tient. Les rejouer ici donnerait deux sources de verite que
rien ne synchronise, et un mot de passe change dans le portail ne le serait
pas dans Keycloak. « IamUnsupported » le dit, avec l'endroit ou le faire.

LE MOT DE PASSE TRAVERSE L'API, une fois, vers le point « token » de Keycloak
(octroi « password »). C'est ce que le portail sait faire aujourd'hui. Le
remplacer par une redirection OIDC avec PKCE est le pas suivant : le portail ne
verrait plus jamais le mot de passe.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import jwt

from app.application.ports.iam import (
    AuthToken,
    GlobalRole,
    IamUnavailable,
    IamUnsupported,
    Identity,
    InvalidCredentials,
    InvalidToken,
    Right,
    TokenExpired,
    UserNotFound,
    UserUpdate,
)
from app.infrastructure.iam.fake_iam import FakeIamClient, _UserRecord

_OU_LE_FAIRE = "se fait dans Keycloak (page de compte du realm), pas par cette API"


@dataclass(frozen=True)
class KeycloakConfig:
    url: str                          # https://192.168.123.50:8443
    realm: str                        # gandal
    client_id: str                    # client confidentiel de l'API
    client_secret: str
    accepted_clients: frozenset[str]  # « azp » admis : l'API, le portail, la CLI...
    admin_role: str = "admin"
    audience: str = "gandal-backend"  # vide : pas de controle d'audience
    admin_acr: str = "2"              # niveau exige pour le role admin ; vide : aucun
    verify: str | bool = True         # chemin de l'autorite GANDAL, ou True
    timeout: float = 10.0
    jwks_ttl: float = 300.0

    @property
    def issuer(self) -> str:
        return f"{self.url.rstrip('/')}/realms/{self.realm}"


class KeycloakIamClient(FakeIamClient):
    def __init__(
        self,
        config: KeycloakConfig,
        known_rights: Iterable[Right],
        http_factory: Callable[[], httpx.Client] | None = None,
    ):
        super().__init__(known_rights=known_rights, secret="inutilise", token_ttl=timedelta(0))
        self._cfg = config
        self._http_factory = http_factory or (
            lambda: httpx.Client(verify=config.verify, timeout=config.timeout)
        )
        self._jwks: dict[str, Any] = {}
        self._jwks_at = 0.0
        self._jwks_lock = threading.Lock()
        self._svc_token: tuple[str, float] | None = None

    # ─── connexion et jetons ────────────────────────────────────────────────
    async def login(self, email: str, password: str) -> AuthToken:
        data = {
            "grant_type": "password",
            "client_id": self._cfg.client_id,
            "client_secret": self._cfg.client_secret,
            "username": email.strip(),
            "password": password,
            "scope": "openid email profile",
        }
        r = self._post(self._token_url(), data)
        if r.status_code in (400, 401):
            # « invalid_grant » : identifiants faux. Tout le reste (client sans
            # octroi « password », secret refuse) est une CONFIGURATION : le
            # dire comme un mauvais mot de passe enverrait l'usager reessayer
            # un mot de passe juste.
            erreur = (self._json(r) or {}).get("error") if r.content else None
            if erreur == "invalid_grant":
                raise InvalidCredentials()
            raise IamUnsupported(
                "La connexion par mot de passe n'est pas ouverte pour ce client : "
                "se connecter par la page Keycloak (redirection du portail)"
            )
        corps = self._json(r)
        jeton = corps.get("access_token")
        if not jeton:
            raise IamUnavailable("Keycloak n'a pas rendu de jeton")
        self._remember(self.decode(jeton))
        return AuthToken(access_token=jeton, expires_in=int(corps.get("expires_in", 0)))

    async def validate_token(self, token: str) -> Identity:
        return self.decode(token)

    def decode(self, token: str) -> Identity:
        """Verifie la signature, l'emetteur, l'expiration et le client. Synchrone."""
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.InvalidTokenError:
            raise InvalidToken() from None
        cle = self._key(kid)
        try:
            claims = jwt.decode(
                token,
                cle,
                algorithms=["RS256"],
                issuer=self._cfg.issuer,
                options={"require": ["sub", "exp", "iat", "iss"], "verify_aud": False},
            )
        except jwt.ExpiredSignatureError:
            raise TokenExpired() from None
        except jwt.InvalidTokenError:
            raise InvalidToken() from None
        # L'AUDIENCE de Keycloak vaut « account » par defaut : elle ne dit pas
        # pour qui le jeton a ete demande. « azp » le dit.
        if claims.get("azp") not in self._cfg.accepted_clients:
            raise InvalidToken()
        if claims.get("typ", "Bearer") != "Bearer":
            raise InvalidToken()
        # L'AUDIENCE : le jeton doit avoir ete emis POUR cette plateforme. Les
        # clients du portail et de la CLI la posent par un mappeur
        # (10-realm-gandal.sh, « audiences du jeton ») ; un jeton emis pour un
        # autre service du realm ne doit pas ouvrir cette API.
        if self._cfg.audience:
            aud = claims.get("aud") or []
            if self._cfg.audience not in ([aud] if isinstance(aud, str) else aud):
                raise InvalidToken()
        identity = self._identity_from_claims(claims)
        self._remember(identity)
        return identity

    # ─── annuaire : l'API d'administration, en lecture seule ────────────────
    async def get_user(self, user_id: str) -> Identity:
        record = self._users.get(user_id)
        if record is not None and record.identity.email:
            return record.identity
        r = self._admin_get(f"users/{user_id}")
        if r.status_code == 404:
            raise UserNotFound(user_id)
        return self._remember(self._identity_from_rep(self._json(r)))

    async def find_user_id_by_email(self, email: str) -> str | None:
        needle = email.strip().lower()
        r = self._admin_get("users", params={"email": needle, "exact": "true"})
        for rep in self._json(r) or []:
            if (rep.get("email") or "").lower() == needle:
                return self._remember(self._identity_from_rep(rep)).user_id
        return None

    async def list_users(self, offset: int, limit: int) -> tuple[tuple[Identity, ...], int]:
        total = int(self._json(self._admin_get("users/count")))
        reps = self._json(self._admin_get("users", params={"first": offset, "max": limit}))
        users = tuple(self._remember(self._identity_from_rep(rep)) for rep in reps)
        return users, total

    # ─── ce que Keycloak tient seul ─────────────────────────────────────────
    async def register_user(self, email, password, first_name, last_name) -> AuthToken:
        raise IamUnsupported(f"L'inscription {_OU_LE_FAIRE}")

    async def create_admin(self, email, password, first_name, last_name) -> Identity:
        raise IamUnsupported(f"La creation d'un administrateur {_OU_LE_FAIRE}")

    async def update_user(self, user_id: str, changes: UserUpdate) -> AuthToken:
        raise IamUnsupported(f"La modification du profil {_OU_LE_FAIRE}")

    async def change_password(self, user_id: str, old_password: str, new_password: str) -> None:
        raise IamUnsupported(f"Le changement de mot de passe {_OU_LE_FAIRE}")

    async def delete_account(self, user_id: str) -> None:
        raise IamUnsupported(f"La suppression du compte {_OU_LE_FAIRE}")

    # ─── appartenance : la base metier fait foi ─────────────────────────────
    def restore_project(self, project_id, owner_id, grants) -> None:
        """Comme le simulateur, mais sans exiger que l'on connaisse deja les comptes.

        Au demarrage, aucun utilisateur ne s'est encore connecte : les ignorer
        rendrait tous les projets orphelins jusqu'a la connexion de leur
        proprietaire. Un identifiant de la base vient d'un jeton deja verifie.
        """
        for user in (owner_id, *grants):
            self._placeholder(user)
        super().restore_project(project_id, owner_id, grants)

    def _get_user(self, user_id: str) -> _UserRecord:
        return self._users.get(user_id) or self._placeholder(user_id)

    # ─── prive ──────────────────────────────────────────────────────────────
    def _placeholder(self, user_id: str) -> _UserRecord:
        record = self._users.get(user_id)
        if record is None:
            record = _UserRecord(Identity(user_id, "", "", "", GlobalRole.USER), "")
            self._users[user_id] = record
        return record

    def _remember(self, identity: Identity) -> Identity:
        record = self._users.get(identity.user_id)
        if record is None:
            self._users[identity.user_id] = _UserRecord(identity, "")
        else:
            record.identity = identity
        return identity

    def _identity_from_claims(self, c: dict[str, Any]) -> Identity:
        roles = set((c.get("realm_access") or {}).get("roles") or ())
        # LE ROLE ADMIN SE MERITE PAR LE SECOND FACTEUR. Un compte admin connecte
        # par le client du portail (acr=1) entre comme simple utilisateur ; il
        # faut passer par « gandal-admin », qui demande acr_values=2. Sans cette
        # regle, le mot de passe seul d'un admin ouvrirait toute la plateforme.
        admin = self._cfg.admin_role in roles and self._niveau_suffisant(c.get("acr"))
        return Identity(
            user_id=c["sub"],
            email=(c.get("email") or c.get("preferred_username") or "").lower(),
            first_name=c.get("given_name") or "",
            last_name=c.get("family_name") or "",
            role=GlobalRole.ADMIN if admin else GlobalRole.USER,
        )

    def _niveau_suffisant(self, acr: Any) -> bool:
        if not self._cfg.admin_acr:
            return True
        try:
            return int(str(acr)) >= int(self._cfg.admin_acr)
        except (TypeError, ValueError):
            return False

    def _identity_from_rep(self, rep: dict[str, Any]) -> Identity:
        admin = self._is_admin(rep["id"])
        return Identity(
            user_id=rep["id"],
            email=(rep.get("email") or rep.get("username") or "").lower(),
            first_name=rep.get("firstName") or "",
            last_name=rep.get("lastName") or "",
            role=GlobalRole.ADMIN if admin else GlobalRole.USER,
        )

    def _is_admin(self, user_id: str) -> bool:
        # Compte par compte, roles composites compris. « roles/admin/users »
        # serait un seul appel, mais il exige « view-realm » : lire toute la
        # configuration du realm pour savoir qui est admin, c'est trop donner.
        r = self._admin_get(f"users/{user_id}/role-mappings/realm/composite")
        if r.status_code == 404:
            return False
        return any(role.get("name") == self._cfg.admin_role for role in self._json(r))

    def _key(self, kid: str | None):
        with self._jwks_lock:
            perime = time.monotonic() - self._jwks_at > self._cfg.jwks_ttl
            if perime or kid not in self._jwks:
                # Une cle inconnue force un rechargement : c'est ainsi qu'une
                # rotation de cle dans Keycloak passe sans redemarrer l'API.
                # Mais pas plus d'un rechargement toutes les 10 s : un jeton
                # forge avec un « kid » au hasard ne doit pas marteler Keycloak.
                if not perime and time.monotonic() - self._jwks_at < 10:
                    raise InvalidToken()
                r = self._get(f"{self._cfg.issuer}/protocol/openid-connect/certs")
                jeu = jwt.PyJWKSet.from_dict(self._json(r))
                self._jwks = {k.key_id: k.key for k in jeu.keys if k.key_id}
                self._jwks_at = time.monotonic()
            try:
                return self._jwks[kid]
            except KeyError:
                raise InvalidToken() from None

    def _service_token(self) -> str:
        if self._svc_token and self._svc_token[1] > time.monotonic() + 30:
            return self._svc_token[0]
        r = self._post(self._token_url(), {
            "grant_type": "client_credentials",
            "client_id": self._cfg.client_id,
            "client_secret": self._cfg.client_secret,
        })
        if r.status_code != 200:
            raise IamUnavailable(f"compte de service refuse par Keycloak ({r.status_code})")
        corps = self._json(r)
        self._svc_token = (corps["access_token"], time.monotonic() + int(corps.get("expires_in", 60)))
        return self._svc_token[0]

    def _admin_get(self, chemin: str, params: dict | None = None) -> httpx.Response:
        url = f"{self._cfg.url.rstrip('/')}/admin/realms/{self._cfg.realm}/{chemin}"
        r = self._get(url, params=params, headers={"Authorization": f"Bearer {self._service_token()}"})
        if r.status_code in (401, 403):
            raise IamUnavailable(
                "le compte de service de l'API n'a pas le droit de lire l'annuaire "
                "(roles realm-management : view-users, query-users)"
            )
        return r

    def _token_url(self) -> str:
        return f"{self._cfg.issuer}/protocol/openid-connect/token"

    def _post(self, url: str, data: dict) -> httpx.Response:
        try:
            with self._http_factory() as c:
                return c.post(url, data=data)
        except httpx.HTTPError as exc:
            raise IamUnavailable(f"Keycloak injoignable : {exc.__class__.__name__}") from None

    def _get(self, url: str, **kw) -> httpx.Response:
        try:
            with self._http_factory() as c:
                return c.get(url, **kw)
        except httpx.HTTPError as exc:
            raise IamUnavailable(f"Keycloak injoignable : {exc.__class__.__name__}") from None

    @staticmethod
    def _json(r: httpx.Response) -> Any:
        if r.status_code >= 500:
            raise IamUnavailable(f"Keycloak a repondu {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise IamUnavailable("Keycloak a rendu une reponse illisible") from None
