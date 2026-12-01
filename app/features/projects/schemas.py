"""Schemas des projets, membres et invitations."""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.shared.enums import InvitationStatus, MembershipRole
from app.shared.time import UtcDateTime


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("Le nom ne peut pas etre vide.")
    return value.strip()


def _trim_optional_name(value: str | None) -> str | None:
    """Un nom absent reste absent ; un nom fourni ne peut pas etre blanc."""
    if value is None:
        return None
    return _not_blank(value)


def _normalize_invitee_id(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("L'identifiant de l'invite ne peut pas etre vide.")
    return value


def _normalize_email(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip().lower()
    local, separator, domain = value.partition("@")
    if not separator or not local or not domain or any(char.isspace() for char in value):
        raise ValueError("Adresse email invalide.")
    return value


class ProjectCreateIn(BaseModel):
    """Corps de creation d'un projet (F12)."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"name": "Projet Alpha"}]})

    name: str = Field(min_length=1, max_length=128)

    _trim = field_validator("name")(_not_blank)


def _clean_summary(value: str | None) -> str | None:
    """Un resume vide ou blanc vaut « pas de resume », pas une chaine vide.

    Sans cela, effacer le texte dans un formulaire enregistrerait « " " » et la
    vitrine afficherait une ligne vide au lieu de montrer le nom seul.
    """
    if value is None:
        return None
    value = value.strip()
    return value or None


class ProjectUpdateIn(BaseModel):
    """Modification d'un projet. Reserve au proprietaire.

    TOUT CHAMP OMIS EST INCHANGE, et ce n'est pas la meme chose qu'un champ
    envoye a « null » : omettre « public_summary » garde le resume en place,
    l'envoyer a « null » l'effACE. C'est pour cela que les trois champs sont
    facultatifs et que le service distingue « non fourni » de « vide » --
    autrement, renommer un projet aurait efface son resume au passage.

    Le nom reste facultatif pour la meme raison : publier un projet ne doit pas
    obliger a renvoyer son nom.
    """

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"name": "Projet Alpha"},
                {"is_public": True, "public_summary": "Un detecteur d'intrusion sur reseau SDN."},
                {"is_public": False},
            ]
        }
    )

    name: str | None = Field(default=None, min_length=1, max_length=128)
    is_public: bool | None = None
    public_summary: str | None = Field(default=None, max_length=1000)

    _trim = field_validator("name")(_trim_optional_name)
    _clean = field_validator("public_summary")(_clean_summary)


class ProjectOut(BaseModel):
    """Projet renvoye par l'API, avec le role de l'utilisateur courant."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    owner_id: str
    current_user_role: MembershipRole
    created_at: UtcDateTime
    # La visibilite est rendue a TOUS les membres, pas au seul proprietaire :
    # un membre doit savoir que ce qu'il fabrique est visible du public. Seul
    # le droit de la CHANGER est reserve au proprietaire.
    is_public: bool
    public_summary: str | None


class PublicProjectOut(BaseModel):
    """Un projet publie, tel que le site public le montre, SANS authentification.

    CE QU'IL NE PORTE PAS, ET POURQUOI. Pas de « owner_id » : c'est un
    identifiant IAM, et le publier sur une page ouverte donnerait a n'importe
    qui de quoi enumerer les comptes. Pas de nom d'auteur non plus -- le
    traduire demanderait « GET /admin/users », qui exige le role
    administrateur ; une route publique ne peut pas l'appeler, et inventer un
    nom d'auteur est exactement ce que cette vitrine faisait avant.

    Pas d'etat (« en ligne », « en maintenance ») : rien ne le mesure. Pas de
    liste de technologies : le projet n'en declare aucune.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    public_summary: str | None
    created_at: UtcDateTime


class ProjectMemberOut(BaseModel):
    """Membre d'un projet : identite, profil, droits effectifs et date d'entree.

    POURQUOI L IDENTITE EST ICI. Ce schema ne portait que « user_id ». Or la
    seule route qui traduit un identifiant en personne, « GET /admin/users »,
    exige le role administrateur : un proprietaire de projet ne pouvait donc
    nommer aucun de ses propres membres, et une interface n avait le choix
    qu entre afficher « usr-7f3a… » ou inventer un nom.

    Les trois champs sont FACULTATIFS, et ce n est pas une precaution de
    style : une adhesion survit a la disparition du compte IAM qu elle
    designe. Les rendre obligatoires ferait echouer toute la liste a cause
    d un seul compte efface -- un membre fantome doit rester visible pour
    pouvoir etre retire.
    """

    user_id: str
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    role: MembershipRole
    profile_id: str | None
    rights: list[str]
    joined_at: UtcDateTime


class MemberRightsUpdateIn(BaseModel):
    """Modification des droits d'un invite. Champs omis = inchanges."""

    profile_id: str | None = None
    additional_rights: list[str] | None = None


class InvitationCreateIn(BaseModel):
    """Invitation : identifiant IAM ou email, avec profil et droits a la carte (R8)."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "email": "bob@iaas.cm",
                    "profile_id": "prof-lecteur",
                    "additional_rights": ["vm.request_create"],
                },
                {
                    "invitee_id": "usr-bob",
                    "profile_id": "prof-lecteur",
                    "additional_rights": ["vm.request_create"],
                },
            ]
        }
    )

    invitee_id: str | None = Field(default=None, min_length=1, max_length=36)
    email: str | None = Field(default=None, min_length=3, max_length=320)
    profile_id: str | None = None
    additional_rights: list[str] = Field(default_factory=list)

    _trim_invitee_id = field_validator("invitee_id")(_normalize_invitee_id)
    _clean_email = field_validator("email")(_normalize_email)

    @model_validator(mode="after")
    def _require_one_identifier(self) -> "InvitationCreateIn":
        if (self.invitee_id is None) == (self.email is None):
            raise ValueError("Fournir soit invitee_id, soit email, mais pas les deux.")
        return self


class InvitationOut(BaseModel):
    """Invitation et son etat."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    project_name: str
    inviter_id: str
    invitee_id: str
    invitee_email: str | None
    status: InvitationStatus
    profile_id: str | None
    additional_rights: list[str]
    created_at: UtcDateTime
    updated_at: UtcDateTime
