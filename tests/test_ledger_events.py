"""阶段 6 扩展点单测：事件总线 + 配置化。凭证服务需 DB 上下文，放在回归里验。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shenhui_app"))

from domain.events import (  # noqa: E402
    subscribe, unsubscribe, publish, clear, CONTRACT_CREATED,
)


class TestEventBus(unittest.TestCase):

    def setUp(self):
        clear()

    def tearDown(self):
        clear()

    def test_subscribe_publish(self):
        got = []
        subscribe(CONTRACT_CREATED, lambda p: got.append(p))
        publish(CONTRACT_CREATED, {"contract_id": 7})
        self.assertEqual(got, [{"contract_id": 7}])

    def test_no_duplicate_subscriber(self):
        calls = []

        def handler(p):
            calls.append(p)

        subscribe(CONTRACT_CREATED, handler)
        subscribe(CONTRACT_CREATED, handler)
        publish(CONTRACT_CREATED, {"x": 1})
        self.assertEqual(len(calls), 1)

    def test_unsubscribe(self):
        got = []

        def handler(p):
            got.append(p)

        subscribe(CONTRACT_CREATED, handler)
        unsubscribe(CONTRACT_CREATED, handler)
        publish(CONTRACT_CREATED, {"x": 1})
        self.assertEqual(got, [])

    def test_handler_error_isolated(self):
        got = []

        def bad(p):
            raise RuntimeError("boom")

        subscribe(CONTRACT_CREATED, bad)
        subscribe(CONTRACT_CREATED, lambda p: got.append(p))
        results = publish(CONTRACT_CREATED, {"x": 1})
        self.assertEqual(got, [{"x": 1}])
        self.assertEqual(len(results), 2)
        self.assertIsNotNone(results[0][2])

    def test_clear(self):
        got = []
        subscribe(CONTRACT_CREATED, lambda p: got.append(p))
        clear(CONTRACT_CREATED)
        publish(CONTRACT_CREATED, {"x": 1})
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()
