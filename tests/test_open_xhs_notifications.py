import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mediahub import catalog


class OpenXhsNotificationsTest(unittest.TestCase):
    @patch.object(catalog,"call")
    @patch.object(catalog,"accounts")
    def test_fixed_destination_in_active_read_account(self,accounts,call):
        accounts.return_value=[{"id":7,"platform":"xhs","status":"active"}]
        call.side_effect=[
            [{"id":7,"status":"active","platform":"xhs","has_read_login":True}],
            {"ok":True,"login_scope":"read","login_state":"authenticated","private":"DO_NOT_EXPOSE"},
        ]
        self.assertEqual(catalog.open_xhs_notifications("unused",12345,7),{"login_state":"authenticated"})
        accounts.assert_called_once_with("unused","xhs")
        self.assertEqual(len(call.call_args_list),2)
        self.assertEqual(call.call_args_list[0].args,(12345,"/api/accounts?platform=xhs"))
        self.assertEqual(call.call_args_list[0].kwargs,{"method":"GET"})
        endpoint=urlsplit(call.call_args_list[1].args[1])
        self.assertEqual(endpoint.path,"/api/accounts/7/open-browser")
        self.assertEqual(parse_qs(endpoint.query),{"url":["https://www.xiaohongshu.com/notification"]})

    @patch.object(catalog,"call")
    @patch.object(catalog,"accounts")
    def test_inactive_invalid_and_creator_only_are_not_opened(self,accounts,call):
        accounts.return_value=[{"id":7,"platform":"xhs","status":"inactive"}]
        for account in (True,0,7,9,"7",2**53):
            with self.assertRaises(ValueError):
                catalog.open_xhs_notifications("unused",12345,account)
        call.assert_not_called()
        accounts.return_value=[{"id":7,"platform":"xhs","status":"active"}]
        call.return_value=[{"id":7,"status":"active","platform":"xhs","has_read_login":False}]
        with self.assertRaisesRegex(ValueError,"主站登录态"):
            catalog.open_xhs_notifications("unused",12345,7)
        call.assert_called_once_with(12345,"/api/accounts?platform=xhs",method="GET")
