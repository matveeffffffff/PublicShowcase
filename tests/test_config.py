import os
import unittest
from unittest.mock import patch

from app.config import env_product_days


class ProductDaysConfigurationTest(unittest.TestCase):
    def test_parses_fixed_product_durations(self):
        with patch.dict(os.environ, {"TEST_PRODUCT_DAYS": "123:30, 456:90"}):
            self.assertEqual(env_product_days("TEST_PRODUCT_DAYS"), {123: 30, 456: 90})

    def test_rejects_malformed_and_duplicate_product_mappings(self):
        for value in ("123", "123:0", "123:366", "123:30,123:90", "abc:30"):
            with self.subTest(value=value), patch.dict(os.environ, {"TEST_PRODUCT_DAYS": value}):
                with self.assertRaises(RuntimeError):
                    env_product_days("TEST_PRODUCT_DAYS")


if __name__ == "__main__":
    unittest.main()
