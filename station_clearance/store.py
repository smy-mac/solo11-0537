import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

from .model import TRACKS, PATHS, ident, integer, require, Reject


def dump(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)


def load(text):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'DUPLICATE_FIELD', key)
            result[key] = value
        return result

    def invalid(value):
        raise Reject('BAD_NUMBER', value)

    return json.loads(text, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)


def connect(path, readonly=False):
    target = 'file:' + quote(str(Path(path).resolve())) + '?mode=ro' if readonly else path
    db = sqlite3.connect(target, isolation_level=None, uri=readonly)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    require(version in (0, 1, 2), 'SCHEMA_VERSION', version)
    if version == 0:
        sql = Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
        db.executescript('BEGIN IMMEDIATE;\n' + sql + '\nPRAGMA user_version=2; COMMIT;')
    elif version == 1:
        db.execute('BEGIN IMMEDIATE')
        db.execute('ALTER TABLE circuits ADD COLUMN clear_epoch INTEGER NOT NULL DEFAULT 0')
        db.execute('ALTER TABLE cancel_requests ADD COLUMN scoped INTEGER NOT NULL DEFAULT 0')
        db.execute('''CREATE TABLE IF NOT EXISTS scope_confirmations(scene TEXT, id TEXT, request TEXT NOT NULL,
            role TEXT NOT NULL, operator TEXT NOT NULL, witness TEXT NOT NULL, units TEXT NOT NULL,
            tokens TEXT NOT NULL, PRIMARY KEY(scene,id),
            FOREIGN KEY(scene,request) REFERENCES cancel_requests(scene,id))''')
        db.execute('PRAGMA user_version=2')
        db.commit()


class Scene:
    def __init__(self, db, scene, event=None, seq=None, t=None, hook=None):
        self.db, self.id = db, scene
        self.event, self.seq, self.t, self.hook = event, seq, t, hook
        self.meta = self.db.execute('SELECT * FROM scenes WHERE id=?', (scene,)).fetchone()
        require(self.meta is not None, 'SCENE_NOT_FOUND', scene)
        self.mode = self.meta['mode']

    def rows(self, table, where='1', values=(), order='rowid'):
        sql = f'SELECT * FROM {table} WHERE scene=? AND ({where}) ORDER BY {order}'
        return [dict(row) for row in self.db.execute(sql, (self.id, *values))]

    def one(self, table, where='1', values=()):
        rows = self.rows(table, where, values)
        return rows[0] if rows else None

    def add(self, table, **fields):
        columns = ','.join(('scene', *fields))
        marks = ','.join('?' for _ in range(len(fields) + 1))
        self.db.execute(f'INSERT INTO {table} ({columns}) VALUES ({marks})', (self.id, *fields.values()))

    def update(self, table, where, values, **fields):
        assignments = ','.join(f'{field}=?' for field in fields)
        self.db.execute(f'UPDATE {table} SET {assignments} WHERE scene=? AND ({where})',
                        (*fields.values(), self.id, *values))

    def witness(self, value):
        require(isinstance(value, dict) and set(value) == {'evidence_id', 'source'}, 'BAD_WITNESS')
        key, source = ident(value['evidence_id']), ident(value['source'])
        require(self.one('evidence', 'id=?', (key,)) is None, 'EVIDENCE_USED', key)
        self.add('evidence', id=key, source=source, seq=self.seq)
        return key, source


def create(db, scene, mode='joint', initial=None):
    ident(scene)
    require(mode in ('joint', 'circuit', 'route', 'train'), 'BAD_MODE')
    initial = {} if initial is None else initial
    allowed = {'joint': set(), 'circuit': {'axes'}, 'route': {'clear', 'boundaries'}, 'train': {'binding'}}[mode]
    require(isinstance(initial, dict) and set(initial) <= allowed, 'BAD_INITIAL')
    axes = initial.get('axes', {})
    clear = initial.get('clear', [])
    binding = initial.get('binding')
    boundaries = initial.get('boundaries', [])
    require(isinstance(boundaries, list), 'BAD_INITIAL')
    seen_edges, seen_evidence = set(), set()
    for item in boundaries:
        require(isinstance(item, dict) and set(item) == {'instance', 'edge', 'n', 'prefix', 'evidence', 'source'}, 'BAD_INITIAL')
        for field in ('instance', 'edge', 'evidence', 'source'):
            ident(item[field])
        integer(item['prefix'], 0, integer(item['n'], 1, 16))
        key = (item['instance'], item['edge'])
        require(key not in seen_edges and item['evidence'] not in seen_evidence, 'BAD_INITIAL')
        seen_edges.add(key)
        seen_evidence.add(item['evidence'])
    require(isinstance(axes, dict) and set(axes) <= set('ABCD'), 'BAD_INITIAL')
    require(isinstance(clear, list) and all(isinstance(x, str) and x in tuple(TRACKS) for x in clear), 'BAD_INITIAL')
    for count in axes.values():
        integer(count, 0, 48)
    if binding is not None:
        require(isinstance(binding, str) and binding in PATHS, 'BAD_INITIAL')
    db.execute('BEGIN IMMEDIATE')
    try:
        existing = db.execute('SELECT mode,initial FROM scenes WHERE id=?', (scene,)).fetchone()
        if existing:
            require(tuple(existing) == (mode, dump(initial)), 'SCENE_CONFLICT')
        else:
            db.execute('INSERT INTO scenes(id,mode,initial) VALUES (?,?,?)', (scene, mode, dump(initial)))
            ctx = Scene(db, scene)
            for track in TRACKS:
                ctx.add('circuits', track=track, generation=0)
                if track in axes or track in clear:
                    ctx.add('fixture_proofs', track=track, source='fixture', axles=axes.get(track, 0),
                            proof=f'fixture-{track}' if track in clear else None)
            ctx.add('switches', generation=0, state='PROVEN_N', p=0, proof='initial-N')
            for item in boundaries:
                ctx.add('fixture_boundaries', **item)
            if binding:
                from .route import acquire
                acquire(ctx, binding, 'fixture-route')
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return Scene(db, scene).meta['version']
