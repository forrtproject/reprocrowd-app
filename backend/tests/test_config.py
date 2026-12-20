"""Which configuration is in force: the user's file, or one a caller gives with ``using``."""
import sys
import threading
from pathlib import Path

import pytest

from reprocrowd import jobs, pilots
from reprocrowd.config import file_settings, load_settings, private_folders, settings, using
from reprocrowd.package import Registry


@pytest.fixture
def user_file(tmp_path, monkeypatch):
    """The user's configuration file, which names no model command that could be run by mistake."""
    cfg = tmp_path / "user" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(f'[server]\nregistry = "{(tmp_path / "user" / "registry.json").as_posix()}"\n[run]\ntimeout_s = 11\n', encoding="utf-8")
    monkeypatch.setenv("REPROCROWD_CONFIG", str(cfg))
    file_settings.cache_clear()
    yield cfg
    file_settings.cache_clear()


def other(tmp_path, name: str, **changes):
    return file_settings().model_copy(update={"registry": tmp_path / name / "registry.json", **changes})


def test_a_given_configuration_replaces_the_file_only_inside_the_block(user_file, tmp_path):
    a, b = other(tmp_path, "a", run_timeout_s=1), other(tmp_path, "b", run_timeout_s=2)
    assert settings().run_timeout_s == 11
    with using(a) as given:
        assert settings() is given is a
        with using(b):
            assert settings() is b
        assert settings() is a
        with pytest.raises(RuntimeError), using(b):
            raise RuntimeError
        assert settings() is a  # an error inside the block doesn't leave its configuration behind
    assert settings() is file_settings()


def test_threads_keep_their_own_configuration(user_file, tmp_path):
    both, seen = threading.Barrier(2, timeout=10), {}

    def work(name: str, timeout: int) -> None:
        with using(other(tmp_path, name, run_timeout_s=timeout)):
            both.wait()  # both blocks are open now
            seen[name] = settings().run_timeout_s
            both.wait()

    threads = [threading.Thread(target=work, args=(n, t)) for n, t in (("a", 1), ("b", 2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    assert seen == {"a": 1, "b": 2} and settings().run_timeout_s == 11


def test_each_configuration_has_its_own_registry(user_file, tmp_path):
    a, b = other(tmp_path, "a"), other(tmp_path, "b")
    with using(a):
        Registry().create(tmp_path / "pkg-a", None)
    with using(b):
        Registry().create(tmp_path / "pkg-b", None)
        assert [p.id for p in Registry().list()] == ["pkg-b"]
    with using(a):
        assert [p.id for p in Registry().list()] == ["pkg-a"]
    assert Registry().list() == []


def test_a_job_keeps_the_configuration_it_was_started_with(user_file, tmp_path):
    seen, go = [], threading.Event()
    with using(other(tmp_path, "a", run_timeout_s=1)):
        pkg = Registry().create(tmp_path / "pkg", None)

        def worker(ctx):
            go.wait(10)  # until the caller has left the block
            seen.append(settings().run_timeout_s)
            return "succeeded", 0

        job = jobs.start_custom(pkg, jid=jobs.new_id(pkg), type="run", argv=[sys.executable], stdin="", timeout_s=20, events_format="text",
                                profile=None, request={}, worker=worker, finish=lambda j: seen.append(settings().run_timeout_s))
    assert settings().run_timeout_s == 11
    go.set()
    assert jobs.wait(pkg, job.id).status == "succeeded"
    assert seen == [1, 1]


def test_analysis_code_is_kept_from_every_configuration_in_use(user_file, tmp_path):
    cfg = tmp_path / "elsewhere" / "mine.toml"
    cfg.parent.mkdir()
    cfg.write_text(f'[server]\nregistry = "{(tmp_path / "data" / "registry.json").as_posix()}"\n[zenodo]\ntoken = "secret"\n', encoding="utf-8")
    assert private_folders() == [user_file.parent.resolve()]
    with using(load_settings(cfg)):
        assert private_folders() == [p.resolve() for p in (user_file.parent, cfg.parent, tmp_path / "data")]
    with using(load_settings(cfg).model_copy(update={"run_timeout_s": 5})):  # a variant of it still holds its token's folder
        assert cfg.parent.resolve() in private_folders()


def test_the_file_is_read_as_utf8(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_bytes('[[zenodo.creators]]\nname = "Müller, Zoë"\n'.encode())
    real = Path.read_text
    # As on a computer whose locale isn't UTF-8, such as Windows: reading without an encoding gives another text.
    monkeypatch.setattr(Path, "read_text", lambda self, encoding=None, *a, **k: real(self, encoding or "cp1252", *a, **k))
    assert load_settings(cfg).zenodo_creators == [{"name": "Müller, Zoë"}]


def test_pilot_lookups_at_one_github_are_not_taken_for_anothers(user_file, tmp_path, monkeypatch):
    asked = []

    class Nothing:
        status_code = 200

        @staticmethod
        def json():
            return {"items": []}

    class Api:
        def __init__(self, api):
            self.api = api

        def request(self, *args, **kwargs):
            asked.append(self.api)
            return Nothing

    monkeypatch.setattr(pilots, "_public", Api)
    monkeypatch.setattr(pilots, "_found", {})
    for api in ("https://one.test", "https://two.test", "https://one.test"):
        with using(other(tmp_path, "a", github_api_url=api)):
            assert pilots.find("10.1234/x") == []
    assert asked == ["https://one.test", "https://two.test"]
