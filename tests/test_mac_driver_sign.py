"""ISS-041: on a Mac, Prism patches the chromedriver itself, ad-hoc signs it,
and only then hands it to undetected-chromedriver, because uc's byte patch
breaks the signature and macOS kills the driver (exit -9).

This machine is not a Mac: sys.platform, codesign and uc.Chrome are faked;
uc's real Patcher patches a fake driver file. Run with HOME set to a sandbox:
  HOME=/some/sandbox .venv/bin/python -m pytest tests/test_mac_driver_sign.py
"""
import os
import subprocess
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import automation as AU   # noqa: E402

real_uc = pytest.importorskip("undetected_chromedriver")

KILLED = ("Message: Service /x/chromedriver unexpectedly exited. "
          "Status code was: -9")


class _Drv:
    def set_page_load_timeout(self, _):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A fake driver on disk, a fake uc whose Chrome() records what the
    driver file looked like at launch, and a recording subprocess.run."""
    drv = tmp_path / "chromedriver"
    drv.write_bytes(b"\xcf\xfa\xed\xfe head {window.cdc_adoQpoasnfa76pfcZLmcfl;} tail")
    events = []

    class Patcher(real_uc.Patcher):
        data_path = str(tmp_path / "uc-data")

    def chrome(**kw):
        path = kw.get("driver_executable_path")
        patched = bool(path) and b"undetected chromedriver" in open(path, "rb").read()
        events.append(("launch", path, patched))
        if fail["launch"]:
            raise RuntimeError(fail["launch"])
        return _Drv()

    fail = {"launch": None}
    fake_uc = types.SimpleNamespace(Patcher=Patcher, Chrome=chrome,
                                    ChromeOptions=real_uc.ChromeOptions)
    monkeypatch.setitem(sys.modules, "undetected_chromedriver", fake_uc)

    def run(cmd, **kw):
        if cmd and cmd[0] == "/usr/bin/codesign":
            patched = b"undetected chromedriver" in open(cmd[-1], "rb").read()
            events.append(("codesign", list(cmd), patched, kw.get("timeout")))
            if fail.get("codesign") == "missing":
                raise FileNotFoundError(cmd[0])
            rc = 1 if fail.get("codesign") == "rc" else 0
            return subprocess.CompletedProcess(cmd, rc, "", "bad sig" if rc else "")
        raise AssertionError(f"unexpected subprocess {cmd}")

    monkeypatch.setattr(AU.subprocess, "run", run)
    for name in ("seed_profile", "_clear_profile_locks", "_prune_preferences",
                 "_ensure_session_restore", "_reset_to_blank_tab",
                 "_refuse_intel_fallback"):
        monkeypatch.setattr(AU, name, lambda *a, **k: None)
    monkeypatch.setattr(AU, "profile_is_seeded", lambda: True)
    monkeypatch.setattr(AU, "_release_profile", lambda: 0)
    monkeypatch.setattr(AU, "detect_chrome_version", lambda: 158)
    monkeypatch.setattr(AU, "_uc_cache_dir", lambda: str(tmp_path / "none"))
    monkeypatch.setattr(AU, "_apple_silicon_driver", lambda v=None: str(drv))
    monkeypatch.setattr(AU, "_driver_has_live_tab", lambda d: True)
    monkeypatch.setattr(AU, "_CHROME_BINARIES", [])
    monkeypatch.setattr(AU, "PROFILE_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(AU.time, "sleep", lambda s: None)
    return types.SimpleNamespace(drv=str(drv), events=events, fail=fail)


def test_darwin_signs_patched_driver_before_launch(env, monkeypatch):
    monkeypatch.setattr(AU.sys, "platform", "darwin")
    AU._setup_chrome_driver()
    sign, launch = env.events
    assert sign[0] == "codesign"
    assert sign[1] == ["/usr/bin/codesign", "--force", "--sign", "-", env.drv]
    assert sign[2] is True, "signed before the bytes were patched"
    assert sign[3], "codesign runs without a timeout"
    assert launch == ("launch", env.drv, True)


@pytest.mark.parametrize("plat", ["linux", "win32"])
def test_never_signs_off_mac(env, monkeypatch, plat):
    monkeypatch.setattr(AU.sys, "platform", plat)
    AU._setup_chrome_driver()
    assert [e[0] for e in env.events] == ["launch"]
    # Off a Mac Prism leaves patching to uc, as before.
    assert env.events[0][2] is False


@pytest.mark.parametrize("how", ["missing", "rc"])
def test_codesign_failure_does_not_raise(env, monkeypatch, how):
    monkeypatch.setattr(AU.sys, "platform", "darwin")
    env.fail["codesign"] = how
    warned = []
    monkeypatch.setattr(AU.ui, "warn", lambda m, *a, **k: warned.append(m))
    assert AU._setup_chrome_driver() is not None
    assert [e[0] for e in env.events] == ["codesign", "launch"]
    assert any("couldn't sign the browser driver" in w for w in warned)


def test_killed_driver_message_on_mac(env, monkeypatch):
    monkeypatch.setattr(AU.sys, "platform", "darwin")
    env.fail["launch"] = KILLED
    monkeypatch.setattr(AU.ui, "warn", lambda *a, **k: None)
    with pytest.raises(RuntimeError) as ei:
        AU._setup_chrome_driver()
    msg = str(ei.value)
    assert "macOS stopped the browser driver" in msg
    assert "version mismatch" not in msg
    # Both attempts signed first.
    assert [e[0] for e in env.events] == ["codesign", "launch"] * 2


def test_killed_by_macos_only_on_darwin(monkeypatch):
    monkeypatch.setattr(AU.sys, "platform", "darwin")
    assert AU._killed_by_macos(KILLED)
    assert AU._killed_by_macos("unexpectedly exited. Status code was: 137")
    assert not AU._killed_by_macos("Status code was: -95")
    assert not AU._killed_by_macos("session not created")
    monkeypatch.setattr(AU.sys, "platform", "linux")
    assert not AU._killed_by_macos(KILLED)
