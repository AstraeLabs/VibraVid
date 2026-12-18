# 08.12.26
# ruff: noqa: E402

"""``-i <service> --login [TYPE]`` / ``--logout``: the service's ``interactive_login()`` / ``logout()`` hooks (as 'Log in / pair
device' and 'Log out' in the GUI/TUI), with a generic logout for services without one: saved sessions removed from ``.cache``."""

import sys
from pathlib import Path
from types import SimpleNamespace

repo_root = Path(__file__).resolve().parents[2]
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

import pytest

from VibraVid.cli import run
from VibraVid.services._base import site_extra_args
from VibraVid.services._base.site_extra_args import SiteLoginError, run_site_login, run_site_logout


class _Lazy:
    def __init__(self, module):
        self.module = module

    def get_module(self):
        return self.module


@pytest.fixture
def service(monkeypatch):
    """One fake service 'svc'; its module attributes are what each test sets."""
    module = SimpleNamespace()
    saved: dict = {"active": "tv", "cleared": [], "has_files": True}

    def clear_service(site):
        saved["cleared"].append(site)
        saved["active"] = None
        saved["has_files"] = False
        return 2

    def set_active_login(site, kind):
        saved["active"] = kind

    monkeypatch.setattr(site_extra_args, "load_search_functions", lambda: {"svc_search": _Lazy(module)})
    monkeypatch.setattr(site_extra_args, "resolve_persisted_site_options", lambda site: {"country": "it"})
    monkeypatch.setattr(site_extra_args, "service_meta", lambda site: {"label": "Svc TV"})
    monkeypatch.setattr(site_extra_args.disk_cache, "clear_service", clear_service)
    monkeypatch.setattr(site_extra_args.disk_cache, "get_active_login", lambda site: saved["active"])
    monkeypatch.setattr(site_extra_args.disk_cache, "set_active_login", set_active_login)
    monkeypatch.setattr(site_extra_args.disk_cache, "has_service_files", lambda site: saved["has_files"])
    monkeypatch.setattr(site_extra_args.context_tracker, "site_options", None)
    return module, saved


def test_login_runs_the_interactive_login_hook(service):
    module, _ = service
    calls = []
    module.interactive_login = lambda: calls.append("paired")

    assert run_site_login("svc") is True  # a hook that returns None succeeded
    assert calls == ["paired"]


def test_login_type_goes_to_a_hook_that_takes_it(service):
    module, _ = service
    calls = []
    module.interactive_login = lambda kind=None: calls.append(kind) or True

    assert run_site_login("svc", "phone") is True
    assert calls == ["phone"]


def test_login_type_is_refused_by_a_single_login_service(service):
    module, _ = service
    module.interactive_login = lambda: True

    with pytest.raises(SiteLoginError, match="Svc TV has a single login"):
        run_site_login("svc", "phone")


def test_login_without_hook_points_to_login_toml(service):
    with pytest.raises(SiteLoginError, match=r"Svc TV has no device pairing.*\[svc\] section"):
        run_site_login("svc")


def test_login_availability_sees_the_options_of_this_run(service, monkeypatch):
    module, _ = service
    seen = []
    module.interactive_login = lambda: True
    module.interactive_login_available = lambda options: seen.append(dict(options)) or options.get("country") == "it"
    monkeypatch.setattr(site_extra_args.context_tracker, "site_options", {"country": "es"})

    with pytest.raises(SiteLoginError, match="no interactive login with these options"):
        run_site_login("svc")
    assert seen == [{"country": "es"}]  # --country of this run beats login.toml's args


def test_login_reports_a_declined_login(service):
    module, _ = service
    module.interactive_login = lambda: False

    assert run_site_login("svc") is False


def test_logout_uses_the_service_hook(service):
    module, saved = service
    module.logout = lambda: True

    assert run_site_logout("svc") is True
    assert saved["cleared"] == [] and saved["active"] is None


def test_generic_logout_clears_cached_sessions(service):
    _, saved = service

    assert run_site_logout("svc") is True
    assert saved["cleared"] == ["svc"]
    assert saved["active"] is None
    assert site_extra_args.get_site_session_info("svc") == {
        "active_login": None,
        "has_session": False,
        "can_logout": False,
    }


def test_session_info_reports_active_login(service):
    info = site_extra_args.get_site_session_info("svc")
    assert info == {"active_login": "tv", "has_session": True, "can_logout": True}


def test_session_info_ignores_non_login_cache_on_cookie_only_service(service):
    _, saved = service
    saved["active"] = None
    saved["has_files"] = True  # e.g. chrome_stable_version.json on a cookie-only service

    assert site_extra_args.get_site_session_info("svc") == {
        "active_login": None,
        "has_session": False,
        "can_logout": False,
    }


# ── CLI ──────────────────────────────────────────────────────────────────────

def _args(site="svc", login=None, logout=False):
    return SimpleNamespace(site=site, login=login, logout=logout, clear=False)


def test_login_and_logout_require_a_service():
    assert run.clear_args_error(_args(site=None, login="")) is not None
    assert run.clear_args_error(_args(site=None, logout=True)) is not None
    assert run.clear_args_error(_args(login="")) is None
    assert run.clear_args_error(_args(site=None)) is None


def test_cli_does_nothing_without_the_flags():
    assert run.handle_service_login(_args(), "svc") is None


def test_cli_logout_then_login(monkeypatch):
    calls = []
    monkeypatch.setattr(run, "run_site_logout", lambda site: calls.append(("logout", site)) or True)
    monkeypatch.setattr(run, "run_site_login", lambda site, kind=None: calls.append(("login", site, kind)) or True)

    assert run.handle_service_login(_args(login="tv", logout=True), "svc") is True
    assert calls == [("logout", "svc"), ("login", "svc", "tv")]

    calls.clear()
    assert run.handle_service_login(_args(login=""), "svc") is True
    assert calls == [("login", "svc", None)]  # bare --login: no type


def test_cli_errors_exit_false(monkeypatch):
    def refuse(site, kind=None):
        raise SiteLoginError("no login here")

    def broken(site, kind=None):
        raise RuntimeError("network down")

    monkeypatch.setattr(run, "run_site_login", refuse)
    assert run.handle_service_login(_args(login=""), "svc") is False

    monkeypatch.setattr(run, "run_site_login", broken)
    assert run.handle_service_login(_args(login=""), "svc") is False

    assert run.handle_service_login(_args(site="nope", login=""), None) is False  # unknown -i
