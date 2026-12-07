"""Opt-in pytest plugin for local runs on Windows: `pytest -p tests.winsock`.

asyncio on Windows builds its event loop on an AF_INET socketpair, which the Home Assistant test plugin's socket block
refuses, so every HA-level test errors before it starts. This re-enables sockets around fixture setup. CI runs on Linux
and does not load it.
"""

import sys
import types

if sys.platform == "win32" and "fcntl" not in sys.modules:
    # Home Assistant's runner imports fcntl (POSIX only) for its single-instance lock. Tests never take that lock,
    # so a stand-in with no-op flock is enough to let the test plugin import on Windows.
    _fcntl = types.ModuleType("fcntl")
    _fcntl.LOCK_SH, _fcntl.LOCK_EX, _fcntl.LOCK_NB, _fcntl.LOCK_UN = 1, 2, 4, 8
    _fcntl.flock = lambda *args, **kwargs: None
    sys.modules["fcntl"] = _fcntl

if sys.platform == "win32" and "resource" not in sys.modules:
    # Same story for the open-file limit helper, which imports resource (POSIX only).
    _resource = types.ModuleType("resource")
    _resource.RLIMIT_NOFILE = 7
    _resource.RLIM_INFINITY = -1
    _resource.getrlimit = lambda _which: (8192, 8192)
    _resource.setrlimit = lambda _which, _limits: None
    sys.modules["resource"] = _resource

import pytest  # noqa: E402
import pytest_socket  # noqa: E402


@pytest.hookimpl(trylast=True)
def pytest_runtest_setup(item):
    pytest_socket.enable_socket()


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    pytest_socket.enable_socket()
    yield
