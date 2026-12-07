# SPDX-License-Identifier: Apache-2.0
import pytest

from ach_runtime.manifest import ManifestError, local_skill_dirs


def test_a_dir_skill_resolves_to_its_folder(tmp_path) -> None:
    (tmp_path / "skills" / "deck").mkdir(parents=True)
    (tmp_path / "skills" / "deck" / "SKILL.md").write_text("---\nname: deck\n---\n")
    entries = [{"name": "deck", "type": "dir", "path": "./skills/deck"}, {"name": "git", "type": "github"}]
    assert local_skill_dirs(entries, tmp_path) == {"deck": tmp_path / "skills" / "deck"}


@pytest.mark.parametrize(("entry", "error"), [
    ("{name: deck, type: dir, path: ./missing}", "no SKILL.md"),
    ("{name: deck, type: dir, path: ., ref: main}", "nothing else"),
    ("{name: ../deck, type: dir, path: .}", "lowercase name"),
    ("{name: deck, type: dir, path: .}, {name: deck, type: dir, path: .}", "twice"),
])
def test_a_bad_dir_skill_is_rejected(tmp_path, entry, error) -> None:
    import yaml

    (tmp_path / "SKILL.md").write_text("---\nname: deck\n---\n")
    with pytest.raises(ManifestError, match=error):
        local_skill_dirs(yaml.safe_load(f"[{entry}]"), tmp_path)
