"""Tool modules for tool-call.py; each one serves /tool/<NAME> on the CPA gateway.

A tool module defines NAME, DESCRIPTION, DEFAULT_CONCURRENCY, DEFAULT_TIMEOUT,
add_arguments(parser), prepare(item, args) -> dict (with "preview") and
run_one(client, prepared, args) -> record dict (ok, error, status, attempts, ...).
Optional: check_args(args), items_from_args(args) (None means the tool reads --in only).
Tool-specific rules stay in that tool's module.
"""
import importlib

NAMES = ('jev', 'mineru', 'oxr', 'gemini')


class ToolError(Exception):
    """An input or argument refused before any request; the message is shown as is."""


RETIRED_MESSAGES = {
    'vela': (
        "tool 'vela' has been retired; migrate standard judgment tasks to "
        "'tool-call.py jev --model d3-ultra', or use 'tool-call.py jev --model mobius-1' "
        "for object states, span/extract/verify/relation tasks when mobius-1 is enabled"
    ),
}


def load(name):
    if name in RETIRED_MESSAGES:
        raise ToolError(RETIRED_MESSAGES[name])
    if name not in NAMES:
        raise ToolError('unknown tool: %s (known: %s)' % (name, ', '.join(NAMES)))
    return importlib.import_module('tools.' + name)
