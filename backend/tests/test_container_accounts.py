import os
import subprocess

import pytest

from autoeval.planning.container_accounts import account_file, prepare


@pytest.mark.parametrize("uid,gid", [(1008, 1008), (2731, 4082)])
def test_image_accounts_preserved_and_missing_ids_added_once(uid, gid):
    passwd = f"autoeval-{uid}:x:23:24:existing:/home/existing:/bin/sh".encode()
    group = f"autoeval-{gid}:x:24:existing".encode()
    mapped_user = account_file(passwd, "passwd", uid, gid)
    mapped_group = account_file(group, "group", uid, gid)
    assert (
        mapped_user
        == passwd + f"\nautoeval-{uid}-:x:{uid}:{gid}:AutoEval:/tmp:/bin/false\n".encode()
    )
    assert mapped_group == group + f"\nautoeval-{gid}-:x:{gid}:\n".encode()
    assert account_file(mapped_user, "passwd", uid, gid) == mapped_user
    assert account_file(mapped_group, "group", uid, gid) == mapped_group
    assert account_file(b"runner:x:2731:24::/:/bin/sh", "passwd", 2731, gid) == (
        b"runner:x:2731:24::/:/bin/sh"
    )
    assert account_file(b"staff:x:4082:\n", "group", uid, 4082) == b"staff:x:4082:\n"


@pytest.mark.skipif(os.name != "posix", reason="SSH 节点使用 POSIX 文件权限和目录锁")
def test_failed_extraction_can_retry_and_completed_pair_is_reused(tmp_path, monkeypatch):
    uid, gid = os.getuid(), os.getgid()
    image = "sha256:" + "a" * 64
    identity = f"{uid}:{gid}"
    commands = []

    def extract(argv, **kwargs):
        commands.append(argv)
        if len(commands) == 1:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, b"\0")

    monkeypatch.setattr(subprocess, "run", extract)
    with pytest.raises(subprocess.CalledProcessError):
        prepare(tmp_path, image, identity)
    files = prepare(tmp_path, image, identity)
    assert prepare(tmp_path, image, identity) == files
    assert len(commands) == 2
    assert commands[1][commands[1].index("--user") + 1] == identity
    for db in ("passwd", "group"):
        assert (files / db).read_bytes() == account_file(b"", db, uid, gid)
        assert (files / db).stat().st_mode & 0o777 == 0o444
