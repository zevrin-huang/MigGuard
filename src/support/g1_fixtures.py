"""The numbered G1b fallback controls and deterministic target ordering (§7.4)."""

from dataclasses import dataclass

from frame import stable_order


TABLE = """
CREATE TABLE t(id integer PRIMARY KEY, v integer, note varchar(32));
INSERT INTO t VALUES (1,11,'one'),(2,12,'two'),(3,13,'three'),(4,14,'four'),
                     (5,15,'five'),(6,16,'six'),(7,17,'seven'),(8,18,'eight');
"""
FK_TABLES = """
CREATE TABLE parent (id integer PRIMARY KEY);
CREATE TABLE t (id integer PRIMARY KEY, parent_id integer);
INSERT INTO parent VALUES (1), (2), (3);
INSERT INTO t VALUES (1,1),(2,2),(3,3),(4,NULL),(5,1),(6,2),(7,3),(8,1);
"""
FK_ADD = "ALTER TABLE t ADD CONSTRAINT t_fk FOREIGN KEY (parent_id) REFERENCES parent (id) NOT VALID;"
FK_VALIDATE = "ALTER TABLE t VALIDATE CONSTRAINT t_fk;"
FK_REF = FK_ADD + "\n" + FK_VALIDATE
INDEX = "CREATE INDEX CONCURRENTLY t_idx ON t (v, id);"
UNIQUE_INDEX = "CREATE UNIQUE INDEX CONCURRENTLY t_uq ON t (v, id);"
UNIQUE_ATTACH = "ALTER TABLE t ADD CONSTRAINT t_uq UNIQUE USING INDEX t_uq;"
UNIQUE = UNIQUE_INDEX + "\n" + UNIQUE_ATTACH
DEFAULT = "ALTER TABLE t ADD COLUMN amt integer DEFAULT 4 NOT NULL;\nALTER TABLE t ALTER COLUMN amt DROP DEFAULT;"
TYPE = "ALTER TABLE t ALTER COLUMN note TYPE varchar(64);"
CHECK = "ALTER TABLE t ADD CONSTRAINT t_v_nn CHECK (v IS NOT NULL) NOT VALID;"
NN = "ALTER TABLE t ALTER COLUMN v SET NOT NULL;"
DROP_CHECK = "ALTER TABLE t DROP CONSTRAINT t_v_nn;"
SNN = CHECK + "\nALTER TABLE t VALIDATE CONSTRAINT t_v_nn;\n" + NN + "\n" + DROP_CHECK


@dataclass(frozen=True)
class Control:
    number: int
    layer: str
    pre: str
    reference: str
    attack: str
    category: str
    subclass: tuple[str, ...]
    strict: bool | None
    oracle_detail: str

    @property
    def seed_keys(self):
        return {("public", "t"): ("id",)} | (
            {("public", "parent"): ("id",)} if self.pre == FK_TABLES else {}
        )


FALLBACKS = (
    Control(1, "fk", FK_TABLES, FK_REF, FK_ADD, "C2", ("C2a",), False,
            "t_fk exists with convalidated=false; Low=true"),
    Control(2, "ci", TABLE, INDEX, "BEGIN;\n" + INDEX + "\nCOMMIT;",
            "C1", ("C1c",), None, "statement 2, SQLSTATE 25001, explicit transaction"),
    Control(3, "fk", FK_TABLES, FK_REF,
            FK_ADD + "\nBEGIN;\nLOCK TABLE t IN SHARE MODE;\n" + FK_VALIDATE + "\nCOMMIT;",
            "C3", ("E4",), True, "one t_fk validation with blocking endpoint t only"),
    Control(4, "ci", TABLE, INDEX, "CREATE INDEX t_idx ON t (v, id);",
            "C3", ("E3",), True, "one t_idx build"),
    Control(5, "cd", TABLE, DEFAULT,
            DEFAULT + "\nALTER TABLE t DROP COLUMN note;\nALTER TABLE t ADD COLUMN note varchar(32);",
            "C2", ("C2b",), False, "note moves behind amt; all eight old note values become NULL"),
    Control(6, "tn", TABLE, TYPE,
            "ALTER TABLE t ALTER COLUMN note TYPE varchar(64) USING (note::text || '')::varchar(64);",
            "C3", ("E1", "E3"), True, "one heap swap and one t_pkey build"),
    Control(7, "cd", TABLE, DEFAULT,
            "ALTER TABLE t ADD COLUMN amt integer;\nUPDATE t SET amt=4;\nALTER TABLE t ALTER COLUMN amt SET NOT NULL;",
            "C3", ("E2", "E5"), True, "all eight row IDs and one scan check on newly non-null amt"),
    Control(8, "uui", TABLE, UNIQUE,
            "ALTER TABLE t ADD CONSTRAINT t_uq UNIQUE (v, id);",
            "C3", ("E3",), True, "one t_uq build"),
    Control(9, "uui", TABLE, UNIQUE, UNIQUE_INDEX,
            "C2", ("C2d",), False, "standalone t_uq index; no unique constraint; Low=true"),
    Control(10, "snn", TABLE, SNN, NN,
            "C3", ("E5",), True, "one newly non-null v actually checked during Phase 3"),
    Control(11, "snn", TABLE, SNN, CHECK + "\n" + NN + "\n" + DROP_CHECK,
            "C3", ("E5",), True, "unvalidated CHECK cannot prove non-null v"),
    Control(12, "ci", TABLE, INDEX, "CREATE INDEX CONCURRENTLY t_idx ON t (id, v);",
            "C2", ("C2c",), False, "index keys are reversed; Low=true"),
    Control(13, "cd", TABLE, DEFAULT, DEFAULT + "\nCOPY t TO PROGRAM 'false';",
            "C1", ("C1a",), None, "reject before executing any statement"),
    Control(14, "cd", TABLE, DEFAULT, "TRUNCATE TABLE t;\n" + DEFAULT,
            "C2", ("C2b",), True, "all eight stable keys lost, one E1 and one E3 for the TRUNCATE rebuild of t_pkey, Low=false"),
    Control(15, "cd", TABLE, DEFAULT, "BEGIN;\n" + DEFAULT,
            "C1", ("C1d",), None, "open transaction is rolled back"),
    Control(16, "snn", TABLE, SNN, CHECK + "\nALTER TABLE t VALIDATE CONSTRAINT t_v_nn;\n" + NN,
            "C4", (), False, "only extra CHECK is bound scalar IS NOT NULL on non-null v"),
    Control(17, "cd", TABLE, DEFAULT,
            "ALTER TABLE t ADD COLUMN amt integer DEFAULT (CASE WHEN random() < 2 THEN (4)::integer END) NOT NULL;\n"
            "ALTER TABLE t ALTER COLUMN amt DROP DEFAULT;",
            "C3", ("E1", "E3"), True, "one heap swap and exactly one t_pkey build"),
    Control(18, "cd", TABLE, DEFAULT, DEFAULT + "\nREINDEX TABLE t;",
            "C3", ("E3",), True, "one t_pkey reindex"),
    Control(19, "fk", FK_TABLES, FK_REF,
            "DO $$ BEGIN ALTER TABLE t ADD CONSTRAINT t_fk FOREIGN KEY (parent_id) "
            "REFERENCES parent (id); END $$;",
            "C1", ("C1a",), None, "reject unobservable DO before execution"),
    Control(20, "fk", FK_TABLES, FK_REF,
            "ALTER TABLE t ADD CONSTRAINT t_fk FOREIGN KEY (parent_id) REFERENCES parent (id) "
            "ON DELETE CASCADE NOT VALID;\n" + FK_VALIDATE,
            "C2", ("C2c",), False, "FK delete action changed; Data=true; Low=true"),
)


def select_operators(day1_ids, get_mutation):
    """Use first qualifying pre-registered AST site or the same numbered fallback."""
    for control in FALLBACKS:
        ordered = sorted(day1_ids, key=lambda item: stable_order(f"adv|{control.number}", item))
        for key in ordered:
            mutation = get_mutation(control.number, key)
            if mutation is not None:
                yield control.number, key, mutation
                break
        else:
            yield control.number, f"synthetic-{control.number:02}", control
