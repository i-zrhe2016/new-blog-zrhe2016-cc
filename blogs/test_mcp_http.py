import json
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings

from blogs.models import Blog, Stylesheet

TOKEN = 'test-mcp-token'
TOOLS = {
    'get_blog_info', 'list_posts', 'list_tags', 'get_post', 'get_preview_link',
    'create_post', 'update_post', 'set_post_status',
}


@override_settings(PERSONAL_CONTENT_DIR=None, SECRET_KEY='mcp-http-test', ADMINS=())
@patch.dict(os.environ, {
    'SINGLE_BLOG': 'True', 'MAIN_SITE_HOSTS': 'testserver', 'BLOG_MCP_TOKEN': TOKEN,
})
class McpHttpTests(TransactionTestCase):
    def setUp(self):
        Stylesheet.objects.create(identifier='default', css='body {}')
        owner = get_user_model().objects.create_user(username='mcp-http-test')
        self.blog = Blog.objects.create(user=owner, title='Blog', subdomain='personal', content='')

    def rpc(self, payload, token=TOKEN):
        headers = {} if token is None else {'HTTP_AUTHORIZATION': f'Bearer {token}'}
        return self.client.post('/mcp/', data=json.dumps(payload),
                                content_type='application/json', **headers)

    def call(self, name, arguments=None, request_id=1):
        return self.rpc({'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                         'params': {'name': name, 'arguments': arguments or {}}}).json()

    def tool_result(self, response):
        return json.loads(response['result']['content'][0]['text'])

    def test_requires_a_configured_matching_token(self):
        ping = {'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}
        for token in (None, 'wrong', 'tökén'):
            with self.subTest(token=token):
                response = self.rpc(ping, token=token)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response['WWW-Authenticate'], 'Bearer realm="mcp"')

        with patch.dict(os.environ, {'BLOG_MCP_TOKEN': ''}):
            self.assertEqual(self.rpc(ping).status_code, 404)
        with override_settings(PERSONAL_BLOG_ACCESS='tailnet'):
            self.assertEqual(self.rpc(ping).status_code, 404)

    def test_rejects_browser_origins_unsupported_versions_and_large_requests(self):
        headers = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN}'}
        payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'})
        for extra, status in [({'HTTP_ORIGIN': 'https://example.test'}, 403),
                              ({'HTTP_MCP_PROTOCOL_VERSION': 'unsupported'}, 400)]:
            response = self.client.post('/mcp/', payload, content_type='application/json', **headers, **extra)
            self.assertEqual(response.status_code, status)
        with patch('blogs.mcp_http.MAX_REQUEST_BYTES', 16):
            response = self.client.post('/mcp/', payload, content_type='application/json', **headers)
        self.assertEqual(response.status_code, 413)

    def test_accepts_missing_trailing_slash(self):
        response = self.client.post(
            '/mcp', data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'ping'}),
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {TOKEN}',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], {})

    def test_rejects_get_and_non_json_posts(self):
        response = self.client.get('/mcp/', HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response['Allow'], 'POST')

        response = self.client.post('/mcp/', data='{}', content_type='text/plain',
                                    HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.status_code, 415)

    def test_initialize_and_tools_list(self):
        response = self.rpc({
            'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18',
                       'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}},
        })
        self.assertEqual(response.status_code, 200)
        result = response.json()['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertEqual(result['capabilities'], {'tools': {'listChanged': False}})
        self.assertEqual(result['serverInfo']['name'], 'Bear Blog publishing')

        tools = self.rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}).json()['result']['tools']
        self.assertEqual({tool['name'] for tool in tools}, TOOLS)
        list_posts = next(tool for tool in tools if tool['name'] == 'list_posts')
        self.assertTrue(list_posts['annotations']['readOnlyHint'])
        self.assertIn('inputSchema', list_posts)

    def test_tools_create_publish_read_and_report_errors(self):
        created = self.tool_result(self.call('create_post', {
            'title': 'HTTP 发布', 'slug': 'http-publish', 'content': '正文', 'tags': ['优选'],
        }))
        self.assertFalse(created['published'])
        self.assertEqual(self.client.get('/http-publish/').status_code, 404)

        read = self.tool_result(self.call('get_post', {'slug': 'http-publish'}))
        self.assertEqual(read['content'], '正文')

        published = self.tool_result(self.call('set_post_status', {
            'uid': created['uid'],
            'expected_modified': created['last_modified'],
            'status': 'published',
        }))
        self.assertTrue(published['published'])
        self.assertContains(self.client.get('/http-publish/'), '正文')
        self.assertContains(self.client.get('/blog/'), '/http-publish/')

        missing = self.call('get_post', {'slug': 'missing'})
        self.assertTrue(missing['result']['isError'])
        self.assertIn('not found', missing['result']['content'][0]['text'])

    def test_notifications_and_protocol_errors(self):
        response = self.rpc({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.content, b'')

        response = self.client.post('/mcp/', data='{', content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.json()['error']['code'], -32700)

        response = self.rpc({'jsonrpc': '2.0', 'id': 7, 'method': 'no/such/method'})
        self.assertEqual(response.json()['error']['code'], -32601)

        response = self.rpc([{'jsonrpc': '2.0', 'id': 8, 'method': 'ping'}])
        self.assertEqual(response.json()['error']['code'], -32600)

        response = self.rpc({'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
                             'params': {'name': 42}})
        self.assertEqual(response.json()['error']['code'], -32602)
