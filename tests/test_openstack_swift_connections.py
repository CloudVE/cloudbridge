"""Using one OpenStack provider's object store from several threads at once.

Servers such as Galaxy build one provider and share it between their request
and job threads, and hand an object's content stream to code that reads it
later, while the thread that opened it goes on to make other calls. A
swiftclient connection is not safe for that: it keeps only the latest
response, and a streamed body reads through whichever response that is.
These tests pin that calls and streams through a shared provider stay
separate. The streaming tests run swiftclient against a small in-process
Swift; the last one stands in for swiftclient to see which calls share a
connection.
"""

import hashlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.parse import parse_qs
from urllib.parse import unquote
from urllib.parse import urlparse

from cloudbridge.providers.openstack.provider import OpenStackCloudProvider

CHUNK = 1024
# Same length, different bytes: a stream that reads the other object's
# response returns the right amount of the wrong content.
CONTENT = {'a': b'A' * 64 * CHUNK, 'b': b'B' * 64 * CHUNK}


class _SwiftHandler(BaseHTTPRequestHandler):
    """The few Swift API calls the tests make, on account ``AUTH_test``."""

    protocol_version = 'HTTP/1.1'
    # Drop a connection left idle this long, so a client stuck reading a
    # response that will send no more fails the test instead of hanging it.
    timeout = 10

    def do_GET(self):  # noqa: N802 - the http.server naming convention
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.split('/')[3:] if p]
        prefix = parse_qs(url.query).get('prefix', [''])[0]
        if not parts:
            self._send_json([{'name': 'bucket', 'count': len(CONTENT), 'bytes': 0}])
        elif len(parts) == 1:
            self._send_json([{'name': name, 'bytes': len(body), 'hash': '', 'content_type': '',
                              'last_modified': '2026-12-11T00:00:00'}
                             for name, body in CONTENT.items() if name.startswith(prefix)])
        else:
            body = CONTENT[parts[1]]
            start = 0
            if 'Range' in self.headers:
                start = int(self.headers['Range'].split('=')[1].split('-')[0])
            self._send(206 if start else 200, body[start:], 'application/octet-stream',
                       ETag=hashlib.md5(body).hexdigest())

    def _send_json(self, value):
        self._send(200, json.dumps(value).encode(), 'application/json')

    def _send(self, status, body, content_type, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _provider(storage_url):
    # A storage URL and token mean swiftclient never asks Keystone; a
    # configured zone keeps the compute service from asking Nova for one.
    return OpenStackCloudProvider({
        'os_auth_url': 'https://keystone.example.org:5000/v3',
        'os_zone_name': 'nova',
        'os_storage_url': storage_url,
        'os_auth_token': 'token',
    })


class OpenStackSwiftStreamTestCase(unittest.TestCase):

    def setUp(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), _SwiftHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        provider = _provider(f'http://127.0.0.1:{server.server_port}/v1/AUTH_test')
        self.bucket = provider.storage.buckets.get('bucket')

    def _stream(self, name):
        return iter(self.bucket.objects.get(name).iter_content(chunk_size=CHUNK))

    def test_objects_streamed_from_two_threads_at_once_each_read_their_own_bytes(self):
        a_started, b_started = threading.Event(), threading.Event()
        read = {}

        def read_a():
            try:
                chunks = self._stream('a')
                first = next(chunks)
                a_started.set()
                b_started.wait(5)
                read['a'] = first + b''.join(chunks)
            except Exception as e:
                read['a error'] = e
                a_started.set()

        thread = threading.Thread(target=read_a)
        thread.start()
        a_started.wait(5)
        b_chunks = self._stream('b')
        b_first = next(b_chunks)
        b_started.set()
        thread.join(10)

        if 'a error' in read:
            raise read['a error']
        self.assertEqual(read['a'], CONTENT['a'], "thread A read another object's bytes")
        self.assertEqual(b_first + b''.join(b_chunks), CONTENT['b'], "thread B read another object's bytes")

    def test_an_open_stream_reads_its_own_bytes_while_its_thread_opens_another(self):
        a_chunks = self._stream('a')
        a_first = next(a_chunks)
        b_chunks = self._stream('b')
        b_first = next(b_chunks)

        self.assertEqual(a_first + b''.join(a_chunks), CONTENT['a'])
        self.assertEqual(b_first + b''.join(b_chunks), CONTENT['b'])


class OpenStackSwiftConnectionPerThreadTestCase(unittest.TestCase):

    def test_calls_from_two_threads_at_once_do_not_share_a_connection(self):
        both_in_flight = threading.Barrier(2, timeout=5)
        shared = []

        class _Connection:
            """Stands in for swiftclient.Connection: notes a call that
            arrives while another is in flight on the same connection."""

            def __init__(self, **kwargs):
                self._in_flight = threading.Lock()

            def get_account(self, prefix=None, **kwargs):
                exclusive = self._in_flight.acquire(blocking=False)
                if not exclusive:
                    shared.append(prefix)
                try:
                    # Hold this call open until the other thread's is open
                    # too, so the two are certain to overlap.
                    both_in_flight.wait()
                finally:
                    if exclusive:
                        self._in_flight.release()
                return {}, [{'name': prefix, 'count': 0, 'bytes': 0}]

        provider = _provider('https://swift.example.org/v1/AUTH_test')
        found = []
        with mock.patch('swiftclient.client.Connection', _Connection):
            threads = [threading.Thread(target=lambda: found.append(provider.storage.buckets.get('bucket')))
                       for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)

        self.assertEqual(len(found), 2)
        self.assertEqual(shared, [], 'two threads sent calls through one swiftclient connection at once')


if __name__ == '__main__':
    unittest.main()
