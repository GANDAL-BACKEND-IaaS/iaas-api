"""Cas nominaux et limites de la liste des membres (F12)."""

from tests.support import login_header


async def test_list_members_includes_owner(client, iam):
    """Le proprietaire apparait dans les membres."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    response = client.get(f"/api/v1/projects/{created['id']}/members", headers=headers)
    assert response.status_code == 200
    assert response.json()["total_items"] == 1
    assert response.json()["items"][0]["role"] == "owner"


async def test_owner_cannot_be_removed(client, iam):
    """Le proprietaire ne peut pas etre retire : 409 invalid_state."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    me = client.get("/api/v1/auth/me", headers=headers).json()
    response = client.delete(
        f"/api/v1/projects/{created['id']}/members/{me['user_id']}", headers=headers
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"


def test_list_members_requires_a_token(client):
    """Sans jeton, la route est refusee."""
    assert client.get("/api/v1/projects/p1/members").status_code == 401


async def test_les_membres_portent_leur_identite(client, iam):
    """Un proprietaire doit pouvoir NOMMER ses membres.

    Sans ces champs, la seule route qui traduit un identifiant en personne est
    « GET /admin/users », reservee aux administrateurs : une interface n avait
    le choix qu entre afficher « usr-7f3a... » ou inventer un nom.
    """
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()

    membre = client.get(f"/api/v1/projects/{created['id']}/members", headers=headers).json()
    membre = membre["items"][0]

    assert membre["email"] == "u@x.cm"
    assert membre["first_name"] == "Ulrich"
    assert membre["last_name"] == "Kamga"


async def test_un_membre_sans_compte_iam_reste_visible(client, iam, db):
    """Une adhesion survit a la suppression du compte qu elle designe.

    Si « get_user » faisait tomber la liste, un seul compte efface rendrait la
    page inconsultable -- donc le membre fantome IMPOSSIBLE A RETIRER, ce qui
    est exactement la situation ou l on a besoin de le voir.
    """
    from app.shared.models.projects import Membership

    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    db.add(
        Membership(
            project_id=created["id"],
            user_id="usr-efface-du-iam",
            role="guest",
            additional_rights=[],
        )
    )
    db.commit()

    reponse = client.get(f"/api/v1/projects/{created['id']}/members", headers=headers)
    assert reponse.status_code == 200, reponse.text

    fantome = next(
        m for m in reponse.json()["items"] if m["user_id"] == "usr-efface-du-iam"
    )
    # Visible, et sans nom invente.
    assert fantome["email"] is None
    assert fantome["first_name"] is None
    assert fantome["last_name"] is None
    # Le reste de la page n est pas abime pour autant.
    proprietaire = next(m for m in reponse.json()["items"] if m["role"] == "owner")
    assert proprietaire["email"] == "u@x.cm"


async def test_la_modification_des_droits_rend_aussi_l_identite(client, iam, db):
    """« PUT .../rights » rend un « ProjectMemberOut » : meme forme, meme contenu.

    Les deux constructions vivaient cote a cote dans le service ; enrichir
    l une sans l autre aurait fait disparaitre le nom au moment precis ou
    l interface rafraichit la ligne apres un enregistrement.
    """
    from app.shared.models.projects import Membership

    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    invite = await iam.register_user("invite@x.cm", "pw", "Awa", "Njoya")
    invite_id = (await iam.validate_token(invite.access_token)).user_id
    await iam.invite_user(invite_id, created["id"], [])
    db.add(
        Membership(
            project_id=created["id"], user_id=invite_id, role="guest", additional_rights=[]
        )
    )
    db.commit()

    reponse = client.put(
        f"/api/v1/projects/{created['id']}/members/{invite_id}/rights",
        headers=headers,
        json={"additional_rights": ["vm.view"]},
    )
    assert reponse.status_code == 200, reponse.text
    assert reponse.json()["email"] == "invite@x.cm"
    assert reponse.json()["first_name"] == "Awa"
