"""httpx/httpcore не пишут полный URL запросов к панели (short_uuid — секрет)."""
import logging
import unittest

import main


class HttpClientLogLevelTests(unittest.TestCase):
    def test_http_client_loggers_quieted(self):
        for name in main.HTTP_CLIENT_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)
        main.quiet_http_client_loggers()
        for name in ("httpx", "httpcore"):
            self.assertEqual(logging.getLogger(name).level, logging.WARNING)
            self.assertFalse(logging.getLogger(name).isEnabledFor(logging.INFO))


if __name__ == "__main__":
    unittest.main()
