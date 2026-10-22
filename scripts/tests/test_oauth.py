import unittest
from unittest.mock import Mock

from scripts.garmin.cn import oauth


class OAuthExchangeTest(unittest.TestCase):
    def test_oauth_exchange_closes_response_and_session_on_success(self):
        factory = Mock()
        session = factory.return_value
        session.get.return_value.text = "oauth_token=synthetic&oauth_token_secret=synthetic-secret"
        token = oauth.get_oauth1_token("synthetic-ticket", "garmin.cn",
                                      {"consumer_key": "synthetic", "consumer_secret": "synthetic-secret"}, factory)
        self.assertEqual(token["domain"], "garmin.cn")
        session.get.return_value.close.assert_called_once()
        session.close.assert_called_once()

    def test_oauth_exchange_closes_response_and_session_on_failure(self):
        factory = Mock()
        session = factory.return_value
        session.post.return_value.raise_for_status.side_effect = RuntimeError("synthetic")
        with self.assertRaises(RuntimeError):
            oauth.exchange_oauth2_token({"domain": "garmin.cn", "oauth_token": "synthetic", "oauth_token_secret": "synthetic-secret"},
                                        {"consumer_key": "synthetic", "consumer_secret": "synthetic-secret"}, factory)
        session.post.return_value.close.assert_called_once()
        session.close.assert_called_once()
