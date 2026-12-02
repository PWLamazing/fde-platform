from uuid import UUID

from .gitlab_mr import RepairRequest


def parse_repair(value):
    if not isinstance(value, dict) or set(value) != {
            'request_id', 'task_id', 'project_id', 'base_sha', 'head_sha', 'patch_digest'}:
        raise ValueError('invalid repair request fields')
    request = RepairRequest(**{**value, 'request_id': UUID(value['request_id']), 'task_id': UUID(value['task_id'])})
    request.validate()
    return request
