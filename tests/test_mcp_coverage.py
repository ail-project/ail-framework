#!/usr/bin/env python3
# -*-coding:UTF-8 -*

"""
Every Flask endpoint must be mapped to an MCP tool, or be explicitly exempt, in bin/lib/mcp/coverage.py.
Run in a configured AIL environment (like the other tests): python -m pytest tests/test_mcp_coverage.py
"""

import os
import sys
import unittest

sys.path.append(os.environ['AIL_BIN'])
sys.path.append(os.environ['AIL_FLASK'])
##################################
# Import Project packages
##################################
from lib.mcp import coverage
from lib.mcp import registry
from lib.mcp import server

import Flask_server

IGNORED_BLUEPRINTS = ('mcp_b.', 'mcp_wellknown.')


class TestMcpCoverage(unittest.TestCase):

    def get_endpoints(self):
        return {rule.endpoint for rule in Flask_server.app.url_map.iter_rules() if rule.endpoint != 'static' and not rule.endpoint.startswith(IGNORED_BLUEPRINTS)}

    def test_all_endpoints_are_mapped(self):
        unmapped = sorted(endpoint for endpoint in self.get_endpoints() if coverage.get_status(endpoint) == 'unmapped')
        self.assertEqual(unmapped, [], 'Add these endpoints to bin/lib/mcp/coverage.py (tool, exempt: or todo:)')

    def test_manifest_has_no_stale_endpoint(self):
        stale = sorted(set(coverage.COVERAGE) - self.get_endpoints())
        self.assertEqual(stale, [])

    def test_mapped_tools_exist(self):
        self.assertTrue(server.TOOL_MODULES)
        missing = sorted(endpoint for endpoint, value in coverage.COVERAGE.items() if coverage.get_status(endpoint) == 'tool' and value not in registry.TOOLS)
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
