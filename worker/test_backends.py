"""Synthetic, offline fixtures. No pretrained checkpoints or cloud credentials."""
import base64
from importlib.util import find_spec
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

import numpy as np

from worker.engine import Engine


class BackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.version = str(uuid4())
        self.path = self.root / (self.version + ".bundle")
        self.path.mkdir()
        self.engine = Engine("http://localhost", {}, cpu=True)
        self.engine.root = self.root
        self.job = dict(version_id=self.version, model="owner/example", inputs=[1, 2])
        self.x = np.asarray([[1, 2], [2, 4], [6, 8]], dtype=np.float32)
        self.y = np.array([3, 6, 14])

    def predict(self, framework, **extra):
        job = dict(self.job, framework=framework, **extra)
        results = self.engine.run([job, job])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.engine.run([job])[0], results[0])
        return results[0]

    def test_bundle_atomicity(self):
        self.path.rmdir()
        urls = MagicMock()
        urls.json.return_value = {"model.safetensors": "https://test/1", "config.json": "https://test/2"}
        data = MagicMock(status_code=200)
        data.__enter__.return_value = data
        data.iter_content.return_value = [b"test"]
        with patch("worker.engine.requests.get", side_effect=[urls, data, data, urls, data, data]) as get:
            files = ("model.safetensors", "config.json")
            self.engine.disk_limit = 7
            with self.assertRaises(ValueError):
                self.engine.download(self.version, files)
            self.assertFalse(list(self.root.iterdir()))
            self.engine.disk_limit = 8
            for _ in range(2):
                self.assertEqual(self.engine.download(self.version, files), self.path)
            self.assertEqual(get.call_count, 6)
            self.engine.prune(1)
            self.assertFalse(self.path.exists())

    @unittest.skipUnless(find_spec("skops"), "optional skops")
    def test_sklearn(self):
        import skops.io
        from sklearn.linear_model import LinearRegression

        model = LinearRegression().fit(self.x, self.y)
        skops.io.dump(model, self.path / "model.skops")
        self.assertAlmostEqual(self.predict("sklearn"), 3, places=4)

    @unittest.skipUnless(find_spec("xgboost"), "optional xgboost")
    def test_xgboost(self):
        import xgboost as xgb

        model = xgb.train({"nthread": 1}, xgb.DMatrix(self.x, label=self.y), num_boost_round=2)
        model.save_model(self.path / "model.ubj")
        self.assertAlmostEqual(self.predict("xgboost"), model.inplace_predict(self.x)[0])

    @unittest.skipUnless(find_spec("torch"), "optional torch")
    def test_pytorch(self):
        import torch
        from safetensors.torch import save_file

        save_file({"weight": torch.tensor([[2., -1.]]), "bias": torch.tensor([5.])},
                  self.path / "model.safetensors")
        config = self.path / "config.json"
        config.write_text('{"architecture":"unsupported"}')
        with self.assertRaises(ValueError):
            self.predict("pytorch")
        config.write_text('{"architecture":"linear"}')
        self.assertEqual(self.predict("pytorch"), [5.])

    @unittest.skipUnless(find_spec("transformers") and find_spec("torch"), "optional transformers")
    def test_text(self):
        from tokenizers import Tokenizer, models
        from transformers import DistilBertConfig, DistilBertForSequenceClassification

        tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "hello": 1}, unk_token="[UNK]"))
        tokenizer.save(str(self.path / "tokenizer.json"))
        config = DistilBertConfig(vocab_size=2, n_layers=1, n_heads=2, dim=8, hidden_dim=16)
        DistilBertForSequenceClassification(config).save_pretrained(self.path)
        result = self.predict("transformers", input_kind="text", payload="hello")
        self.assertIn(result["label"], ["LABEL_0", "LABEL_1"])

    @unittest.skipUnless(find_spec("transformers") and find_spec("torch"), "optional transformers")
    def test_image(self):
        from PIL import Image
        from transformers import ViTConfig, ViTForImageClassification, ViTImageProcessor

        config = ViTConfig(image_size=16, patch_size=8, hidden_size=8, num_hidden_layers=1,
                           num_attention_heads=2, intermediate_size=16)
        ViTForImageClassification(config).save_pretrained(self.path)
        ViTImageProcessor(size={"width": 16, "height": 16}).save_pretrained(self.path)
        img = io.BytesIO()
        Image.new("RGB", (16, 16)).save(img, format="PNG")
        encoded = base64.b64encode(img.getvalue()).decode()
        self.assertGreaterEqual(self.predict("transformers", input_kind="image", payload=encoded)["score"], 0.5)

    @unittest.skipUnless(find_spec("llama_cpp") and find_spec("gguf"), "optional llama.cpp")
    def test_gguf(self):
        import gguf

        writer = gguf.GGUFWriter(str(self.path / "model.gguf"), "llama")
        writer.add_context_length(1024)
        writer.add_embedding_length(32)
        writer.add_block_count(1)
        writer.add_feed_forward_length(32)
        writer.add_head_count(1)
        writer.add_layer_norm_rms_eps(1e-5)
        writer.add_tokenizer_model("llama")
        tokens = ["<unk>", "<s>", "</s>"] + [f"<0x{i:02X}>" for i in range(256)] + ["▁", "x"]
        writer.add_token_list(tokens)
        writer.add_token_types([2, 3, 3] + [6]*256 + [1, 1])
        writer.add_token_scores([0.0]*len(tokens))
        writer.add_bos_token_id(1)
        writer.add_eos_token_id(2)
        writer.add_unk_token_id(0)
        writer.add_tensor("token_embd.weight", np.ones((len(tokens), 32), np.float32))
        out = np.zeros((len(tokens), 32), np.float32)
        out[-1, :] = 1
        writer.add_tensor("output.weight", out)
        for name in ("output_norm", "blk.0.attn_norm", "blk.0.ffn_norm"):
            writer.add_tensor(name+".weight", np.ones(32, np.float32))
        for name in ("attn_q", "attn_k", "attn_v", "attn_output", "ffn_gate", "ffn_down", "ffn_up"):
            writer.add_tensor(f"blk.0.{name}.weight", np.zeros((32, 32), np.float32))
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_tensors_to_file()
        writer.close()
        self.assertEqual(self.predict("llamacpp", input_kind="text", payload="x"), "x"*128)

    def test_mixed_batches_rejected_before_loading(self):
        for change in ({"inputs": [1]}, {"model": "owner/other"}, {"version_id": str(uuid4())},
                       {"framework": "sklearn"}, {"input_kind": "image"}):
            with self.subTest(change=change), patch.object(self.engine, "session") as load:
                with self.assertRaisesRegex(ValueError, "incompatible batch"):
                    self.engine.run([self.job, dict(self.job, **change)])
                load.assert_not_called()

    def test_invalid_backend_results_clear_cached_session(self):
        for result in ([], [None], [float("nan")], [{"score": float("inf")}], [1, 2]):
            with self.subTest(result=result):
                self.engine.sessions[self.version] = MagicMock(return_value=result)
                with self.assertRaises(ValueError):
                    self.engine.run([dict(self.job, framework="sklearn")])
                self.assertNotIn(self.version, self.engine.sessions)

    def test_incomplete_cache_and_links_rejected(self):
        config = self.path / "config.json"
        files = ("config.json", "model.safetensors")
        config.write_text("{}")
        with patch("worker.engine.requests.get") as get:
            with self.assertRaises(ValueError):
                self.engine.download(self.version, files)
            (self.path / "model.safetensors").symlink_to(config)
            with self.assertRaises(ValueError):
                self.engine.download(self.version, files)
            get.assert_not_called()

    def test_bundle_filename_cannot_escape_staging(self):
        self.path.rmdir()
        with patch("worker.engine.requests.get") as get:
            with self.assertRaises(ValueError):
                self.engine.download(self.version, ("../config.json",))
            get.assert_called_once()
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(find_spec("torch"), "optional torch")
    def test_nonfinite_weights_are_rejected(self):
        import torch
        from safetensors.torch import save_file

        (self.path / "config.json").write_text('{"architecture":"linear"}')
        save_file({"weight": torch.tensor([[float("inf"), 1.]])}, self.path / "model.safetensors")
        with self.assertRaisesRegex(ValueError, "invalid linear layer"):
            self.predict("pytorch")
        self.assertFalse(self.engine.sessions)
