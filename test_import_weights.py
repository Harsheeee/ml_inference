from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import onnxruntime as ort

from import_weights import convert

try:
    from gguf import GGUFWriter
    from safetensors.numpy import save_file
except ImportError:
    GGUFWriter = None


@unittest.skipUnless(GGUFWriter, "requires requirements-import.txt")
class ConversionTest(unittest.TestCase):
    def test_formats(self):
        weights = {"weight": np.array([[2, 3], [1, 0], [0, -1]], np.float32),
                   "bias": np.array([1, 2, 3], np.float32)}
        with TemporaryDirectory() as d:
            root = Path(d)
            save_file(weights, str(root / "linear.safetensors"))
            writer = GGUFWriter(root / "linear.gguf", "linear")
            for name, array in weights.items():
                writer.add_tensor(name, array)
            writer.write_header_to_file()
            writer.write_kv_data_to_file()
            writer.write_tensors_to_file()
            writer.close()
            for ext in ("gguf", "safetensors"):
                target = root / (ext + ".onnx")
                self.assertEqual(convert(root / ("linear." + ext), target), 2)
                session = ort.InferenceSession(str(target), providers=["CPUExecutionProvider"])
                x = np.array([[1, 2], [3, 4]], np.float32)
                np.testing.assert_allclose(session.run(None, {"x": x})[0],
                                           x @ weights["weight"].T + weights["bias"])

    def test_invalid_weights_never_write_output(self):
        with TemporaryDirectory() as d:
            source = Path(d)/"bad.safetensors"
            target = Path(d)/"output.onnx"
            for weights in [{"unrecognized": np.ones(2, np.float32)},
                            {"weight": np.ones((2, 3), np.int32)},
                            {"weight": np.array([[np.nan]], np.float32)},
                            {"weight": np.ones((2, 4097), np.float32)},
                            {"weight": np.ones((2, 3), np.float32), "bias": np.zeros(1, np.float32)}]:
                save_file(weights, str(source))
                with self.assertRaises(ValueError):
                    convert(source, target)
                self.assertFalse(target.exists())
            target.write_bytes(b"original")
            save_file({"weight": np.eye(2, dtype=np.float32)}, str(source))
            with self.assertRaises(FileExistsError):
                convert(source, target)
            self.assertEqual(target.read_bytes(), b"original")
