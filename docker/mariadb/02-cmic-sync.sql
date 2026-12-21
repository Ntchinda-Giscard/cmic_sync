-- [Pile de test locale uniquement] Compte de l'intergiciel sur la base de l'outil de planification.
-- En production, faire de même sur le serveur du client : compte en LECTURE SEULE (EF-04, H3).
-- L'intergiciel n'a pas de base MySQL à lui : il crée son propre fichier SQLite.
CREATE USER IF NOT EXISTS 'cmic_ro'@'%' IDENTIFIED BY 'cmic_ro_dev';
GRANT SELECT ON projetyous.* TO 'cmic_ro'@'%';

FLUSH PRIVILEGES;
