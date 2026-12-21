from pathlib import Path

import pytest

from cmic_sync.devtools.mysql_dump import iter_inserts

SQL = r"""
CREATE TABLE `livraison` (`code_liv` varchar(30) NOT NULL) ENGINE=InnoDB;
INSERT INTO `livraison` (`code_liv`, `Client`, `Ncde`, `quantite`) VALUES
('L1', 'O\'NEIL; SARL', 'ORD-1', 1),
('L2', 'DUPONT ''FILS''', 'ORD-2', NULL);
INSERT INTO `config_systeme` (`id`, `cle`, `valeur`) VALUES
(1, 'taux_penalite', '150');
"""


def test_iter_inserts_parses_tuples_quotes_and_nulls():
    assert list(iter_inserts(SQL)) == [
        (
            "livraison",
            ["code_liv", "Client", "Ncde", "quantite"],
            [("L1", "O'NEIL; SARL", "ORD-1", 1), ("L2", "DUPONT 'FILS'", "ORD-2", None)],
        ),
        ("config_systeme", ["id", "cle", "valeur"], [(1, "taux_penalite", "150")]),
    ]


def test_project_dump_parses_completely():
    dump = Path(__file__).parents[1] / "projetyous.sql"
    if not dump.exists():
        pytest.skip("projetyous.sql absent")

    tables = {name: (columns, rows) for name, columns, rows in iter_inserts(dump.read_text("utf-8"))}

    assert {"livraison", "config_systeme"} <= set(tables)
    columns, rows = tables["livraison"]
    assert rows and all(len(row) == len(columns) == 9 for row in rows)
