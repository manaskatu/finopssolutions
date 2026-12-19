"""Preflight: confirm tools and the target account before deploying.  python ops/preflight.py"""
import shutil
import subprocess
import sys

ok = True


def check(name, cond, hint=''):
    global ok
    print(('[ OK ] ' if cond else '[FAIL] ') + name + ('' if cond else '  -> ' + hint))
    ok = ok and cond


check('Python >= 3.10', sys.version_info >= (3, 10), 'install Python 3.10+')
check('aws cli on PATH', bool(shutil.which('aws')), 'install AWS CLI v2')
check('uv on PATH', bool(shutil.which('uv')), 'pip install uv')
try:
    import boto3
    sts = boto3.client('sts').get_caller_identity()
    print('       account:', sts['Account'], ' principal:', sts['Arn'])
    check('AWS credentials', True)
except Exception as exc:  # noqa: BLE001
    check('AWS credentials', False, f'set AWS_PROFILE / sign in ({exc.__class__.__name__})')
sys.exit(0 if ok else 1)
