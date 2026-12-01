"""
Unit tests for EndpointClassifier

Tests the classification of API endpoints into data write, operational, and read-only categories.
"""

import os
import sys
import pytest

# Add parent directory for imports (matches existing test style)
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from utils.endpoint_classifier import EndpointClassifier, ApiEndpoint


class TestEndpointClassifier:
    """Test suite for EndpointClassifier"""
    
    @pytest.fixture
    def classifier(self):
        return EndpointClassifier()
    
    # ==========================================================================
    # PRIORITY 1: Bulk File Import (Exception to File Ops Rule)
    # ==========================================================================
    
    def test_bulk_import_csv_is_data_write(self, classifier):
        """POST /api/import/csv should be classified as data write"""
        endpoint = ApiEndpoint(
            path="/api/import/csv",
            method="POST",
            description="Import records from CSV file"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_bulk_upload_is_data_write(self, classifier):
        """POST /api/bulk/upload should be classified as data write"""
        endpoint = ApiEndpoint(
            path="/api/bulk/upload",
            method="POST",
            description="Bulk upload user records"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_users_import_is_data_write(self, classifier):
        """POST /api/users/import should be classified as data write"""
        endpoint = ApiEndpoint(
            path="/api/users/import",
            method="POST",
            description="Import users from file"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_batch_import_json_is_data_write(self, classifier):
        """POST /api/batch/import should be classified as data write"""
        endpoint = ApiEndpoint(
            path="/api/batch/import",
            method="POST",
            description="Import JSON data in batch"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    # ==========================================================================
    # PRIORITY 2: Operational Endpoints (NOT Data Writes)
    # ==========================================================================
    
    def test_file_upload_is_operational(self, classifier):
        """POST /api/files/upload should be operational (not data write)"""
        endpoint = ApiEndpoint(
            path="/api/files/upload",
            method="POST",
            description="Upload a file to storage"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_file_download_is_operational(self, classifier):
        """GET /api/files/download should be operational"""
        endpoint = ApiEndpoint(
            path="/api/files/download",
            method="GET",
            description="Download a file"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_attachment_upload_is_operational(self, classifier):
        """POST /api/attachments should be operational"""
        endpoint = ApiEndpoint(
            path="/api/attachments",
            method="POST",
            description="Upload an attachment"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_auth_login_is_operational(self, classifier):
        """POST /api/auth/login should be operational"""
        endpoint = ApiEndpoint(
            path="/api/auth/login",
            method="POST",
            description="Authenticate user"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_webhook_subscription_is_operational(self, classifier):
        """POST /api/webhooks should be operational"""
        endpoint = ApiEndpoint(
            path="/api/webhooks",
            method="POST",
            description="Subscribe to webhook events"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_token_refresh_is_operational(self, classifier):
        """POST /api/token/refresh should be operational"""
        endpoint = ApiEndpoint(
            path="/api/token/refresh",
            method="POST",
            description="Refresh access token"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_account_settings_is_operational(self, classifier):
        """PUT /api/account/settings should be operational"""
        endpoint = ApiEndpoint(
            path="/api/account/settings",
            method="PUT",
            description="Update account settings"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_billing_invoice_is_operational(self, classifier):
        """POST /api/billing/invoice should be operational"""
        endpoint = ApiEndpoint(
            path="/api/billing/invoice",
            method="POST",
            description="Create billing invoice"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_metadata_endpoint_is_operational(self, classifier):
        """GET /api/metadata should be operational"""
        endpoint = ApiEndpoint(
            path="/api/metadata",
            method="GET",
            description="Get API metadata"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    # ==========================================================================
    # PRIORITY 3: Standard Data Write Patterns
    # ==========================================================================
    
    def test_create_user_is_data_write(self, classifier):
        """POST /api/users should be data write"""
        endpoint = ApiEndpoint(
            path="/api/users",
            method="POST",
            description="Create a new user"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_update_contact_is_data_write(self, classifier):
        """PUT /api/contacts/{id} should be data write"""
        endpoint = ApiEndpoint(
            path="/api/contacts/123",
            method="PUT",
            description="Update contact information"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_delete_ticket_is_data_write(self, classifier):
        """DELETE /api/tickets/{id} should be data write"""
        endpoint = ApiEndpoint(
            path="/api/tickets/456",
            method="DELETE",
            description="Delete a ticket"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_batch_create_leads_is_data_write(self, classifier):
        """POST /api/leads/batch should be data write"""
        endpoint = ApiEndpoint(
            path="/api/leads/batch",
            method="POST",
            description="Create multiple leads in batch"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_upsert_records_is_data_write(self, classifier):
        """POST /api/records/upsert should be data write"""
        endpoint = ApiEndpoint(
            path="/api/records/upsert",
            method="POST",
            description="Upsert records (insert or update)"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    # ==========================================================================
    # Read-Only Endpoints
    # ==========================================================================
    
    def test_get_users_is_read_only(self, classifier):
        """GET /api/users should be read-only"""
        endpoint = ApiEndpoint(
            path="/api/users",
            method="GET",
            description="List all users"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_search_contacts_is_read_only(self, classifier):
        """GET /api/contacts/search should be read-only"""
        endpoint = ApiEndpoint(
            path="/api/contacts/search",
            method="GET",
            description="Search contacts"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    def test_export_data_is_read_only(self, classifier):
        """GET /api/export should be read-only"""
        endpoint = ApiEndpoint(
            path="/api/export",
            method="GET",
            description="Export data to CSV"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False
    
    # ==========================================================================
    # Edge Cases
    # ==========================================================================
    
    def test_bulk_import_overrides_file_ops(self, classifier):
        """Bulk import should override generic file upload classification"""
        # Generic file upload (operational)
        upload = ApiEndpoint(
            path="/api/files/upload",
            method="POST",
            description="Upload files"
        )
        assert classifier.is_data_write_endpoint(upload) is False
        
        # Bulk import (data write, despite 'upload' keyword)
        bulk_import = ApiEndpoint(
            path="/api/bulk/import",
            method="POST",
            description="Bulk import via file upload"
        )
        assert classifier.is_data_write_endpoint(bulk_import) is True
    
    def test_post_without_data_indicators_is_not_write(self, classifier):
        """POST without data indicators should not be classified as write"""
        endpoint = ApiEndpoint(
            path="/api/validate",
            method="POST",
            description="Validate configuration"
        )
        assert classifier.is_data_write_endpoint(endpoint) is False

    def test_get_data_write_endpoints(self, classifier):
        """Test get_data_write_endpoints filters correctly"""
        endpoints = [
            ApiEndpoint("/api/users", "POST", "Create user"),  # data write
            ApiEndpoint("/api/users", "GET", "List users"),  # read-only
            ApiEndpoint("/api/auth/login", "POST", "Login"),  # operational
            ApiEndpoint("/api/contacts", "PUT", "Update contact"),  # data write
        ]
        
        writes = classifier.get_data_write_endpoints(endpoints)
        
        assert len(writes) == 2
        assert writes[0].path == "/api/users"
        assert writes[0].method == "POST"
        assert writes[1].path == "/api/contacts"
        assert writes[1].method == "PUT"
    
    # ==========================================================================
    # Real-World Examples
    # ==========================================================================
    
    def test_freshdesk_create_ticket_is_data_write(self, classifier):
        """Freshdesk: POST /api/v2/tickets"""
        endpoint = ApiEndpoint(
            path="/api/v2/tickets",
            method="POST",
            description="Create a new support ticket"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_salesforce_bulk_insert_is_data_write(self, classifier):
        """Salesforce: POST /services/data/v58.0/jobs/ingest"""
        endpoint = ApiEndpoint(
            path="/services/data/v58.0/jobs/ingest",
            method="POST",
            description="Create a bulk ingest job"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_stripe_create_charge_is_data_write(self, classifier):
        """Stripe: POST /v1/charges (but this is a payment API, not data sync)"""
        # Note: Stripe should be in the DENY list despite having write endpoints
        endpoint = ApiEndpoint(
            path="/v1/charges",
            method="POST",
            description="Create a charge"
        )
        # This WILL be classified as data write by the detector
        # But the policy override should deny Stripe as a destination
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_github_create_issue_is_data_write(self, classifier):
        """GitHub: POST /repos/{owner}/{repo}/issues"""
        endpoint = ApiEndpoint(
            path="/repos/owner/repo/issues",
            method="POST",
            description="Create an issue"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True
    
    def test_airtable_create_records_is_data_write(self, classifier):
        """Airtable: POST /v0/{baseId}/{tableId}"""
        endpoint = ApiEndpoint(
            path="/v0/base123/table456",
            method="POST",
            description="Create records in a table"
        )
        assert classifier.is_data_write_endpoint(endpoint) is True

