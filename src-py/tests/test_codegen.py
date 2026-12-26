"""Verify generated cross-language contracts stay in sync with schema sources."""

from downloadanything.schema import taxonomy
from downloadanything.tools import codegen


def test_generated_targets_match_disk():
    for path, content in codegen.targets():
        assert path.exists(), f"missing generated file: {path}"
        assert path.read_text(encoding="utf-8") == content, f"stale generated file: {path}"


def test_taxonomy_sets_do_not_overlap():
    assert not (set(taxonomy.VIDEO_EXTS) & set(taxonomy.AUDIO_EXTS))
    assert not (set(taxonomy.VIDEO_EXTS) & set(taxonomy.RETIRED_EXTS))
    assert not (set(taxonomy.AUDIO_EXTS) & set(taxonomy.RETIRED_EXTS))
    assert set(taxonomy.RETIRED_VIDEO_EXTS) <= set(taxonomy.RETIRED_EXTS)
    assert set(taxonomy.RETIRED_AUDIO_EXTS) <= set(taxonomy.RETIRED_EXTS)
