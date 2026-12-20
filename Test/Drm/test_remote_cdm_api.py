# 09.10.26

import base64
import sys
from pathlib import Path
from uuid import UUID

import pytest

workspace_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(workspace_root))

from pywidevine.pssh import PSSH

from VibraVid.core.drm import widevine
from VibraVid.core.drm.cdm.remote.decryptlabs import DecryptLabsCdm as RemoteCdmApi
from VibraVid.core.drm.cdm.remote.remote_cdm_api import build_remote_cdm

KID_A, KID_B = "aa" * 16, "bb" * 16
KEY_A, KEY_B = "11" * 16, "22" * 16
WV_PSSH = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[UUID(hex=KID_A)], version=1).dumps()
TEST_HOST = "http://remote-cdm.test"


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload, self.status_code, self.text = payload, status, str(payload)

    def json(self):
        return self._payload


class FakeHttp:
    """Replaces the requests session: answers each POST from a per-path queue and records the calls."""
    def __init__(self, **queues):
        self.queues = {f"/{path}": list(items) for path, items in queues.items()}
        self.calls = []

    def post(self, url, json=None, timeout=None):  # noqa: ARG002
        path = "/" + url.rsplit("/", 1)[1]
        self.calls.append((path, json))
        return FakeResponse(self.queues[path].pop(0))


def _cdm(**queues) -> tuple[RemoteCdmApi, FakeHttp]:
    cdm = RemoteCdmApi(secret="s3cret", host=TEST_HOST, device_name="L3")
    cdm._http = FakeHttp(**queues)
    return cdm, cdm._http


def _cached(*pairs):
    return {"message": "success", "message_type": "cached-keys", "cached_keys": [{"kid": k, "key": v} for k, v in pairs]}


def _challenge():
    return {"message": "success", "message_type": "license-request", "challenge": base64.b64encode(b"CHAL").decode(), "session_id": "api-1"}


def test_cached_keys_that_cover_the_required_kid_skip_the_license():
    cdm, http = _cdm(**{"get-request": [_cached((KID_A, KEY_A))]})
    sid = cdm.open()
    cdm.set_required_kids([KID_A], sid)

    assert cdm.get_license_challenge(sid, PSSH(WV_PSSH)) == b""

    [key] = cdm.get_keys(sid)
    assert key.kid.hex == KID_A and key.key.hex() == KEY_A and key.type == "CONTENT"
    assert key.key_id == key.kid  # PlayReady code reads key_id
    assert len(http.calls) == 1


def test_partial_cache_requests_a_license_and_merges_without_duplicates():
    cdm, http = _cdm(
        **{
            "get-request": [_cached((KID_A, KEY_A)), _challenge()],
            "decrypt-response": [{"message": "success", "keys": [{"kid": KID_A, "key": KEY_A}, {"kid": KID_B, "key": KEY_B}]}],
        }
    )
    sid = cdm.open()
    cdm.set_required_kids([KID_A, KID_B], sid)

    assert cdm.get_license_challenge(sid, PSSH(WV_PSSH)) == b"CHAL"
    assert http.calls[1][1]["get_cached_keys_if_exists"] is False

    cdm.parse_license(sid, b"LICENSE")
    assert sorted(k.kid.hex for k in cdm.get_keys(sid)) == [KID_A, KID_B]
    assert http.calls[2][0] == "/decrypt-response"
    assert http.calls[2][1]["session_id"] == "api-1"


def test_api_error_is_raised_with_details():
    import requests

    cdm, _ = _cdm(**{"get-request": [{"message": "failure", "details": "bad key"}]})
    with pytest.raises(requests.RequestException, match="bad key"):
        cdm.get_license_challenge(cdm.open(), PSSH(WV_PSSH))


def test_playready_needs_pssh_b64_and_parses_key_string():
    cdm = RemoteCdmApi(secret="x", host=TEST_HOST, device_name="SL3")
    assert cdm.is_playready
    with pytest.raises(ValueError, match="set_pssh_b64"):
        cdm._init_data(object(), None)
    assert cdm.parse_keys_response({"keys": f"--key {KID_A}:{KEY_A}\n--key {KID_B}:{KEY_B}"}) == [
        {"kid": KID_A, "key": KEY_A, "type": "CONTENT"},
        {"kid": KID_B, "key": KEY_B, "type": "CONTENT"},
    ]


def test_factory_selects_backend_and_does_not_mutate_config(monkeypatch):
    seen = {}

    class StockRemote:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr("pywidevine.remotecdm.RemoteCdm", StockRemote)

    api_cfg = {"type": "custom_api_1", "secret": "k", "host": TEST_HOST, "device_name": "L1"}
    assert isinstance(build_remote_cdm(api_cfg, "widevine"), RemoteCdmApi)
    assert api_cfg == {"type": "custom_api_1", "secret": "k", "host": TEST_HOST, "device_name": "L1"}

    pr = build_remote_cdm({"type": "custom_api_1", "secret": "k", "host": TEST_HOST, "device_name": "SL3"}, "playready")
    assert pr.is_playready

    wv_cfg = {"device_type": "ANDROID", "host": "http://h", "secret": "s", "device_name": "n"}
    build_remote_cdm(wv_cfg, "widevine")
    assert wv_cfg["device_type"] == "ANDROID"  # the old code replaced this with an enum in place
    assert seen["host"] == "http://h" and "type" not in seen

    with pytest.raises(ValueError, match="device type"):
        build_remote_cdm({"device_type": "TOASTER"}, "widevine")


def test_remote_cdm_wins_over_local_device_and_empty_challenge_skips_license(monkeypatch):
    http = FakeHttp(**{"get-request": [_cached((KID_A, KEY_A))]})
    real_factory = widevine.build_remote_cdm

    def factory(cfg, system):
        cdm = real_factory(cfg, system)
        cdm._http = http
        return cdm

    def no_license_post(*args, **kwargs):
        raise AssertionError("license server must not be contacted when the keys came from the cache")

    monkeypatch.setattr(widevine, "build_remote_cdm", factory)
    monkeypatch.setattr(widevine, "create_client", no_license_post)

    keys = widevine.get_widevine_keys(
        [{"pssh": WV_PSSH, "kid": KID_A, "type": "video"}],
        "https://license.test/wv",
        cdm_device_path="C:/does/not/exist.wvd",
        cdm_remote_api={"type": "custom_api_1", "secret": "k", "host": TEST_HOST, "device_name": "L3"},
    )

    assert keys is not None
    assert keys.get_keys_list() == [f"{KID_A}:{KEY_A}"]


def test_prism_remote_cdm_factory_and_endpoints(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm
    from VibraVid.setup.device_install import remote_cdm_system

    assert remote_cdm_system({"id": "prism"}) == "widevine"
    assert not hasattr(prism_cdm, "DEFAULT_BRIDGE_URL")
    assert not hasattr(prism_cdm, "DOCKER_CONTAINER_NAME")

    calls = []

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):
            calls.append((url, json, dict(self.headers)))
            if url.endswith("/challenge"):
                return FakeResponse({"session_id": "srv-1", "challenge": "Q0hBTA=="}, 200)
            if url.endswith("/parse"):
                return FakeResponse({"status": "ok", "keys": [{"kid": KID_A, "key": KEY_A}]}, 200)
            return FakeResponse({"error": "Not found"}, 404)

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeSession)

    cfg = {"id": "prism", "host": "https://cdm.example.com/", "secret": "tok"}
    cdm = build_remote_cdm(cfg, "widevine")
    assert isinstance(cdm, prism_cdm.PrismCdm)
    assert cdm.host == "https://cdm.example.com"
    assert cdm.secret == "tok"
    assert cfg == {"id": "prism", "host": "https://cdm.example.com/", "secret": "tok"}

    sid = cdm.open()
    cdm.set_service_certificate(sid, None)
    assert cdm.get_license_challenge(sid, PSSH(WV_PSSH)) == b"CHAL"
    cdm.parse_license(sid, b"LIC")
    out = cdm.get_keys(sid)
    cdm.close(sid)

    assert len(out) == 1 and out[0].kid.hex == KID_A and out[0].key.hex() == KEY_A
    assert calls[0][0] == "https://cdm.example.com/challenge"
    assert calls[0][1]["certificate"] is None
    assert calls[0][2]["X-API-Key"] == "tok"
    assert calls[1][0] == "https://cdm.example.com/parse"
    assert calls[1][1]["session_id"] == "srv-1"

    with pytest.raises(ValueError, match="host"):
        build_remote_cdm({"id": "prism", "secret": "tok"}, "widevine")

    with pytest.raises(ValueError, match="does not support system"):
        build_remote_cdm({"id": "prism", "host": "https://cdm.example.com"}, "clearkey")


def test_prism_playready_sl2k_challenge_and_license(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm
    from VibraVid.setup.device_install import remote_cdm_system

    assert remote_cdm_system({"id": "prism_edge", "type": "prism", "scheme": "sl2k"}) == "playready"
    assert remote_cdm_system({"id": "prism_chrome", "backend": "win", "scheme": "l2"}) == "widevine"
    assert prism_cdm.label({"id": "prism_edge", "scheme": "sl2k"}) == "prism_edge SL2K"
    assert prism_cdm.label({"id": "prism"}) == "prism"

    calls = []

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):
            calls.append((url, json))
            if url.endswith("/challenge"):
                return FakeResponse({"session_id": "srv-1", "challenge": "Q0hBTA=="}, 200)
            return FakeResponse({"status": "ok", "keys": [{"kid": KID_A, "key": KEY_A}]}, 200)

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeSession)

    cfg = {"id": "prism_edge", "type": "prism", "host": "https://cdm.example.com", "secret": "tok", "backend": "win", "scheme": "sl2k"}
    cdm = build_remote_cdm(cfg, "playready")
    wrm = '<WRMHEADER version="4.2.0.0"></WRMHEADER>'

    sid = cdm.open()
    assert cdm.get_license_challenge(sid, wrm) == b"CHAL"
    challenge = calls[0][1]
    # a WRM header is sent as its own bytes; PlayReady carries no Widevine certificate, and each call names the device itself
    assert base64.b64decode(challenge["pssh"]) == wrm.encode()
    assert challenge["system"] == "win" and challenge["scheme"] == "sl2k"
    assert "certificate" not in challenge and "session_id" not in challenge

    cdm.parse_license(sid, "<License>xml</License>")
    assert base64.b64decode(calls[1][1]["license"]) == b"<License>xml</License>"
    assert [(k.kid.hex, k.key.hex()) for k in cdm.get_keys(sid)] == [(KID_A, KEY_A)]
    cdm.close(sid)

    # without backend/scheme in the block a PlayReady build still targets the SL2000 device
    bare = build_remote_cdm({"id": "prism", "host": "https://cdm.example.com"}, "playready")
    assert (bare._backend, bare._scheme) == ("win", "sl2k")


def test_prism_server_cache_is_asked_for_and_can_be_refused(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm

    calls = []

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):
            calls.append((url, json))
            return FakeResponse({"from_cache_db": True, "keys": [{"kid": KID_A, "key": KEY_A}, {"kid": KID_B, "key": ""}]}, 200)

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeSession)
    cfg = {"id": "prism", "host": "https://cdm.example.com"}

    cdm = build_remote_cdm(cfg, "widevine")
    sid = cdm.open()
    # served from the server's key cache: no challenge, no license round trip, the keys are ready; a key without value is dropped
    assert cdm.get_license_challenge(sid, PSSH(WV_PSSH)) == b""
    assert calls[0][1]["use_cache"] is True
    assert [(k.kid.hex, k.key.hex()) for k in cdm.get_keys(sid)] == [(KID_A, KEY_A)]
    cdm.parse_license(sid, b"LIC")  # nothing to send: the cached keys stay
    assert len(calls) == 1 and len(cdm.get_keys(sid)) == 1

    # a fresh license (vault cache bypassed) leaves use_cache out, and use_cache = false in the block does too
    cdm.get_license_challenge(sid, PSSH(WV_PSSH), ask_cache=False)
    assert "use_cache" not in calls[1][1]
    off = build_remote_cdm({**cfg, "use_cache": False}, "widevine")
    off.get_license_challenge(off.open(), PSSH(WV_PSSH))
    assert "use_cache" not in calls[2][1]
    cdm.close(sid)

    # a server that does not answer from cache and a session never asked for a challenge
    fresh = build_remote_cdm(cfg, "widevine")
    with pytest.raises(prism_cdm.InvalidSession):
        fresh.parse_license(fresh.open(), b"LIC")


def test_prism_playready_uses_the_pssh_set_for_the_session(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm

    calls = []

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):
            calls.append(json)
            return FakeResponse({"session_id": "srv-1", "challenge": "Q0hBTA=="}, 200)

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeSession)
    pr = build_remote_cdm({"id": "prism_edge", "type": "prism", "host": "https://cdm.example.com", "scheme": "sl2k"}, "playready")
    sid = pr.open()
    pr.set_pssh_b64("UFNTSA==", sid)
    pr.get_license_challenge(sid, '<WRMHEADER version="4.2.0.0"></WRMHEADER>')
    assert calls[0]["pssh"] == "UFNTSA=="  # the whole PSSH box, which the server needs to know the key ids

    with pytest.raises(prism_cdm.InvalidSession):
        pr.set_pssh_b64("UFNTSA==", b"unknown-session")


def test_remote_client_is_picked_from_the_block_id():
    from VibraVid.core.drm.cdm.remote.remote_cdm_api import load_remote_client
    from VibraVid.setup.device_install import remote_cdm_system

    assert load_remote_client({"id": "decryptlabs"}).__name__.endswith(".decryptlabs")
    assert load_remote_client({"id": "Prism"}).__name__.endswith(".prism")
    assert load_remote_client({"id": "prism_chrome"}).__name__.endswith(".prism")
    assert load_remote_client({"id": "prism_edge"}).__name__.endswith(".prism")
    assert load_remote_client({"id": "prism_safari"}).__name__.endswith(".prism")
    assert load_remote_client({"id": "second_account", "type": "decryptlabs"}).__name__.endswith(".decryptlabs")
    assert load_remote_client({"type": "custom_api_1"}).__name__.endswith(".decryptlabs")  # old alias
    assert load_remote_client({"id": "my_widevine"}) is None
    assert load_remote_client({"id": "remote_cdm_api"}) is None
    assert load_remote_client({"id": "../etc/passwd"}) is None
    assert load_remote_client({}) is None

    assert remote_cdm_system({"id": "decryptlabs", "device_name": "ChromeCDM"}) == "widevine"
    assert remote_cdm_system({"id": "decryptlabs", "device_name": "SL3"}) == "playready"
    assert remote_cdm_system({"id": "my_widevine", "device_type": "ANDROID"}) == "widevine"
    assert remote_cdm_system({"id": "my_playready", "device_name": "public"}) == "playready"


def test_decryptlabs_built_from_id_without_type():
    cdm = build_remote_cdm({"id": "decryptlabs", "secret": "k", "host": TEST_HOST, "device_name": "L1"}, "widevine")
    assert isinstance(cdm, RemoteCdmApi) and not cdm.is_playready

    pr = build_remote_cdm({"id": "decryptlabs", "secret": "k", "host": TEST_HOST, "device_name": "SL3"}, "playready")
    assert pr.is_playready


def test_scheme_is_sent_to_the_provider_and_device_name_is_its_old_alias():
    for kwargs, expected in (({"scheme": "L1"}, "L1"), ({"device_name": "L2"}, "L2"), ({"scheme": "L3", "device_name": "L1"}, "L3"), ({}, "ChromeCDM")):
        cdm = RemoteCdmApi(secret="s", host=TEST_HOST, **kwargs)
        assert cdm.scheme == expected and cdm.device_name == expected
        assert not cdm.is_playready

    assert RemoteCdmApi(secret="s", host=TEST_HOST, scheme="SL3").is_playready

    cdm = RemoteCdmApi(secret="s", host=TEST_HOST, scheme="L1")
    cdm._http = FakeHttp(**{"get-request": [_challenge()]})
    sid = cdm.open()
    cdm.get_license_challenge(sid, PSSH(WV_PSSH))
    assert cdm._http.calls[0][1]["scheme"] == "L1"


def test_identity_helpers_use_id_and_scheme_not_device_name():
    from VibraVid.core.drm.cdm.remote.remote_cdm_api import remote_label
    from VibraVid.setup.device_install import describe_remote_cdm, remote_cdm_system

    assert remote_label({"id": "decryptlabs", "scheme": "L3"}) == "decryptlabs L3"
    assert remote_label({"id": "prism"}) == "prism"
    assert remote_label({"device_name": "legacy"}) == "legacy"
    assert remote_label({}) == "?"

    assert remote_cdm_system({"id": "decryptlabs", "scheme": "SL3"}) == "playready"
    assert remote_cdm_system({"id": "decryptlabs", "scheme": "L1"}) == "widevine"
    assert remote_cdm_system({"id": "prism"}) == "widevine"  # no device_name needed

    assert describe_remote_cdm({"id": "prism"}) == {"name": "prism", "type": "CHROME", "security_level": None}
    assert describe_remote_cdm({"id": "decryptlabs", "scheme": "L1"}) == {"name": "L1", "type": "ANDROID", "security_level": 1}
    assert describe_remote_cdm({"id": "decryptlabs", "scheme": "ChromeCDM"})["type"] == "CHROME"
    assert describe_remote_cdm({"id": "decryptlabs", "scheme": "SL3"})["security_level"] == 3000


def test_prism_live_service_cert_negotiation_over_license_url(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm

    cdm_calls = []
    lic_posts = []

    class FakeCdmSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):
            cdm_calls.append((url, json))
            if url.endswith("/challenge"):
                if "certificate" not in json:
                    return FakeResponse({"session_id": "s-1", "challenge": base64.b64encode(b"\x08\x04").decode()}, 200)
                assert json["certificate"] == base64.b64encode(b"NAGRA-CERT").decode()
                return FakeResponse({"session_id": "s-1", "challenge": base64.b64encode(b"ENC-CHAL").decode()}, 200)
            if url.endswith("/parse"):
                return FakeResponse({"status": "ok", "keys": [{"kid": KID_A, "key": KEY_A}]}, 200)
            return FakeResponse({}, 404)

    class FakeLicenseClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, data=None):
            lic_posts.append((url, data))
            if data == b"\x08\x04":
                return type("R", (), {"status_code": 200, "headers": {}, "content": b"NAGRA-CERT"})()
            return type("R", (), {"status_code": 200, "headers": {}, "content": b"NAGRA-LIC"})()

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeCdmSession)
    monkeypatch.setattr(widevine, "create_client", lambda headers=None: FakeLicenseClient())

    keys = widevine.get_widevine_keys(
        [{"pssh": WV_PSSH, "kid": KID_A, "type": "video"}],
        "https://license.test/nagra",
        cdm_remote_api={"id": "prism", "host": "https://cdm.example.com", "secret": "tok"},
    )
    assert keys is not None and keys.get_keys_list() == [f"{KID_A}:{KEY_A}"]
    assert lic_posts == [("https://license.test/nagra", b"\x08\x04"), ("https://license.test/nagra", b"ENC-CHAL")]
    # the certificate probe is sent to the license server only: the CDM gets the real challenge and the license
    assert [url.rsplit("/", 1)[-1] for url, _ in cdm_calls] == ["challenge", "parse"]
    assert cdm_calls[0][1]["certificate"] == base64.b64encode(b"NAGRA-CERT").decode()


def test_prism_fairplay_remote_cdm_factory_and_endpoints(monkeypatch):
    from VibraVid.core.drm.cdm.remote import prism as prism_cdm
    from VibraVid.core.drm.cdm.remote.remote_cdm_api import load_remote_client, remote_label
    from VibraVid.setup.device_install import describe_remote_cdm, remote_cdm_system

    cfg = {
        "id": "prism_safari",
        "host": "https://prism.example.com/",
        "secret": "fp-tok",
        "backend": "mac",
        "scheme": "fr",
    }
    assert load_remote_client(cfg).__name__.endswith(".prism")
    assert load_remote_client({"id": "my_fp", "type": "prism", "scheme": "fr"}).__name__.endswith(".prism")
    assert remote_cdm_system(cfg) == "fairplay"
    assert remote_cdm_system({"id": "my_fp", "type": "prism", "scheme": "fr"}) == "fairplay"
    assert remote_label(cfg) == "prism_safari FR"
    assert describe_remote_cdm(cfg) == {"name": "prism", "type": "FAIRPLAY", "security_level": None}

    calls = []

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def post(self, url, json=None, timeout=None):  # noqa: ARG002
            calls.append(("POST", url, json, dict(self.headers)))
            if url.endswith("/spc"):
                return FakeResponse({"status": "ok", "session_id": "fp-1", "spc": base64.b64encode(b"SPC").decode()}, 200)
            if url.endswith("/ckc"):
                return FakeResponse({"status": "ok", "key": KEY_A, "iv": KEY_B, "verified": True}, 200)
            return FakeResponse({"detail": "Not found"}, 404)

        def delete(self, url, timeout=None):  # noqa: ARG002
            calls.append(("DELETE", url, None, dict(self.headers)))
            return FakeResponse({"status": "ok", "released": True}, 200)

    monkeypatch.setattr(prism_cdm.requests, "Session", FakeSession)

    cdm = build_remote_cdm(cfg, "fairplay")
    assert isinstance(cdm, prism_cdm.PrismFairPlayCdm)
    assert cdm.host == "https://prism.example.com"

    sid = cdm.open()
    cdm.set_certificate(sid, b"CERT")
    spc = cdm.get_spc(sid, b"skd://asset")
    assert spc == b"SPC"
    key_b, iv_b = cdm.unpack_ckc(sid, b"CKC", kid=KID_A)
    assert key_b.hex() == KEY_A and iv_b.hex() == KEY_B
    [fp_key] = cdm.get_keys(sid)
    assert fp_key.kid.hex == KID_A and fp_key.key.hex() == KEY_A and fp_key.iv.hex() == KEY_B
    cdm.close(sid)

    assert calls[0][0] == "POST" and calls[0][1] == "https://prism.example.com/spc"
    assert calls[0][3]["X-API-Key"] == "fp-tok"
    assert calls[1][0] == "POST" and calls[1][1] == "https://prism.example.com/ckc"
    assert calls[1][2]["session_id"] == "fp-1"

    p_wv = {"id": "prism_chrome", "host": "https://prism.example.com", "secret": "tok", "backend": "win", "scheme": "l2"}
    p_pr = {"id": "prism_edge", "host": "https://prism.example.com", "secret": "tok", "backend": "win", "scheme": "sl2k"}
    assert remote_cdm_system(p_wv) == "widevine" and remote_label(p_wv) == "prism_chrome"
    assert remote_cdm_system(p_pr) == "playready" and remote_label(p_pr) == "prism_edge SL2K"
    assert isinstance(build_remote_cdm(p_wv, "widevine"), prism_cdm.PrismCdm)
    assert isinstance(build_remote_cdm(p_pr, "playready"), prism_cdm.PrismCdm)


def test_fairplay_pssh_synthesis_and_tenc_iv_extraction():
    from VibraVid.core.drm.system import DRMType, _DRMSystems
    from VibraVid.core.manifest.stream import DRMInfo

    skd = "skd://itunes.apple.com/p1279078304/c6"
    kid = "43fa5568966e9c41f2ba30995bb28c6e"

    # v1 FairPlay PSSH box carries KID + skd URI and parses cleanly in pywidevine & DRMInfo
    pssh_v1 = _DRMSystems.build_fairplay_pssh(skd, kid)
    assert _DRMSystems.extract_skd_from_fairplay_pssh(pssh_v1) == skd
    parsed = PSSH(pssh_v1)
    assert parsed.version == 1
    assert parsed.system_id == UUID(hex=_DRMSystems.FAIRPLAY)
    assert [k.hex for k in parsed.key_ids] == [kid]
    assert parsed.init_data == skd.encode("utf-8")

    info = DRMInfo()
    info.set_pssh(pssh_v1)
    assert info.get_pssh_for(DRMType.FAIRPLAY) == pssh_v1

    # v0 fallback when KID is absent
    pssh_v0 = _DRMSystems.build_fairplay_pssh(skd)
    assert _DRMSystems.extract_skd_from_fairplay_pssh(pssh_v0) == skd
    assert PSSH(pssh_v0).version == 0

    # MP4 tenc default_constant_IV extraction (cbcs multi-stsd)
    def _box(fourcc: bytes, payload: bytes) -> bytes:
        return (8 + len(payload)).to_bytes(4, "big") + fourcc + payload

    iv1 = bytes.fromhex("01fd9a7b55fb7021ec2a7421e38a21f7")
    iv2 = bytes.fromhex(kid)
    tenc1 = _box(b"tenc", b"\x01\x00\x00\x00\x00\x00\x01\x00" + b"\x00" * 16 + b"\x10" + iv1)
    tenc2 = _box(b"tenc", b"\x01\x00\x00\x00\x00\x00\x01\x00" + b"\x00" * 16 + b"\x10" + iv2)
    enca1 = _box(b"enca", b"\x00" * 28 + _box(b"sinf", _box(b"schi", tenc1)))
    enca2 = _box(b"enca", b"\x00" * 28 + _box(b"sinf", _box(b"schi", tenc2)))
    stsd = _box(b"stsd", b"\x00\x00\x00\x00\x00\x00\x00\x02" + enca1 + enca2)
    moov = _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"minf", _box(b"stbl", stsd)))))
    assert _DRMSystems.extract_tenc_constant_ivs(moov) == [iv1.hex(), iv2.hex()]


