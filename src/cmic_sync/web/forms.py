"""Formulaires des pages « Paramètres » : description des champs, lecture et validation."""

from __future__ import annotations

import types
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Union, get_args, get_origin

from pydantic import SecretStr, ValidationError

from cmic_sync.managed_config import Section


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"  # text | number | decimal | password | checkbox | select | textarea | email
    help: str = ""
    choices: tuple[tuple[str, str], ...] = ()
    placeholder: str = ""
    group: str = ""


@dataclass(frozen=True)
class SectionForm:
    name: str
    title: str
    intro: str
    fields: tuple[Field, ...]
    test_label: str | None = None
    test_field: Field | None = None

    def groups(self) -> list[tuple[str, list[Field]]]:
        out: dict[str, list[Field]] = {}
        for f in self.fields:
            out.setdefault(f.group, []).append(f)
        return list(out.items())


FORMS: dict[str, SectionForm] = {
    "source": SectionForm(
        name="source",
        title="Base de l'outil de planification",
        intro=(
            "Connexion MySQL/MariaDB à la base de l'outil de planification (projetyous), avec un compte "
            "en lecture seule : l'intergiciel n'y écrit jamais. Hôte vide : la connexion de la variable "
            "SOURCE_DATABASE_URL (ou DATABASE_URL en développement) est utilisée."
        ),
        fields=(
            Field("host", "Hôte", placeholder="ex. 192.168.1.20"),
            Field("port", "Port", "number"),
            Field("database", "Base de données", placeholder="projetyous"),
            Field("user", "Utilisateur (lecture seule)"),
            Field("password", "Mot de passe", "password"),
        ),
        test_label="Tester la connexion",
    ),
    "x3": SectionForm(
        name="x3",
        title="Sage X3",
        intro=(
            "Web services SOAP génériques CAdxWebServiceXmlCC. Le backend « simulé » ne contacte pas X3 "
            "(développement) : une commande y existe si son numéro respecte le format indiqué plus bas."
        ),
        fields=(
            Field(
                "backend",
                "Backend",
                "select",
                choices=(("fake", "Simulé (aucun appel à X3)"), ("soap", "SOAP (X3 réel)")),
            ),
            Field(
                "url",
                "URL du web service",
                placeholder="http://x3:8124/soap-generic/syracuse/collaboration/syracuse/CAdxWebServiceXmlCC",
            ),
            Field("pool_alias", "Alias du pool"),
            Field("lang", "Langue", placeholder="FRA"),
            Field("user", "Utilisateur"),
            Field("password", "Mot de passe", "password"),
            Field(
                "credentials_in_context",
                "Identifiants dans le callContext (X3 V6)",
                "checkbox",
                help="Décoché : authentification HTTP Basic (X3 V12 et suivantes).",
            ),
            Field("timeout_seconds", "Délai d'attente (s)", "decimal"),
            Field(
                "order_block_publication",
                "Web service de blocage des commandes",
                help="Web service d'import X3, appelé une fois par commande à bloquer.",
                group="Blocage des commandes (import X3)",
            ),
            Field(
                "block_import_template",
                "Modèle d'import",
                help="Modèle d'import X3 utilisé pour bloquer (I_MODIMP).",
                group="Blocage des commandes (import X3)",
            ),
            Field(
                "block_user",
                "Utilisateur inscrit dans X3",
                help="Code utilisateur indiqué comme auteur du blocage dans la ligne importée.",
                group="Blocage des commandes (import X3)",
            ),
            Field(
                "customer_block_publication",
                "Web service de blocage des clients",
                help="Seulement si « Client avec compte : bloquer » vaut « Le client » (page Traitement).",
                group="Blocage des clients (sous-programme à développer côté X3)",
            ),
            Field(
                "order_publication",
                "Publication commande",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "order_key_field",
                "Champ n° de commande",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "order_customer_field",
                "Champ client commandé",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "customer_publication",
                "Publication client",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "customer_key_field",
                "Champ code client",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "customer_type_field",
                "Champ type de client",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "misc_customer_type_values",
                "Valeurs « client divers »",
                help="Valeurs du champ type de client désignant un client divers, séparées par des virgules.",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "not_found_pattern",
                "Message « fiche inexistante »",
                help="Expression régulière reconnaissant le message X3 d'une commande introuvable.",
                group="Objets et champs X3 (à valider avec le consultant X3)",
            ),
            Field(
                "fake_order_pattern",
                "Format des commandes (backend simulé)",
                help="Expression régulière : en mode simulé, une commande existe si son numéro la respecte.",
                group="Backend simulé",
            ),
        ),
        test_label="Tester la connexion",
    ),
    "processing": SectionForm(
        name="processing",
        title="Traitement",
        intro="Fréquence et règles de blocage. Les changements s'appliquent au cycle suivant.",
        fields=(
            Field("enabled", "Traitement actif", "checkbox", help="Décoché : aucun cycle automatique."),
            Field("interval_seconds", "Intervalle entre deux cycles (s)", "number"),
            Field(
                "dry_run",
                "Mode simulation",
                "checkbox",
                help="Coché : aucune écriture dans X3, les blocages sont seulement journalisés.",
            ),
            Field(
                "delay_days",
                "Délai avant blocage (jours)",
                "number",
                help="La commande est bloquée quand la date du jour dépasse la date de livraison (date_d) "
                "de plus de ce nombre de jours.",
            ),
            Field(
                "excluded_statuses",
                "Statuts jamais bloqués",
                help="Statuts de livraison ignorés, séparés par des virgules. Vide : aucun n'est ignoré.",
            ),
            Field(
                "block_trigger",
                "Déclencheur du blocage",
                "select",
                choices=(("any", "Toute pénalité due"), ("max_threshold", "À partir d'un seuil maximum")),
            ),
            Field("max_threshold", "Seuil maximum", "decimal", help="Montant de pénalité d'une commande."),
            Field(
                "account_target",
                "Client avec compte : bloquer",
                "select",
                choices=(("order", "La commande"), ("customer", "Le client")),
            ),
            Field("log_retention_days", "Conservation du journal (jours)", "number"),
        ),
    ),
    "smtp": SectionForm(
        name="smtp",
        title="Serveur d'envoi d'emails (SMTP)",
        intro="Serveur utilisé pour le rapport d'anomalies envoyé aux personnes désignées.",
        fields=(
            Field("host", "Serveur SMTP", placeholder="smtp.exemple.com"),
            Field("port", "Port", "number", help="587 avec STARTTLS, 465 avec SSL, 25 sans chiffrement."),
            Field(
                "security",
                "Chiffrement",
                "select",
                choices=(("starttls", "STARTTLS"), ("ssl", "SSL/TLS"), ("none", "Aucun")),
            ),
            Field("user", "Utilisateur"),
            Field("password", "Mot de passe", "password"),
            Field("sender", "Adresse expéditeur", "email", placeholder="intergiciel@exemple.com"),
            Field("timeout_seconds", "Délai d'attente (s)", "decimal"),
        ),
        test_label="Envoyer un email de test",
        test_field=Field("test_recipient", "Destinataire de l'email de test", "email"),
    ),
    "alerts": SectionForm(
        name="alerts",
        title="Personnes désignées",
        intro=(
            "Destinataires du rapport des numéros de commande introuvables dans X3 (EF-15). "
            "Chaque anomalie n'est signalée qu'une fois."
        ),
        fields=(
            Field("recipients", "Adresses email", "textarea", help="Une adresse par ligne."),
            Field(
                "frequency",
                "Fréquence d'envoi",
                "select",
                choices=(
                    ("cycle", "À chaque cycle (dès qu'il y a de nouvelles anomalies)"),
                    ("hourly", "Au plus une fois par heure"),
                    ("daily", "Au plus une fois par jour"),
                ),
            ),
        ),
        test_label="Envoyer un email de test aux destinataires",
    ),
}


def _accepts_none(model: type[Section], name: str) -> bool:
    annotation = model.model_fields[name].annotation
    origin = get_origin(annotation)
    return origin in (Union, types.UnionType) and type(None) in get_args(annotation)


def display_values(form: SectionForm, section: Section) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for f in form.fields:
        value = getattr(section, f.name)
        if f.kind == "checkbox":
            values[f.name] = bool(value)
        elif f.kind == "password":
            values[f.name] = ""
        elif isinstance(value, list):
            values[f.name] = "\n".join(value)
        elif value is None:
            values[f.name] = ""
        elif isinstance(value, Decimal):
            values[f.name] = format(value, "f")
        else:
            values[f.name] = str(value)
    return values


def secrets_set(form: SectionForm, section: Section) -> set[str]:
    return {
        f.name
        for f in form.fields
        if f.kind == "password" and isinstance(getattr(section, f.name), SecretStr)
    }


@dataclass
class ParseResult:
    section: Section | None
    errors: dict[str, str]
    values: dict[str, Any]


def parse_section(
    form: SectionForm, model: type[Section], data: Mapping[str, Any], current: Section
) -> ParseResult:
    raw: dict[str, Any] = {}
    shown: dict[str, Any] = {}
    for f in form.fields:
        if f.kind == "checkbox":
            raw[f.name] = shown[f.name] = f.name in data
            continue
        value = str(data.get(f.name) or "").strip()
        if f.kind == "password":
            shown[f.name] = ""
            if data.get(f"{f.name}__clear"):
                raw[f.name] = None
            else:
                raw[f.name] = value or getattr(current, f.name)  # vide : on conserve l'existant
            continue
        shown[f.name] = value
        if not value:
            if _accepts_none(model, f.name):
                raw[f.name] = None
            continue  # valeur par défaut
        if f.kind == "decimal":
            value = value.replace(" ", "").replace("\u00a0", "").replace(",", ".")
        raw[f.name] = value
    try:
        return ParseResult(model.model_validate(raw), {}, shown)
    except ValidationError as exc:
        return ParseResult(None, translate_errors(exc), shown)


_MESSAGES = {
    "missing": "champ obligatoire",
    "int_parsing": "nombre entier attendu",
    "int_from_float": "nombre entier attendu",
    "float_parsing": "nombre attendu",
    "decimal_parsing": "nombre attendu",
    "bool_parsing": "oui / non attendu",
    "literal_error": "valeur non autorisée",
    "string_type": "texte attendu",
}


def translate_errors(exc: ValidationError) -> dict[str, str]:
    errors: dict[str, str] = {}
    for err in exc.errors():
        field = str(err["loc"][0]) if err["loc"] else "__all__"
        kind, ctx = err["type"], err.get("ctx") or {}
        if kind == "greater_than_equal":
            message = f"doit être supérieur ou égal à {ctx['ge']}"
        elif kind == "greater_than":
            message = f"doit être supérieur à {ctx['gt']}"
        elif kind == "less_than_equal":
            message = f"doit être inférieur ou égal à {ctx['le']}"
        elif kind == "less_than":
            message = f"doit être inférieur à {ctx['lt']}"
        elif kind == "value_error":
            message = str(err["msg"]).removeprefix("Value error, ")
        else:
            message = _MESSAGES.get(kind, str(err["msg"]))
        errors.setdefault(field, message)
    return errors
