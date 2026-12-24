"""L'adaptateur Keycloak, contre un faux Keycloak qui signe avec une vraie cle RSA.

Ce qui est prouve ici : un jeton n'est accepte que signe par le realm, emis par
lui, encore valide et demande par un client nomme ; le role « admin » du realm
donne le role global ; la connexion relaie le mot de passe et rend le jeton de
Keycloak ; l'annuaire passe par le compte de service ; et ce que Keycloak tient
seul (inscription, mot de passe) est refuse en 501, pas en 500.
"""

import asyncio
import json
import time
import uuid

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.application.ports.iam import (
    GlobalRole,
    IamUnavailable,
    IamUnsupported,
    InvalidCredentials,
    InvalidToken,
    TokenExpired,
)
from app.core.database import get_db
from app.core.dependencies import (
    get_hypervisor,
    get_iam,
    get_network,
    get_notifications,
    get_token_decoder,
)
from app.infrastructure.iam.keycloak_iam import KeycloakConfig, KeycloakIamClient
from app.main import app
from app.shared.seed.loader import load_rights_catalog

URL = "https://kc.test"
REALM = "gandal"
ISS = f"{URL}/realms/{REALM}"
ALICE = str(uuid.uuid4())
ROOT = str(uuid.uuid4())

CLE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
AUTRE_CLE = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(cle, kid):
    d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cle.public_key()))
    d.update(kid=kid, use="sig", alg="RS256")
    return d


def jeton(sub=ALICE, *, cle=CLE, kid="k1", iss=ISS, azp="gandal-frontend", exp=300,
          roles=("user",), email="alice@x.cm", aud=("account", "gandal-backend", "gandal-iam"),
          acr="1"):
    now = int(time.time())
    claims = {
        "sub": sub, "iss": iss, "azp": azp, "typ": "Bearer", "iat": now, "exp": now + exp,
        "email": email, "given_name": "Alice", "family_name": "Ngono",
        "realm_access": {"roles": list(roles)},
        "acr": acr,
    }
    if aud is not None:
        claims["aud"] = list(aud) if not isinstance(aud, str) else aud
    return jwt.encode(claims, cle, algorithm="RS256", headers={"kid": kid})


class FauxKeycloak:
    def __init__(self):
        self.annuaire_permis = True
        self.comptes = {"alice@x.cm": ("secret", ALICE, ("user",)),
                        "root@x.cm": ("secret", ROOT, ("user", "admin"))}
        self.appels = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.appels.append((req.method, req.url.path))
        p = req.url.path
        if p == f"/realms/{REALM}/protocol/openid-connect/certs":
            return httpx.Response(200, json={"keys": [_jwk(CLE, "k1")]})
        if p == f"/realms/{REALM}/protocol/openid-connect/token":
            f = dict(httpx.QueryParams(req.content.decode()))
            if f.get("client_secret") != "s3cret":
                return httpx.Response(401, json={"error": "unauthorized_client"})
            if f["grant_type"] == "client_credentials":
                return httpx.Response(200, json={"access_token": "svc", "expires_in": 300})
            mdp, sub, roles = self.comptes.get(f["username"], (None, None, ()))
            if mdp is None or f["password"] != mdp:
                return httpx.Response(401, json={"error": "invalid_grant"})
            return httpx.Response(200, json={
                "access_token": jeton(sub, azp="iaas-api", roles=roles, email=f["username"]),
                "expires_in": 300})
        if p.startswith(f"/admin/realms/{REALM}/"):
            if not self.annuaire_permis or req.headers.get("authorization") != "Bearer svc":
                return httpx.Response(403)
            reste = p.removeprefix(f"/admin/realms/{REALM}/")
            gens = [{"id": ALICE, "email": "alice@x.cm", "firstName": "Alice", "lastName": "Ngono"},
                    {"id": ROOT, "email": "root@x.cm", "firstName": "Root", "lastName": ""}]
            if reste == "users/count":
                return httpx.Response(200, json=len(gens))
            if reste == "users":
                email = req.url.params.get("email")
                return httpx.Response(200, json=[g for g in gens if not email or g["email"] == email])
            if reste == "roles/admin/users":
                return httpx.Response(403)   # exigerait view-realm : jamais demande
            if reste.endswith("/role-mappings/realm/composite"):
                uid = reste.split("/")[1]
                roles = [{"name": "user"}] + ([{"name": "admin"}] if uid == ROOT else [])
                return httpx.Response(200, json=roles)
            if reste.startswith("users/"):
                g = [g for g in gens if g["id"] == reste.split("/")[1]]
                return httpx.Response(200, json=g[0]) if g else httpx.Response(404)
        return httpx.Response(404)


@pytest.fixture
def kc():
    return FauxKeycloak()


@pytest.fixture
def kiam(kc):
    cfg = KeycloakConfig(URL, REALM, "iaas-api", "s3cret",
                         frozenset({"iaas-api", "gandal-frontend"}))
    return KeycloakIamClient(cfg, load_rights_catalog().right_codes,
                             http_factory=lambda: httpx.Client(transport=httpx.MockTransport(kc)))


def run(coro):
    return asyncio.run(coro)


# ─── les jetons ─────────────────────────────────────────────────────────────
def test_jeton_valide_donne_l_identite(kiam):
    ident = kiam.decode(jeton())
    assert (ident.user_id, ident.email, ident.first_name, ident.role) == (
        ALICE, "alice@x.cm", "Alice", GlobalRole.USER)


def test_le_role_admin_du_realm_donne_le_role_global_avec_le_second_facteur(kiam):
    assert kiam.decode(jeton(ROOT, roles=("user", "admin"), acr="2")).role == GlobalRole.ADMIN


@pytest.mark.parametrize("acr", ["1", None, "abc"])
def test_admin_sans_second_facteur_reste_utilisateur(kiam, acr):
    assert kiam.decode(jeton(ROOT, roles=("user", "admin"), acr=acr)).role == GlobalRole.USER


@pytest.mark.parametrize("modif", [
    {"cle": AUTRE_CLE},                 # signature d'une autre cle
    {"iss": "https://ailleurs/realms/gandal"},
    {"azp": "client-inconnu"},          # demande par un client non nomme
    {"kid": "inconnu"},
    {"aud": ("account", "gandal-iam")},  # emis pour un autre service du realm
    {"aud": None},
])
def test_jeton_refuse(kiam, modif):
    with pytest.raises(InvalidToken):
        kiam.decode(jeton(**modif))


def test_audience_en_chaine_simple(kiam):
    assert kiam.decode(jeton(aud="gandal-backend")).user_id == ALICE


def test_jeton_expire(kiam):
    with pytest.raises(TokenExpired):
        kiam.decode(jeton(exp=-60))


def test_jeton_hs256_signe_avec_le_secret_du_simulateur_refuse(kiam):
    faux = jwt.encode({"sub": ALICE, "iss": ISS, "azp": "gandal-frontend",
                       "iat": int(time.time()), "exp": int(time.time()) + 60},
                      "dev-secret-change-me", algorithm="HS256", headers={"kid": "k1"})
    with pytest.raises(InvalidToken):
        kiam.decode(faux)


def test_un_kid_inconnu_ne_martele_pas_keycloak(kiam, kc):
    kiam.decode(jeton())
    for _ in range(5):
        with pytest.raises(InvalidToken):
            kiam.decode(jeton(kid="inconnu"))
    assert sum(1 for _, p in kc.appels if p.endswith("/certs")) == 1


# ─── connexion ──────────────────────────────────────────────────────────────
def test_connexion_relaie_et_rend_le_jeton_de_keycloak(kiam):
    tok = run(kiam.login("alice@x.cm", "secret"))
    assert kiam.decode(tok.access_token).user_id == ALICE
    assert tok.expires_in == 300


def test_mauvais_mot_de_passe(kiam):
    with pytest.raises(InvalidCredentials):
        run(kiam.login("alice@x.cm", "faux"))


def test_client_sans_octroi_password_n_est_pas_un_mauvais_mot_de_passe(kiam, kc):
    kc.comptes.clear()
    orig = kc.__call__

    def refus(req):
        if req.url.path.endswith("/token") and b"grant_type=password" in req.content:
            return httpx.Response(400, json={"error": "unauthorized_client"})
        return orig(req)
    kiam._http_factory = lambda: httpx.Client(transport=httpx.MockTransport(refus))
    with pytest.raises(IamUnsupported, match="page Keycloak"):
        run(kiam.login("alice@x.cm", "secret"))


def test_keycloak_injoignable_n_est_pas_un_mauvais_mot_de_passe():
    def panne(_):
        raise httpx.ConnectError("refuse")
    cfg = KeycloakConfig(URL, REALM, "iaas-api", "s3cret", frozenset({"iaas-api"}))
    kiam = KeycloakIamClient(
        cfg, [], http_factory=lambda: httpx.Client(transport=httpx.MockTransport(panne)))
    with pytest.raises(IamUnavailable):
        run(kiam.login("alice@x.cm", "secret"))


# ─── annuaire ───────────────────────────────────────────────────────────────
def test_invitation_par_email_trouve_un_compte_jamais_connecte(kiam):
    assert run(kiam.find_user_id_by_email("ROOT@x.cm")) == ROOT
    assert run(kiam.find_user_id_by_email("personne@x.cm")) is None


def test_get_user_et_liste(kiam):
    assert run(kiam.get_user(ROOT)).role == GlobalRole.ADMIN
    users, total = run(kiam.list_users(0, 10))
    assert total == 2 and {u.user_id for u in users} == {ALICE, ROOT}


def test_annuaire_interdit_est_dit(kiam, kc):
    kc.annuaire_permis = False
    with pytest.raises(IamUnavailable, match="view-users"):
        run(kiam.find_user_id_by_email("alice@x.cm"))


# ─── ce que Keycloak tient seul ─────────────────────────────────────────────
@pytest.mark.parametrize("appel", [
    lambda i: i.register_user("a@x.cm", "p", "A", "B"),
    lambda i: i.create_admin("a@x.cm", "p", "A", "B"),
    lambda i: i.change_password(ALICE, "a", "b"),
    lambda i: i.delete_account(ALICE),
])
def test_operations_tenues_par_keycloak(kiam, appel):
    with pytest.raises(IamUnsupported):
        run(appel(kiam))


# ─── appartenance : rechargee au demarrage, sans connaitre les comptes ──────
def test_restaurer_un_projet_avant_toute_connexion(kiam):
    kiam.restore_project("p1", ALICE, {ROOT: ["vm.view"]})
    assert run(kiam.list_projects(ALICE)) == frozenset({"p1"})
    assert run(kiam.get_rights(ROOT, "p1")) == frozenset({"vm.view"})


# ─── de bout en bout, par les routes ────────────────────────────────────────
@pytest.fixture
def api(db, kiam, hypervisor, network, notifications):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_iam] = lambda: kiam
    app.dependency_overrides[get_token_decoder] = lambda: kiam.decode
    app.dependency_overrides[get_hypervisor] = lambda: hypervisor
    app.dependency_overrides[get_network] = lambda: network
    app.dependency_overrides[get_notifications] = lambda: notifications
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_portail_connexion_puis_me(api):
    r = api.post("/api/v1/auth/login", json={"email": "alice@x.cm", "password": "secret"})
    assert r.status_code == 200, r.text
    me = api.get("/api/v1/auth/me",
                 headers={"Authorization": f"Bearer {r.json()['access_token']}"})
    assert me.status_code == 200 and me.json()["email"] == "alice@x.cm"


def test_portail_mauvais_mot_de_passe_401(api):
    r = api.post("/api/v1/auth/login", json={"email": "alice@x.cm", "password": "non"})
    assert r.status_code == 401


def test_inscription_par_l_api_501_avec_la_raison(api):
    r = api.post("/api/v1/auth/register", json={
        "email": "n@x.cm", "password": "motdepasse123", "first_name": "N", "last_name": "X"})
    assert r.status_code == 501, r.text
    assert r.json()["error"]["code"] == "not_implemented"
    assert "Keycloak" in r.json()["error"]["message"]


def test_jeton_du_simulateur_refuse_par_les_routes(api):
    faux = jwt.encode({"sub": ALICE, "email": "a", "first_name": "", "last_name": "",
                       "role": "admin", "iat": int(time.time()), "exp": int(time.time()) + 60},
                      "dev-secret-change-me", algorithm="HS256")
    r = api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {faux}"})
    assert r.status_code == 401
