"""Convert a trusted single affine layer from SafeTensors or GGUF to ONNX."""
import argparse
from pathlib import Path

import numpy as np
from onnx import TensorProto, checker, helper, numpy_helper


def read_weights(source):
    if source.suffix == ".safetensors":
        from safetensors.numpy import load_file
        return load_file(str(source))
    if source.suffix == ".gguf":
        from gguf import GGUFReader, GGMLQuantizationType
        tensors = GGUFReader(source).tensors
        if any(t.tensor_type not in (GGMLQuantizationType.F16, GGMLQuantizationType.F32)
               for t in tensors):
            raise ValueError("Only F16 and F32 GGUF tensors are supported")
        return {t.name: t.data for t in tensors}
    raise ValueError("Expected a .gguf or .safetensors file")


def convert(source, target):
    weights = read_weights(source)
    if set(weights) not in ({"weight"}, {"weight", "bias"}):
        raise ValueError("Expected weight and optional bias only")
    if any(v.dtype not in (np.float16, np.float32) or not np.isfinite(v).all()
           for v in weights.values()):
        raise ValueError("Expected finite float16 or float32 weights")
    weight = weights["weight"]
    if weight.ndim != 2 or not 1 <= weight.shape[1] <= 4096 or weight.shape[0] == 0:
        raise ValueError("Expected [outputs, inputs] weights with 1-4096 inputs")
    outputs, width = weight.shape
    bias = weights.get("bias", np.zeros(outputs, dtype=np.float32))
    if bias.shape != (outputs,):
        raise ValueError("Invalid bias shape")
    x = helper.make_tensor_value_info("x", TensorProto.FLOAT, ["batch", width])
    y = helper.make_tensor_value_info("y", TensorProto.FLOAT, ["batch", outputs])
    node = helper.make_node("Gemm", ["x", "weight", "bias"], ["y"], transB=1)
    graph = helper.make_graph([node], "linear", [x], [y], [
        numpy_helper.from_array(weight.astype(np.float32), "weight"),
        numpy_helper.from_array(bias.astype(np.float32), "bias")])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=9)
    checker.check_model(model)
    with target.open("xb") as out:
        out.write(model.SerializeToString())
    return width


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    print("ONNX input_width", convert(args.source, args.target))
