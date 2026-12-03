#!/usr/bin/env python3
"""Bind the pattern-layout engine release to its locally tested source bytes.

This gate does not read or transmit PLT files. The audit report stays local.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
COHORT_SHA256 = '062380a7e438af664beb9b990eae9c286911b02be8eed5bf3842cde1304b7553'
DIGEST = re.compile(r'^[0-9a-f]{64}$')
# 经逐案核对的非拐点局部边数量。最终样本基准变更时同步更新。
GEOMETRIC_SUBEDGES = 24
REQUIRED_FILES = ('Dockerfile.pattern-layout', 'compose.pattern-layout.yaml', '.dockerignore',
                  'requirements.txt', 'scripts/pattern_layout_entrypoint.sh')


def hash_file(h, path):
    with path.open('rb') as stream:
        while block := stream.read(1024 * 1024):
            h.update(block)


def fingerprint(root):
    """Hash the actual Docker COPY inputs, including local untracked application files."""
    paths = [root / name for name in REQUIRED_FILES]
    app = root / 'app'
    if not app.is_dir():
        raise ValueError('缺少排版引擎 app 目录')
    for current, directories, files in os.walk(app, followlinks=False):
        directories[:] = sorted(d for d in directories if d != '__pycache__')
        base = Path(current)
        for directory in list(directories):
            path = base / directory
            if path.is_symlink():
                paths.append(path)
                directories.remove(directory)
        paths.extend(base / name for name in files if not name.endswith(('.pyc', '.pyo')))
    h = hashlib.sha256()
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if not path.exists() and not path.is_symlink():
            raise ValueError(f'缺少构建文件：{rel}')
        if path.is_symlink():
            kind, payload = 'link', os.readlink(path).encode()
        elif path.is_file():
            kind, payload = 'file', None
        else:
            raise ValueError(f'构建文件类型不受支持：{rel}')
        header = f'{kind}\0{rel}\0{bool(path.lstat().st_mode & stat.S_IXUSR)}\0'.encode()
        h.update(len(header).to_bytes(4, 'big'))
        h.update(header)
        if payload is not None:
            h.update(len(payload).to_bytes(8, 'big'))
            h.update(payload)
        else:
            h.update(path.stat().st_size.to_bytes(8, 'big'))
            hash_file(h, path)
    return h.hexdigest()


def is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_counts(data):
    fields = ('ordinary_pieces', 'ordinary_matches', 'fold_cases', 'fold_matches',
              'expected_rejections', 'approved_whole_edges', 'forbidden_subedges',
              'geometric_subedges', 'retained_review', 'unexpected')
    if any(not is_count(data.get(name)) for name in fields):
        raise ValueError('验收数据缺少有效的检查数量')
    if (data['ordinary_pieces'] != 303 or data['ordinary_matches'] != 303 or
            data['fold_cases'] != 430 or
            data['fold_matches'] + data['expected_rejections'] != data['fold_cases'] or
            data['expected_rejections'] != data['forbidden_subedges'] + data['geometric_subedges'] or
            data['approved_whole_edges'] != 3 or data['forbidden_subedges'] != 8 or
            data['geometric_subedges'] != GEOMETRIC_SUBEDGES or
            data['retained_review'] != 0 or data['unexpected'] != 0):
        raise ValueError('31 份纸样的普通排版或人工标注折边检查未全部完成')
    return {name: data[name] for name in fields}


def validate_report(report):
    if not isinstance(report, dict) or report.get('schema_version') != 2 or report.get('status') != 'passed':
        raise ValueError('缺少已通过的完整验收报告')
    fixtures = report.get('fixtures')
    if not isinstance(fixtures, list) or len(fixtures) != 31:
        raise ValueError('验收报告须包含全部 31 份样本')
    pairs = []
    for item in fixtures:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str):
            raise ValueError('样本编号缺失')
        digest = item.get('sha256')
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError('样本哈希缺失或无效')
        pairs.append([item['id'], digest])
    if len({x[0] for x in pairs}) != 31 or len({x[1] for x in pairs}) != 31:
        raise ValueError('样本存在重复')
    encoded = json.dumps(sorted(pairs), separators=(',', ':')).encode()
    cohort = hashlib.sha256(encoded).hexdigest()
    if cohort != COHORT_SHA256:
        raise ValueError('验收样本与固定 31 份纸样不一致')
    return {'sample_count': len(fixtures), 'cohort_sha256': cohort, **validate_counts(report)}


def seal(root, report, expected):
    if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
        raise ValueError('缺少有效的验收前源码指纹')
    if not isinstance(report, dict) or report.get('engine_fingerprint') != expected:
        raise ValueError('验收前后的引擎源码指纹不一致')
    current = fingerprint(root)
    if expected != current:
        raise ValueError('引擎源码已变动，请重新运行 31 样本验收')
    return {'schema': 2, 'engine_sha256': current, **validate_report(report)}


def check(root, receipt):
    if not isinstance(receipt, dict) or receipt.get('schema') != 2:
        raise ValueError('验收记录格式无效')
    if receipt.get('sample_count') != 31 or receipt.get('cohort_sha256') != COHORT_SHA256:
        raise ValueError('验收记录不是固定的 31 份样本')
    validate_counts(receipt)
    if receipt.get('engine_sha256') != fingerprint(root):
        raise ValueError('发布候选源码与验收源码不一致，请重新验收')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('fingerprint', help='计算本机引擎构建输入的指纹')
    seal_parser = sub.add_parser('seal', help='由成功报告生成脱敏验收记录')
    seal_parser.add_argument('--report', required=True)
    seal_parser.add_argument('--fingerprint', required=True)
    seal_parser.add_argument('--receipt', required=True)
    check_parser = sub.add_parser('check', help='检查待发布源码与验收记录')
    check_parser.add_argument('--receipt', required=True)
    deploy = sub.add_parser('deploy', help='检查通过后执行原排版引擎 compose 发布')
    deploy.add_argument('--receipt', required=True)
    deploy.add_argument('--override', required=True, help='原生产 compose 覆盖文件')
    args = parser.parse_args()
    if args.command == 'fingerprint':
        print(fingerprint(ROOT))
    elif args.command == 'seal':
        result = seal(ROOT, read_json(args.report), args.fingerprint)
        # A fresh record is required to avoid quietly replacing prior evidence.
        with Path(args.receipt).open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        print('31 份纸样验收记录已生成')
    elif args.command in {'check', 'deploy'}:
        receipt_path = Path(args.receipt).resolve(strict=True)
        receipt = read_json(receipt_path)
        check(ROOT, receipt)
        print('31 份纸样验收记录与引擎源码一致', flush=True)
        if args.command == 'deploy':
            override = Path(args.override).resolve(strict=True)
            os.chdir(ROOT)
            compose = ['docker', 'compose', '-f', 'compose.pattern-layout.yaml', '-f', str(override)]
            config = subprocess.run(compose + ['config', '--format', 'json'],
                                    check=True, capture_output=True, text=True)
            services = json.loads(config.stdout)['services']
            build = services['pattern-layout']['build']
            if not isinstance(build, dict):
                raise ValueError('排版服务缺少构建配置')
            context = Path(build.get('context', '')).resolve()
            dockerfile = Path(build.get('dockerfile', ''))
            if not dockerfile.is_absolute():
                dockerfile = context / dockerfile
            if (context != ROOT or dockerfile.resolve() != ROOT / 'Dockerfile.pattern-layout' or
                    build.get('dockerfile_inline') or build.get('target') or build.get('additional_contexts')):
                raise ValueError('排版服务构建配置与已验收候选不一致')
            if fingerprint(ROOT) != read_json(receipt_path)['engine_sha256']:
                raise ValueError('源码在配置核验时发生变动，请重新验收')
            os.execvp('docker', compose + ['up', '-d', '--build'])


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f'排版引擎验收未通过：{error}', file=sys.stderr)
        sys.exit(1)
