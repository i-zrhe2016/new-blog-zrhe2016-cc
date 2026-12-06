"""Token-authenticated Streamable HTTP transport for the publishing MCP server.

The endpoint is stateless: every POST carries a complete JSON-RPC message and
gets a JSON response. It is safe to run behind multiple WSGI workers, and it
does not accept GET/DELETE sessions because it never issues an MCP session id.
"""
import hmac
import json
import logging
import os
import threading

from asgiref.sync import async_to_sync
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)
MAX_REQUEST_BYTES = 16 * 1024 * 1024

_server = None
_server_lock = threading.Lock()


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _get_server():
    global _server
    if _server is None:
        with _server_lock:
            if _server is None:
                from blogs.mcp_server import create_server
                _server = create_server()
    return _server


def _error(request_id, code, message, status=200):
    response = JsonResponse(
        {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}},
        status=status,
    )
    response['Cache-Control'] = 'no-store'
    return response


def _authorized(request, expected):
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    return scheme.lower() == 'bearer' and hmac.compare_digest(token.strip().encode(), expected.encode())


def _dump_block(block):
    return block.model_dump(by_alias=True, exclude_none=True) if hasattr(block, 'model_dump') else block


async def _call_tool(server, params):
    from mcp.server.fastmcp.exceptions import ToolError
    from pydantic import ValidationError

    name = params.get('name')
    arguments = params.get('arguments', {})
    if not isinstance(name, str) or not name:
        raise RpcError(-32602, 'Invalid params: tool name is required.')
    if not isinstance(arguments, dict):
        raise RpcError(-32602, 'Invalid params: arguments must be an object.')
    try:
        result = await server.call_tool(name, arguments)
    except ToolError as exc:
        cause = exc.__cause__
        if isinstance(cause, ValidationError):
            text = 'Invalid tool arguments; check the tool input schema.'
        elif type(cause) is ValueError:
            text = str(cause)
        elif cause is None:
            text = 'Unknown tool.'
        else:
            logger.error('MCP tool failed: %s', type(cause).__name__)
            text = 'Tool execution failed.'
        return {'content': [{'type': 'text', 'text': text}], 'isError': True}
    except Exception as exc:
        logger.error('MCP tool failed: %s', type(exc).__name__)
        return {'content': [{'type': 'text', 'text': 'Tool execution failed.'}], 'isError': True}

    structured = None
    if isinstance(result, tuple) and len(result) == 2:
        result, structured = result
    if isinstance(result, dict):
        blocks = [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False, indent=2)}]
    else:
        blocks = [_dump_block(block) for block in result]
    payload = {'content': blocks, 'isError': False}
    if structured is not None:
        payload['structuredContent'] = structured
    return payload


async def _dispatch(server, message):
    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
    from mcp.types import LATEST_PROTOCOL_VERSION

    method = message['method']
    params = message.get('params', {})

    if method == 'initialize':
        requested = params.get('protocolVersion')
        protocol = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            'protocolVersion': protocol,
            'capabilities': {'tools': {'listChanged': False}},
            'serverInfo': {'name': 'Bear Blog publishing', 'version': '1.0.0'},
            'instructions': 'Read, create, update and publish posts on the personal blog.',
        }
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': [tool.model_dump(by_alias=True, exclude_none=True)
                          for tool in await server.list_tools()]}
    if method == 'tools/call':
        return await _call_tool(server, params)
    raise RpcError(-32601, f'Method not found: {method}')


@csrf_exempt
def mcp_endpoint(request):
    expected = os.environ.get('BLOG_MCP_TOKEN', '').strip()
    if not expected or settings.PERSONAL_BLOG_ACCESS == 'tailnet':
        return _error(None, -32603, 'MCP endpoint is not enabled.', status=404)
    # This API is for direct MCP clients, not browser cross-origin requests.
    if 'Origin' in request.headers:
        return _error(None, -32600, 'Browser origins are not supported.', status=403)
    if not _authorized(request, expected):
        response = _error(None, -32001, 'Unauthorized.', status=401)
        response['WWW-Authenticate'] = 'Bearer realm="mcp"'
        return response
    if request.method != 'POST':
        response = _error(None, -32600, 'Only POST is supported.', status=405)
        response['Allow'] = 'POST'
        return response

    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

    version = request.headers.get('MCP-Protocol-Version')
    if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _error(None, -32600, 'Unsupported MCP protocol version.', status=400)
    if request.content_type != 'application/json':
        return _error(None, -32600, 'Content-Type must be application/json.', status=415)

    body = request.read(MAX_REQUEST_BYTES + 1)
    if len(body) > MAX_REQUEST_BYTES:
        return _error(None, -32600, 'Request body is too large.', status=413)
    try:
        message = json.loads(body.decode('utf-8'))
    except (ValueError, RecursionError):
        return _error(None, -32700, 'Parse error.')

    if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
            or not isinstance(message.get('method'), str)):
        return _error(None, -32600, 'Invalid Request.')
    request_id = message.get('id')
    if 'id' in message and type(request_id) not in (int, str):
        return _error(None, -32600, 'Invalid request id.')
    if not isinstance(message.get('params', {}), dict):
        return _error(request_id, -32602, 'Invalid params: expected an object.')

    from blogs import mcp_publishing as publishing
    try:
        blog = publishing.personal_blog()
        if not blog.user.is_active:
            raise ValueError('Inactive owner')
    except ValueError:
        return _error(None, -32603, 'MCP endpoint is not enabled.', status=404)

    # Notifications have no response body and cannot call publishing tools.
    if 'id' not in message:
        return HttpResponse(status=202, headers={'Cache-Control': 'no-store'})

    try:
        result = async_to_sync(_dispatch)(_get_server(), message)
    except RpcError as exc:
        return _error(message.get('id'), exc.code, str(exc))
    except Exception:
        logger.exception('MCP request failed')
        return _error(message.get('id'), -32603, 'Internal error.')

    response = JsonResponse(
        {'jsonrpc': '2.0', 'id': message.get('id'), 'result': result},
        json_dumps_params={'ensure_ascii': False},
    )
    response['Cache-Control'] = 'no-store'
    return response
