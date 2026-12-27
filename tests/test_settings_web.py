import hashlib
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from src.settings.service import UserSettingsService
from src.settings.web import SettingsPathDispatcher, settings_app
from src.api_keys.auth import _jwk_client
from src.settings.oauth_session import OAuthSessionExpired, OAuthSessionUnavailable


class SettingsWebTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.session_ttl = 2592000
        self.store.begin_login.return_value = ("state-value", "verifier", "challenge-value")
        self.store.oauth_client.authorization_url.return_value = "https://auth.snappytory.com/oauth2/authorize?state=state-value"
        self.store.resolve = AsyncMock()
        self.store.oauth_client.exchange_code = AsyncMock(return_value={"access_token": "access", "refresh_token": "refresh"})
        self.store.logout = AsyncMock(return_value=(
            "https://auth.snappytory.com/connect/logout?id_token_hint=id-token",
            True,
        ))
        self.store.create.return_value = "opaque-session-id"
        self.store_patcher = patch("src.settings.web.session_store", return_value=self.store)
        self.store_patcher.start()
        self.client = TestClient(settings_app)

    def tearDown(self):
        self.store_patcher.stop()

    def authenticate(self, session_id="opaque-session"):
        self.client.cookies.set("knowledge_session", session_id)

    def test_cookie_requests_are_same_origin_and_keys_use_configured_host(self):
        self.client.cookies.set("knowledge_session", "test")
        result = self.client.post("/api/library/note",json={},headers={"Origin":"https://other.invalid"})
        self.assertEqual(result.status_code,403)
        self.store.resolve.assert_not_awaited()
        with patch.dict(os.environ, {"MCP_PUBLIC_HOST":"tools.example.test"}):
            page = self.client.get("/settings/keys")
        self.assertEqual(page.status_code,200)
        self.assertIn("https://tools.example.test/mcp",page.text)
        self.assertNotIn("{{mcp_endpoint}}",page.text)
        self.assertIn("게이트웨이 위임 토큰", page.text)
        self.assertIn("웹 API", page.text)

    def test_public_routes_are_available_without_redirecting_root(self):
        root = self.client.get("/")
        self.assertEqual(root.status_code, 200)
        self.assertEqual(root.json()["mcp_endpoint"], "/mcp")
        self.assertEqual(self.client.get("/health").status_code, 200)
        page = self.client.get("/settings", follow_redirects=False)
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.headers["location"], "/login")
        login = self.client.get("/login", follow_redirects=False)
        self.assertIn("/oauth2/authorize", login.headers["location"])
        callback = self.client.get("/callback")
        self.assertEqual(callback.status_code, 400)

    @patch.dict(os.environ, {"SETTINGS_PUBLIC_HOST": "knowledge.lynply.com"})
    def test_knowledge_root_redirects_to_login(self):
        root = self.client.get("/", headers={"host": "knowledge.lynply.com"}, follow_redirects=False)
        self.assertEqual(root.status_code, 302)
        self.assertEqual(root.headers["location"], "/login")

    def test_jwks_client_uses_service_user_agent(self):
        client = _jwk_client()
        self.assertEqual(client.headers["User-Agent"], "llm-wiki-jwks/1.0")
        self.assertEqual(client.headers["Accept"], "application/json")
        self.assertEqual(client.timeout, 10)

    def test_callback_code_is_exchanged_for_secure_http_only_cookie(self):
        self.store.consume_login.return_value = "verifier"
        response = self.client.get("/callback?code=one-time-code&state=state-value", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        cookie = response.headers["set-cookie"]
        self.assertIn("knowledge_session=opaque-session-id", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertEqual(response.headers["location"], "/dashboard")
        self.store.consume_login.assert_called_once_with("state-value")
        self.store.oauth_client.exchange_code.assert_awaited_once_with("one-time-code", "verifier")

    def test_callback_logs_only_error_type(self):
        from src.settings.oauth_session import OAuthSessionExpired
        self.store.consume_login.side_effect = OAuthSessionExpired("sensitive-state-detail")
        with self.assertLogs("settings_auth", level="WARNING") as captured:
            response = self.client.get("/callback?code=secret-code&state=secret-state")
        self.assertEqual(response.status_code, 401)
        output = "\n".join(captured.output)
        self.assertIn("OAuthSessionExpired", output)
        self.assertNotIn("secret-code", output)
        self.assertNotIn("secret-state", output)
        self.assertNotIn("sensitive-state-detail", output)

    def test_settings_page_is_available_with_valid_server_session(self):
        self.authenticate()
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200)
        self.assertIn("LLM-Wiki 설정", response.text)
        self.assertIn("등록·수정", response.text)
        self.store.resolve.assert_awaited_once_with("opaque-session")

    def test_temporary_auth_outage_preserves_page_cookie_and_recovers(self):
        self.authenticate()
        self.store.resolve.side_effect = OAuthSessionUnavailable("sensitive-outage-detail")
        response = self.client.get("/settings", follow_redirects=False)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["retry-after"], "5")
        self.assertNotIn("set-cookie", response.headers)
        self.assertNotIn("location", response.headers)
        self.assertNotIn("sensitive-outage-detail", response.text)
        self.assertEqual(self.client.cookies.get("knowledge_session"), "opaque-session")
        self.store.resolve.side_effect = None
        self.assertEqual(self.client.get("/settings").status_code, 200)

    def test_expired_page_session_still_clears_cookie_and_redirects(self):
        self.authenticate()
        self.store.resolve.side_effect = OAuthSessionExpired("expired")
        response = self.client.get("/settings", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "/login")
        self.assertIn("Max-Age=0", response.headers["set-cookie"])

    @patch("src.settings.web.ApiKeyService")
    @patch("src.settings.web.UserSettingsService")
    def test_temporary_auth_outage_rejects_both_api_auth_paths_without_401(
        self, settings_service, api_key_service,
    ):
        self.authenticate()
        self.store.resolve.side_effect = OAuthSessionUnavailable("sensitive-outage-detail")
        for path in ("/api/settings", "/api/keys"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn("set-cookie", response.headers)
                self.assertEqual(response.headers["retry-after"], "5")
                self.assertNotIn("sensitive-outage-detail", response.text)
        settings_service.assert_not_called()
        api_key_service.assert_not_called()

    def test_expired_api_sessions_still_return_401(self):
        self.authenticate()
        self.store.resolve.side_effect = OAuthSessionExpired("expired")
        for path in ("/api/settings", "/api/keys"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)

    def test_callback_outage_returns_503_without_replacing_existing_cookie(self):
        self.authenticate()
        self.store.oauth_client.exchange_code.side_effect = OAuthSessionUnavailable("sensitive-outage-detail")
        response = self.client.get("/callback?code=code&state=state", follow_redirects=False)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("set-cookie", response.headers)
        self.assertNotIn("sensitive-outage-detail", response.text)

    def test_settings_edit_is_separate_from_read_only_page(self):
        self.authenticate()
        response = self.client.get("/settings/edit")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Credential Broker", response.text)
        self.assertNotIn('id="openai-key"', response.text)
        self.assertIn("settings-form", response.text)

    def test_dashboard_is_the_authenticated_landing_page(self):
        self.authenticate()
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("LLM-Wiki 대시보드", response.text)
        self.assertIn("빠른 기록", response.text)
        self.assertIn("내 지식 검색", response.text)
        self.assertNotIn("새 키 발급", response.text)
        self.assertIn("새 키 발급", self.client.get("/settings/keys").text)

    def test_documents_page_is_protected_and_serves_local_assets(self):
        unauthenticated = self.client.get("/documents", follow_redirects=False)
        self.assertEqual(unauthenticated.status_code, 302)
        self.assertEqual(unauthenticated.headers["location"], "/login")

        self.authenticate()
        response = self.client.get("/documents")
        self.assertEqual(response.status_code, 200)
        self.assertIn("LLM-Wiki 문서", response.text)
        self.assertIn("문서 검색", response.text)
        self.assertEqual(self.client.get("/settings/assets/documents.js").status_code, 200)

    def test_search_controls_use_the_deployed_script_and_style_versions(self):
        self.authenticate()
        page = self.client.get("/documents?semantic=1")
        self.assertIn("no-store", page.headers["cache-control"])
        self.assertIn("유사도 검색", page.text)
        for name in ("documents.js", "documents.css"):
            url = "/settings/assets/" + name
            content = self.client.get(url).content
            version = hashlib.sha256(content).hexdigest()[:12]
            versioned = f"{url}?v={version}"
            self.assertIn(f'"{versioned}"', page.text)
            self.assertNotIn(f'"{url}"', page.text)
            self.assertEqual(self.client.get(versioned).content, content)

    def test_inbox_page_is_protected_and_serves_upload_ui(self):
        unauthenticated = self.client.get("/inbox", follow_redirects=False)
        self.assertEqual(unauthenticated.status_code, 302)
        self.authenticate()
        response = self.client.get("/inbox")
        self.assertEqual(response.status_code, 200)
        self.assertIn("파일 올리기", response.text)
        self.assertIn("링크 보관", response.text)
        self.assertEqual(self.client.get("/settings/assets/inbox.js").status_code, 200)

    def test_learning_dashboard_is_protected_and_serves_local_assets(self):
        unauthenticated = self.client.get("/learning", follow_redirects=False)
        self.assertEqual(unauthenticated.status_code, 302)
        self.authenticate()
        response = self.client.get("/learning")
        self.assertEqual(response.status_code, 200)
        self.assertIn("학습 현황", response.text)
        self.assertIn("두 평가 모두 실제 이해도와 다를 수 있습니다", response.text)
        self.assertEqual(self.client.get("/settings/assets/learning.js").status_code, 200)
        self.assertEqual(self.client.get("/settings/assets/learning.css").status_code, 200)

    @patch("src.settings.web.DatabaseManager")
    @patch("src.settings.web.LearningDashboardService")
    @patch("src.settings.web._authenticated_user")
    def test_learning_metrics_are_owner_scoped(self, authenticated_user, service_class, database_manager):
        authenticated_user.return_value = "USER_7"
        service_class.return_value.get.return_value = {
            "sessions": {"active_sessions": 1}, "metric_contract": {"client_llm_assessments_are_ground_truth": False},
        }

        response = self.client.get("/api/learning/dashboard?days=90")

        self.assertEqual(response.status_code, 200)
        service_class.return_value.get.assert_called_once_with("USER_7", 90)
        database_manager.return_value.close.assert_called_once()

    @patch("src.settings.web.InboxService")
    @patch("src.settings.web._authenticated_user")
    def test_inbox_list_is_scoped_to_authenticated_owner(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_1"
        service_class.return_value.list_items.return_value = [{"id": "one", "type": "link"}]
        response = self.client.get("/api/inbox")
        self.assertEqual(response.status_code, 200)
        service_class.assert_called_once_with("USER_1")

    @patch("src.settings.web.InboxService")
    @patch("src.settings.web._authenticated_user")
    def test_inbox_accepts_link_and_file_for_authenticated_owner(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_2"
        service_class.return_value.add_link.return_value = {"id": "link", "type": "link"}
        link = self.client.post("/api/inbox/links", json={"url": "https://example.com", "title": "Example"})
        self.assertEqual(link.status_code, 201)
        service_class.assert_called_with("USER_2")

        service_class.return_value.add_file.return_value = {"id": "file", "type": "file"}
        uploaded = self.client.post(
            "/api/inbox/files",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            data={"note": "study"},
        )
        self.assertEqual(uploaded.status_code, 201)
        service_class.return_value.add_file.assert_called_once_with("notes.txt", b"hello", "text/plain", "study")

    @patch("src.settings.web.DocumentBrowserService")
    @patch("src.settings.web._authenticated_user")
    def test_document_list_is_scoped_to_authenticated_owner(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_1"
        service_class.return_value.list_documents.return_value = [
            {"path": "qa/one.md", "name": "one.md", "section": "qa"},
        ]

        response = self.client.get("/api/documents")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["documents"][0]["path"], "qa/one.md")
        service_class.assert_called_once_with("USER_1")

    @patch("src.settings.web.DocumentBrowserService")
    @patch("src.settings.web._authenticated_user")
    def test_document_body_is_scoped_to_authenticated_owner(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_2"
        service_class.return_value.read_document.return_value = {
            "path": "topics/Development/wiki.md", "name": "wiki.md", "content": "# Mine",
        }

        response = self.client.get("/api/documents/topics/Development/wiki.md")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["content"], "# Mine")
        service_class.assert_called_once_with("USER_2")
        service_class.return_value.read_document.assert_called_once_with("topics/Development/wiki.md")

    def test_search_feedback_has_a_dedicated_page(self):
        self.authenticate()
        response = self.client.get("/search-feedback")
        self.assertEqual(response.status_code, 200)
        self.assertIn("LLM-Wiki 검색 평가", response.text)
        feedback_js = self.client.get("/settings/assets/feedback.js").text
        self.assertIn("전체 만족", feedback_js)
        self.assertIn("오래됨", feedback_js)
        self.assertIn("relation_helpful", feedback_js)

    def test_search_graph_page_loads_bundled_visualization(self):
        self.authenticate()
        response = self.client.get("/search-feedback/event-1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("검색 그래프", response.text)
        asset = self.client.get("/settings/assets/cytoscape-3.34.0.min.js")
        self.assertEqual(asset.status_code, 200)
        self.assertGreater(len(asset.content), 400000)

    def test_logout_revokes_server_session(self):
        self.authenticate()
        response = self.client.post("/logout")
        self.assertEqual(response.status_code, 200)
        self.store.logout.assert_awaited_once_with("opaque-session")
        self.assertTrue(response.json()["remotely_revoked"])
        self.assertIn("/connect/logout", response.json()["logout_url"])
        self.assertIn("knowledge_session=", response.headers["set-cookie"])

    def test_logged_out_page_does_not_start_a_new_login(self):
        response = self.client.get("/logged-out")
        self.assertEqual(response.status_code, 200)
        self.assertIn("로그아웃되었습니다", response.text)
        self.store.begin_login.assert_not_called()

    def test_logout_buttons_follow_authorization_server_logout_url(self):
        shared = self.client.get("/settings/assets/shell.js")
        self.assertIn("result.logout_url", shared.text)
        for asset_name in ("dashboard.js", "documents.js", "inbox.js", "settings.js", "keys.js"):
            asset = self.client.get(f"/settings/assets/{asset_name}")
            self.assertEqual(asset.status_code, 200)
            self.assertNotIn('fetch("/logout"', asset.text)

    def test_every_page_uses_the_same_menu_and_accessible_active_section(self):
        import re
        from src.settings.web_pages import PAGES, SECTIONS
        from src.settings.web_dispatcher import is_web_path
        routes = [p.replace("{search_id}", "event-1") for p in PAGES]
        for path in routes:
            self.assertEqual(self.client.get(path,follow_redirects=False).status_code,302,path)
        self.authenticate()
        for path in routes:
            self.assertTrue(is_web_path(path))
            result = self.client.get(path)
            self.assertEqual(result.status_code,200,path)
            html = result.text
            self.assertEqual(html.count('<nav '),1,path)
            self.assertEqual(html.count('id="logout-button"'),1)
            self.assertIn('aria-controls="menu"',html)
            self.assertIn('id="main"',html)
            menu = html.split('<nav aria-label="전체 메뉴">')[1].split("</nav>")[0]
            self.assertEqual(re.findall(r'href="([^"]+)"', menu),[p for p,_,_ in SECTIONS],path)
            self.assertEqual(menu.count('aria-current="page"'),1)
            self.assertIn(f'href="/{path.split("/")[1]}" aria-current="page"',menu)
            self.assertNotIn("feedback-links.js",html)
            for url in re.findall(r'(?:href|src)="(/settings/assets/[^"]+)"',html):
                self.assertEqual(self.client.get(url).status_code,200,url)

    def test_library_routes_need_auth_and_are_not_forwarded_to_mcp(self):
        from src.settings.web_dispatcher import is_web_path
        for page in ["/api/library/home","/api/library/search","/api/library/review",
                     "/api/library/study","/api/library/baselines","/api/library/backup"]:
            self.assertTrue(is_web_path(page))
            self.assertEqual(self.client.get(page).status_code,401)

    def test_settings_api_requires_authorization(self):
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.get("/api/search-feedback/events").status_code, 401)

    @patch("src.settings.web.invalidate_storage_cache")
    @patch("src.settings.web.UserSettingsService")
    @patch("src.settings.web._authenticated_user")
    def test_settings_save_is_owner_scoped_and_invalidates_owner_cache(
        self, authenticated_user, service_class, invalidate_cache,
    ):
        authenticated_user.return_value = "USER_3"
        service = service_class.return_value
        service.get_public.return_value = {
            "s3_access_key_configured": True,
            "s3_secret_key_configured": True,
        }
        service.save.return_value = {"storage_type": "s3"}

        response = self.client.put("/api/settings", json={
            "storage_type": "s3",
            "s3_endpoint_url": "https://storage.example",
            "s3_bucket_name": "owner-bucket",
        })

        self.assertEqual(response.status_code, 200)
        service.save.assert_called_once()
        self.assertEqual(service.save.call_args.args[0], "USER_3")
        invalidate_cache.assert_called_once_with("USER_3")
        service.db_manager.close.assert_called_once()

    @patch("src.settings.web.UserSettingsService")
    @patch("src.settings.web._authenticated_user")
    def test_settings_save_requires_initial_storage_credentials(
        self, authenticated_user, service_class,
    ):
        authenticated_user.return_value = "USER_4"
        service = service_class.return_value
        service.get_public.return_value = {
            "s3_access_key_configured": False,
            "s3_secret_key_configured": False,
        }

        response = self.client.put("/api/settings", json={
            "storage_type": "r2",
            "s3_endpoint_url": "https://r2.example",
            "s3_bucket_name": "owner-bucket",
        })

        self.assertEqual(response.status_code, 422)
        service.save.assert_not_called()
        service.db_manager.close.assert_called_once()

    @patch("src.settings.web._authenticated_user", return_value="USER_4")
    def test_settings_rejects_local_provider_credentials(self, _authenticated_user):
        response = self.client.put("/api/settings", json={
            "storage_type": "s3",
            "s3_endpoint_url": "https://storage.example",
            "s3_bucket_name": "owner-bucket",
            "openai_api_key": "must-go-to-broker",
        })

        self.assertEqual(response.status_code, 422)

    @patch("src.settings.web.SearchFeedbackService")
    @patch("src.settings.web._authenticated_user")
    def test_recent_search_feedback_is_owner_scoped(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_1"
        service_class.return_value.list_recent.return_value = [{"search_id": "event-1"}]

        response = self.client.get("/api/search-feedback/events?limit=10")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["events"][0]["search_id"], "event-1")
        service_class.return_value.list_recent.assert_called_once_with("USER_1", 10)

    @patch("src.settings.web.SearchFeedbackService")
    @patch("src.settings.web._authenticated_user")
    def test_search_behavior_is_owner_scoped(self, authenticated_user, service_class):
        authenticated_user.return_value = "USER_1"
        service_class.return_value.record_behavior.return_value = {
            "search_id": "event-1", "occurred_at": "2026-07-17T00:00:00+00:00",
        }

        response = self.client.post(
            "/api/search-feedback/event-1/behavior",
            json={"action": "follow_graph", "file_path": None, "position": None},
        )

        self.assertEqual(response.status_code, 201)
        service_class.return_value.record_behavior.assert_called_once_with(
            "USER_1", "event-1", action="follow_graph", file_path=None, position=None,
        )

    def test_secret_values_can_be_encrypted_and_decrypted(self):
        previous = os.environ.get("SETTINGS_ENCRYPTION_KEY")
        os.environ["SETTINGS_ENCRYPTION_KEY"] = "test-master-key"
        try:
            service = UserSettingsService(db_manager=object())
            encrypted = service._encrypt("secret-value")
            self.assertNotIn("secret-value", encrypted)
            self.assertEqual(service._decrypt(encrypted), "secret-value")
        finally:
            if previous is None:
                os.environ.pop("SETTINGS_ENCRYPTION_KEY", None)
            else:
                os.environ["SETTINGS_ENCRYPTION_KEY"] = previous

    def test_dispatcher_separates_settings_and_mcp_hosts(self):
        async def fallback(scope, receive, send):
            from starlette.responses import PlainTextResponse
            await PlainTextResponse("mcp")(scope, receive, send)

        old_settings = os.environ.get("SETTINGS_PUBLIC_HOST")
        old_mcp = os.environ.get("MCP_PUBLIC_HOST")
        os.environ["SETTINGS_PUBLIC_HOST"] = "knowledge.lynply.com"
        os.environ["MCP_PUBLIC_HOST"] = "mcp.lynply.com"
        try:
            client = TestClient(SettingsPathDispatcher(settings_app, fallback))
            self.assertEqual(client.get("/settings", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/dashboard", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/search-feedback", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/documents", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/api/documents", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/inbox", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/api/inbox", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/learning", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/api/learning/dashboard", headers={"host": "mcp.lynply.com"}).status_code, 404)
            self.assertEqual(client.post("/mcp", headers={"host": "knowledge.lynply.com"}).status_code, 404)
            self.assertEqual(client.get("/settings", headers={"host": "knowledge.lynply.com"}).status_code, 200)
        finally:
            if old_settings is None:
                os.environ.pop("SETTINGS_PUBLIC_HOST", None)
            else:
                os.environ["SETTINGS_PUBLIC_HOST"] = old_settings
            if old_mcp is None:
                os.environ.pop("MCP_PUBLIC_HOST", None)
            else:
                os.environ["MCP_PUBLIC_HOST"] = old_mcp

    @patch("src.settings.web._authenticated_user", return_value="USER_1")
    @patch("src.settings.broker_codex_client.BrokerCodexClient.start_device_flow")
    @patch("src.settings.broker_codex_client.BrokerIdentityRepository.subject_for_owner", return_value="verified-subject")
    def test_start_openai_device_code_endpoint(self, mock_subject, mock_start, mock_auth):
        self.authenticate()
        mock_start.return_value = {
            "device_code": "dev-code-123",
            "user_code": "USER-1234",
            "verification_uri": "https://auth.openai.com/activate",
            "expires_in": 900,
            "interval": 5,
        }

        response = self.client.post("/api/settings/openai-oauth/device-code")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user_code"], "USER-1234")

    @patch("src.settings.web._authenticated_user", return_value="USER_1")
    @patch("src.settings.broker_codex_client.BrokerCodexClient.check_device_token")
    @patch("src.settings.service.UserSettingsService.switch_llm_auth_type")
    @patch("src.settings.broker_codex_client.BrokerIdentityRepository.subject_for_owner", return_value="verified-subject")
    def test_poll_openai_device_token_endpoint(self, mock_subject, mock_switch, mock_check, mock_auth):
        self.authenticate()
        # 1. Pending status
        mock_check.return_value = {"status": "PENDING"}
        pending_resp = self.client.post("/api/settings/openai-oauth/poll", json={"device_code": "dev-code-123", "user_code": "USER-1234"})
        self.assertEqual(pending_resp.status_code, 200)
        self.assertEqual(pending_resp.json()["status"], "pending")

        # 2. Complete status
        mock_check.return_value = {"status": "COMPLETED"}
        mock_switch.return_value = {"configured": True, "llm_auth_type": "openai_oauth"}

        complete_resp = self.client.post("/api/settings/openai-oauth/poll", json={"device_code": "dev-code-123", "user_code": "USER-1234"})
        self.assertEqual(complete_resp.status_code, 200)
        self.assertEqual(complete_resp.json()["status"], "complete")
        self.assertEqual(complete_resp.json()["settings"]["llm_auth_type"], "openai_oauth")

    @patch("src.settings.web._authenticated_user", return_value="USER_1")
    @patch("src.settings.broker_codex_client.BrokerCodexClient.unlink")
    @patch("src.settings.service.UserSettingsService.switch_llm_auth_type")
    @patch("src.settings.broker_codex_client.BrokerIdentityRepository.subject_for_owner", return_value="verified-subject")
    def test_unlink_openai_oauth_removes_broker_credential_and_switches_mode(
        self, mock_subject, mock_switch, mock_unlink, mock_auth,
    ):
        self.authenticate()
        mock_unlink.return_value = {"unlinked": True}
        mock_switch.return_value = {"configured": True, "llm_auth_type": "api_key"}

        response = self.client.post("/api/settings/openai-oauth/unlink")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["llm_auth_type"], "api_key")
        mock_unlink.assert_awaited_once()
        mock_switch.assert_called_once_with("USER_1", "api_key")

    @patch("src.settings.web._authenticated_user", return_value="USER_1")
    @patch("src.settings.service.UserSettingsService.switch_llm_auth_type")
    def test_switch_auth_type_endpoint(self, mock_switch, mock_auth):
        self.authenticate()
        mock_switch.return_value = {"configured": True, "llm_auth_type": "openai_oauth"}

        resp = self.client.post("/api/settings/switch-auth-type", json={"llm_auth_type": "openai_oauth"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["llm_auth_type"], "openai_oauth")


if __name__ == "__main__":
    unittest.main()
