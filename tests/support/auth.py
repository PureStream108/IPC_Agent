from __future__ import annotations

from fastapi.testclient import TestClient

TEST_ADMIN_PASSWORD = "test administrator password"


def setup_test_auth(client: TestClient) -> None:
    """Create the single administrator account the app requires on first boot."""
    response = client.post("/auth/setup", json={"password": TEST_ADMIN_PASSWORD})
    assert response.status_code == 201, response.text
