import stat
from pathlib import Path

import pytest

from offgit.config import Config, ServerConfig, dump_config, load_config, save_config
from offgit.errors import ConfigError
from offgit.local_state import FileBase
from offgit.reconcile import Kind, Observation, Remote, classify, make_plan

A, B, C = "a" * 64, "b" * 64, "c" * 64


def test_config_roundtrip_and_permissions(tmp_path: Path) -> None:
    cfg = Config(
        server=ServerConfig(host="pi5", user="offgit", port=2222, identity_file="~/.ssh/k"),
        host_aliases={"github-work": "github.com"},
        device_name="ws",
    )
    path = save_config(cfg, tmp_path / "c" / "config.toml")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = load_config(path)
    assert loaded.server is not None and loaded.server.port == 2222
    assert loaded.host_aliases == {"github-work": "github.com"}
    assert "password" not in dump_config(cfg).lower()


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "a b", "a;b", "$(id)", "", "a..b"])
def test_host_injection_rejected(host: str) -> None:
    with pytest.raises(ConfigError):
        ServerConfig(host=host).validate()


@pytest.mark.parametrize(
    "kw",
    [
        {"user": "-l"},
        {"user": "a b"},
        {"port": 0},
        {"identity_file": "-i"},
        {"server_binary": "offgitd"},
        {"server_binary": "/opt/x; rm -rf /"},
        {"server_binary": "/opt/../bin/sh"},
    ],
)
def test_server_options_rejected(kw) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigError):
        ServerConfig(host="pi5", **kw).validate()


def test_unknown_config_keys_rejected(tmp_path: Path) -> None:
    p = tmp_path / "c.toml"
    p.write_text('[server]\nhost = "pi5"\npassword = "x"\n')
    with pytest.raises(ConfigError):
        load_config(p)


def test_stall_timeout_is_written_only_when_changed(tmp_path: Path) -> None:
    cfg = Config(server=ServerConfig(host="pi5"))
    assert "stall_timeout" not in dump_config(cfg)  # older clients reject the key
    assert cfg.sanitized()["server"]["stall_timeout"] == 60
    assert cfg.server is not None
    cfg.server.stall_timeout = 15
    loaded = load_config(save_config(cfg, tmp_path / "config.toml"))
    assert loaded.server is not None and loaded.server.stall_timeout == 15
    for bad in (0, 3601, True, "60"):
        with pytest.raises(ConfigError):
            ServerConfig(host="pi5", stall_timeout=bad).validate()  # type: ignore[arg-type]


def obs(sha: str | None) -> Observation:
    return Observation("f", exists=sha is not None, sha256=sha)


def rem(sha: str, registered: bool = True) -> Remote:
    return Remote("f", sha, 1, registered)


@pytest.mark.parametrize(
    ("base", "local", "remote", "kind"),
    [
        (A, A, A, Kind.IN_SYNC),
        (A, B, B, Kind.IN_SYNC),
        (A, B, A, Kind.LOCAL_AHEAD),
        (A, A, B, Kind.REMOTE_AHEAD),
        (A, B, C, Kind.CONFLICT),
        (A, None, A, Kind.MISSING),
        (A, None, B, Kind.MISSING),
        (None, None, A, Kind.MISSING),
        (None, A, A, Kind.IN_SYNC),
        (None, B, A, Kind.CONFLICT),
    ],
)
def test_classify_table(base, local, remote, kind) -> None:  # type: ignore[no-untyped-def]
    fb = FileBase(base) if base else None
    assert classify("f", fb, obs(local), rem(remote)).kind is kind


def test_unregistered() -> None:
    assert classify("f", FileBase(A), obs(A), rem(A, False)).kind is Kind.UNREGISTERED
    assert classify("f", FileBase(A), obs(B), rem(A, False)).kind is Kind.UNREGISTERED_MODIFIED
    assert classify("f", FileBase(A), obs(None), None).kind is Kind.UNREGISTERED


def test_unsafe_beats_everything() -> None:
    o = Observation("f", exists=True, sha256=A, unsafe="symlink")
    assert classify("f", FileBase(A), o, rem(A)).kind is Kind.UNSAFE


def test_plan_directions() -> None:
    ahead = classify("f", FileBase(A), obs(B), rem(A))
    behind = classify("f", FileBase(A), obs(A), rem(B))
    push = make_plan([ahead, behind], direction="push")
    assert push.uploads == [ahead] and push.skipped == [behind] and not push.downloads
    pull = make_plan([ahead, behind], direction="pull")
    assert pull.downloads == [behind] and pull.skipped == [ahead]
    sync = make_plan([ahead, behind], direction="sync")
    assert sync.uploads == [ahead] and sync.downloads == [behind]


def test_plan_conflict_blocks_unless_named() -> None:
    c = classify("f", FileBase(A), obs(B), rem(C))
    assert make_plan([c], direction="push").blocked
    p = make_plan([c], direction="push", prefer_local={"f"})
    assert not p.blocked and p.uploads == [c] and p.forced == [c]
    assert make_plan([c], direction="pull", prefer_local={"f"}).blocked
