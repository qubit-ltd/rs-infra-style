import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rust_style_review_config as config


class RetryConfigurationTests(unittest.TestCase):
    def test_default_allows_three_retries_after_initial_attempt(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(config.max_retries(), 3)

    def test_environment_overrides_shared_retry_limit(self):
        for limit in (0, 1, 5):
            with self.subTest(limit=limit), patch.dict(os.environ, {config.RETRY_LIMIT_ENV: str(limit)}):
                self.assertEqual(config.max_retries(), limit)

    def test_invalid_retry_limit_is_rejected(self):
        for raw in ('-1', '1.5', 'invalid', ''):
            with self.subTest(raw=raw), patch.dict(os.environ, {config.RETRY_LIMIT_ENV: raw}):
                with self.assertRaisesRegex(ValueError, '必须为非负整数'):
                    config.max_retries()


if __name__ == '__main__':
    unittest.main()
