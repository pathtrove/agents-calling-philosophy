"""Tool jev: judgment (systemone) through the jev-* gateways.

Input line: {"id", "state"?: "<text>" | {...}, "questions": {...}, "model"?: "<id>",
"images"?: [<path or data URI>], ...}. Extended top-level fields such as roles, assets,
videos, pdfs, or documents and extension question types (span, extract, verify, relation,
box, track, set) are forwarded unchanged so each model backend validates its own schema.
"""
from tools import ToolError
from tools import systemone

NAME = 'jev'
DESCRIPTION = 'judgment through the jev-* gateways'
PATH = '/jev/systemone'
DEFAULT_CONCURRENCY = 128
DEFAULT_TIMEOUT = 160.0


def add_arguments(parser):
    systemone.add_arguments(parser)


def check_args(args):
    systemone.check_args(args)


def prepare(item, args):
    has_ext_context = (
        (isinstance(item.get('roles'), (dict, list)) and bool(item.get('roles')))
        or (isinstance(item.get('assets'), (dict, list)) and bool(item.get('assets')))
    )
    if 'state' in item and item['state'] is not None:
        state = item['state']
        if isinstance(state, str):
            if not state.strip():
                raise ToolError('needs a nonempty string or object "state"')
        elif isinstance(state, dict):
            if not state:
                raise ToolError('needs a nonempty string or object "state"')
        else:
            raise ToolError('needs a nonempty string or object "state"')
    elif has_ext_context:
        state = None
    else:
        raise ToolError('needs a nonempty "state" (string or object) or nonempty "roles"/"assets"')
    questions = item.get('questions')
    systemone.check_questions(questions)
    model, body = systemone.judgment_body(item, args, state, questions)
    return {'model': model, 'body': body, 'preview': body}


def run_one(client, prepared, args):
    return systemone.run_judgment(client, PATH, prepared, args)
