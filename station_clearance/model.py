import re

PATHS = {'P': ('E', ('A', 'B', 'C'), 'N'),
         'Q': ('F', ('D', 'B', 'C'), 'R'),
         'K': ('E', ('A', 'D'), None)}
TRACKS = 'EFABCD'
POS = {'N': 0, 'R': 10}
TERMINAL = ('COMPLETE', 'CANCELLED')


class Reject(Exception):
    def __init__(self, code, detail=None):
        self.code = code
        self.detail = detail


def require(condition, code, detail=None):
    if not condition:
        raise Reject(code, detail)


def ident(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', value), 'BAD_ID')
    return value


def integer(value, low, high):
    require(type(value) is int and low <= value <= high, 'BAD_INTEGER', [low, high])
    return value


def choice(value, choices):
    require(isinstance(value, str) and value in choices, 'BAD_CHOICE', list(choices))
    return value


def resources(name):
    _, path, direction = PATHS[name]
    return (*path, 'S') if direction else path


def edges(name):
    _, path, _ = PATHS[name]
    points = ('BEFORE', *path, 'OUT_' + path[-1])
    return tuple(zip(points, points[1:]))
