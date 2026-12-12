import helpers  # noqa: F401  (sets up fake redis, config, stubs)

from lib.mcp import registry


def test_tools_registered():
    tools = registry.TOOLS
    assert len(tools) > 150, len(tools)
    for name, t in tools.items():
        assert name.startswith('ail_') and len(name) <= 128 and name.replace('_', '').isalnum(), name
        assert t.description and len(t.description) < 400, name
        schema = t.schema
        assert schema['type'] == 'object'
        for req in schema.get('required', []):
            assert req in schema['properties'], (name, req)
        for prop, definition in schema['properties'].items():
            assert 'type' in definition, (name, prop)
            if definition['type'] == 'array':
                assert 'items' in definition, (name, prop)
        assert t.scopes[0] in ('ail:read', 'ail:write', 'ail:delete', 'ail:admin')
        if t.scopes[0] == 'ail:admin':
            assert t.role == 'admin', name
        if t.scopes[0] in ('ail:write', 'ail:delete'):
            assert registry.ROLE_RANK[t.role] >= 2 or name in ('ail_revoke_my_mcp_grant',), (name, t.role)
        ann = t.annotations
        assert ann['readOnlyHint'] == (t.scopes[0] == 'ail:read')
    by_scope = {}
    for t in tools.values():
        by_scope.setdefault(t.scopes[0], []).append(t.name)
    print({k: len(v) for k, v in by_scope.items()}, len(tools))


def test_manifest_references_existing_tools():
    from lib.mcp import coverage
    missing = [(e, v) for e, v in coverage.COVERAGE.items() if coverage.get_status(e) == 'tool' and v not in registry.TOOLS]
    assert not missing, missing
    used = {v for v in coverage.COVERAGE.values() if v.startswith('ail_')}
    unused = sorted(set(registry.TOOLS) - used)
    print('tools not referenced by the manifest:', unused)
