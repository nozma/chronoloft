import asyncio
import importlib.util
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from mcp_adapter import ApiClient, NoRedirect, create_server


class McpClientTests(unittest.TestCase):
    def test_only_local_urls_allowed(self):
        for url in ('https://example.com', 'http://example.com', 'http://localhost.evil',
                    'http://user:pass@localhost', 'http://@localhost', 'http://localhost/path',
                    'http://localhost?q=x', 'http://localhost:0', 'http://localhost:65536'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ApiClient(url, 'x' * 32)

    def test_uses_numeric_loopback(self):
        self.assertEqual(ApiClient('http://LOCALHOST:5000/', 'x' * 32).url,
                         'http://127.0.0.1:5000/api/external/v1')
        self.assertEqual(ApiClient('http://[::1]:5000', 'x' * 32).url,
                         'http://[::1]:5000/api/external/v1')

    def test_rejects_invalid_tokens_without_exposing_them(self):
        for suffix in ('\n', '\x00', '日'):
            with self.assertRaises(ValueError) as error:
                ApiClient('http://localhost:5000', 'test-only-value' * 3 + suffix)
            self.assertNotIn('test-only-value', str(error.exception))
        with self.assertRaises(ValueError):
            ApiClient('http://localhost:5000', '')

    def test_request_and_safe_error(self):
        client = ApiClient('http://127.0.0.1:5000', 'x' * 32)
        response = Mock()
        response.read.return_value = b'{"id": 1}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(client.opener, 'open', return_value=response) as opening:
            self.assertEqual(client.call('POST', '/records', {'value': 15}, 'key'), {'id': 1})
            request = opening.call_args.args[0]
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + 'x' * 32)
            self.assertEqual(request.get_header('Idempotency-key'), 'key')
            self.assertEqual(json.loads(request.data), {'value': 15})
        with patch.object(client.opener, 'open', side_effect=HTTPError('secret', 409, 'secret', {}, None)):
            with self.assertRaisesRegex(RuntimeError, '^Chronoloft API error: HTTP 409$'):
                client.call('GET', '/sessions/active')
        with patch.object(client.opener, 'open', side_effect=URLError('secret')):
            with self.assertRaises(RuntimeError):
                client.call('GET', '/sessions/active')
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, '', {}, 'http://example.com'))


@unittest.skipUnless(importlib.util.find_spec('mcp'), '任意のMCP SDKは未インストール')
class McpToolsTests(unittest.TestCase):
    def test_tools_schema_and_forwarding(self):
        async def check():
            client = Mock()
            client.call.return_value = {'items': []}
            server = create_server(client)
            tools = await server.list_tools()
            self.assertEqual({t.name for t in tools}, {'search_activities', 'get_active_sessions',
                             'start_activity', 'finish_activity', 'create_record'})
            await server.call_tool('search_activities', {'query': '読書'})
            self.assertIn('q=', client.call.call_args.args[1])
            await server.call_tool('start_activity', {'activity_id': 1, 'idempotency_key': 'abc'})
            self.assertEqual(client.call.call_args.args, ('POST', '/sessions', {'activity_id': 1, 'memo': ''}, 'abc'))
            await server.call_tool('create_record', {'activity_id': 1, 'value': 15, 'idempotency_key': 'def'})
            self.assertEqual(client.call.call_args.args[-1], 'def')
        asyncio.run(check())

    def test_stdio_protocol_reads_and_writes_isolated_api(self):
        import os
        import sys
        from pathlib import Path
        from threading import Thread
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from app.models import Record
        from test_local_activity_cli import isolated_server

        async def check(env):
            parameters = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve().parents[1] / 'mcp_adapter.py')],
                env={**env, 'PYTHONPATH': os.environ.get('PYTHONPATH', '')})
            async with stdio_client(parameters) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    self.assertEqual(len((await session.list_tools()).tools), 5)

                    async def call(name, **arguments):
                        result = await session.call_tool(name, arguments)
                        self.assertFalse(result.isError, result.content)
                        message, = result.content
                        return json.loads(message.text)

                    activity, = (await call('search_activities', query='どくしょ'))['items']
                    started = (await call('start_activity', activity_id=activity['id'], idempotency_key='mcp-start',
                                          started_at='2026-01-01T09:00:00Z'))['item']
                    active, = (await call('get_active_sessions'))['items']
                    self.assertEqual(active['id'], started['id'])
                    await call('finish_activity', session_id=active['id'], revision=active['revision'],
                               ended_at='2026-01-01T09:15:00Z')
                    self.assertEqual((await call('get_active_sessions'))['items'], [])
                    arguments = dict(activity_id=activity['id'], value=15, idempotency_key='mcp-record')
                    self.assertEqual(await call('create_record', **arguments), await call('create_record', **arguments))

        with isolated_server() as (app, server, env):
            listener = Thread(target=server.serve_forever)
            listener.start()
            try:
                asyncio.run(asyncio.wait_for(check(env), timeout=20))
                with app.app_context():
                    self.assertEqual(Record.query.count(), 2)
            finally:
                server.shutdown()
                listener.join()
