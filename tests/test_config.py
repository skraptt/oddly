from oddly import config


def test_bundled_defaults_are_the_repo_config():
    # The wheel copies config/*.yaml to oddly/defaults; in a checkout config_file reads config/.
    for name in config.CONFIG_FILES:
        assert config.config_file(name) == config.PROJECT_ROOT / "config" / name


def test_config_file_falls_back_to_bundled(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    assert config.config_file("rules.yaml") == config.BUNDLED_CONFIG / "rules.yaml"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "rules.yaml").write_text("x")
    assert config.config_file("rules.yaml") == tmp_path / "config" / "rules.yaml"


def test_init_copies_defaults_and_keeps_edits(tmp_path, monkeypatch):
    src = tmp_path / "src"
    (src / "config").mkdir(parents=True)
    for name in config.CONFIG_FILES:
        (src / "config" / name).write_text(f"default {name}")
    monkeypatch.setattr(config, "PROJECT_ROOT", src)
    target = tmp_path / "work"
    assert len(config.init_config(target)) == len(config.CONFIG_FILES)
    (target / "config" / "rules.yaml").write_text("edited")
    assert config.init_config(target) == []
    assert (target / "config" / "rules.yaml").read_text() == "edited"
