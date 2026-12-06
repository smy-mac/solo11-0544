import sqlite3
from contextlib import contextmanager

from .model import dump, load, require

SCHEMA_VERSION = 2
AIR = ('bags', 'valve_orders', 'gas_ledger')
RIVER = ('reaches', 'water_batches', 'station_ledger')
ANCHORS = ('anchor_sections', 'overload_records', 'repair_witnesses')
BYPASS = ('bypass_orders',)
TABLES = AIR + RIVER + ANCHORS + BYPASS
DOMAINS = {'air': AIR + ('repair_witnesses',), 'river': RIVER, 'anchors': ANCHORS}


@contextmanager
def transaction(db, *, write=False):
    db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


@contextmanager
def connect(path):
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA recursive_triggers=ON')
        with transaction(db, write=True):
            version = db.execute('PRAGMA user_version').fetchone()[0]
            require(version in (0, 1, SCHEMA_VERSION), 'SCHEMA_VERSION', str(version))
            if version == 0:
                require(not db.execute('SELECT name FROM sqlite_master').fetchone(), 'SCHEMA_VERSION', 'unversioned database')
                initialize(db)
            elif version < SCHEMA_VERSION:
                migrate(db)
        yield db
    finally:
        db.close()


def fact_table(db, table):
    db.execute(f'''CREATE TABLE {table} (
        scene TEXT NOT NULL REFERENCES scenarios, version INTEGER NOT NULL, id TEXT NOT NULL,
        data TEXT NOT NULL, PRIMARY KEY (scene, id, version))''')


def bypass_tables(db):
    fact_table(db, 'bypass_orders')
    db.execute('''CREATE TABLE bypass_events (
        scene TEXT NOT NULL REFERENCES scenarios, version INTEGER NOT NULL, key TEXT NOT NULL,
        request TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY (scene, key))''')
    for action in ('UPDATE', 'DELETE'):
        db.execute(f'''CREATE TRIGGER immutable_bypass_events_{action.lower()} BEFORE {action} ON bypass_events
                        BEGIN SELECT RAISE(ABORT, 'immutable event'); END''')


def initialize(db):
    db.execute('CREATE TABLE scenarios (scene TEXT PRIMARY KEY, config TEXT NOT NULL, version INTEGER NOT NULL, tick INTEGER NOT NULL)')
    db.execute('''CREATE TABLE events (
        scene TEXT NOT NULL REFERENCES scenarios, version INTEGER NOT NULL, tick INTEGER NOT NULL,
        key TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
        PRIMARY KEY (scene, version), UNIQUE (scene, key))''')
    for table in TABLES:
        if table not in BYPASS:
            fact_table(db, table)
    bypass_tables(db)
    for action in ('UPDATE', 'DELETE'):
        db.execute(f'''CREATE TRIGGER immutable_events_{action.lower()} BEFORE {action} ON events
                        BEGIN SELECT RAISE(ABORT, 'immutable event'); END''')
    db.execute('''CREATE TRIGGER immutable_config BEFORE UPDATE OF config, scene ON scenarios
                  BEGIN SELECT RAISE(ABORT, 'immutable configuration'); END''')
    db.execute('''CREATE TRIGGER immutable_scene BEFORE DELETE ON scenarios
                  BEGIN SELECT RAISE(ABORT, 'immutable configuration'); END''')
    db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


def migrate(db):
    bypass_tables(db)
    db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


class Facts:
    def __init__(self, db, scene, version):
        self.db, self.scene, self.version = db, scene, version

    def put(self, table, id_, data):
        self.db.execute(f'''INSERT INTO {table} VALUES (?,?,?,?)
                           ON CONFLICT(scene,id,version) DO UPDATE SET data=excluded.data''',
                        (self.scene, self.version, id_, dump(data)))

    def rows(self, table):
        rows = self.db.execute(f'''SELECT id,data FROM {table} AS fact WHERE scene=? AND version<=?
            AND version=(SELECT MAX(history.version) FROM {table} AS history
                         WHERE history.scene=fact.scene AND history.id=fact.id AND history.version<=?)
            ORDER BY id''', (self.scene, self.version, self.version))
        return {id_: load(data) for id_, data in rows}

    def get(self, table, id_):
        row = self.db.execute(f'''SELECT data FROM {table} WHERE scene=? AND id=? AND version<=?
                                 ORDER BY version DESC LIMIT 1''', (self.scene, id_, self.version)).fetchone()
        return load(row[0]) if row else None
