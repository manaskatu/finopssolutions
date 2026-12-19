"""Pluggable storage for the dashboard's cached JSON (snapshots, runbooks).

STORAGE=local (default; EC2 and tests): files under a data directory, exactly
                as before.
STORAGE=s3     (serverless): objects in s3://$DATA_BUCKET/data/<name>, and
                per-region locks in the DynamoDB table $LOCK_TABLE.

Callers pass a logical *name* (for example 'cost_snapshot_us-east-1.json') and
a data directory that is only used in local mode.
"""
import json
import os
import time

MODE = os.environ.get('STORAGE', 'local').lower()
BUCKET = os.environ.get('DATA_BUCKET', '')
LOCK_TABLE = os.environ.get('LOCK_TABLE', '')
PREFIX = 'data/'

_s3 = None
_ddb = None


def is_s3():
    return MODE == 's3'


def _s3c():
    global _s3
    if _s3 is None:
        import boto3
        _s3 = boto3.client('s3')
    return _s3


def _ddbc():
    global _ddb
    if _ddb is None:
        import boto3
        _ddb = boto3.client('dynamodb')
    return _ddb


def _local(data_dir, name):
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, name)


# ----------------------------------------------------------------------- JSON
def read_json(data_dir, name, default=None):
    """Return the parsed JSON object, or ``default`` when absent/unreadable."""
    if is_s3():
        try:
            body = _s3c().get_object(Bucket=BUCKET, Key=PREFIX + name)['Body'].read()
            return json.loads(body)
        except Exception as e:
            if getattr(e, 'response', {}).get('Error', {}).get('Code') in ('NoSuchKey', '404', 'NotFound'):
                return default
            if isinstance(e, ValueError):
                return default
            raise
    path = os.path.join(data_dir, name)
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(data_dir, name, obj, indent=2):
    """Write ``obj`` atomically (local: temp file + rename; S3: single PUT)."""
    text = json.dumps(obj, indent=indent, default=str)
    if is_s3():
        _s3c().put_object(Bucket=BUCKET, Key=PREFIX + name, Body=text.encode(),
                          ContentType='application/json')
        return
    path = _local(data_dir, name)
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------------- locks
def acquire_lock(data_dir, name, stale_seconds):
    """Create an exclusive lock. Stale locks older than ``stale_seconds`` are taken over."""
    now = int(time.time())
    if is_s3():
        from botocore.exceptions import ClientError
        try:
            _ddbc().put_item(
                TableName=LOCK_TABLE,
                Item={'lockId': {'S': name}, 'createdAt': {'N': str(now)},
                      'expiresAt': {'N': str(now + stale_seconds)}},
                ConditionExpression='attribute_not_exists(lockId) OR expiresAt < :now',
                ExpressionAttributeValues={':now': {'N': str(now)}})
            return True
        except ClientError as e:
            if e.response['Error']['Code'] == 'ConditionalCheckFailedException':
                return False
            raise
    path = _local(data_dir, name)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > stale_seconds:
                    os.remove(path)
                    continue
            except OSError:
                pass
            return False
    return False


def release_lock(data_dir, name):
    if is_s3():
        try:
            _ddbc().delete_item(TableName=LOCK_TABLE, Key={'lockId': {'S': name}})
        except Exception:
            pass
        return
    try:
        os.remove(os.path.join(data_dir, name))
    except OSError:
        pass


def lock_exists(data_dir, name):
    if is_s3():
        try:
            item = _ddbc().get_item(TableName=LOCK_TABLE, Key={'lockId': {'S': name}},
                                    ConsistentRead=True).get('Item')
        except Exception:
            return False
        return bool(item) and int(item['expiresAt']['N']) >= int(time.time())
    return os.path.exists(os.path.join(data_dir, name))
