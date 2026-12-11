"""Local, presentation-only customer details. No network queries or new PII store."""
import re
import logging
from functools import lru_cache

log=logging.getLogger(__name__)

# Mainland China mobiles, including +86 and common 3-4-4 formatting.
_MOBILE=re.compile(r"(?<![\d+])(?:(?:\+86|0086)[ -]?|86[ -]+)?(1[3-9][0-9][ -]?[0-9]{4}[ -]?[0-9]{4})(?!\d)")
_NON_PHONE_LABEL=re.compile(r"(?:订单号|订单编号|快递单号|运单号|物流单号|商品编号|设备编号|序列号|身份证号|验证码|order\s*(?:id|no\.?))\s*[:：#=]?\s*$",re.I)
_FOREIGN_PREFIX=re.compile(r"\+[0-9]{1,3}[ -]+$")
_DIGITS=str.maketrans("０１２３４５６７８９＋－　\u00a0\u202f","0123456789+-   ")
_UNKNOWN_NAMES=("未知客户","未知联系人","未知用户","未命名用户")

@lru_cache(maxsize=1)
def _phone_backend():
    try:
        import phonenumbers
        from phonenumbers import geocoder
        return phonenumbers,geocoder
    except (ImportError,OSError):
        # No customer numbers or private message text in logs.
        log.warning("Offline phone attribution dependency unavailable; run MediaHub dependency repair")
        return None

def phone_region(number):
    """Use local libphonenumber metadata, never an external lookup service."""
    backend=_phone_backend()
    if backend is None:
        return None
    lib,geocoder=backend
    try:
        parsed=lib.parse(number,"CN")
        if not lib.is_valid_number(parsed) or parsed.country_code!=86:
            return None
        if lib.number_type(parsed) not in (lib.PhoneNumberType.MOBILE,
                                          lib.PhoneNumberType.FIXED_LINE_OR_MOBILE):
            return None
        region=geocoder.description_for_number(parsed,"zh")
        return region if region and region not in ("中国","China","中国大陆") else None
    except (lib.NumberParseException,ValueError,OSError):
        return None

def require_phone_metadata():
    """Installation/CI health probe using a public synthetic lookup fixture."""
    if "北京" not in (phone_region("13800138000") or ""):
        raise RuntimeError("手机号离线归属地数据库不可用，请修复 MediaHub 依赖")
    return True

def phone_numbers(text):
    if not isinstance(text,str):
        return []
    seen=set()
    result=[]
    normalized=text[:32768].translate(_DIGITS)
    for match in _MOBILE.finditer(normalized):
        context=normalized[max(0,match.start()-40):match.start()]
        if _NON_PHONE_LABEL.search(context) or _FOREIGN_PREFIX.search(context):
            continue
        number=re.sub(r"[^0-9]","",match.group(1))
        if number in seen:
            continue
        seen.add(number)
        result.append(number)
        if len(result)>=10:
            break
    return result

def phone_details(text, *, cache=None):
    cache={} if cache is None else cache
    result=[]
    for number in phone_numbers(text):
        if number not in cache:
            cache[number]=phone_region(number)
        result.append({"number":number,"region":cache[number]})
    return result

def phone_search(value):
    if not isinstance(value,str):
        return ""
    match=_MOBILE.fullmatch(value.strip().translate(_DIGITS))
    return re.sub(r"[^0-9]","",match.group(1)) if match else ""

def matches_phone(text, number):
    numbers=phone_numbers(text)
    return int(number in numbers if number else bool(numbers))

def clean_nickname(value):
    if not isinstance(value,str):
        return ""
    name=" ".join(value.split())[:256]
    return "" if name in _UNKNOWN_NAMES else name

def nickname_sql(alias="c", *, follow=False):
    """Only reuse a name from the same account and verified peer identifiers."""
    # Alias is an internal SQL identifier, never supplied by a client.
    if alias not in ("c","p"):
        raise ValueError("invalid SQL alias")
    def known(a):
        return f"CASE WHEN TRIM(COALESCE({a}.peer_nickname,'')) NOT IN ('','未知客户','未知联系人','未知用户','未命名用户') THEN TRIM({a}.peer_nickname) END"
    follow_name=""
    if follow:
        follow_name=f""", (SELECT TRIM(f.nickname) FROM followedge f
            WHERE f.platform={alias}.platform AND f.account_id={alias}.account_id
            AND TRIM(COALESCE(f.nickname,'')) NOT IN ('','未知客户','未知联系人','未知用户','未命名用户')
            AND ((COALESCE({alias}.peer_uid,'')!='' AND f.uid={alias}.peer_uid)
              OR (COALESCE({alias}.peer_sec_uid,'')!='' AND f.sec_uid={alias}.peer_sec_uid))
            AND (COALESCE({alias}.peer_uid,'')='' OR COALESCE(f.uid,'')='' OR f.uid={alias}.peer_uid)
            AND (COALESCE({alias}.peer_sec_uid,'')='' OR COALESCE(f.sec_uid,'')='' OR f.sec_uid={alias}.peer_sec_uid)
            ORDER BY f.id DESC LIMIT 1)"""
    return f"""COALESCE({known(alias)}, (SELECT {known('h')} FROM dmconversation h
        WHERE h.platform={alias}.platform AND h.account_id={alias}.account_id
        AND {known('h')} IS NOT NULL
        AND ((COALESCE({alias}.peer_uid,'')!='' AND h.peer_uid={alias}.peer_uid)
          OR (COALESCE({alias}.peer_sec_uid,'')!='' AND h.peer_sec_uid={alias}.peer_sec_uid))
        AND (COALESCE({alias}.peer_uid,'')='' OR COALESCE(h.peer_uid,'')='' OR h.peer_uid={alias}.peer_uid)
        AND (COALESCE({alias}.peer_sec_uid,'')='' OR COALESCE(h.peer_sec_uid,'')='' OR h.peer_sec_uid={alias}.peer_sec_uid)
        ORDER BY h.last_time DESC,h.id DESC LIMIT 1){follow_name},'')"""

def nickname_rows(source, template, params=(), **kwargs):
    """Read existing contact data; old schemas without followedge still work."""
    import sqlite3
    from . import catalog
    try:
        return catalog.rows(source,template.replace("__PEER_NAME__",nickname_sql(follow=True)),params,**kwargs)
    except sqlite3.OperationalError as exc:
        if "no such table: followedge" not in str(exc).lower():
            raise
        return catalog.rows(source,template.replace("__PEER_NAME__",nickname_sql()),params,**kwargs)


def preserve_nickname(incoming, previous):
    """Only retain an established nickname for a positively matching peer."""
    current=clean_nickname(incoming.get("peer_nickname"))
    if current:
        return current
    if previous is None or str(incoming.get("conv_id") or "")!=str(previous.conv_id or ""):
        return ""
    pairs=[(str(incoming.get(field) or "").strip(),str(getattr(previous,field,"") or "").strip())
           for field in ("peer_uid","peer_sec_uid")]
    if any(a and b and a!=b for a,b in pairs) or not any(a and b and a==b for a,b in pairs):
        return ""
    return clean_nickname(previous.peer_nickname)
