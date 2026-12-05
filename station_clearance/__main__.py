import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .fixtures import DEMO, run
from .model import Reject, ident, require
from .service import DOMAINS, apply, audit, show
from .store import SCHEMA_VERSION, connect, create, initialize, load


def parser():
    cli = argparse.ArgumentParser(description='站界余锁离线教学演练器')
    cli.add_argument('--db', required=True)
    commands = cli.add_subparsers(dest='command', required=True)
    init = commands.add_parser('init')
    init.add_argument('--scene')
    commands.add_parser('demo')
    commands.add_parser('fixture').add_argument('name')
    commands.add_parser('audit').add_argument('--scene', required=True)
    for name in DOMAINS:
        domain = commands.add_parser(name).add_subparsers(dest='operation', required=True)
        domain.add_parser('apply').add_argument('--input', required=True)
        query = domain.add_parser('show')
        query.add_argument('--scene', required=True)
        query.add_argument('--at', type=int)
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    status = 0
    try:
        readonly = args.command == 'audit' or getattr(args, 'operation', None) == 'show'
        with closing(connect(args.db, readonly=readonly)) as db:
            if readonly:
                require(db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION, 'SCHEMA_VERSION')
                db.execute('BEGIN')
            else:
                initialize(db)
            if args.command == 'init':
                result = dict(ok=True, schema_version=SCHEMA_VERSION)
                if args.scene:
                    result.update(scene=args.scene, version=create(db, args.scene))
            elif args.command == 'fixture':
                result = run(db, args.name)
            elif args.command == 'demo':
                result = dict(ok=True, scenarios=[run(db, name) for name in DEMO])
            elif args.command == 'audit':
                result = audit(db, ident(args.scene))
                status = 0 if result['ok'] else 5
            elif args.operation == 'show':
                result = show(db, args.command, ident(args.scene), args.at)
            else:
                result = apply(db, args.command, load(Path(args.input).read_text(encoding='utf-8')))
                status = 0 if result['ok'] else 2
    except Reject as error:
        result = dict(ok=False, code=error.code, reason=error.detail if error.detail is not None else error.code)
        status = 2
    except (ValueError, OSError, RecursionError) as error:
        result = dict(ok=False, code='INPUT_ERROR', reason=str(error))
        status = 2
    except sqlite3.Error as error:
        result = dict(ok=False, code='STORAGE_ERROR', reason=str(error))
        status = 4
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
