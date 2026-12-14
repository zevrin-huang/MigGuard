"""SQL for fresh, identically seeded PostgreSQL 16 trial databases."""
from dataclasses import dataclass


PAIRS = ("snn", "uui", "fk", "ci", "at_pass_e5", "tr_bigint")
VARIANTS = {p: ("C3", "C4") for p in PAIRS}
VARIANTS["tr_bigint"] = ("direct", "expand_contract")


def setup(cur, pair, rows):
    cur.execute("CREATE TABLE parent (id integer PRIMARY KEY, touches integer NOT NULL DEFAULT 0)")
    cur.execute("INSERT INTO parent(id) SELECT generate_series(1, 1024)")
    cur.execute("""
        CREATE TABLE items (
            id bigserial PRIMARY KEY, parent_id integer NOT NULL,
            external_key bigint NOT NULL, val integer, touches integer NOT NULL DEFAULT 0,
            payload text NOT NULL
        ) WITH (fillfactor=85)
    """)
    cur.execute("""
        INSERT INTO items(id,parent_id,external_key,val,payload)
        SELECT i, 1 + i %% 1024, i, i, repeat(md5(i::text), 6)
        FROM generate_series(1, %s) i
    """, (rows,))
    cur.execute("SELECT setval('items_id_seq', %s)", (rows,))
    cur.execute("CREATE INDEX items_parent_idx ON items(parent_id)")
    cur.execute("CREATE INDEX items_val_idx ON items(val)")
    if pair == "at_pass_e5":
        cur.execute("ALTER TABLE items ADD CONSTRAINT chk_nn CHECK (val IS NOT NULL)")
    if pair == "tr_bigint":
        cur.execute("ALTER TABLE items ALTER COLUMN val SET NOT NULL")
    cur.execute("VACUUM (ANALYZE) items")
    cur.execute("VACUUM (ANALYZE) parent")
    cur.execute("CHECKPOINT")


READ = "SELECT val, payload FROM items WHERE id=%s"
UPDATE = "UPDATE items SET val=val+1, touches=touches+1 WHERE id=%s"
PARENT_UPDATE = "UPDATE parent SET touches=touches+1 WHERE id=%s"
INSERT = """
    WITH k AS (SELECT nextval('items_id_seq')::integer AS id)
    INSERT INTO items(id,parent_id,external_key,val,payload)
    SELECT id, 1 + id % 1024, id, id, repeat(md5(id::text), 6) FROM k
"""


@dataclass(frozen=True)
class Step:
    name: str
    sql: str


SET_NN = "ALTER TABLE items ALTER COLUMN val SET NOT NULL"
DROP_CHECK = "ALTER TABLE items DROP CONSTRAINT chk_nn"
VALIDATE = "ALTER TABLE items VALIDATE CONSTRAINT "
FK = "ALTER TABLE items ADD CONSTRAINT item_fk FOREIGN KEY(parent_id) REFERENCES parent(id)"
DIRECT = "ALTER TABLE items ALTER COLUMN val TYPE bigint"
EXPAND = """
    ALTER TABLE items ADD COLUMN val_new bigint;
    CREATE FUNCTION sync_val() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN NEW.val_new := NEW.val; RETURN NEW; END $$;
    CREATE TRIGGER sync_val BEFORE INSERT OR UPDATE ON items
    FOR EACH ROW EXECUTE FUNCTION sync_val()
"""
BACKFILL = """
    UPDATE items SET val_new=val
    WHERE id > %s AND id <= %s AND val_new IS NULL
"""
CUTOVER = """
    LOCK TABLE items IN ACCESS EXCLUSIVE MODE;
    ALTER TABLE items ALTER COLUMN val_new SET NOT NULL;
    DROP TRIGGER sync_val ON items;
    ALTER TABLE items DROP CONSTRAINT chk_new;
    ALTER TABLE items DROP COLUMN val;
    ALTER TABLE items RENAME COLUMN val_new TO val;
    ALTER INDEX items_new_idx RENAME TO items_val_idx;
    DROP FUNCTION sync_val()
"""


def migration(pair, variant):
    """Each Step is a separate commit. SQL within one Step is atomic."""
    if variant not in VARIANTS[pair]:
        raise ValueError((pair, variant))
    safe = variant in ("C4", "expand_contract")
    if pair == "snn":
        steps = [Step("set_not_null", SET_NN)]
        if safe:
            steps = [
                Step("add_proof", "ALTER TABLE items ADD CONSTRAINT chk_nn CHECK (val IS NOT NULL) NOT VALID"),
                Step("validate", VALIDATE + "chk_nn"), *steps, Step("drop_proof", DROP_CHECK),
            ]
    elif pair == "at_pass_e5":
        steps = ([Step("set_not_null", SET_NN), Step("drop_proof", DROP_CHECK)] if safe else
                 [Step("combined", SET_NN + ", DROP CONSTRAINT chk_nn")])
    elif pair == "uui":
        if safe:
            steps = [
                Step("concurrent_index", "CREATE UNIQUE INDEX CONCURRENTLY item_key ON items(external_key)"),
                Step("attach", "ALTER TABLE items ADD CONSTRAINT item_key UNIQUE USING INDEX item_key"),
            ]
        else:
            steps = [Step("unique", "ALTER TABLE items ADD CONSTRAINT item_key UNIQUE(external_key)")]
    elif pair == "fk":
        steps = ([Step("add_fk", FK + " NOT VALID"), Step("validate", VALIDATE + "item_fk")] if safe
                 else [Step("fk", FK)])
    elif pair == "ci":
        clause = "CONCURRENTLY " if safe else ""
        steps = [Step("index", "CREATE INDEX " + clause + "item_search ON items(parent_id, external_key)")]
    elif safe:
        steps = [
            Step("expand", EXPAND), Step("backfill", BACKFILL),
            Step("concurrent_index", "CREATE INDEX CONCURRENTLY items_new_idx ON items(val_new)"),
            Step("add_proof", "ALTER TABLE items ADD CONSTRAINT chk_new CHECK (val_new IS NOT NULL) NOT VALID"),
            Step("validate", VALIDATE + "chk_new"), Step("cutover", CUTOVER),
        ]
    else:
        steps = [Step("rewrite", DIRECT)]
    return steps


def verify(cur, pair):
    """Run after all clients drain. touches is an independent OLTP value oracle."""
    cur.execute("""
        SELECT count(*), count(*) FILTER (WHERE val IS DISTINCT FROM id + touches OR external_key <> id)
        FROM items
    """)
    rows, invalid = cur.fetchone()
    if invalid:
        raise RuntimeError(f"{invalid} rows failed the value invariant")
    conditions = {
        "snn": "val_nn AND NOT proof_left",
        "at_pass_e5": "val_nn AND NOT proof_left",
        "fk": """EXISTS (SELECT FROM pg_constraint WHERE conrelid='items'::regclass AND
                 conname='item_fk' AND contype='f' AND confrelid='parent'::regclass AND convalidated)""",
        "ci": """EXISTS (SELECT FROM pg_index WHERE indexrelid='item_search'::regclass
                 AND indrelid='items'::regclass AND indisvalid AND indisready)""",
        "uui": """EXISTS (SELECT FROM pg_constraint c JOIN pg_index i ON i.indexrelid=c.conindid
                  WHERE c.conrelid='items'::regclass AND conname='item_key' AND contype='u'
                  AND convalidated AND indisvalid AND indisunique)""",
        "tr_bigint": """val_nn AND val_type='bigint'::regtype AND NOT proof_left AND
            NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid='items'::regclass AND NOT tgisinternal)
            AND EXISTS (SELECT FROM pg_index WHERE indexrelid='items_val_idx'::regclass AND
                        indrelid='items'::regclass AND indisvalid AND indkey[0]=val_attnum)
            AND NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='items'::regclass
                            AND attname='val_new' AND NOT attisdropped)""",
    }
    cur.execute("SELECT " + conditions[pair] + """
        FROM (SELECT attnotnull AS val_nn, atttypid AS val_type, attnum AS val_attnum,
              EXISTS (SELECT FROM pg_constraint WHERE conrelid='items'::regclass
                      AND conname IN ('chk_nn','chk_new')) AS proof_left
              FROM pg_attribute WHERE attrelid='items'::regclass AND attname='val') AS state
    """)
    if cur.fetchone() != (True,):
        raise RuntimeError(f"{pair}: final catalog verification failed")
    return rows
