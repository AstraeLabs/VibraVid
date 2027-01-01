# 09.06.24

import base64
import re

from rich.markup import escape

_SYSTEMS_DATA = {
    "WIDEVINE": ("edef8ba979d64acea3c827dcd51d21ed", "Widevine", "WV"),
    "PLAYREADY": ("9a04f07998404286ab92e65be0885f95", "PlayReady", "PR"),
    "FAIRPLAY": ("94ce86fb07ff4f43adb893d2fa968ca2", "FairPlay", "FP"),
    "PRIMETIME": ("f239e769efa348509c16a903c6932efb", "Adobe Primetime", "PT"),
    "NAGRA": ("adb41c242dbf4a6d958b4457c0d27b95", "Nagra", "NA"),
    "CLEARKEY": ("1077efecc0b24d02ace33c1e52e2fb4b", "ClearKey", "CK"),
    "CLEARKEY_V1": ("e2719d58a985b3c9781ab030af78d30e", "ClearKey (v0.1)", "CK"),
    "IRDETO": ("644fe7b5260f4fad949a0762ffd8b0f4", "Irdeto", "IR"),
    "CMLA": ("69f908af481646ea910ccd5dcccb0a3a", "CMLA (OMA DRM)", "CM"),
    "ITTIAM": ("80a6be7e14484c379e70d5aebe04c8d2", "Ittiam", "IT"),
    "SECUREMEDIA": ("3ea8778f77424bf9b18be834b2356d01", "SecureMedia", "SM"),
    "MARLIN": ("5e629af538da4332a621485ea588cb3f", "Marlin", "ML"),
    "MARLIN_MSB": ("29701fe43cc74a348c5bae90c7439a47", "Marlin", "ML"),
}
KNOWN_DRM_SYSTEMS = {data[0]: data[1] for data in _SYSTEMS_DATA.values()}


def cdm_load_line(name: str, why: str | None = None, detail: str | tuple[str, object] | None = None) -> str:
    """The console line for the CDM in use: ``[+] <name>``, then an optional security level (``L1``/``SL3000``) or ``label: value`` and ``why`` it was picked when known."""
    line = f"[green]\\[+][/green] [bold cyan]{escape(name)}[/]"
    if isinstance(detail, tuple):
        line += f" [dim]·[/] [dim]{escape(detail[0])}:[/] [white]{escape(str(detail[1]))}[/]"
    elif detail:
        line += f" [dim]·[/] [bold yellow]{escape(str(detail))}[/]"
    return f"{line} [dim]· ({escape(why)})[/]" if why else line


def normalize_kid(kid) -> str:
    """Canonical KID/KEY hex form: dash-stripped, whitespace-trimmed, lowercase."""
    return str(kid if kid is not None else "").replace("-", "").strip().lower()


def accumulate_content_key(keys_list: list, extracted_kids: set, kid_raw, key_raw) -> None:
    """Format a CDM key as ``"kid:key"``. Drops all-zero keys -- CDMs (Widevine/PlayReady)"""
    key = normalize_kid(key_raw)
    if not key or set(key) == {"0"}:
        return
    
    kid = normalize_kid(kid_raw)
    formatted = f"{kid}:{key}"
    if formatted not in keys_list:
        keys_list.append(formatted)
        extracted_kids.add(kid)


class _DRMSystems(dict):
    WIDEVINE = _SYSTEMS_DATA["WIDEVINE"][0]
    PLAYREADY = _SYSTEMS_DATA["PLAYREADY"][0]
    FAIRPLAY = _SYSTEMS_DATA["FAIRPLAY"][0]
    PRIMETIME = _SYSTEMS_DATA["PRIMETIME"][0]
    NAGRA = _SYSTEMS_DATA["NAGRA"][0]
    CLEARKEY = _SYSTEMS_DATA["CLEARKEY"][0]
    CLEARKEY_V1 = _SYSTEMS_DATA["CLEARKEY_V1"][0]
    IRDETO = _SYSTEMS_DATA["IRDETO"][0]
    CMLA = _SYSTEMS_DATA["CMLA"][0]
    ITTIAM = _SYSTEMS_DATA["ITTIAM"][0]
    SECUREMEDIA = _SYSTEMS_DATA["SECUREMEDIA"][0]
    MARLIN = _SYSTEMS_DATA["MARLIN"][0]
    MARLIN_MSB = _SYSTEMS_DATA["MARLIN_MSB"][0]

    def __init__(self):
        super().__init__((name, data[0]) for name, data in _SYSTEMS_DATA.items())

    def __getattr__(self, name):
        if name in _SYSTEMS_DATA:
            return _SYSTEMS_DATA[name][0]
        raise AttributeError(f"Unknown DRM system: {name}")

    @staticmethod
    def to_system_id(hex_id: str) -> str:
        """Convert 32-char hex to dashed UUID format (8-4-4-4-12)."""
        h = normalize_kid(hex_id)
        if len(h) != 32:
            raise ValueError(f"Expected 32 hex chars, got {len(h)}: {hex_id!r}")
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"

    @staticmethod
    def norm_system_id(raw: str) -> str:
        """Normalize GUID/SystemID to lowercase dashed form, handling Microsoft GUID syntax."""
        s = (raw or "").lower().replace("{", "").replace("}", "").strip()
        s = s.replace("-", "")
        if len(s) != 32:
            return raw
        return f"{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}"

    @staticmethod
    def wrap_bare_playready_header(data_b64: str) -> str:
        """Wrap a bare UTF-16LE WRMHEADER (some packagers emit it with no PSSH box / PlayReady Object) into a PlayReady Object; anything else is returned unchanged."""
        try:
            raw = base64.b64decode(data_b64)
        except Exception:
            return data_b64

        if not raw.startswith(b"<\x00") or "<WRMHEADER" not in raw[:64].decode("utf-16-le", errors="ignore") or len(raw) > 0xFFFF:
            return data_b64

        record = (1).to_bytes(2, "little") + len(raw).to_bytes(2, "little") + raw
        pro = (6 + len(record)).to_bytes(4, "little") + (1).to_bytes(2, "little") + record
        return base64.b64encode(pro).decode("ascii")

    @staticmethod
    def extract_kid_from_playready_pro(pro_b64: str):
        """Extract KID from base64 PlayReady Object (PRO) or WRM Header."""
        try:
            data = base64.b64decode(pro_b64)
        except Exception:
            return None

        try:
            if len(data) < 6:
                return None

            offset = 6
            while offset + 4 <= len(data):
                rec_type = int.from_bytes(data[offset : offset + 2], "little")
                rec_len = int.from_bytes(data[offset + 2 : offset + 4], "little")
                offset += 4
                if rec_len <= 0 or offset + rec_len > len(data):
                    break

                if rec_type == 0x0001:
                    wrm_xml = data[offset : offset + rec_len].decode("utf-16-le", errors="ignore")

                    m = re.search(r"<KID[^>]*>([A-Za-z0-9+/=]+)</KID>", wrm_xml)
                    if m:
                        kid_b64 = m.group(1).strip()
                        kid_bytes = base64.b64decode(kid_b64)
                        if len(kid_bytes) == 16:
                            b = kid_bytes
                            return (
                                f"{b[3]:02x}{b[2]:02x}{b[1]:02x}{b[0]:02x}"
                                f"{b[5]:02x}{b[4]:02x}{b[7]:02x}{b[6]:02x}" + b[8:16].hex()
                            )

                    m = re.search(r'KeyID="([^"]+)"', wrm_xml)
                    if m:
                        return m.group(1).strip()

                    m = re.search(r'VALUE="([A-Za-z0-9+/=]+)"', wrm_xml)
                    if m:
                        kid_b64 = m.group(1)
                        kid_bytes = base64.b64decode(kid_b64 + "==")
                        if len(kid_bytes) >= 16:
                            return (
                                kid_bytes[3::-1].hex()
                                + kid_bytes[5:3:-1].hex()
                                + kid_bytes[7:5:-1].hex()
                                + kid_bytes[8:10].hex()
                                + kid_bytes[10:16].hex()
                            )

                offset += rec_len

        except Exception:
            pass

        return None

    @staticmethod
    def extract_kids_from_playready_pro(pro_b64: str) -> list[str]:
        """Extract all KIDs from base64 PlayReady Object (PRO) or WRM Header."""
        try:
            data = base64.b64decode(pro_b64)
        except Exception:
            return []

        kids: list[str] = []
        try:
            if len(data) < 6:
                return []

            offset = 6
            while offset + 4 <= len(data):
                rec_type = int.from_bytes(data[offset : offset + 2], "little")
                rec_len = int.from_bytes(data[offset + 2 : offset + 4], "little")
                offset += 4
                if rec_len <= 0 or offset + rec_len > len(data):
                    break

                if rec_type == 0x0001:
                    wrm_xml = data[offset : offset + rec_len].decode("utf-16-le", errors="ignore")
                    for kid_b64 in re.findall(r'<KID[^>]*\bVALUE="([A-Za-z0-9+/=]+)"', wrm_xml):
                        try:
                            kid_bytes = base64.b64decode(kid_b64 + "==")
                        except Exception:
                            continue
                        if len(kid_bytes) < 16:
                            continue
                        hex_kid = (
                            kid_bytes[3::-1].hex()
                            + kid_bytes[5:3:-1].hex()
                            + kid_bytes[7:5:-1].hex()
                            + kid_bytes[8:10].hex()
                            + kid_bytes[10:16].hex()
                        )
                        if hex_kid not in kids:
                            kids.append(hex_kid)

                    # Fallback: the redundant <KID>base64</KID> element body -- only
                    # useful when no VALUE-attribute form was present at all.
                    if not kids:
                        m = re.search(r"<KID[^>]*>([A-Za-z0-9+/=]+)</KID>", wrm_xml)
                        if m:
                            try:
                                kid_bytes = base64.b64decode(m.group(1).strip())
                                if len(kid_bytes) == 16:
                                    b = kid_bytes
                                    kids.append(
                                        f"{b[3]:02x}{b[2]:02x}{b[1]:02x}{b[0]:02x}"
                                        f"{b[5]:02x}{b[4]:02x}{b[7]:02x}{b[6]:02x}" + b[8:16].hex()
                                    )
                            except Exception:
                                pass

                    if not kids:
                        m = re.search(r'KeyID="([^"]+)"', wrm_xml)
                        if m:
                            kids.append(m.group(1).strip())

                offset += rec_len

        except Exception:
            pass

        return kids

    @staticmethod
    def build_widevine_pssh_from_kid(kid_hex: str) -> str:
        """Synthesize minimal Widevine v0 PSSH box from KID hex."""
        from uuid import UUID

        from pywidevine.pssh import PSSH

        kid = normalize_kid(kid_hex)
        pssh = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[UUID(bytes=bytes.fromhex(kid))])
        return pssh.dumps()

    @staticmethod
    def build_fairplay_pssh(skd_uri: str, kid_hex: str | None = None) -> str:
        """Build a standard ISO BMFF FairPlay PSSH box (SystemID 94ce86fb-07ff-4f43-adb8-93d2fa968ca2)."""
        uri_bytes = str(skd_uri or "").strip().encode("utf-8")
        system_id = bytes.fromhex(_DRMSystems.FAIRPLAY)
        kid = normalize_kid(kid_hex) if kid_hex else ""
        has_kid = len(kid) == 32 and set(kid) <= set("0123456789abcdef") and set(kid) != {"0"}

        if has_kid:
            version_flags = b"\x01\x00\x00\x00"
            kid_section = (1).to_bytes(4, "big") + bytes.fromhex(kid)
        else:
            version_flags = b"\x00\x00\x00\x00"
            kid_section = b""

        payload = version_flags + system_id + kid_section + len(uri_bytes).to_bytes(4, "big") + uri_bytes
        box = (8 + len(payload)).to_bytes(4, "big") + b"pssh" + payload
        return base64.b64encode(box).decode("ascii")

    @staticmethod
    def extract_skd_from_fairplay_pssh(pssh_or_uri: str) -> str | None:
        """Extract the UTF-8 skd:// URI from a FairPlay PSSH box (or return a raw skd:// URI unchanged)."""
        raw_str = str(pssh_or_uri or "").strip()
        if not raw_str:
            return None
        if raw_str.lower().startswith("skd:"):
            return raw_str
        try:
            data = base64.b64decode(raw_str)
        except Exception:
            return None
        if len(data) < 32 or data[4:8] != b"pssh" or data[12:28].hex() != _DRMSystems.FAIRPLAY:
            return None
        version = data[8]
        offset = 28
        if version == 1:
            if offset + 4 > len(data):
                return None
            kid_count = int.from_bytes(data[offset : offset + 4], "big")
            offset += 4 + 16 * kid_count
        if offset + 4 > len(data):
            return None
        data_size = int.from_bytes(data[offset : offset + 4], "big")
        offset += 4
        if data_size <= 0 or offset + data_size > len(data):
            return None
        try:
            uri = data[offset : offset + data_size].decode("utf-8").strip()
            return uri or None
        except UnicodeDecodeError:
            return None

    @staticmethod
    def extract_tenc_constant_ivs(mp4_bytes: bytes) -> list[str]:
        """Extract 16-byte default_constant_IV values (lowercase 32-hex) from MP4 tenc boxes in stsd order."""
        if not mp4_bytes:
            return []
        ivs: list[str] = []
        containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"sinf", b"schi"}
        audio_entries = {b"enca", b"mp4a", b"alac", b"ec-3", b"ac-3"}

        def _walk(start: int, end: int) -> None:
            pos = start
            while pos + 8 <= end:
                size = int.from_bytes(mp4_bytes[pos : pos + 4], "big")
                typ = mp4_bytes[pos + 4 : pos + 8]
                if size == 1 and pos + 16 <= end:
                    size = int.from_bytes(mp4_bytes[pos + 8 : pos + 16], "big")
                    hdr = 16
                else:
                    hdr = 8
                if size < hdr or pos + size > end:
                    break
                box_end = pos + size
                if typ == b"tenc":
                    payload = mp4_bytes[pos + hdr : box_end]
                    if len(payload) >= 25 and payload[6] == 1 and payload[7] == 0:
                        iv_size = payload[24]
                        if iv_size == 16 and len(payload) >= 41:
                            iv_hex = payload[25:41].hex()
                            if iv_hex not in ivs:
                                ivs.append(iv_hex)
                elif typ in containers:
                    _walk(pos + hdr, box_end)
                elif typ == b"stsd" and pos + hdr + 8 < box_end:
                    _walk(pos + hdr + 8, box_end)
                elif typ in audio_entries and pos + hdr + 28 < box_end:
                    _walk(pos + hdr + 28, box_end)
                elif typ == b"encv" and pos + hdr + 78 < box_end:
                    _walk(pos + hdr + 78, box_end)
                pos = box_end

        _walk(0, len(mp4_bytes))
        return ivs


class DRMType:
    WIDEVINE = "WV"
    PLAYREADY = "PR"
    FAIRPLAY = "FP"
    PRIMETIME = "PT"
    NAGRA = "NA"
    CLEARKEY = "CK"
    IRDETO = "IR"
    CMLA = "CM"
    ITTIAM = "IT"
    SECUREMEDIA = "SM"
    MARLIN = "ML"
    UNKNOWN = "UNK"

    ALL = ("WV", "PR", "FP", "PT", "NA", "CK", "IR", "CM", "IT", "SM", "ML", "UNK")
    KNOWN = ("WV", "PR", "FP", "PT", "NA", "CK", "IR", "CM", "IT", "SM", "ML")
    HEX_TO_CODE = {data[0]: data[2] for data in _SYSTEMS_DATA.values()}

    DISPLAY = {data[2]: data[1] for data in _SYSTEMS_DATA.values()}
    DISPLAY["UNK"] = "Unknown"

    @classmethod
    def from_scheme(cls, scheme) -> str:
        """Classify a DRM system from any scheme string"""
        s = (scheme or "").lower()
        if not s:
            return cls.UNKNOWN

        sd = s.replace("-", "")
        if "widevine" in s or "edef8ba9" in sd:
            return cls.WIDEVINE

        if "playready" in s or "com.microsoft" in s or "9a04f079" in sd:
            return cls.PLAYREADY

        if "fairplay" in s or "com.apple" in s or "streamingkeydelivery" in s or "94ce86fb" in sd:
            return cls.FAIRPLAY

        if "clearkey" in s or "org.w3.clearkey" in s or "1077efec" in sd:
            return cls.CLEARKEY

        if "e2719d58" in sd:
            return cls.CLEARKEY
        
        return cls.UNKNOWN

    @classmethod
    def display(cls, code: str) -> str:
        """Return human-readable name for short code."""
        return cls.DISPLAY.get(code.upper(), "Unknown")
