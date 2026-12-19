"""Grounding check for model-written AWS CLI commands.

Every ``aws <service> <operation> [--flags]`` found in a generated runbook is
verified against botocore's service models, so hallucinated services,
operations, flags, missing required parameters, or bare strings passed to
structure-typed parameters are caught before they reach the dashboard.
Commands are only parsed, never executed.
"""
import difflib
import re
import shlex

import botocore.session
from botocore import xform_name

# AWS CLI service names that differ from the botocore service name.
CLI_TO_BOTOCORE = {
    's3api': 's3',
    'configservice': 'config',
    'deploy': 'codedeploy',
}

# High-level / customised CLI commands that have no botocore operation.
S3_HIGH_LEVEL_OPS = {'ls', 'cp', 'mv', 'rm', 'sync', 'mb', 'rb', 'presign', 'website'}
CUSTOM_OPS = {
    ('cloudformation', 'deploy'), ('cloudformation', 'package'),
    ('logs', 'tail'), ('ecr', 'get-login-password'),
    ('eks', 'update-kubeconfig'), ('rds', 'generate-db-auth-token'),
    ('cloudtrail', 'validate-logs'), ('emr', 'create-default-roles'),
    ('deploy', 'push'), ('deploy', 'register'), ('deploy', 'deregister'),
    ('datapipeline', 'list-runs'), ('codeartifact', 'login'),
}
GENERIC_OPS = {'wait', 'help'}
NON_SERVICE = {'configure', 'help', 'cli-dev', 'history', 'login', 'logout'}

# Options accepted by every command (plus pagination options).
GLOBAL_FLAGS = {
    'region', 'output', 'query', 'profile', 'debug', 'endpoint-url', 'no-verify-ssl',
    'no-paginate', 'no-sign-request', 'ca-bundle', 'cli-read-timeout', 'cli-connect-timeout',
    'color', 'no-cli-pager', 'cli-auto-prompt', 'no-cli-auto-prompt', 'version',
    'max-items', 'page-size', 'starting-token', 'cli-binary-format',
    'cli-input-json', 'cli-input-yaml', 'generate-cli-skeleton', 'paginate',
}
INPUT_FILE_FLAGS = {'cli-input-json', 'cli-input-yaml', 'generate-cli-skeleton'}
# CLI customisations that make otherwise-required model members optional.
REQUIRED_SATISFIED_BY = {('ec2', 'run-instances'): {'min-count': 'count', 'max-count': 'count'},
                         ('lambda', 'create-function'): {'code': 'zip-file'}}
# Flags the CLI adds that are not members of the service model.
EXTRA_FLAGS = {('ec2', 'run-instances'): {'count'},
               ('lambda', 'create-function'): {'zip-file'}}
SHELL_WORDS = {'export', 'for', 'while', 'if', 'echo', 'jq', 'cat', 'date', 'set', 'read',
               'printf', 'test', 'sleep', 'xargs', 'grep', 'sed', 'awk', 'cut', 'sort',
               'head', 'tail', 'wc', 'tr', 'curl', 'python3', 'python', 'sh', 'bash', 'cd'}
TERMINATORS = {'|', '||', '&&', ';', 'do', 'done', 'then', 'fi', 'else', '>', '>>', '&'}

_session = botocore.session.get_session()
_SERVICES = set(_session.get_available_services())
_op_cache = {}


def _operations(service):
    """Map lower-case, hyphen-less operation name -> botocore operation name."""
    if service not in _op_cache:
        model = _session.get_service_model(service)
        _op_cache[service] = {op.lower(): op for op in model.operation_names}
    return _op_cache[service]


def _hyphen(name):
    return xform_name(name).replace('_', '-')


def _cli_names(service):
    return sorted(_hyphen(op) for op in _operations(service).values())


def _suggest(botocore_name, service, op):
    """Close real operations, so a retry can pick one that exists."""
    names = _cli_names(botocore_name)
    close = difflib.get_close_matches(op, names, n=6, cutoff=0.45)
    words = {w for w in op.split('-') if len(w) > 3}
    related = [n for n in names if n not in close and words & set(n.split('-'))]
    picks = (close + related)[:12]
    hint = ('Real operations for "aws %s" that are similar: %s.' % (service, ', '.join(picks))
            if picks else 'Run "aws %s help" for the real operations.' % service)
    return hint + ' If none does what you need, do not invent a command; describe that action in notes.'


def _parse_calls(text):
    """Yield (service, op, {flag: value-or-None}) for each aws call in text."""
    text = re.sub(r'\\\s*\n', ' ', text or '')
    text = re.sub(r'\$\(\s*aws\b|`\s*aws\b', ' aws', text)
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return  # unbalanced quotes etc.: skip flag-level checks
    i, n = 0, len(tokens)
    while i < n:
        if tokens[i] == 'aws' and i + 2 < n:
            service, op, flags = tokens[i + 1], tokens[i + 2], {}
            j = i + 3
            while j < n and tokens[j] != 'aws' and tokens[j] not in TERMINATORS:
                t = tokens[j]
                if t.startswith('--') and len(t) > 2:
                    name, _, val = t[2:].partition('=')
                    if not _ and j + 1 < n and not tokens[j + 1].startswith('--') \
                            and tokens[j + 1] not in TERMINATORS:
                        val = tokens[j + 1]
                        j += 1
                    elif not _:
                        val = None
                    flags[name] = val
                j += 1
            yield service, op, flags
            i = j
        else:
            i += 1


def _check_flags(botocore_name, service, op, flags):
    problems = []
    model = _session.get_service_model(botocore_name)
    op_model = model.operation_model(_operations(botocore_name)[op.replace('-', '')])
    shape = op_model.input_shape
    members = {_hyphen(m): s for m, s in (shape.members.items() if shape else [])}
    required = {_hyphen(m) for m in (shape.required_members if shape else [])}
    for name, val in flags.items():
        base = name[3:] if name.startswith('no-') and name[3:] in members else name
        if base in GLOBAL_FLAGS or name in GLOBAL_FLAGS or name in EXTRA_FLAGS.get((service, op), ()):
            continue
        if base not in members:
            word = base[:-1] if base.endswith('s') else base
            related = [n for n in _cli_names(botocore_name) if word in n and n != op][:6]
            hint = (f" Other 'aws {service}' operations mentioning '{word}': {', '.join(related)}."
                    if related else '')
            problems.append(f"'aws {service} {op}' has no parameter --{name}. Valid parameters: " +
                            ', '.join('--' + m for m in sorted(members)[:25]) + '.' + hint)
            continue
        kind = members[base].type_name
        if kind in ('structure', 'map') and val is not None:
            v = val.strip()
            if not (v.startswith(('{', 'file://', 'fileb://', 'http', '$')) or '=' in v):
                problems.append(
                    f"--{name} of 'aws {service} {op}' is a {kind}; give JSON ('{{\"Key\":\"value\"}}') "
                    f"or shorthand (Key=value), not the bare value '{v}'")
    if not (INPUT_FILE_FLAGS & set(flags)):
        satisfied = REQUIRED_SATISFIED_BY.get((service, op), {})
        for r in sorted(required):
            if r not in flags and satisfied.get(r) not in flags:
                problems.append(f"'aws {service} {op}' is missing required parameter --{r}")
    return problems


def check_command(command):
    """Return a list of human-readable problems for one command string."""
    problems = []
    for service, op, flags in _parse_calls(command):
        if service in NON_SERVICE:
            continue
        if service == 's3':
            if op not in S3_HIGH_LEVEL_OPS:
                problems.append(f"'aws s3 {op}' is not an s3 command (use s3api?)")
            continue
        botocore_name = CLI_TO_BOTOCORE.get(service, service)
        if botocore_name not in _SERVICES:
            problems.append(f"'aws {service}' is not an AWS CLI service")
            continue
        if op in GENERIC_OPS or (service, op) in CUSTOM_OPS:
            continue
        if op.replace('-', '') not in _operations(botocore_name):
            problems.append(f"'aws {service} {op}' is not a valid operation. " +
                            _suggest(botocore_name, service, op))
            continue
        problems.extend(_check_flags(botocore_name, service, op, flags))
    return problems


def looks_like_prose(cmd):
    first = cmd.strip().split(None, 1)[0] if cmd.strip() else ''
    return bool(first) and first[0].isupper() and first.lower() not in SHELL_WORDS \
        and 'aws ' not in cmd


def validate_runbook(runbook):
    """Check every command field in a runbook. Returns a list of problems."""
    problems = []
    if not (runbook.get('steps') or []):
        problems.append('runbook has no steps')
    for section in ('steps', 'verification', 'rollback'):
        for i, item in enumerate(runbook.get(section) or []):
            cmd = str((item or {}).get('command', ''))
            if not cmd.strip():
                continue  # manual step (label only)
            if looks_like_prose(cmd):
                problems.append(f'{section}[{i}]: command holds prose; leave command empty for '
                                f'manual actions and describe them in label')
                continue
            for p in check_command(cmd):
                problems.append(f'{section}[{i}]: {p}')
    return problems
