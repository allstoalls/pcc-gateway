"""The verification library only consumes objects in its own compile plan."""

from pathlib import Path

import pytest

from scripts.build_owned_openssl import plan


BUILD = """\
/usr/bin/perl -I. util/dofile.pl der.h.in > include/der.h
/usr/bin/false -I. -Iinclude -DX=3 -UOLD -c -o crypto/a.o crypto/a.c
/usr/bin/false -c -o crypto/b.o crypto/b.c
/usr/bin/false -c -o ssl/c.o ssl/c.c
/usr/bin/false qc libcrypto.a crypto/b.o
/usr/bin/false qc libcrypto.a crypto/a.o
/usr/bin/false libcrypto.a || echo Never mind.
/usr/bin/false qc libssl.a ssl/c.o
"""


def test_plan_preserves_member_order_and_source_flags():
    generated, units, archives = plan(BUILD)
    assert generated == ["include/der.h"]
    assert units[Path("crypto/a.o")] == (Path("crypto/a.c"), [".", "include"], ["-DX=3", "-UOLD"])
    assert archives["libcrypto.a"] == [Path("crypto/b.o"), Path("crypto/a.o")]
    assert archives["libssl.a"] == [Path("ssl/c.o")]


@pytest.mark.parametrize("line", [
    "/usr/bin/false qc libcrypto.a missing.o",
    "/usr/bin/false qc libssl.a ssl/c.o",
    "/usr/bin/false -c -o crypto/a.o new.c",
    "/usr/bin/false -c -o ../outside.o new.c",
    "/usr/bin/cc -c -o outside.o new.c",
])
def test_plan_rejects_unowned_and_duplicate_inputs(line):
    with pytest.raises(ValueError):
        plan(BUILD + line)
