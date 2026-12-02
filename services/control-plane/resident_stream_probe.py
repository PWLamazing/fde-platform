"""Operator-only, metadata-only observer for the unchanged VM generator.

The primary reader receives the original LF readline semantics. A shadow SSE
decoder observes CR, LF and CRLF boundaries without releasing any candidate.
No response bodies, source text, reasoning, credentials or arbitrary strings
are persisted. Run independently, never with a real task identity.
"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time


EXPECTED_HELPER = 'e68a8d175d361e456630ffc80bee700df156ac9fd994710c3fc1e193d8a8faf0'
EVENTS = frozenset(('response.created', 'response.in_progress',
    'response.output_item.added', 'response.output_item.done',
    'response.content_part.added', 'response.content_part.done',
    'response.output_text.delta', 'response.output_text.done', 'response.metadata',
    'response.reasoning_summary_part.added', 'response.reasoning_summary_part.done',
    'response.reasoning_summary_text.delta', 'response.reasoning_summary_text.done',
    'response.completed', 'response.failed', 'response.incomplete', 'error'))
STATUSES = frozenset(('completed', 'in_progress', 'incomplete', 'failed', 'cancelled'))


def increment(mapping, key):
    mapping[key] = mapping.get(key, 0) + 1


def safe_event(value):
    return value if isinstance(value, str) and value in EVENTS else 'other'


class ShadowSSE:
    """Bounded universal-newline framing; output consists of metadata only."""
    def __init__(self, report, maximum):
        self.report, self.maximum = report, maximum
        self.line, self.data, self.event_header = bytearray(), [], None
        self.after_cr = False
        report.update(shadow_lines=0, shadow_frames=0, shadow_events={},
                      line_endings={'lf': 0, 'cr': 0, 'crlf': 0},
                      pending_line_bytes=0, pending_frame_bytes=0,
                      event_header_mismatches=0)

    def feed(self, chunk):
        for byte in chunk:
            if self.after_cr:
                self.after_cr = False
                if byte == 10:
                    self.report['line_endings']['cr'] -= 1
                    self.report['line_endings']['crlf'] += 1
                    continue
            if byte in (10, 13):
                increment(self.report['line_endings'], 'lf' if byte == 10 else 'cr')
                self.consume_line(bytes(self.line))
                self.line.clear()
                self.after_cr = byte == 13
            else:
                self.line.append(byte)
            if len(self.line) + sum(map(len, self.data)) > self.maximum:
                raise ValueError('diagnostic framing bound exceeded')
        self.report['pending_line_bytes'] = len(self.line)
        self.report['pending_frame_bytes'] = sum(map(len, self.data))

    def consume_line(self, line):
        self.report['shadow_lines'] += 1
        if line:
            field, _, value = line.partition(b':')
            if value.startswith(b' '):
                value = value[1:]
            if field == b'data':
                self.data.append(value)
            elif field == b'event':
                self.event_header = safe_event(value.decode('utf-8', errors='replace'))
            return
        if not self.data:
            self.event_header = None
            return
        raw, self.data = b'\n'.join(self.data), []
        self.report['shadow_frames'] += 1
        if raw == b'[DONE]':
            kind, event = '[DONE]', None
        else:
            try:
                event = json.loads(raw)
                kind = safe_event(event.get('type')) if isinstance(event, dict) else 'non-object'
            except (ValueError, UnicodeError):
                kind, event = 'invalid-json', None
        increment(self.report['shadow_events'], kind)
        self.report['shadow_last_event'] = kind
        if self.event_header is not None and self.event_header != kind:
            self.report['event_header_mismatches'] += 1
        self.event_header = None
        if not isinstance(event, dict):
            return
        if kind in ('response.completed', 'response.failed', 'response.incomplete'):
            response = event.get('response')
            if isinstance(response, dict):
                status = response.get('status')
                self.report['shadow_terminal_status'] = status if isinstance(status, str) and status in STATUSES else 'other'
        if kind == 'response.output_item.done':
            item = event.get('item')
            if isinstance(item, dict):
                item_type = item.get('type')
                item_type = item_type if isinstance(item_type, str) and item_type in ('message', 'reasoning', 'function_call') else 'other'
                increment(self.report.setdefault('done_item_types', {}), item_type)
                if item_type == 'message':
                    phase = item.get('phase')
                    phase = phase if isinstance(phase, str) and phase in ('analysis', 'commentary', 'final_answer') else 'other'
                    increment(self.report.setdefault('message_phases', {}), phase)


class ObservedStream:
    """Read chunks but retain LF readline behavior for the installed parser."""
    def __init__(self, stream, report, maximum, started=None):
        self.stream, self.report, self.maximum = stream, report, maximum
        self.started = time.monotonic() if started is None else started
        self.buffer, self.eof = bytearray(), False
        self.shadow = ShadowSSE(report, maximum)
        report.update(received_bytes=0, chunks=0, returned_lines=0,
                      primary_pending_bytes=0, max_primary_pending_bytes=0)

    def __enter__(self):
        self.stream.__enter__()
        self.report['headers_after_seconds'] = round(time.monotonic() - self.started, 3)
        return self

    def __exit__(self, *exc):
        return self.stream.__exit__(*exc)

    def readline(self, limit=-1):
        limit = self.maximum + 1 if limit < 0 else min(limit, self.maximum + 1)
        while True:
            newline = self.buffer.find(b'\n', 0, limit)
            length = newline + 1 if newline >= 0 else min(len(self.buffer), limit)
            if newline >= 0 or len(self.buffer) >= limit or self.eof:
                line = bytes(self.buffer[:length])
                del self.buffer[:length]
                self.report['primary_pending_bytes'] = len(self.buffer)
                self.report['returned_lines'] += bool(line)
                return line
            chunk = self.stream.read1(min(8192, self.maximum + 1 - self.report['received_bytes']))
            if not chunk:
                self.eof = True
                self.report['eof'] = True
                continue
            elapsed = round(time.monotonic() - self.started, 3)
            self.report.setdefault('first_chunk_after_seconds', elapsed)
            self.report['last_chunk_after_seconds'] = elapsed
            self.report['received_bytes'] += len(chunk)
            self.report['chunks'] += 1
            if self.report['received_bytes'] > self.maximum:
                raise ValueError('diagnostic response exceeded bound')
            self.buffer.extend(chunk)
            self.report['primary_pending_bytes'] = len(self.buffer)
            self.report['max_primary_pending_bytes'] = max(self.report['max_primary_pending_bytes'], len(self.buffer))
            self.shadow.feed(chunk)


def read_json_response(response, report, maximum, started):
    """Diagnostic alternative: a bounded complete HTTP JSON body, never SSE."""
    chunks, received = [], 0
    report['received_bytes'] = report['chunks'] = 0
    while received <= maximum:
        chunk = response.read1(min(8192, maximum + 1 - received))
        if not chunk:
            report['eof'] = True
            break
        received += len(chunk)
        report['received_bytes'] = received
        report['chunks'] += 1
        elapsed = round(time.monotonic() - started, 3)
        report.setdefault('first_chunk_after_seconds', elapsed)
        report['last_chunk_after_seconds'] = elapsed
        if received > maximum:
            raise ValueError('diagnostic response exceeded bound')
        chunks.append(chunk)
    value = json.loads(b''.join(chunks))
    if not isinstance(value, dict) or value.get('status') != 'completed' or not isinstance(value.get('output'), list):
        raise ValueError('diagnostic response incomplete')
    report['completed_response_status'] = 'completed'
    return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--deadline-seconds', type=int, default=180)
    parser.add_argument('--transport', choices=('sse', 'json'), default='sse')
    args = parser.parse_args()
    if not 30 <= args.deadline_seconds <= 180:
        raise SystemExit('Diagnostic deadline must be 30 to 180 seconds')
    path = Path('/opt/fde-resident-codegen.py')
    if hashlib.sha256(path.read_bytes()).hexdigest() != EXPECTED_HELPER:
        raise SystemExit('Installed helper differs; inspect before diagnosing')
    spec = importlib.util.spec_from_file_location('installed_helper', path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    raw = sys.stdin.buffer.read(helper.MAX_INPUT + 1)
    if len(raw) > helper.MAX_INPUT:
        raise SystemExit('Diagnostic input exceeds bound')
    data = json.loads(raw)
    if set(data) != {'task', 'base_sha', 'files'} or data['task'].get('title') != 'Operator transport observation only':
        raise SystemExit('Independent operator diagnostic input required')
    report = dict(classification='operator-only-chunk-stream-diagnostic' if args.transport == 'sse' else 'operator-only-json-response-diagnostic',
                  model='gpt-6.1-sol', effort='xhigh',
                  deadline_seconds=args.deadline_seconds,
                  database_writes=0, gitlab_writes=0, jenkins_writes=0,
                  real_task_replayed=False, installed_helper_sha256=EXPECTED_HELPER)
    started, original_open = time.monotonic(), helper.urllib.request.urlopen
    def observed_open(request, timeout):
        if args.transport == 'json':
            payload = json.loads(request.data)
            payload['stream'] = False
            request.data = json.dumps(payload).encode()
            request.add_header('Accept', 'application/json')
            report['request_stream'] = False
        stream = original_open(request, timeout=timeout)
        if args.transport == 'sse':
            return ObservedStream(stream, report, helper.MAX_OUTPUT, started)
        report['headers_after_seconds'] = round(time.monotonic() - started, 3)
        content_type = stream.headers.get_content_type()
        report['content_type'] = content_type if content_type in ('application/json', 'text/event-stream') else 'other'
        return stream
    helper.urllib.request.urlopen = observed_open
    if args.transport == 'json':
        helper.read_sse_response = lambda response, telemetry=None: read_json_response(response, report, helper.MAX_OUTPUT, started)
    try:
        value = helper.generate(data, deadline_seconds=args.deadline_seconds)
        files = value['candidate'].get('files', [])
        report.update(status='generated', candidate_files=[dict(
            path=f['path'] if f['path'] in ('README.md', 'src/app.py', 'tests/test_auto_rounding.py') else 'outside-requested-scope',
            bytes=len(f['content'].encode()), sha256=hashlib.sha256(f['content'].encode()).hexdigest()) for f in files])
    except Exception as exc:
        name = type(exc).__name__
        report.update(status='failed', error_type=name if name in (
            'TimeoutError', 'HTTPError', 'URLError', 'ValueError', 'JSONDecodeError', 'OSError', 'RuntimeError') else 'other')
    finally:
        report['elapsed_seconds'] = round(time.monotonic() - started, 3)
        print(json.dumps(report, ensure_ascii=True), flush=True)
    return 0 if report['status'] == 'generated' else 1


if __name__ == '__main__':
    raise SystemExit(main())

