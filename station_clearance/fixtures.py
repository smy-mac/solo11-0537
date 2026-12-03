from pathlib import Path

from .model import ident, require
from .service import apply
from .store import Scene, create, load

DIRECTORY = Path(__file__).resolve().parent.parent / 'fixtures'
DEMO = ('front-reuse', 'switch-control', 'frozen-resume', 'cancel-control', 'double-confirm')


def definition(name):
    path = DIRECTORY / (ident(name) + '.json')
    require(path.is_file(), 'FIXTURE_NOT_FOUND', name)
    return load(path.read_text(encoding='utf-8'))


def run(db, name):
    fixture = definition(name)
    scene = fixture['scene']
    create(db, scene, fixture['mode'], fixture['initial'])
    version = 0
    results = []
    for step in fixture['steps']:
        data = {key: step[key] for key in ('id', 't', 'action', 'args')}
        result = apply(db, step['domain'], dict(data, scene=scene, expected_version=version))
        wanted = step['want']
        require(result['ok'] if wanted is True else not result['ok'] and result['code'] == wanted,
                'FIXTURE_DIVERGED', dict(step=step['id'], result=result))
        version = result['version']
        results.append(result)
    return dict(ok=True, scene=scene, mode=fixture['mode'], version=Scene(db, scene).meta['version'], results=results)
