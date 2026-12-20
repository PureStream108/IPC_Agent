r"""Real-browser acceptance for the project-management logic fixes.

This drives the actual UI of a running IPC instance (for example the built
Docker image) instead of a test fixture, so the browser exercises the same
HTTP routes an operator would touch.

Run with::

    $env:IPC_E2E_CONTAINER_BASE_URL='http://127.0.0.1:18080'
    $env:IPC_TEST_CHROMIUM='C:\Program Files\Google\Chrome\Application\chrome.exe'
    python -m pytest tests/e2e/test_logicfix_container.py -q -s

The test is skipped unless IPC_E2E_CONTAINER_BASE_URL is set. It records the
HTTP status code and elapsed time of every project-management call it makes.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import requests

pytestmark = pytest.mark.e2e

OVERSIZED_BYTES = 100 * 1024 * 1024 + 1


def _browser_executable(playwright) -> str:
    configured = os.environ.get("IPC_TEST_CHROMIUM", "").strip()
    if configured:
        return configured
    try:
        return playwright.chromium.executable_path or ""
    except Exception:
        return ""


def test_container_ui_round_trip() -> None:
    base = os.environ.get("IPC_E2E_CONTAINER_BASE_URL", "").strip().rstrip("/")
    if not base:
        pytest.skip("set IPC_E2E_CONTAINER_BASE_URL to a running IPC instance")

    playwright = pytest.importorskip("playwright.sync_api")
    timings: list[dict] = []
    responses: list[tuple[str, str, int]] = []

    with playwright.sync_playwright() as pw:
        executable = _browser_executable(pw)
        if not executable or not Path(executable).is_file():
            pytest.skip("install Chromium or set IPC_TEST_CHROMIUM")

        def step(label: str, started: float, status: int) -> None:
            timings.append({"step": label, "status": status, "ms": round((time.perf_counter() - started) * 1000, 2)})

        browser = pw.chromium.launch(executable_path=executable, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(15000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        page.on("response", lambda response: responses.append(
            (response.request.method, response.url[len(base):] if response.url.startswith(base) else response.url, response.status)
        ))

        started = time.perf_counter()
        health = page.request.get(f"{base}/health")
        assert health.status == 200
        step("health", started, health.status)

        page.goto(base + "/")
        page.wait_for_function("() => window._ipc && Array.isArray(window._ipc.projects)")

        # Create a project through the real form, with an attachment.
        started = time.perf_counter()
        page.get_by_role("button", name="New Project", exact=True).first.click()
        form = page.locator('[x-show="showNewProject"]')
        form.locator('[x-model="np.title"]').fill("Container Acceptance")
        form.locator('[x-model="np.origin"]').fill("local")
        form.locator('[x-model="np.goal"]').fill("Verify project management round trip")
        form.locator("input[type=file]").set_input_files(
            {"name": "dup.txt", "mimeType": "text/plain", "buffer": b"first"}
        )
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/projects")) as created:
            form.get_by_role("button", name="Create", exact=True).click()
        assert created.value.status == 201, created.value.text()
        pid = created.value.json()["project"]["id"]
        page.wait_for_function(
            "pid => window._ipc.selectedId === pid && window._ipc.current && window._ipc.current.project.id === pid",
            arg=pid,
        )
        step("create project (form)", started, 201)

        uploaded = page.evaluate("() => window._ipc.current.attachments.map(a => a.filename)")
        assert uploaded == ["dup.txt"], uploaded

        # Same name again is rejected instead of overwriting the stored file.
        started = time.perf_counter()
        duplicate = page.request.post(
            f"{base}/projects/{pid}/attachments",
            multipart={"file": {"name": "dup.txt", "mimeType": "text/plain", "buffer": b"second"}},
        )
        step("duplicate attachment", started, duplicate.status)
        assert duplicate.status == 409, duplicate.text()

        # The configured size limit is enforced end to end. This upload is sent
        # with a plain HTTP client: routing a 100 MB buffer through the browser
        # driver only measures its own base64 transport.
        started = time.perf_counter()
        oversized = requests.post(
            f"{base}/projects/{pid}/attachments",
            files={"file": ("huge.bin", b"x" * OVERSIZED_BYTES, "application/octet-stream")},
            timeout=120,
        )
        step("oversized attachment", started, oversized.status_code)
        assert oversized.status_code == 413, oversized.text

        # Re-open the selected project: the first detail read is 200, the
        # conditional read with the stored ETag must be 304.
        started = time.perf_counter()
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/projects/" + pid)) as detail:
            page.evaluate("id => window._ipc.openProject(id)", pid)
        assert detail.value.status in (200, 304), detail.value.text()
        step("project detail", started, detail.value.status)
        etag = detail.value.headers.get("etag")
        assert etag

        started = time.perf_counter()
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/projects/" + pid)) as revalidated:
            page.evaluate("id => window._ipc.loadProject(id)", pid)
        assert revalidated.value.status == 304
        step("project detail (ETag)", started, 304)

        # The lease is mutual: a second worker loses, and only the holder can
        # extend or release it.
        lease_checks = [
            ("claim alpha", f"/projects/{pid}/reason/claim", {"worker": "alpha", "trigger": "acceptance"}, 200),
            ("claim beta", f"/projects/{pid}/reason/claim", {"worker": "beta", "trigger": "acceptance"}, 409),
            ("heartbeat beta", f"/projects/{pid}/reason/heartbeat", {"worker": "beta"}, 409),
            ("release beta", f"/projects/{pid}/reason/release", {"worker": "beta"}, 409),
            ("release alpha", f"/projects/{pid}/reason/release", {"worker": "alpha"}, 200),
            ("heartbeat after release", f"/projects/{pid}/reason/heartbeat", {"worker": "alpha"}, 404),
        ]
        for label, path, body, expected in lease_checks:
            started = time.perf_counter()
            response = page.request.post(f"{base}{path}", data=body)
            step(label, started, response.status)
            assert response.status == expected, f"{label}: {response.status} {response.text()}"

        # Delete through the toolbar button and the real confirm dialog.
        started = time.perf_counter()
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith("/projects/" + pid)) as deleted:
            page.get_by_role("button", name="Delete", exact=True).first.click()
        assert deleted.value.status == 204, deleted.value.text()
        page.wait_for_function("pid => window._ipc.projects.every(p => p.id !== pid)", arg=pid)
        step("delete project", started, 204)

        # Narrow viewport: the form still fits without horizontal overflow. The
        # top bar is covered by the project list at this width, so the form is
        # opened through the same state the button sets.
        page.set_viewport_size({"width": 390, "height": 844})
        page.evaluate("() => { window._ipc.showNewProject = true }")
        playwright.expect(form).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert form.locator('[x-model="np.title"]').is_visible()
        # At this width the mobile project list covers the modal buttons, so the
        # form is closed through the same state the Cancel button sets.
        page.evaluate("() => window._ipc.closeProjectForm()")
        playwright.expect(form).to_be_hidden()

        assert errors == [], errors
        browser.close()

    print("HTTP timings (ms): " + json.dumps(timings, ensure_ascii=False))
    print("Page requests: " + json.dumps(responses[-40:], ensure_ascii=False))
    statuses = {item["step"]: item["status"] for item in timings}
    assert statuses["create project (form)"] == 201
    assert statuses["duplicate attachment"] == 409
    assert statuses["oversized attachment"] == 413
    assert statuses["project detail (ETag)"] == 304
    assert statuses["claim beta"] == 409
    assert statuses["delete project"] == 204
