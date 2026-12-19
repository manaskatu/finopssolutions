"""FinOps Remediation Agent - Amazon Bedrock AgentCore Runtime entrypoint.

Input : one cost-optimization recommendation already listed on the dashboard.
Output: an AWS CLI remediation runbook written by Amazon Nova Pro.

Grounding rules enforced here (not just requested in the prompt):
  * Output shape is forced with a Converse tool schema (structured output).
  * Every ``aws <service> <operation>`` is validated against botocore models;
    invalid commands trigger a corrective retry.
  * Savings figures are never produced by the model; the caller owns those.
"""
import json
import os
import time
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from bedrock_agentcore.runtime import BedrockAgentCoreApp

from cli_validator import looks_like_prose, validate_runbook

MODEL_ID = os.environ.get('BEDROCK_MODEL_ID', 'us.amazon.nova-pro-v1:0')
MODEL_REGION = os.environ.get('BEDROCK_REGION', os.environ.get('AWS_REGION', 'us-east-1'))
MAX_ATTEMPTS = int(os.environ.get('MAX_GENERATION_ATTEMPTS', '3'))

SYSTEM_PROMPT = (
    "You are a senior AWS FinOps engineer writing a remediation runbook for ONE cost "
    "recommendation that has already been identified for the customer's account.\n"
    "Rules:\n"
    "1. Address only the given recommendation. Do not add unrelated actions.\n"
    "2. Use AWS CLI v2 commands only, and only services and operations that really exist.\n"
    "3. Never invent resource IDs, ARNs, bucket names, account IDs, tag keys or tag values, "
    "or any number that depends on the customer's usage (commitment amounts, thresholds, "
    "retention you were not given). Where a value is specific to the customer's environment, "
    "use an UPPER_SNAKE placeholder in angle brackets such as <INSTANCE_ID> or "
    "<HOURLY_COMMITMENT_USD>, and say in notes how to derive it. Use $AWS_ACCOUNT_ID for the "
    "account ID.\n"
    "4. Start with read-only discovery commands (list/describe/get) that find the real "
    "resources the recommendation is about, then the change commands.\n"
    "5. Put --region <region> on regional commands, using the region you are given.\n"
    "6. Structure-typed CLI parameters take JSON or shorthand (Key=value), never a bare value. "
    "Include every required parameter of each command.\n"
    "7. Mark a step destructive=true if it deletes, terminates, releases, stops or overwrites "
    "anything, and give a rollback or recovery path (or state that none exists).\n"
    "8. risk=HIGH for financial commitments (Savings Plans, Reserved Instances, provisioned "
    "capacity), irreversible deletion, or data loss; MEDIUM for service interruption or "
    "changes affecting running workloads; LOW for read-only or easily reversible config.\n"
    "9. Prefer a real CLI command whenever one exists, including read-only discovery "
    "(for example CloudWatch metrics, Resource Groups Tagging API, Cost Explorer). Only if an "
    "action truly has no AWS CLI equivalent (an application code change, console-only), give "
    "the step a label that explains it and leave command as an empty string. Never put prose "
    "in command.\n"
    "10. Do not state dollar savings; savings are supplied separately.\n"
    "11. Keep it concise: a short summary, 2 to 6 steps, a verification step, a rollback.\n"
    "Respond ONLY by calling the submit_runbook tool."
)

COMMAND_ITEM = {
    'type': 'object',
    'properties': {
        'label': {'type': 'string', 'description': 'What this command does'},
        'command': {'type': 'string', 'description': 'AWS CLI command(s)'},
    },
    'required': ['label', 'command'],
}
RUNBOOK_SCHEMA = {
    'type': 'object',
    'properties': {
        'summary': {'type': 'string', 'description': '1-2 sentences: what is done and why'},
        'risk': {'type': 'string', 'enum': ['LOW', 'MEDIUM', 'HIGH']},
        'estimated_minutes': {'type': 'integer'},
        'prerequisites': {'type': 'array', 'items': {'type': 'string'}},
        'steps': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'label': {'type': 'string'},
                    'command': {'type': 'string'},
                    'destructive': {'type': 'boolean'},
                },
                'required': ['label', 'command', 'destructive'],
            },
        },
        'verification': {'type': 'array', 'items': COMMAND_ITEM},
        'rollback': {'type': 'array', 'items': COMMAND_ITEM},
        'notes': {'type': 'string'},
    },
    'required': ['summary', 'risk', 'estimated_minutes', 'steps', 'verification', 'rollback'],
}
TOOL_CONFIG = {
    'tools': [{
        'toolSpec': {
            'name': 'submit_runbook',
            'description': 'Submit the remediation runbook for the recommendation.',
            'inputSchema': {'json': RUNBOOK_SCHEMA},
        }
    }],
    'toolChoice': {'tool': {'name': 'submit_runbook'}},
}

_bedrock = boto3.client(
    'bedrock-runtime',
    region_name=MODEL_REGION,
    config=Config(retries={'max_attempts': 8, 'mode': 'adaptive'}, read_timeout=120),
)


def _user_prompt(rec: dict, region: str) -> str:
    return '\n'.join([
        f"Region: {region}",
        "Recommendation to remediate:",
        f"- Category: {rec.get('category', '')}",
        f"- Recommendation: {rec.get('recommendation', '')}",
        f"- Resource scope: {rec.get('resource', '')}",
        f"- Expected benefit: {rec.get('benefit', '')}",
        f"- Effort: {rec.get('effort', '')}",
        f"- Priority: {rec.get('priority', '')}",
    ])


def _converse(messages: list[dict]) -> tuple[dict, dict, dict]:
    """One Converse call. Returns (tool input, usage, assistant message)."""
    resp = _bedrock.converse(
        modelId=MODEL_ID,
        system=[{'text': SYSTEM_PROMPT}],
        messages=messages,
        inferenceConfig={'maxTokens': 2500, 'temperature': 0.0},
        toolConfig=TOOL_CONFIG,
    )
    message = resp['output']['message']
    for block in message['content']:
        if 'toolUse' in block:
            return block['toolUse']['input'], resp.get('usage', {}), message
    raise ValueError('model returned no tool call')


def _clean(runbook: dict) -> dict:
    """Normalise model output into the shape the dashboard renders."""
    def items(key, with_destructive=False):
        out = []
        for it in runbook.get(key) or []:
            if not isinstance(it, dict) or not str(it.get('label', '')).strip():
                continue
            # An empty command is a manual action described by its label. If the model
            # wrote prose into command, move it to the label (nothing is invented).
            label, command = str(it['label']).strip(), str(it.get('command', '')).strip()
            if command and looks_like_prose(command):
                label, command = f'{label}: {command}', ''
            row = {'label': label, 'command': command}
            if with_destructive:
                row['destructive'] = bool(it.get('destructive', False))
            out.append(row)
        return out

    risk = str(runbook.get('risk', 'MEDIUM')).upper()
    return {
        'summary': str(runbook.get('summary', '')).strip(),
        'risk': risk if risk in ('LOW', 'MEDIUM', 'HIGH') else 'MEDIUM',
        'estimated_minutes': int(runbook.get('estimated_minutes') or 0),
        'prerequisites': [str(p) for p in runbook.get('prerequisites') or []],
        'steps': items('steps', with_destructive=True),
        'verification': items('verification'),
        'rollback': items('rollback'),
        'notes': str(runbook.get('notes', '')).strip(),
    }


def generate_runbook(rec: dict, region: str) -> dict[str, Any]:
    """Generate and validate one runbook, retrying with validator feedback."""
    messages: list[dict] = [{'role': 'user', 'content': [{'text': _user_prompt(rec, region)}]}]
    problems: list[str] | None = None
    tokens_in = tokens_out = 0
    runbook: dict = {}
    last_error = ''
    started = time.time()
    attempts = 0
    for attempts in range(1, MAX_ATTEMPTS + 1):
        try:
            raw, usage, assistant = _converse(messages)
        except (ClientError, ValueError) as exc:
            # Nova occasionally emits a malformed tool call (ModelErrorException); try again.
            if isinstance(exc, ClientError) and \
                    exc.response['Error']['Code'] not in ('ModelErrorException', 'ValidationException'):
                raise
            last_error = f'{type(exc).__name__}: {exc}'
            problems = problems or [last_error]
            continue
        tokens_in += usage.get('inputTokens', 0)
        tokens_out += usage.get('outputTokens', 0)
        runbook = _clean(raw)
        problems = validate_runbook(runbook)
        if not problems:
            break
        # Multi-turn correction: the model sees its own tool call and the validator result.
        tool_use_id = next(b['toolUse']['toolUseId'] for b in assistant['content'] if 'toolUse' in b)
        feedback = ("Validation against the AWS CLI service models FAILED. Fix every problem "
                    "and call submit_runbook again with a corrected runbook. Use only real "
                    "operations and parameters:\n" + '\n'.join(f'- {p}' for p in problems))
        messages += [
            assistant,
            {'role': 'user', 'content': [{'toolResult': {
                'toolUseId': tool_use_id, 'status': 'error', 'content': [{'text': feedback}]}}]},
        ]
    if not runbook:
        raise RuntimeError(f'model produced no usable runbook: {last_error}')
    return {
        'runbook': runbook,
        'validated': not problems,
        'validation_problems': problems or [],
        'attempts': attempts,
        'model_id': MODEL_ID,
        'input_tokens': tokens_in,
        'output_tokens': tokens_out,
        'latency_s': round(time.time() - started, 2),
    }


app = BedrockAgentCoreApp()


@app.entrypoint
def handler(request: dict[str, Any]) -> dict[str, Any]:
    """POST /invocations: {"recommendation": {...}, "region": "us-east-1"}."""
    rec = request.get('recommendation')
    if not isinstance(rec, dict) or not rec.get('recommendation'):
        return {'status': 'error', 'message': "payload needs a 'recommendation' object"}
    region = str(request.get('region') or 'us-east-1')
    try:
        result = generate_runbook(rec, region)
        return {'status': 'success', 'id': rec.get('id'), **result}
    except Exception as exc:  # surfaced to the caller, never swallowed silently
        return {'status': 'error', 'id': rec.get('id'), 'message': f'{type(exc).__name__}: {exc}'}


if __name__ == '__main__':
    app.run()
