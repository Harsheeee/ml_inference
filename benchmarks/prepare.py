"""Train a small classifier and export deterministic held-out cases for stress tests."""
import argparse
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper
from sklearn.datasets import load_digits
from sklearn.model_selection import train_test_split
from sklearn.neural_network import MLPClassifier


def roundtrip(data):
    """One temporary Standard object, three S3 calls, no SDK retries."""
    import boto3
    from botocore.config import Config
    from dotenv import dotenv_values

    if len(data) > 1_000_000:
        raise ValueError("Benchmark object exceeds 1 MB")
    env = dotenv_values(".env")
    client = boto3.client("s3", endpoint_url=env["R2_ENDPOINT"], region_name="auto",
                          aws_access_key_id=env["R2_ACCESS_KEY_ID"],
                          aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
                          config=Config(retries={"total_max_attempts": 1},
                                        connect_timeout=5, read_timeout=15))
    obj = dict(Bucket=env["R2_BUCKET"], Key=f"benchmark/{uuid4()}.onnx")
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from r2_budget import reserve
    reserve(env, 1, 1)
    client.put_object(**obj, Body=data, StorageClass="STANDARD")
    try:
        with client.get_object(**obj)["Body"] as stream:
            received = stream.read(len(data)+1)
        if received != data:
            raise ValueError("Download mismatch")
        return received
    finally:
        client.delete_object(**obj)


def prepare(use_r2):
    x, y = load_digits(return_X_y=True)
    train, test, labels, truth = train_test_split(
        x.astype(np.float32)/16, y, test_size=.2, random_state=42, stratify=y)
    net = MLPClassifier(hidden_layer_sizes=(128, 64), random_state=42,
                        max_iter=300, early_stopping=True).fit(train, labels)
    nodes, constants = [], []
    prev = "input"
    for i, (weight, bias) in enumerate(zip(net.coefs_, net.intercepts_, strict=True)):
        w, b, z = f"w{i}", f"b{i}", f"z{i}"
        constants.extend([numpy_helper.from_array(weight, w), numpy_helper.from_array(bias, b)])
        nodes.append(helper.make_node("Gemm", [prev, w, b], [z]))
        prev = f"a{i}"
        nodes.append(helper.make_node("Relu" if i < 2 else "Softmax", [z], [prev]))
    graph = helper.make_graph(nodes, "digits",
                              [helper.make_tensor_value_info("input", TensorProto.FLOAT, [None, 64])],
                              [helper.make_tensor_value_info(prev, TensorProto.FLOAT, [None, 10])],
                              constants)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=9)
    onnx.checker.check_model(model)
    data = model.SerializeToString()
    if use_r2:
        data = roundtrip(data)
        print("R2 round trip matched, temporary object deleted")
    root = Path(__file__).parent
    (root / "digits.onnx").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    cases = dict(sha256=digest, inputs=test.tolist(), expected=net.predict_proba(test).tolist())
    (root / "digits_cases.json").write_text(json.dumps(cases))
    print(len(data), digest, len(test), net.score(test, truth))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--r2-roundtrip", action="store_true",
                        help="Explicit one-shot R2 test independent of server R2_ENABLED")
    prepare(parser.parse_args().r2_roundtrip)
