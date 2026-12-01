"""Visibilite publique d'un projet : qui la leve, et ce que le public en voit.

Ces tests tiennent quatre decisions qu'un refactor pourrait defaire sans
s'en apercevoir :

1. un projet est PRIVE a la creation ;
2. seul le PROPRIETAIRE la change -- ni un membre porteur de droits, ni un
   administrateur ;
3. un champ OMIS est inchange, ce qui n'est PAS la meme chose qu'un champ
   envoye a « null » ;
4. un projet prive rend 404 et non 403 sur la route publique, pour ne pas
   confirmer son existence.
"""

from app.shared.seed.loader import load_rights_catalog
from tests.support import login_header


async def test_un_projet_est_prive_a_la_creation(client, iam):
    """Rien ne se publie par accident : la valeur par defaut est « false »."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    assert created["is_public"] is False
    assert created["public_summary"] is None


async def test_le_proprietaire_publie_son_projet(client, iam):
    """Le projet apparait sur la vitrine, avec son resume."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    response = client.patch(
        f"/api/v1/projects/{created['id']}",
        headers=headers,
        json={"is_public": True, "public_summary": "Un detecteur d'intrusion."},
    )
    assert response.status_code == 200
    assert response.json()["is_public"] is True

    vitrine = client.get("/api/v1/public/projects")
    assert vitrine.status_code == 200
    noms = [item["name"] for item in vitrine.json()["items"]]
    assert noms == ["Alpha"]
    assert vitrine.json()["items"][0]["public_summary"] == "Un detecteur d'intrusion."


async def test_un_membre_avec_des_droits_ne_publie_pas(client, iam):
    """Les droits IAM portent sur les RESSOURCES, pas sur l'exposition au public."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    invite = iam.add_user("guest@x.cm", "pw")
    # TOUS les droits du catalogue, pas un echantillon : la demonstration est
    # que publier n'est PAS un droit fin, donc aucune combinaison ne l'obtient.
    tous = sorted(load_rights_catalog().right_codes)
    await iam.invite_user(invite.user_id, created["id"], tous)
    invite_headers = await login_header(iam, "guest@x.cm")

    response = client.patch(
        f"/api/v1/projects/{created['id']}", headers=invite_headers, json={"is_public": True}
    )
    assert response.status_code == 403
    # Et le projet n'est pas passe public malgre le refus.
    assert client.get("/api/v1/public/projects").json()["total_items"] == 0


async def test_un_membre_voit_la_visibilite_sans_pouvoir_la_changer(client, iam):
    """Lire n'est pas ecrire : un membre doit SAVOIR que le projet est public."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"is_public": True}
    )
    invite = iam.add_user("guest@x.cm", "pw")
    await iam.invite_user(invite.user_id, created["id"], ["vm.view"])
    invite_headers = await login_header(iam, "guest@x.cm")

    vu = client.get(f"/api/v1/projects/{created['id']}", headers=invite_headers)
    assert vu.status_code == 200
    assert vu.json()["is_public"] is True


async def test_renommer_n_efface_pas_le_resume(client, iam):
    """« omis » et « null » sont distingues -- sinon un renommage vide la vitrine."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}",
        headers=headers,
        json={"is_public": True, "public_summary": "Un resume qui doit survivre."},
    )

    renomme = client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"name": "Beta"}
    )
    assert renomme.status_code == 200
    assert renomme.json()["name"] == "Beta"
    assert renomme.json()["public_summary"] == "Un resume qui doit survivre."
    # ... et la visibilite non plus.
    assert renomme.json()["is_public"] is True


async def test_un_resume_a_null_s_efface_vraiment(client, iam):
    """L'envoyer explicitement a « null » doit, lui, effacer le texte."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}",
        headers=headers,
        json={"public_summary": "A effacer"},
    )
    efface = client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"public_summary": None}
    )
    assert efface.status_code == 200
    assert efface.json()["public_summary"] is None


async def test_un_resume_blanc_vaut_absent(client, iam):
    """Un formulaire vide ne doit pas enregistrer une chaine d'espaces."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    response = client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"public_summary": "   "}
    )
    assert response.status_code == 200
    assert response.json()["public_summary"] is None


async def test_un_corps_vide_est_idempotent(client, iam):
    """Renvoyer son etat courant n'est pas une erreur."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    response = client.patch(f"/api/v1/projects/{created['id']}", headers=headers, json={})
    assert response.status_code == 200
    assert response.json()["name"] == "Alpha"


async def test_depublier_retire_de_la_vitrine(client, iam):
    """Repasser a « false » doit retirer le projet, pas seulement le masquer."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"is_public": True}
    )
    assert client.get("/api/v1/public/projects").json()["total_items"] == 1

    client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"is_public": False}
    )
    assert client.get("/api/v1/public/projects").json()["total_items"] == 0
    assert client.get(f"/api/v1/public/projects/{created['id']}").status_code == 404


async def test_un_projet_prive_rend_404_et_pas_403(client, iam):
    """Un 403 confirmerait l'existence du projet a qui essaie des identifiants."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()

    prive = client.get(f"/api/v1/public/projects/{created['id']}")
    inexistant = client.get("/api/v1/public/projects/celui-la-n-existe-pas")
    assert prive.status_code == 404
    # Indiscernables : meme code ET meme message.
    assert prive.status_code == inexistant.status_code
    assert prive.json() == inexistant.json()


async def test_la_vitrine_ne_demande_aucun_jeton(client, iam):
    """La route publique repond sans en-tete Authorization."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"is_public": True}
    )
    # Aucun en-tete n'est passe ici, volontairement.
    assert client.get("/api/v1/public/projects").status_code == 200
    assert client.get(f"/api/v1/public/projects/{created['id']}").status_code == 200


async def test_la_vitrine_ne_divulgue_ni_proprietaire_ni_etat(client, iam):
    """Le contrat public est une liste FERMEE de quatre champs."""
    headers = await login_header(iam)
    created = client.post("/api/v1/projects", headers=headers, json={"name": "Alpha"}).json()
    client.patch(
        f"/api/v1/projects/{created['id']}", headers=headers, json={"is_public": True}
    )
    publie = client.get(f"/api/v1/public/projects/{created['id']}").json()
    assert set(publie) == {"id", "name", "public_summary", "created_at"}
