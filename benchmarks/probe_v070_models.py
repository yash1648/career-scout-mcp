"""Offline CPU comparison of three pre-fetched, checksum-verified ONNX exports."""

import argparse
import hashlib
import json
import resource
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

from career_scout.semantic_backend import ARTIFACTS, QUERY_PREFIX
from career_scout.semantic_index import normalized_vectors

MODELS = {
    "bge": (
        Path("model_quantized.onnx"),
        ARTIFACTS["model_quantized.onnx"][2],
        ARTIFACTS["tokenizer.json"][2],
        QUERY_PREFIX,
        "",
    ),
    "e5": (
        Path("model.onnx"),
        "7d9092cb25f2bd1c023b7e8d2aa459044a02030ac880e5a59fdaf27af69f1ded",
        "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
        "query: ",
        "passage: ",
    ),
    "minilm": (
        Path("model.onnx"),
        "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21",
        "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
        "",
        "",
    ),
}
parser = argparse.ArgumentParser()
parser.add_argument("model", choices=MODELS)
parser.add_argument("directory", type=Path)
args = parser.parse_args()
filename, weights_hash, tokenizer_hash, query_prefix, doc_prefix = MODELS[args.model]
start = perf_counter()
weights = (args.directory / filename).read_bytes()
tokenizer_bytes = (args.directory / "tokenizer.json").read_bytes()
for data, checksum in ((weights, weights_hash), (tokenizer_bytes, tokenizer_hash)):
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("Artifact checksum mismatch")
ort.disable_telemetry_events()
options = ort.SessionOptions()
options.intra_op_num_threads = 2
options.inter_op_num_threads = 1
options.use_deterministic_compute = True
session = ort.InferenceSession(weights, options, providers=["CPUExecutionProvider"])
tokenizer = Tokenizer.from_str(tokenizer_bytes.decode("utf-8"))
tokenizer.enable_truncation(max_length=128)
tokenizer.enable_padding()
init = perf_counter() - start
size = len(weights) + len(tokenizer_bytes)
del weights, tokenizer_bytes


def encode(texts, prefix):
    batch = tokenizer.encode_batch([prefix + text[:4096] for text in texts])
    mask = np.asarray([item.attention_mask for item in batch], dtype="int64")
    inputs = {
        "input_ids": np.asarray([item.ids for item in batch], dtype="int64"),
        "attention_mask": mask,
        "token_type_ids": np.asarray([item.type_ids for item in batch], dtype="int64"),
    }
    out = session.run(["last_hidden_state"], inputs)[0]
    pooled = (
        out[:, 0, :]
        if args.model == "bge"
        else ((out * mask[..., None]).sum(axis=1) / mask.sum(axis=1)[:, None])
    )
    return normalized_vectors(pooled, len(texts))


data = json.loads(Path(__file__).with_name("v070-judgments.json").read_text())
docs = list(data["jobs"])
texts = [f"{data['jobs'][key][0]}\n{data['jobs'][key][1]}" for key in docs]
vectors = np.concatenate(
    [encode(texts[i : i + 16], doc_prefix) for i in range(0, len(texts), 16)]
)
# This development-only probe measures role fit before eligibility filtering.
top = []
for case in data["dev"]:
    scores = vectors @ encode([case["query"]], query_prefix)[0]
    top.append(docs[int(np.argmax(scores))] in case["grades"])

query_times = []
batch_times = []
for _ in range(9):
    start = perf_counter()
    encode(["Python backend internships in India"], query_prefix)
    query_times.append(perf_counter() - start)
    start = perf_counter()
    encode(texts[:16], doc_prefix)
    batch_times.append(perf_counter() - start)
print(
    json.dumps(
        {
            "model": args.model,
            "artifact_bytes": size,
            "model_init_s": init,
            "median_query_ms": median(query_times) * 1000,
            "docs_per_second": 16 / median(batch_times),
            "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
            "grade_positive_top1": sum(top),
            "queries": len(top),
        }
    )
)
