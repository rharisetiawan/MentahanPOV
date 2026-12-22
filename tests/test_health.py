"""core/health.py: the dashboard's cache, running checks in parallel, the
Gemini check — and dashboard.py actually using the cache."""

from __future__ import annotations

import base64
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from core import health

OK = health.CheckResult("X", "ok", "fine")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RunAllCachedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.run_all = mock.Mock(return_value=[OK])
        for name, value in (
            ("_clock", self.clock),
            ("run_all", self.run_all),
            ("_cached_results", None),
            ("_cached_at", None),
        ):
            p = mock.patch.object(health, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_reuses_a_result_younger_than_the_ttl(self) -> None:
        results, age = health.run_all_cached(600)
        self.assertEqual((results, age), ([OK], 0))
        self.clock.now += 599
        results, age = health.run_all_cached(600)
        self.assertEqual((results, age), ([OK], 599))
        self.assertEqual(self.run_all.call_count, 1)

    def test_runs_again_once_the_ttl_has_passed(self) -> None:
        health.run_all_cached(600)
        self.clock.now += 600
        _, age = health.run_all_cached(600)
        self.assertEqual(age, 0)
        self.assertEqual(self.run_all.call_count, 2)

    def test_force_bypasses_a_fresh_cache(self) -> None:
        health.run_all_cached(600)
        health.run_all_cached(600, force=True)
        self.assertEqual(self.run_all.call_count, 2)

    def test_zero_ttl_means_no_caching(self) -> None:
        health.run_all_cached(0)
        health.run_all_cached(0)
        self.assertEqual(self.run_all.call_count, 2)


class RunAllTests(unittest.TestCase):
    def test_checks_run_concurrently_and_keep_their_order(self) -> None:
        # Each check blocks until all three are running at once — run one
        # after another, the barrier times out and they'd report "crashed".
        barrier = threading.Barrier(3, timeout=5)

        def make(name: str):
            def check() -> health.CheckResult:
                barrier.wait()
                return health.CheckResult(name, "ok", "")

            return check

        checks = [make("a"), make("b"), make("c")]
        with mock.patch.object(health, "ALL_CHECKS", checks):
            results = health.run_all()
        self.assertEqual([(r.name, r.status) for r in results], [("a", "ok"), ("b", "ok"), ("c", "ok")])

    def test_a_crashing_check_becomes_an_error_row_without_its_message(self) -> None:
        def check_boom() -> health.CheckResult:
            raise ValueError("https://x/?access_token=SECRET")

        with mock.patch.object(health, "ALL_CHECKS", [check_boom, lambda: OK]):
            results = health.run_all()
        self.assertEqual(results[0].status, "error")
        self.assertNotIn("SECRET", results[0].detail)
        self.assertEqual(results[1], OK)


class GeminiCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        p = mock.patch.object(health, "config", SimpleNamespace(gemini_api_key="k"))
        p.start()
        self.addCleanup(p.stop)

    def test_really_generates(self) -> None:
        with mock.patch("google.genai.Client") as client_cls:
            result = health._check_one_gemini_model("gemini-2.5-flash", "Gemini")
        client = client_cls.return_value
        client.models.generate_content.assert_called_once()
        client.models.get.assert_not_called()
        self.assertEqual(result.status, "ok")

    def test_404_still_means_retired(self) -> None:
        with mock.patch("google.genai.Client") as client_cls:
            client_cls.return_value.models.generate_content.side_effect = RuntimeError(
                "404 NOT_FOUND. models/gemini-1.0-pro is not found"
            )
            result = health._check_one_gemini_model("gemini-1.0-pro", "Gemini")
        self.assertEqual(result.status, "error")
        self.assertIn("retired", result.detail)


class DashboardCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        import dashboard

        self.dashboard = dashboard
        self.run_all = mock.Mock(return_value=[OK])
        cfg = SimpleNamespace(
            dashboard_user="admin", dashboard_password="pw", dashboard_health_cache_min=10
        )
        for target, name, value in (
            (dashboard, "config", cfg),
            (dashboard, "_performance_html", lambda: ""),
            (health, "run_all", self.run_all),
            (health, "_cached_results", None),
            (health, "_cached_at", None),
        ):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        auth = base64.b64encode(b"admin:pw").decode()
        self.headers = {"Authorization": f"Basic {auth}"}
        self.client = dashboard.app.test_client()

    def test_auto_refresh_reuses_the_cached_check(self) -> None:
        for _ in range(3):
            resp = self.client.get("/", headers=self.headers)
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.run_all.call_count, 1)
        self.assertIn("barusan", resp.get_data(as_text=True))

    def test_fresh_link_rechecks_then_drops_the_query_string(self) -> None:
        self.client.get("/", headers=self.headers)
        resp = self.client.get("/?fresh=1", headers=self.headers)
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn("fresh", resp.headers["Location"])
        self.assertEqual(self.run_all.call_count, 2)


if __name__ == "__main__":
    unittest.main()
