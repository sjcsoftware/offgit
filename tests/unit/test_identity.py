import pytest

from offgit.errors import IdentityError
from offgit.identity import (
    canonicalize,
    identity_from_url,
    project_key,
    redact_url,
    validate_canonical,
)

GH = "github.com/reflopai/reflop"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/reflopai/reflop.git",
        "https://github.com/reflopai/reflop/",
        "https://github.com/reflopai/reflop",
        "git@github.com:reflopai/reflop.git",
        "ssh://git@github.com/reflopai/reflop.git",
        "ssh://git@github.com:22/reflopai/reflop.git",
        "https://GitHub.com/ReflopAI/Reflop.git",
        "https://user:secret-token@github.com/reflopai/reflop.git",
        "github.com:reflopai/reflop",
    ],
)
def test_github_equivalence(url: str) -> None:
    assert canonicalize(url) == GH


def test_project_key_is_versioned_sha256() -> None:
    import hashlib

    assert project_key(GH) == hashlib.sha256(b"offgit:v1:" + GH.encode()).hexdigest()
    assert identity_from_url("git@github.com:reflopai/reflop.git").project_id == project_key(GH)


def test_fork_and_distinct_hosts_do_not_collide() -> None:
    assert canonicalize("git@github.com:someone/reflop.git") != GH
    assert canonicalize("https://gitlab.com/reflopai/reflop.git") == "gitlab.com/reflopai/reflop"
    assert canonicalize("https://gitlab.com/reflopai/reflop.git") != GH


def test_generic_host_preserves_path_case() -> None:
    a = canonicalize("https://git.example.com/Team/Repo.git")
    b = canonicalize("https://git.example.com/team/repo.git")
    assert a == "git.example.com/Team/Repo"
    assert a != b
    assert canonicalize("git@GIT.example.com:Team/Repo.git") == a


def test_generic_subgroups_and_ssh_equivalence() -> None:
    assert (
        canonicalize("ssh://git@gitlab.example.com/a/b/c.git")
        == canonicalize("git@gitlab.example.com:a/b/c")
        == "gitlab.example.com/a/b/c"
    )


def test_ports_are_namespaced() -> None:
    https_port = canonicalize("https://git.example.com:8443/a/b.git")
    ssh_port = canonicalize("ssh://git@git.example.com:8443/a/b.git")
    assert https_port == "https://git.example.com:8443/a/b"
    assert ssh_port == "ssh://git.example.com:8443/a/b"
    assert https_port != ssh_port != canonicalize("https://git.example.com/a/b")
    assert canonicalize("https://git.example.com:443/a/b") == "git.example.com/a/b"


def test_alias_is_not_assumed_but_can_be_mapped() -> None:
    assert canonicalize("git@github-work:reflopai/reflop.git") == "github-work/reflopai/reflop"
    assert canonicalize("git@github-work:reflopai/reflop.git", {"github-work": "github.com"}) == GH


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/home/me/repo.git",
        "./repo",
        "../repo",
        "~/repo",
        "file:///home/me/repo.git",
        "http://github.com/a/b.git",
        "git://github.com/a/b.git",
        "ext::ssh -o x host",
        "https://github.com/a/b?x=1",
        "https://github.com/a/b#frag",
        "https://github.com/a%2Fb/c",
        "https://github.com/a/b/c",
        "https://github.com/a",
        "https://github.com/../b",
        "https://github.com//b",
        "https://[::1]/a/b",
        "https://github.com:0/a/b",
        "https://git hub.com/a/b",
        "https://github.com/a/b\n",
        "git@host:~user/repo.git",
        "https://exa_mple.com/a/b",
        "https://gïthub.com/a/b",
        "https://host./a/b",
    ],
)
def test_rejects_malformed(url: str) -> None:
    with pytest.raises(IdentityError):
        canonicalize(url)


def test_redaction() -> None:
    assert "secret" not in redact_url("https://user:secret@github.com/a/b.git")
    assert redact_url("git@github.com:a/b.git") == "***@github.com:a/b.git"


@pytest.mark.parametrize(
    "canonical",
    [GH, "git.example.com/Team/Repo", "https://git.example.com:8443/a/b", "ssh://h.example:2222/x"],
)
def test_validate_canonical_accepts(canonical: str) -> None:
    validate_canonical(canonical)


@pytest.mark.parametrize(
    "canonical",
    [
        "github.com/ReflopAI/reflop",
        "github.com/a/b/c",
        "https://h.example:443/a",
        "h.example/a.git",
        "H.example/a",
        "h.example/../a",
        "h.example",
        "",
    ],
)
def test_validate_canonical_rejects(canonical: str) -> None:
    with pytest.raises(IdentityError):
        validate_canonical(canonical)
