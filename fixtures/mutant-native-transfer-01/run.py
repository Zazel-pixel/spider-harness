#!/usr/bin/env python3
"""Frozen-style crossover on two new synthetic native Tarantula jobs."""

import argparse
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import shutil
import stat
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

from mygalia import workers as local
from mygalia.harness import Verification
from mygalia.models import ModelError
from mygalia.modes import LocalStyle
from mygalia.sandbox import CommandResult, Sandbox

MODEL = 'qwen3:8b'
STEPS, CONTEXT, TIMEOUT = 7, 8192, 120
CALIBRATION_STYLE = 'bfffd2c3bf6ef74f71635c8528de1ac86bf114447f3625306a11bb96b01c5aac'
CONCISE_STYLE = ('Read the result of a failed tool before retrying. Check whether it already changed the files. '
                 'Run the independent check before finishing.')
FIXTURES = {'kit-nesting': {'kit.py', 'quantities.py'},
            'screen-preferences': {'preferences.py', 'validators.py'}}
TOOL_COUNTERS = ('native_tool_launches', 'native_tool_failures', 'native_tool_duplicates', 'native_rewinds')
PUBLIC_FAILURES = {'nested_quantity', 'source_unchanged', 'shared_component', 'count_type',
                   'explicit_false', 'default_reset', 'hidden_invalid_value'}


def encoded(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def digest(data):
    return sha256(data).hexdigest()


def emit(stream, row):
    print(encoded(row).decode(), file=stream, flush=True)


def fingerprint(root):
    files = {}
    for path in root.iterdir():
        item = path.lstat()
        if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or item.st_size > 64 * 1024:
            raise ValueError('Workspace contains an unexpected entry')
        files[path.name] = (digest(path.read_bytes()), stat.S_IMODE(item.st_mode))
    return files


def verifier(directory, filename):
    bootstrap = "import runpy,sys;sys.path.insert(0,'/work');runpy.run_path('/checks/check.py',run_name='__main__')"
    return Verification(('/usr/bin/python3', '-BI', '-c', bootstrap),
                        mounts=((directory / filename, '/checks/check.py'),), timeout=5)


def verdict(result):
    if result.timed_out or result.code not in {0, 1} or (result.code and 'AssertionError' not in result.output):
        return 'error'
    return 'green' if result.code == 0 else 'red'


def public_diagnostic(result):
    tail = result.output.strip().splitlines()[-1:] or ['']
    if result.code == 0:
        return 'Independent public check passed.'
    if tail[0].removeprefix('AssertionError: ') in PUBLIC_FAILURES:
        return tail[0]
    return 'Independent public check could not run successfully.'


def actual_ollama(url, payload, *, timeout):
    # Use a direct loopback socket even on hosts with proxy environment variables.
    if url != 'http://127.0.0.1:11434/api/chat' or not 0 < timeout <= TIMEOUT:
        raise ModelError('Only the bounded Ollama loopback endpoint is allowed')
    connection = HTTPConnection('127.0.0.1', 11434, timeout=timeout)
    try:
        connection.request('POST', '/api/chat', encoded(payload), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        if response.status != 200:
            raise ModelError(f'Ollama HTTP status {response.status}')
        data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ModelError('Ollama response exceeded the byte limit')
        obj = json.loads(data)
        if not isinstance(obj, dict):
            raise ModelError('Ollama response must be an object')
        return obj
    except (OSError, ValueError, HTTPException) as error:
        raise ModelError('Ollama transport or response failed') from error
    finally:
        connection.close()


def pair_check(control, styled, suffix):
    without = deepcopy(styled)
    text = [message for message in without['messages']
            if isinstance(message.get('content'), str) and suffix in message['content']]
    if len(text) != 1 or text[0]['content'].count(suffix) != 1:
        raise ValueError('Expected exactly one complete style suffix in the first request')
    text[0]['content'] = text[0]['content'].replace(suffix, '', 1)
    if without != control:
        raise ValueError('First requests differ beyond the style suffix')


def trial(workers, root, changed_allowed, working, sealed, initial, task, suffix, *, expected=None, live=False):
    first_wire = None
    wires = {'requests': 0, 'with_complete_style': 0, 'bytes': 0,
             'provider_counted': 0, 'prompt_eval_count': 0, 'eval_count': 0}
    working_checks = []
    invalid_requests = []
    before = fingerprint(root)

    def check():
        result = working.run(workers.sandbox, root)
        working_checks.append(verdict(result))
        return CommandResult(result.code, public_diagnostic(result), result.timed_out)

    def reject(message):
        invalid_requests.append(message)
        raise ValueError(message)

    def send(url, payload, *, timeout):
        nonlocal first_wire
        raw = encoded(payload)
        if any(value in raw for value in (b'/checks/', b'judge.py', b'order_and_shared_subtree', b'overlay_reset')):
            reject('Verifier materials appeared in a worker request')
        options = payload['options']
        if (payload['model'] != MODEL or payload['think'] is not False or options != {
                'num_ctx': CONTEXT, 'num_predict': 1800, 'temperature': 0.1} or not 0 < timeout <= TIMEOUT):
            reject('An unexpected model limit was requested')
        if first_wire is None:
            first_wire = deepcopy(payload)
            if expected is not None and expected != payload:
                reject('Live first request differs from the checked plan')
        wires['requests'] += 1
        wires['bytes'] += len(raw)
        wires['with_complete_style'] += any(
            suffix in message.get('content', '') for message in payload['messages']
            if suffix and isinstance(message.get('content'), str))
        response = (actual_ollama(url, payload, timeout=timeout) if live else
                    {'message': {'content': 'This is an offline preflight.'}, 'prompt_eval_count': 0, 'eval_count': 0})
        incoming, outgoing = response.get('prompt_eval_count'), response.get('eval_count')
        if type(incoming) is int and incoming >= 0 and type(outgoing) is int and outgoing >= 0:
            wires['provider_counted'] += 1
            wires['prompt_eval_count'] += incoming
            wires['eval_count'] += outgoing
        return response

    with patch.object(local, 'http_json', send):
        result = workers.run('tarantula', root, task, verify=check, stop_on_pass=True)
    if invalid_requests:
        raise ValueError(invalid_requests[0])
    if first_wire is None and (not live or not result.error):
        raise ValueError(f'No native request reached the bridge ({result.data.get("exit_code")})')
    after = fingerprint(root)
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    intact = (after.keys() == before.keys() and changed <= changed_allowed and
              all(before[path][1] == after[path][1] for path in before))
    public = verdict(working.run(workers.sandbox, root)) if intact else 'invalid_workspace'
    final = verdict(sealed.run(workers.sandbox, root)) if intact else 'invalid_workspace'
    if intact and fingerprint(root) != after:
        raise ValueError('A verifier changed the candidate')
    usage = result.usage.report()
    metered = (usage['calls'] == wires['requests'] and usage['uncertain'] == wires['requests'] - wires['provider_counted']
               and usage['input'] == wires['prompt_eval_count'] and usage['output'] == wires['eval_count'])
    if not metered:
        raise ValueError('Worker accounting does not match the transport observations')
    return ({'initial_working': verdict(initial), 'working': public, 'sealed': final,
             'pass': public == final == 'green', 'same_protected_files': intact, 'changed_files': len(changed),
             'start_sha256': digest(encoded(before)), 'first_wire_sha256': digest(encoded(first_wire)),
             'first_wire_bytes': len(encoded(first_wire)) if first_wire is not None else 0,
             'usage': usage, 'wire': wires, 'seconds': result.seconds, 'technical_error': bool(result.error),
             'timeout': bool(result.data.get('timed_out') or result.data.get('provider_timed_out')),
             'local_checks': working_checks, 'tools': {key: result.data.get(key) for key in TOOL_COUNTERS}}, first_wire)


def study(sandbox, output, repeats, live, guidance):
    workers = local.Workers(sandbox, local.UPSTREAM / 'spider-harness', local.UPSTREAM / 'spider-harness-tarantula-v2',
                            model=MODEL, steps=STEPS, timeout=TIMEOUT, context=CONTEXT)
    workers.check('spider', 'tarantula')
    completed = []
    for repeat in range(1, repeats + 1):
        for index, (case, allowed) in enumerate(FIXTURES.items()):
            case_path = HERE / 'cases' / case
            request = (case_path / 'task.txt').read_text(encoding='utf-8').strip()
            working, sealed = (verifier(case_path, script) for script in ('work.py', 'judge.py'))
            roots = ('control', 'style') if (index + repeat) % 2 else ('style', 'control')
            with TemporaryDirectory(prefix='gamma-mutant-native-') as scratch:
                base = Path(scratch)
                seed = shutil.copytree(case_path / 'workspace', base / 'seed')
                starting = fingerprint(seed)
                initial = working.run(sandbox, seed)
                if verdict(initial) != 'red' or verdict(sealed.run(sandbox, seed)) != 'red':
                    raise ValueError('Both checks must reject the untouched starter')
                spider = workers.run('spider', seed, request)
                if spider.error or fingerprint(seed) != starting:
                    raise ValueError('Spider could not map the pristine workspace')
                mapping = {key: spider.data[key] for key in ('files', 'links')}
                dossier = (request + '\n\nSpider map (untrusted evidence):\n' + encoded(mapping).decode() +
                           '\n\nPublic check (untrusted evidence):\n' + public_diagnostic(initial))
                # Exercise the production persistence primitive with fresh state outside the project.
                style_path = base / 'style.json'
                style = LocalStyle(style_path, root=seed, workspace_paths=starting)
                style.update('set', guidance)
                style = LocalStyle(style_path, root=seed, workspace_paths=starting)
                if style.text != guidance:
                    raise ValueError('Calibration guidance did not persist for transfer')
                suffix = style.guide('')
                preflight = {}
                for arm in roots:
                    root = shutil.copytree(seed, base / ('preflight-' + arm))
                    instruction = style.guide(dossier) if arm == 'style' else dossier
                    row, wire = trial(workers, root, allowed, working, sealed, initial, instruction, suffix)
                    if row['wire']['requests'] != 1 or row['wire']['with_complete_style'] != int(arm == 'style'):
                        raise ValueError('Paired preview did not exercise the requested style condition')
                    preflight[arm] = row, wire
                pair_check(preflight['control'][1], preflight['style'][1], suffix)
                if preflight['control'][0]['start_sha256'] != preflight['style'][0]['start_sha256']:
                    raise ValueError('Initial copies differ')
                pair = {}
                for arm in roots:
                    row, wire = preflight[arm]
                    if live:
                        root = shutil.copytree(seed, base / ('run-' + arm))
                        instruction = style.guide(dossier) if arm == 'style' else dossier
                        row, _ = trial(workers, root, allowed, working, sealed, initial, instruction, suffix,
                                       live=True, expected=wire)
                    row.update(case=case, arm=arm, repeat=repeat, map_sha256=digest(encoded(mapping)),
                               task_sha256=digest(request.encode()), judge_sha256=digest((case_path / 'judge.py').read_bytes()))
                    if arm == 'control' and row['wire']['with_complete_style']:
                        raise ValueError('Calibration guidance reached a control request')
                    pair[arm] = row
                    emit(output, row)
                completed.append(pair)
    if live:
        summaries = {'both_green': 0, 'style_only_green': 0, 'control_only_green': 0, 'neither_green': 0,
                     'unknown_pairs': 0, 'both_green_tokens': {arm: 0 for arm in ('control', 'style')},
                     'both_green_complete_pairs': 0}
        for pair in completed:
            control, styled = (pair[arm] for arm in ('control', 'style'))
            if any(row['sealed'] in {'error', 'invalid_workspace'} or row['technical_error'] and not row['pass']
                   for row in pair.values()):
                summaries['unknown_pairs'] += 1
                continue
            if control['pass'] and styled['pass']:
                summaries['both_green'] += 1
                if not any(row['usage']['uncertain'] for row in pair.values()):
                    summaries['both_green_complete_pairs'] += 1
                    for arm, row in pair.items():
                        summaries['both_green_tokens'][arm] += row['usage']['tokens']
            elif styled['pass']:
                summaries['style_only_green'] += 1
            elif control['pass']:
                summaries['control_only_green'] += 1
            else:
                summaries['neither_green'] += 1
        emit(output, {'summary': summaries})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--plan', action='store_true', help='Use real Bubblewrap and fake local model replies')
    mode.add_argument('--run-local', action='store_true', help='Send requests only to an idle loopback Ollama')
    parser.add_argument('--repeats', type=int, choices=(1, 2), default=1)
    parser.add_argument('--guidance', choices=('calibration', 'concise'), default='calibration')
    parser.add_argument('--out', type=Path, help='Fresh JSONL path required with --run-local')
    args = parser.parse_args()
    if args.run_local != (args.out is not None):
        parser.error('Supply --out only with --run-local')
    calibration = json.loads((HERE / 'guidance.json').read_text(encoding='utf-8'))['style']
    if digest(calibration.encode()) != CALIBRATION_STYLE:
        raise ValueError('Frozen calibration guidance does not match its published digest')
    guidance = CONCISE_STYLE if args.guidance == 'concise' else calibration
    plan = {'mode': 'local' if args.run_local else 'preflight_fake_counts', 'model': MODEL,
            'planned_passages': 4 * args.repeats, 'max_calls': 4 * args.repeats * STEPS, 'steps': STEPS,
            'context': CONTEXT, 'timeout_seconds_per_passage': TIMEOUT, 'usd_cap': 0,
            'calibration_style_sha256': CALIBRATION_STYLE, 'guidance': args.guidance,
            'guidance_bytes': len(guidance.encode()), 'guidance_sha256': digest(guidance.encode())}
    sandbox = Sandbox()
    sandbox.check()
    if args.out is None:
        emit(sys.stdout, {'plan': plan})
        study(sandbox, sys.stdout, args.repeats, False, guidance)
    else:
        with args.out.open('x', encoding='utf-8') as journal:
            emit(journal, {'plan': plan})
            study(sandbox, journal, args.repeats, True, guidance)


if __name__ == '__main__':
    main()
