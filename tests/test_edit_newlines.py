"""edit_file must not rewrite the line ends of lines it did not edit."""
from __future__ import annotations

import pytest

from luxe.tools import fs


@pytest.mark.parametrize("before,old,new,after,all_", [
    (b"a = 1\r\nb = 2\r\n", "a = 1", "a = 3", b"a = 3\r\nb = 2\r\n", False),
    (b"a\r\nb\r\nc\r\n", "a\nb", "a\nx\nb", b"a\r\nx\r\nb\r\nc\r\n", False),
    (b"a\r\nb\r\n", "a\r\nb", "z", b"z\r\n", False),
    (b"a\nb\r\nc\n", "c", "d", b"a\nb\r\nd\n", False),          # mixed
    (b"x\r\ny\r\nx\r\n", "x", "q", b"q\r\ny\r\nq\r\n", True),
    (b"a\r\n", "a", "\\1 \\n", b"\\1 \\n\r\n", False),            # no regex escapes
    (b"a\nb\n", "a", "c", b"c\nb\n", False),                    # plain file
])
def test_other_line_ends_survive(tmp_path, before, old, new, after, all_):
    fs.set_repo_root(tmp_path)
    (tmp_path / "f.txt").write_bytes(before)
    _, err = fs._edit_file({"path": "f.txt", "old_string": old, "new_string": new,
                            "replace_all": all_})
    assert err is None and (tmp_path / "f.txt").read_bytes() == after
