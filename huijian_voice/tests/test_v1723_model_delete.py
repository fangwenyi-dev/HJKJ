# -*- coding: utf-8 -*-
"""v1.7.23：用户可删除已下载模型（保留 import/ 手动源包，删除后可重新下载）。"""
import hashlib
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

from core.admin_api import _protected_model_keys
from core.model_store import ModelStore


class _S:
    def __init__(self, d=None):
        self.d = {"power.auto_download": True}
        self.d.update(d or {})

    def get(self, k, default=None):
        return self.d.get(k, default)


def _mk_tar(path: Path, files: dict) -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


def _store(tmp_path: Path):
    models = tmp_path / "models"
    (models / "import").mkdir(parents=True)
    key = "asr_firered_ctc"
    tar_path = models / "import" / "ctc.tar.gz"
    _mk_tar(tar_path, {"pkg/model.onnx": b"weights"})
    sha = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    lock = tmp_path / "models.lock.json"
    lock.write_text(json.dumps({key: {
        "tarball": "ctc.tar.gz", "sha256": sha, "top_dir": "pkg",
        "required_files": ["model.onnx"], "size_mb": 0, "urls": [],
    }}), encoding="utf-8")
    st = ModelStore(_S(), lock_path=lock, models_dir=models, status_file=tmp_path / "status.json")
    d = models / key / "pkg"
    d.mkdir(parents=True)
    (d / "model.onnx").write_bytes(b"weights")
    (models / key / ".extracted_ok").write_text("ctc.tar.gz|" + sha, encoding="utf-8")
    (models / "ctc.tar.gz").write_bytes(tar_path.read_bytes())
    return st, models, key, tar_path


def test_delete_removes_extracted_tree_and_cache_but_keeps_import(tmp_path):
    st, models, key, import_tar = _store(tmp_path)
    assert st.is_ready(key) is True
    res = st.delete(key)
    assert res["ok"] is True, res
    assert st.is_ready(key) is False
    assert not (models / key).exists()
    assert not (models / "ctc.tar.gz").exists()
    assert import_tar.is_file(), "用户手动放进 import/ 的源包绝不能被删除"
    assert st.is_removed(key) is True
    snap = st.snapshot()[key]
    assert snap["ready"] is False and snap["state"] == "pending"

    # 重启（重建 store）后删除标记仍在；用户重新下载/引擎重新需要时 ensure 会清标记。
    st2 = ModelStore(_S(), lock_path=tmp_path / "models.lock.json", models_dir=models,
                     status_file=tmp_path / "status.json")
    assert st2.is_removed(key) is True and st2.is_ready(key) is False
    assert st2.ensure(key) is True
    assert st2.is_ready(key) is True and st2.is_removed(key) is False


def test_delete_unknown_or_absent_model_is_a_clean_refusal(tmp_path):
    st, _, key, _ = _store(tmp_path)
    assert st.delete("not_a_model")["ok"] is False
    assert st.delete(key)["ok"] is True
    again = st.delete(key)
    assert again["ok"] is False and "尚未下载" in again["message"]


def test_protected_keys_include_cloud_fallback_and_in_flight_loaded_engine():
    settings = _S({"stt.provider": "cloud", "stt.local_model": "firered_aed",
                   "tts.provider": "cloud"})
    ctx = SimpleNamespace(
        settings=settings,
        asr=SimpleNamespace(model_key="asr_firered_aed", loaded_kind=lambda: "firered_ctc"),
        tts=SimpleNamespace(model_key=lambda: "tts_melo_zh_en",
                            active_provider=lambda: "local_kokoro"),
    )
    keys = _protected_model_keys(ctx)
    assert {"asr_firered_aed", "asr_firered_ctc", "tts_melo_zh_en", "tts_kokoro_multilang"} <= keys
