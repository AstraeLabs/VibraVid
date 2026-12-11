# 09.12.26

import re

import pycountry

# extra names subscriptions use for a country (English and Chinese), on top of pycountry's names and codes
COUNTRY_ALIASES = {
    "AE": ("UAE", "Dubai", "阿联酋", "迪拜"),
    "AR": ("阿根廷",),
    "AU": ("澳大利亚", "澳洲"),
    "BR": ("巴西",),
    "CA": ("加拿大",),
    "CH": ("瑞士",),
    "CZ": ("Czech",),
    "DE": ("德国", "德國"),
    "ES": ("西班牙",),
    "FR": ("法国", "法國"),
    "GB": ("UK", "Britain", "England", "英国", "英國"),
    "HK": ("香港",),
    "ID": ("印尼", "印度尼西亚"),
    "IN": ("印度",),
    "IR": ("Iran",),
    "IT": ("意大利", "義大利"),
    "JP": ("日本",),
    "KR": ("Korea", "South Korea", "韩国", "韓國"),
    "MO": ("Macau", "Macao", "澳门", "澳門"),
    "MX": ("墨西哥",),
    "MY": ("马来西亚", "馬來西亞"),
    "NL": ("Holland", "荷兰", "荷蘭"),
    "PH": ("菲律宾", "菲律賓"),
    "PL": ("波兰",),
    "RU": ("Russia", "俄罗斯", "俄羅斯"),
    "SE": ("瑞典",),
    "SG": ("新加坡",),
    "TH": ("泰国", "泰國"),
    "TR": ("Turkey", "Türkiye", "土耳其"),
    "TW": ("Taiwan", "台湾", "台灣", "臺灣"),
    "US": ("USA", "America", "United States", "美国", "美國"),
    "VN": ("Vietnam", "越南"),
}
CJK_RE = re.compile(r"[㐀-鿿]")
CODE_PATTERN = r"(?<![^\s\[\(\-|_/]){code}(?![^\s\]\)\-|_/\d])"
LATIN_PATTERN = r"(?<![^\W\d_]){name}(?![^\W\d_])"
LINE_TAGS_RE = re.compile(r"(?<![A-Za-z0-9])CN2(?![A-Za-z0-9])", re.IGNORECASE)
_matchers: list[tuple[str, list[tuple[re.Pattern, int]]]] = []


def _country_matchers() -> list[tuple[str, list[tuple[re.Pattern, int]]]]:
    """(code, [(pattern, weight)]) for every country: names, codes, aliases and the flag emoji. Built once."""
    if _matchers:
        return _matchers
    for country in pycountry.countries:
        code = country.alpha_2
        aliases = COUNTRY_ALIASES.get(code, ())
        names = {getattr(country, attr, "") for attr in ("name", "common_name", "official_name")}
        names.update(a for a in aliases if not CJK_RE.search(a))
        found: list[tuple[re.Pattern, int]] = []
        for name in filter(None, names):
            found.append((re.compile(LATIN_PATTERN.format(name=re.escape(name)), re.IGNORECASE), len(name)))
        for cjk in (a for a in aliases if CJK_RE.search(a)):
            found.append((re.compile(re.escape(cjk)), len(cjk) * 2))
        for token in (code, country.alpha_3):
            found.append((re.compile(CODE_PATTERN.format(code=token)), len(token)))
        flag = "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
        found.append((re.compile(re.escape(flag)), 1))
        _matchers.append((code, found))
    return _matchers


def country_of(name: str) -> str | None:
    """The ISO country code a node name refers to (the longest match wins: "印度尼西亚" is ID, not IN), or None."""
    best, best_score = None, 0
    name = LINE_TAGS_RE.sub(" ", name)
    for code, patterns in _country_matchers():
        for pattern, weight in patterns:
            if weight > best_score and pattern.search(name):
                best, best_score = code, weight
    return best


def country_code(text: str) -> str | None:
    """The ISO code of a country typed by the user (IT, ITA, Italy, UK, 日本), or None when it is not a country."""
    text = text.strip()
    if not text:
        return None
    for code, aliases in COUNTRY_ALIASES.items():
        if text.lower() in (a.lower() for a in aliases):
            return code
    try:
        return pycountry.countries.lookup(text).alpha_2
    except LookupError:
        return None
