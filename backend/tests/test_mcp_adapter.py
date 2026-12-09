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
                    'http://user:pass@localhost', 'http://localhost/path', 'http://localhost?q=x'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ApiClient(url, 'x' * 32)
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

    def test_stdio_protocol_initialize_and_list(self):
        import os
        import sys
        from pathlib import Path
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def check():
            parameters = StdioServerParameters(command=sys.executable,
                args=[str(Path(__file__).resolve().parents[1] / 'mcp_adapter.py')],
                env={'PYTHONPATH': os.environ.get('PYTHONPATH', ''),
                     'CHRONOLOFT_EXTERNAL_API_TOKEN': 'test-only-' + 'x' * 32})
            async with stdio_client(parameters) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    self.assertEqual(len(result.tools), 5)
        asyncio.run(asyncio.wait_for(check(), timeout=20))
