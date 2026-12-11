"""Local, presentation-only customer details. No network queries or new PII store."""
import re

# Mainland China mobiles, including +86 and common 3-4-4 formatting.
_MOBILE=re.compile(r"(?<![0-9])(?:\+86[ -]?)?(1[3-9][0-9][ -]?[0-9]{4}[ -]?[0-9]{4})(?![0-9])")
_DIGITS=str.maketrans("０１２３４５６７８９＋－","0123456789+-")
_UNKNOWN_NAMES=("未知客户","未知联系人","未知用户","未命名用户")

def phone_region(number):
    """Use local libphonenumber metadata, never an external lookup service."""
    try:
        import phonenumbers
        from phonenumbers import geocoder
        parsed=phonenumbers.parse(number,"CN")
        if not phonenumbers.is_valid_number(parsed) or parsed.country_code!=86:
            return None
        if phonenumbers.number_type(parsed) not in (phonenumbers.PhoneNumberType.MOBILE,
                                                    phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE):
            return None
        region=geocoder.description_for_number(parsed,"zh")
        return region if region and region not in ("中国","China") else None
    except (ImportError,ValueError,OSError):
        return None

def phone_details(text):
    if not isinstance(text,str):
        return []
    seen=set()
    result=[]
    for match in _MOBILE.finditer(text[:32768].translate(_DIGITS)):
        number=re.sub(r"[^0-9]","",match.group(1))
        if number in seen:
            continue
        seen.add(number)
        result.append({"number":number,"region":phone_region(number)})
        if len(result)>=10:
            break
    return result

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

def nickname_rows(source, template, params=()):
    """Read existing contact data; old schemas without followedge still work."""
    import sqlite3
    from . import catalog
    try:
        return catalog.rows(source,template.replace("__PEER_NAME__",nickname_sql(follow=True)),params)
    except sqlite3.OperationalError as exc:
        if "no such table: followedge" not in str(exc).lower():
            raise
        return catalog.rows(source,template.replace("__PEER_NAME__",nickname_sql()),params)
