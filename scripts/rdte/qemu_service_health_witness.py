#!/usr/bin/env python3
"""Strict loopback health oracle for the disposable QEMU guest witness.

Run inside the already admitted network namespace; never joins one itself.
No raw response, credentials, or request details are emitted.
"""

import http.client
import json
import os
import sys


MAX_BODY = 262144


def health(token, port=8000):
    if not token:
        return False, ['health_token_unavailable']
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=12)
    try:
        conn.request('GET', '/health', headers={'X-API-Key': token})
        response = conn.getresponse()
        if response.status in (401, 403):
            return False, ['health_auth']
        if response.status != 200:
            return False, ['health_http_error']
        body = response.read(MAX_BODY + 1)
        lengths = [v for k, v in response.getheaders() if k.lower() == 'content-length']
        if len(body) > MAX_BODY or len(lengths) > 1:
            return False, ['health_unparseable']
        if lengths and (not lengths[0].isdigit() or int(lengths[0]) != len(body)):
            return False, ['health_unparseable']
        data = json.loads(body)
        if not isinstance(data, dict):
            return False, ['health_unparseable']
        if data.get('status') == 'ok' and data.get('invariants_ok') is True:
            return True, ['health_ready_on_final_check']
        tools = data.get('tools')
        storage = data.get('storage')
        checks = (
            ('health_prefix', data.get('wineprefix') == 'ready'),
            ('health_display', data.get('x11') == 'connected'),
            ('health_tools', isinstance(tools, dict) and tools.get('ok') is True),
            ('health_storage', isinstance(storage, dict) and storage.get('ok') is True),
            ('health_security', not data.get('security_warning')),
            ('health_invariants', data.get('invariants_ok') is True),
        )
        return False, [label for label, good in checks if not good] + ['health_degraded']
    except TimeoutError:
        return False, ['health_timeout']
    except (ValueError, http.client.IncompleteRead):
        return False, ['health_unparseable']
    except OSError:
        return False, ['health_unreachable']
    except http.client.HTTPException:
        return False, ['health_http_error']
    finally:
        conn.close()


def self_test():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    good = b'{"status":"ok","invariants_ok":true}'
    cases = (
        (200, good, None, True, 'health_ready_on_final_check'),
        (200, b'{"status":"degraded","invariants_ok":true}', None, False, 'health_degraded'),
        (200, b'{"status":"ok","invariants_ok":false}', None, False, 'health_invariants'),
        (200, b'{"status":"ok","invariants_ok":1}', None, False, 'health_invariants'),
        (403, good, None, False, 'health_auth'),
        (200, b'{', None, False, 'health_unparseable'),
        (200, b'[]', None, False, 'health_unparseable'),
        (201, good, None, False, 'health_http_error'),
        (302, b'', None, False, 'health_http_error'),
        (200, good + b' ' * (MAX_BODY - len(good)) + b'invalid-tail', None, False, 'health_unparseable'),
        (200, good, len(good) + 1, False, 'health_unparseable'),
        (200, good + b' ' * (MAX_BODY - len(good)), None, True, 'health_ready_on_final_check'),
    )

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.requests.append((self.path, self.headers.get('X-API-Key')))
            status, body, declared, _, _ = self.server.case
            if self.path != '/health':
                status, body, declared = 200, good, None
            self.send_response(status)
            if status == 302:
                self.send_header('Location', '/alternate')
            self.send_header('Content-Length', str(len(body) if declared is None else declared))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with HTTPServer(('127.0.0.1', 0), Fixture) as server:
        server.requests = []
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            for index, case in enumerate(cases, 1):
                server.case = case
                before = len(server.requests)
                ok, labels = health('synthetic-local-only', server.server_port)
                if (ok is not case[3] or case[4] not in labels
                        or server.requests[before:] != [('/health', 'synthetic-local-only')]):
                    raise SystemExit('WB_SERVICE_HEALTH_SELF_TEST failed case=' + str(index))
            before = len(server.requests)
            if health('', server.server_port) != (False, ['health_token_unavailable']):
                raise SystemExit('WB_SERVICE_HEALTH_SELF_TEST failed missing_token')
            if len(server.requests) != before:
                raise SystemExit('WB_SERVICE_HEALTH_SELF_TEST failed unexpected_request')
        finally:
            server.shutdown()
            thread.join()
    print('WB_SERVICE_HEALTH_SELF_TEST cases=13 result=pass scope=synthetic')


if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        self_test()
    elif sys.argv[1:] in (['check'], ['diagnose']):
        ok, labels = health(os.getenv('WB_WITNESS_TOKEN', ''))
        if sys.argv[1] == 'diagnose':
            for label in labels:
                print('WB_SERVICE_DIAGNOSTIC ' + label, flush=True)
        else:
            raise SystemExit(0 if ok else 1)
    else:
        raise SystemExit(2)
