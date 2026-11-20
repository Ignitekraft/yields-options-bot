import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.main import app


class PlustiveProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    def configured_settings(self):
        return SimpleNamespace(
            wallet_proxy_shared_secret="shared-test-secret",
            plustive_api_key="provider-test-key",
        )

    async def test_rejects_missing_shared_secret(self):
        with patch("app.main.settings", self.configured_settings()):
            response = await self.client.post(
                "/internal/plustive",
                json={"method": "GET", "path": "/networks"},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "UNAUTHORIZED"})

    async def test_rejects_arbitrary_provider_url(self):
        async def unexpected_fetch(**_kwargs):
            self.fail("unsupported URL must not reach an upstream client")

        with (
            patch("app.main.settings", self.configured_settings()),
            patch("app.main.httpx.AsyncClient", side_effect=unexpected_fetch),
        ):
            response = await self.client.post(
                "/internal/plustive",
                headers={"Authorization": "Bearer shared-test-secret"},
                json={"method": "GET", "path": "https://example.com/"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"detail": "UNSUPPORTED_PROVIDER_REQUEST"})

    async def test_forwards_only_allowlisted_request_with_provider_key(self):
        captured_requests = []

        def handle_request(request):
            captured_requests.append(request)
            return httpx.Response(403, json={"errors": [{"reason": "ip.not_configured"}]})

        original_client = httpx.AsyncClient

        def upstream_client(**kwargs):
            return original_client(
                transport=httpx.MockTransport(handle_request),
                **kwargs,
            )

        with (
            patch("app.main.settings", self.configured_settings()),
            patch("app.main.httpx.AsyncClient", side_effect=upstream_client),
        ):
            response = await self.client.post(
                "/internal/plustive",
                headers={"Authorization": "Bearer shared-test-secret"},
                json={
                    "method": "POST",
                    "path": "/airtime",
                    "body": {"networkId": "network-1", "amount": 100},
                },
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json(),
            {"errors": [{"reason": "ip.not_configured"}]},
        )
        self.assertEqual(len(captured_requests), 1)
        forwarded = captured_requests[0]
        self.assertEqual(
            str(forwarded.url),
            "https://api.plustiveimpact.com/api/v1/airtime",
        )
        self.assertEqual(
            forwarded.headers["Authorization"],
            "Bearer provider-test-key",
        )
        self.assertEqual(
            json.loads(forwarded.content),
            {"networkId": "network-1", "amount": 100},
        )


if __name__ == "__main__":
    unittest.main()
