import unittest
from unittest.mock import patch
from mediahub.contact_details import phone_details, phone_region, clean_nickname

class ContactDetailsTest(unittest.TestCase):
    def test_normalization_dedup_and_unknown(self):
        with patch("mediahub.contact_details.phone_region",side_effect=["北京",None]) as lookup:
            rows=phone_details("联系 +86 138-0013-8000，１３８００１３８０００，139 0000 0000；订单 12313800138000123")
            self.assertEqual(rows,[{"number":"13800138000","region":"北京"},{"number":"13900000000","region":None}])
            self.assertEqual(lookup.call_count,2)
        self.assertEqual(phone_details("订单123456789012345678"),[])
        self.assertEqual(clean_nickname(" 未知客户 "),"")
        self.assertEqual(clean_nickname(" 客户 A "),"客户 A")

    def test_offline_metadata_when_installed(self):
        try:
            import phonenumbers
        except ImportError:
            self.skipTest("optional offline phone metadata unavailable")
        from mediahub.contact_details import require_phone_metadata
        self.assertTrue(require_phone_metadata())
        region=phone_region("13800138000")
        self.assertTrue(region and "北京" in region,region)

    def test_explicit_non_phone_labels_and_request_cache(self):
        with patch("mediahub.contact_details.phone_region",return_value="北京") as lookup:
            cache={}
            rows=phone_details("订单号：13800138000；运单号13900000000；+1 13800138000；手机号：＋８６　１３８　００１３　８０００",cache=cache)
            self.assertEqual(rows,[{"number":"13800138000","region":"北京"}])
            self.assertEqual(phone_details("电话138\u00a00013\u202f8000",cache=cache),rows)
            lookup.assert_called_once_with("13800138000")

    def test_phone_matching_does_not_resolve_regions(self):
        from mediahub.contact_details import phone_search, matches_phone
        with patch("mediahub.contact_details.phone_region") as lookup:
            self.assertEqual(phone_search("＋８６　１３８－００１３－８０００"),"13800138000")
            self.assertEqual(phone_search("客户13800138000"),"")
            self.assertEqual(matches_phone("电话：138-0013-8000","13800138000"),1)
            self.assertEqual(matches_phone("订单号：13800138000",""),0)
            lookup.assert_not_called()

    def test_preserve_nickname_only_for_same_verified_peer(self):
        from types import SimpleNamespace
        from mediahub.contact_details import preserve_nickname
        previous=SimpleNamespace(conv_id="c",peer_uid="uid",peer_sec_uid="sec",peer_nickname="客户甲")
        base={"conv_id":"c","peer_uid":"uid","peer_sec_uid":"sec","peer_nickname":""}
        self.assertEqual(preserve_nickname(base,previous),"客户甲")
        self.assertEqual(preserve_nickname({**base,"peer_nickname":"新昵称"},previous),"新昵称")
        self.assertEqual(preserve_nickname({**base,"peer_nickname":"未知客户"},previous),"客户甲")
        self.assertEqual(preserve_nickname({**base,"peer_sec_uid":"conflict"},previous),"")
        self.assertEqual(preserve_nickname({**base,"peer_uid":"","peer_sec_uid":""},previous),"")
        self.assertEqual(preserve_nickname({**base,"conv_id":"different"},previous),"")
        self.assertEqual(preserve_nickname(base,None),"")

    def test_international_prefixes_use_same_number(self):
        with patch("mediahub.contact_details.phone_region",return_value="北京") as lookup:
            rows=phone_details("008613800138000，86 138-0013-8000，+86 13800138000")
            self.assertEqual(rows,[{"number":"13800138000","region":"北京"}])
            lookup.assert_called_once_with("13800138000")


class XhsPeerIdentityTest(unittest.TestCase):
    def test_peer_profile_matches_actual_customer(self):
        from mediahub.contact_details import xhs_peer_name
        self.assertEqual(xhs_peer_name({"info":{"nickname":"客户A"}},"u"),"客户A")
        self.assertEqual(xhs_peer_name({"userInfo":{"userId":"u","nickName":"客户B"}},"u"),"客户B")
        self.assertEqual(xhs_peer_name({"userInfo":{"userId":"other","nickName":"陌生人"}},"u"),"")
        self.assertEqual(xhs_peer_name({"info":{"nickname":"u"}},"u"),"")
        self.assertEqual(xhs_peer_name({"info":{"nickname":"小红书用户"}},"u"),"")

    def test_partial_verified_peer_update(self):
        from types import SimpleNamespace
        from mediahub.contact_details import merge_verified_peer
        old=SimpleNamespace(conv_id="c",peer_uid="u",peer_sec_uid="sec",peer_nickname="客户",peer_avatar="avatar")
        self.assertEqual(merge_verified_peer({"conv_id":"c","peer_uid":"u"},old),{"conv_id":"c","peer_uid":"u","peer_sec_uid":"sec","peer_nickname":"客户","peer_avatar":"avatar"})
        self.assertEqual(merge_verified_peer({"conv_id":"c","peer_uid":"other"},old),{"conv_id":"c","peer_uid":"other","peer_nickname":""})
        self.assertEqual(merge_verified_peer({"conv_id":"c"},old),{"conv_id":"c","peer_nickname":""})

    def test_only_verified_peer_message_is_inbound(self):
        from mediahub.contact_details import xhs_message_direction
        self.assertEqual(xhs_message_direction("u","me","u","me"),"in")
        self.assertEqual(xhs_message_direction("me","u","u","me"),"out")
        self.assertEqual(xhs_message_direction("u","","u",""),"in")
        for sender,receiver in (("other","me"),("","me"),("u","other")):
            self.assertEqual(xhs_message_direction(sender,receiver,"u","me"),"unknown")
