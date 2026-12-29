"""Local inference adapters. Only import a runtime in the process serving it."""
import base64
from io import BytesIO
import json

import numpy as np


def files(framework, kind):
    if framework == "transformers":
        return ("config.json", "model.safetensors",
                "tokenizer.json" if kind == "text" else "preprocessor_config.json")
    return {"sklearn": ("model.skops",), "xgboost": ("model.ubj",),
            "pytorch": ("config.json", "model.safetensors"),
            "llamacpp": ("model.gguf",)}[framework]


def sklearn_backend(path, cpu, kind):
    import skops.io as sio

    model = sio.load(path / "model.skops", trusted=[])
    return model.predict


def xgboost_backend(path, cpu, kind):
    import xgboost as xgb

    model = xgb.Booster()
    model.load_model(path / "model.ubj")
    model.set_param({"device": "cpu", "nthread": 1})
    return model.inplace_predict


def pytorch_backend(path, cpu, kind):
    import torch
    from safetensors.torch import load_file

    config = json.loads((path / "config.json").read_text())
    if config != {"architecture": "linear"}:
        raise ValueError("expected linear architecture")
    weights = load_file(path / "model.safetensors")
    w = weights["weight"]
    if (w.ndim != 2 or not 1 <= w.shape[1] <= 4096 or not 1 <= w.shape[0] <= 4096
            or any(not t.is_floating_point() or not torch.isfinite(t).all() for t in weights.values())):
        raise ValueError("invalid linear layer")
    model = torch.nn.Linear(w.shape[1], w.shape[0], bias="bias" in weights)
    model.load_state_dict(weights, strict=True)
    device = "cpu" if cpu else "cuda"
    model.to(device).eval()

    @torch.inference_mode()
    def predict(batch):
        return model(torch.as_tensor(batch, device=device)).cpu().numpy()

    return predict


def transformers_backend(path, cpu, kind):
    import torch
    from safetensors.torch import load_file
    from transformers import (DistilBertConfig, DistilBertForSequenceClassification,
                              ViTConfig, ViTForImageClassification, ViTImageProcessor)

    config = json.loads((path / "config.json").read_text())
    device = "cpu" if cpu else "cuda"
    if kind == "text" and config["model_type"] == "distilbert":
        from tokenizers import Tokenizer
        tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        model = DistilBertForSequenceClassification(DistilBertConfig.from_dict(config))
        tokenizer.enable_truncation(max_length=min(512, model.config.max_position_embeddings))
        tokenizer.enable_padding(pad_id=model.config.pad_token_id or 0)

        def prepare(batch):
            encoded = tokenizer.encode_batch(batch)
            return {"input_ids": torch.tensor([x.ids for x in encoded]),
                    "attention_mask": torch.tensor([x.attention_mask for x in encoded])}
    elif kind == "image" and config["model_type"] == "vit":
        from PIL import Image
        model = ViTForImageClassification(ViTConfig.from_dict(config))
        processor = ViTImageProcessor.from_dict(json.loads((path / "preprocessor_config.json").read_text()))

        def prepare(batch):
            images = []
            for item in batch:
                with Image.open(BytesIO(base64.b64decode(item, validate=True)), formats=["PNG", "JPEG"]) as image:
                    if image.width * image.height > 4_000_000:
                        raise ValueError("image too large")
                    images.append(image.convert("RGB"))
            return processor(images=images, return_tensors="pt")
    else:
        raise ValueError("expected DistilBERT text or ViT image classification")
    model.load_state_dict(load_file(path / "model.safetensors"), strict=True)
    model.to(device).eval()

    @torch.inference_mode()
    def predict(batch):
        values = {k: v.to(device) for k, v in prepare(batch).items()}
        probabilities = model(**values).logits.softmax(-1).cpu()
        if not torch.isfinite(probabilities).all():
            raise ValueError("nonfinite score")
        return [{"label": model.config.id2label[int(row.argmax())], "score": float(row.max())}
                for row in probabilities]

    return predict


def llama_backend(path, cpu, kind):
    from llama_cpp import Llama

    model = Llama(model_path=str(path / "model.gguf"), n_ctx=1024, n_gpu_layers=0, verbose=False)

    def predict(batch):
        return [model(prompt, max_tokens=128, temperature=0)["choices"][0]["text"]
                for prompt in batch]

    return predict


LOADERS = {"sklearn": sklearn_backend, "xgboost": xgboost_backend, "pytorch": pytorch_backend,
           "transformers": transformers_backend, "llamacpp": llama_backend}
