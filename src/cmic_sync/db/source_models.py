"""Tables de l'outil de planification (base `projetyous`), en lecture seule.

Reflète `projetyous.sql` (dump MariaDB 10.4). Ce schéma appartient à l'outil de planification :
l'intergiciel ne le migre jamais. La table `user` (identifiants de l'outil) n'est pas mappée,
l'intergiciel n'en a pas besoin.
"""

from __future__ import annotations

from datetime import date, time

from sqlalchemy import Date, Integer, MetaData, String, Time
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class SourceBase(DeclarativeBase):
    metadata = MetaData()


class Livraison(SourceBase):
    __tablename__ = "livraison"

    code_liv: Mapped[str] = mapped_column(String(30), primary_key=True)
    client: Mapped[str] = mapped_column("Client", String(30))
    heure_d: Mapped[time] = mapped_column(Time)
    date_d: Mapped[date] = mapped_column(Date)
    camion: Mapped[str] = mapped_column(String(20))
    statut: Mapped[str] = mapped_column(String(20))
    ncde: Mapped[str] = mapped_column("Ncde", String(20))
    quantite: Mapped[int | None] = mapped_column(Integer, default=0)
    chauffeur: Mapped[str] = mapped_column("Chauffeur", String(20))


class ConfigSysteme(SourceBase):
    __tablename__ = "config_systeme"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cle: Mapped[str | None] = mapped_column(String(50), unique=True)
    valeur: Mapped[str | None] = mapped_column(String(255))
