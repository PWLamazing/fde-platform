"""Register an empty static staging target and its first rollback image."""

import argparse
from dataclasses import asdict
from html import escape
import json
from pathlib import Path
import re
import shutil
import socket
from tempfile import TemporaryDirectory

from .delivery_evidence import read_bounded
from .delivery_policy import DeliveryPolicy
from .generated_runtime import Docker
from .release_transaction import ReleaseFrozen
from .runtime_archive import pack_runtime
from .static_release import StaticImage, StaticTarget, seal_static_image
from .static_release_preparation import json_bytes, read_json, sha, write_new


def placeholder(repository, environment):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>FDE 测试环境</title><h1>测试环境已准备</h1>'
            f'<p>{escape(repository)} · {escape(environment)}</p>'
            '<p>当前为首次发布前的回退占位页。应用制品需在 Jenkins 获得发布批准。</p>'
            '</html>\n').encode()


def bootstrap(docker, *, runtime, policy, port, url_prefix, base_image):
    if (not policy.enabled or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}', policy.environment)
            or len(policy.runtime_paths) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]+/', policy.runtime_paths[0])
            or not re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*', url_prefix)
            or type(port) is not int or not 1024 <= port <= 65535):
        raise ValueError('explicit static staging scope required')
    runtime = runtime.resolve(strict=True)
    root = runtime / 'staging-targets'
    directory = root / f'p{policy.project_id}-{policy.environment}'
    root.mkdir(exist_ok=True)
    if root.resolve(strict=True).parent != runtime or directory.resolve().parent != root:
        raise ReleaseFrozen('staging directory resolves outside its registered location')
    target_file = directory / 'target.json'
    policy_file = directory / 'delivery-policy.json'
    policy_bytes = json_bytes(asdict(policy))
    page = placeholder(policy.repository, policy.environment)
    marker = sha(b'fde-static-bootstrap-v1\n' + page)[:40]
    tag = f'fde-static-baseline-p{policy.project_id}-{policy.environment}:{marker}'
    expected = {'project_id': policy.project_id, 'repository': policy.repository, 'environment': policy.environment,
                'base_image': base_image, 'loopback_port': port, 'baseline_kind': 'placeholder', 'image_tag': tag}

    if directory.exists():
        if not target_file.is_file():
            raise ReleaseFrozen('Existing staging initialization requires read-only reconciliation')
        config = read_json(target_file)
        previous = StaticImage(**config['previous'])
        target = StaticTarget(docker, policy=policy, directory=directory, loopback_port=port)
        if (config != {**expected, 'previous': asdict(previous)}
                or previous.revision != marker or previous.index_sha256 != sha(page)
                or previous.url_prefix != url_prefix or read_bounded(policy_file, 65536) != policy_bytes
                or read_bounded(target.compose_path, 65536) != target.compose_bytes(previous)
                or docker.check('image', 'inspect', '--format', '{{.Id}}', tag).decode().strip() != previous.image_id
                or not target._ready(target.project, previous, active=True)):
            raise ReleaseFrozen('Existing staging target differs from its registered placeholder')
        status = 'baseline-verified'
    else:
        directory.mkdir()
        target = StaticTarget(docker, policy=policy, directory=directory, loopback_port=port)
        intent = {**expected, 'bootstrap_revision': marker, 'url_prefix': url_prefix}
        write_new(directory / 'bootstrap-intent.json', json_bytes(intent))
        if (docker.check('ps', '-a', '--filter', f'name=^/{target.project}$', '--format', '{{.Names}}').strip()
                or f'{target.project}_default'.encode() in docker.check('network', 'ls', '--format', '{{.Name}}').splitlines()
                or docker.check('image', 'ls', '--filter', f'reference={tag}', '--format', '{{.ID}}').strip()):
            raise ReleaseFrozen('Existing Docker resources require reconciliation')
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(('127.0.0.1', port))
        prefix = policy.runtime_paths[0][:-1]
        with TemporaryDirectory(prefix='fde-static-bootstrap-') as folder:
            source = Path(folder)
            (source / 'index.html').write_bytes(page)
            bundle = pack_runtime(source, prefix=prefix, policy=policy)
        previous = seal_static_image(
            docker, bundle=bundle, policy=policy, runtime_prefix=prefix, url_prefix=url_prefix,
            revision=marker, base_image=base_image,
        )
        config = {**expected, 'previous': asdict(previous)}
        write_new(directory / 'bootstrap-planned-target.json', json_bytes(config))
        docker.check('image', 'tag', previous.image_id, tag)
        if not target.canary(previous):
            raise ReleaseFrozen('Placeholder failed isolated health check')
        write_new(policy_file, policy_bytes)
        write_new(target.compose_path, target.compose_bytes(previous))
        docker.check('compose', '--project-name', target.project, '--file', str(target.compose_path),
                     'up', '-d', '--pull', 'never', 'site', timeout=60)
        if not target._ready(target.project, previous, active=True):
            raise ReleaseFrozen('Placeholder service requires read-only reconciliation')
        write_new(target_file, json_bytes(config))
        status = 'baseline-created'

    return {'status': status, 'project': policy.repository, 'project_id': policy.project_id,
            'environment': policy.environment, 'baseline_kind': 'placeholder', 'bootstrap_revision': marker,
            'url': f'http://127.0.0.1:{port}{url_prefix}', 'image_id': previous.image_id, 'image_tag': tag,
            'index_sha256': previous.index_sha256, 'target_config': str(target_file),
            'delivery_policy': str(policy_file), 'application_release_triggered': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    for name in ('project-id', 'config-revision', 'port'):
        parser.add_argument('--' + name, type=int, required=True)
    for name in ('repository', 'default-branch', 'environment', 'approver', 'runtime-prefix', 'url-prefix', 'base-image'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    try:
        policy = DeliveryPolicy(
            args.project_id, args.repository, args.default_branch, args.environment, args.approver,
            f'fde-approve-p{args.project_id}-staging', f'fde-merge-p{args.project_id}-staging', args.config_revision,
            enabled=True, runtime_paths=(args.runtime_prefix + '/',),
        )
        result = bootstrap(Docker(shutil.which('docker')), runtime=args.runtime, policy=policy,
                           port=args.port, url_prefix=args.url_prefix, base_image=args.base_image)
        print(json.dumps(result))
        return 0
    except ReleaseFrozen as exc:
        print(json.dumps({'status': 'baseline-stopped', 'reason': str(exc)}))
        return 2
    except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
        print(json.dumps({'status': 'baseline-stopped', 'reason': type(exc).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
