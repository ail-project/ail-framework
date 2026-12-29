import base64

import pytest

import helpers  # noqa: F401  (sets up fake redis, config, stubs)

from lib.mcp import registry
from lib.mcp.registry import Ctx, ToolError

CTX = Ctx(user_id='admin@test', org='org1', role='admin', scopes={'ail:read', 'ail:write', 'ail:delete', 'ail:admin'})


def call(name, **args):
    tool = registry.TOOLS[name]
    registry.validate_args(tool.schema, args)
    return tool.handler(CTX, args)


def test_submit_text_calls_import_queue():
    from lib.mcp.tools import submit
    submit.Tag.is_valid_tags_taxonomies_galaxy.return_value = True
    result = call('ail_submit_text', content='hello', source='manual')
    assert 'uuid' in result
    args = submit.Import_helper.create_import_queue.call_args.args
    assert 'infoleak:submission="manual"' in args[0] and args[2] == 'hello'
    with pytest.raises(ToolError):
        call('ail_submit_text', content='x', source='crawled')
    with pytest.raises(ToolError):
        call('ail_submit_text', content='x', source='bad source!')


def test_submit_file_validation():
    with pytest.raises(ToolError):
        call('ail_submit_file', filename='x.exe', content_base64=base64.b64encode(b'abc').decode())
    with pytest.raises(ToolError):
        call('ail_submit_file', filename='x.txt', content_base64='***')


def test_image_similarity_upload_validation():
    with pytest.raises(ToolError):
        call('ail_image_similarity_search', image_base64='***')
    with pytest.raises(ToolError):
        call('ail_image_similarity_search', image_base64='')


def test_forum_account_active_time_mapping():
    from lib.mcp.tools import forums_admin
    call('ail_forums_save_account', forum='f', account='a', enabled=True, active_time={'mon': [['08:00', '18:00']], 'xxx': [['1', '2']]})
    data = forums_admin.forums_viewer.save_forum_crawl_account.call_args.args[2]
    assert data['enabled'] == 'on' and data['active_time_mode'] == 'limited' and data['active_time_days'] == ['mon']
    assert data['active_time_start_mon'] == ['08:00'] and data['active_time_end_mon'] == ['18:00']


def test_forum_queue_action_requires_key():
    with pytest.raises(ToolError):
        call('ail_forums_queue_action', forum='f', action='remove_item')


def test_vanity_validation():
    with pytest.raises(ToolError):
        call('ail_domains_vanity_explore', vanity='abc')


def test_lookyloo_archive_validation():
    with pytest.raises(ToolError):
        call('ail_crawler_import_lookyloo_archive', archive_base64=base64.b64encode(b'not a zip').decode())


def test_every_admin_tool_requires_admin_role():
    reader = Ctx(user_id='r', org='o', role='user', scopes={'ail:read', 'ail:write', 'ail:delete'})
    for tool in registry.TOOLS.values():
        if tool.role == 'admin':
            assert not tool.is_allowed(reader), tool.name
