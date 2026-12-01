import os
import sys

import pytest

# Add parent directory for imports (same convention as other tests in this package)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from contracts.code_checks import ASTCache, validate_connector_code


def _errs(code: str, category: str = "api_saas"):
    return validate_connector_code(code, category, ASTCache())


def test_api_saas_requires_make_request_v2_and_get_headers_and_api_handler_call():
    code = """
from base_connector import BaseMCPConnector, ApiHandler

class X(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "x"
        self.connector_category = "api_saas"
        self._api_handler = ApiHandler(connector=self)
        self.auth_type = "none"

    def export(self, params=None):
        return self._api_handler.export_resource(connector=self, config={}, resource="r", endpoint="/", params={})
"""
    errors = _errs(code)
    codes = {e.code for e in errors}
    assert "MISSING_MAKE_REQUEST_V2" in codes
    assert "MISSING_GET_HEADERS" in codes


def test_api_saas_get_headers_must_return_dict():
    code = """
from base_connector import BaseMCPConnector, ApiHandler

class X(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "x"
        self.connector_category = "api_saas"
        self._api_handler = ApiHandler(connector=self)
        self.auth_type = "none"

    def _get_headers(self, config):
        token = config.get("api_key")
        if token:
            x = 1
        # BUG: no return dict

    def _make_request_v2(self, method, endpoint, config, params=None, data=None):
        return super()._make_request_v2(method=method, url="http://example", headers={}, params=params, json_data=data, timeout=1)

    def export(self, params=None):
        return self._api_handler.export_resource(connector=self, config={}, resource="r", endpoint="/", params={})
"""
    errors = _errs(code)
    codes = {e.code for e in errors}
    assert "GET_HEADERS_NO_RETURN" in codes


def test_api_saas_make_request_v2_must_delegate_to_super():
    code = """
from base_connector import BaseMCPConnector, ApiHandler

class X(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "x"
        self.connector_category = "api_saas"
        self._api_handler = ApiHandler(connector=self)
        self.auth_type = "none"

    def _get_headers(self, config):
        return {"X-API-Key": "x", "Content-Type": "application/json", "Accept": "application/json"}

    def _make_request_v2(self, method, endpoint, config, params=None, data=None):
        # BUG: does not call super
        return True, 200, {}, {}

    def export(self, params=None):
        return self._api_handler.export_resource(connector=self, config={}, resource="r", endpoint="/", params={})
"""
    errors = _errs(code)
    codes = {e.code for e in errors}
    assert "MAKE_REQUEST_V2_NOT_DELEGATING" in codes


def test_api_saas_auth_type_must_be_oauth_or_none():
    code = """
from base_connector import BaseMCPConnector, ApiHandler

class X(BaseMCPConnector):
    def __init__(self):
        super().__init__()
        self.connector_type = "x"
        self.connector_category = "api_saas"
        self._api_handler = ApiHandler(connector=self)
        self.auth_type = "api_key"

    def _get_headers(self, config):
        return {"Authorization": "Bearer t", "Content-Type": "application/json", "Accept": "application/json"}

    def _make_request_v2(self, method, endpoint, config, params=None, data=None):
        return super()._make_request_v2(method=method, url="http://example", headers={}, params=params, json_data=data, timeout=1)

    def export(self, params=None):
        return self._api_handler.export_resource(connector=self, config={}, resource="r", endpoint="/", params={})
"""
    errors = _errs(code)
    codes = {e.code for e in errors}
    assert "INVALID_AUTH_TYPE" in codes


