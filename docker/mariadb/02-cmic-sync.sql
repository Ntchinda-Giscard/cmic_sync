-- [Pile de test locale uniquement] Base de l'intergiciel et comptes dédiés.
-- En production : compte en LECTURE SEULE sur la base de l'outil de planification (EF-04, H3)
-- et compte distinct, en lecture-écriture, sur la base de l'intergiciel.
CREATE DATABASE IF NOT EXISTS cmic_sync CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'cmic_ro'@'%' IDENTIFIED BY 'cmic_ro_dev';
GRANT SELECT ON projetyous.* TO 'cmic_ro'@'%';

CREATE USER IF NOT EXISTS 'cmic_app'@'%' IDENTIFIED BY 'cmic_app_dev';
GRANT ALL PRIVILEGES ON cmic_sync.* TO 'cmic_app'@'%';

FLUSH PRIVILEGES;
