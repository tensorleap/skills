"""Checks onnx_channel_last.py against the layouts `--transform-input` produced.

Needs onnx, onnxruntime and numpy: python -m pytest test_onnx_channel_last.py
"""
import os
import subprocess
import sys
import tempfile

import numpy as np
import onnx
import onnxruntime as ort
from onnx import TensorProto, helper, numpy_helper

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "onnx_channel_last.py")


def _model(opset):
    rng = np.random.default_rng(0)
    w = numpy_helper.from_array(rng.standard_normal((4, 3, 3, 3)).astype(np.float32), "w")
    shape = numpy_helper.from_array(np.array([0, 4, -1], dtype=np.int64), "shape")
    if opset >= 18:
        axes = numpy_helper.from_array(np.array([1, 2, 3], dtype=np.int64), "axes")
        mean = helper.make_node("ReduceMean", ["feat", "axes"], ["score"], keepdims=0)
        inits = [w, shape, axes]
    else:
        mean = helper.make_node("ReduceMean", ["feat"], ["score"], axes=[1, 2, 3], keepdims=0)
        inits = [w, shape]
    nodes = [
        helper.make_node("Conv", ["image", "w"], ["feat"], pads=[1, 1, 1, 1]),
        helper.make_node("GlobalAveragePool", ["feat"], ["pooled"]),
        helper.make_node("Flatten", ["pooled"], ["logits"]),
        mean,
        helper.make_node("Reshape", ["feat", "shape"], ["tokens"]),
        helper.make_node("Relu", ["feat"], ["mask"]),
    ]
    graph = helper.make_graph(
        nodes, "g",
        [helper.make_tensor_value_info("image", TensorProto.FLOAT, ["N", 3, 8, 8])],
        [helper.make_tensor_value_info("mask", TensorProto.FLOAT, ["N", 4, 8, 8]),
         helper.make_tensor_value_info("logits", TensorProto.FLOAT, ["N", 4]),
         helper.make_tensor_value_info("score", TensorProto.FLOAT, ["N"]),
         helper.make_tensor_value_info("tokens", TensorProto.FLOAT, None)],  # rank found by inference
        inits)
    return helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])


def _run(opset):
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "m.onnx"), os.path.join(d, "m_cl.onnx")
        onnx.save(_model(opset), src)
        subprocess.run([sys.executable, SCRIPT, src, dst], check=True, capture_output=True)
        x = np.random.default_rng(1).standard_normal((2, 3, 8, 8)).astype(np.float32)
        before = ort.InferenceSession(src).run(None, {"image": x})
        sess = ort.InferenceSession(dst)
        assert [i.name for i in sess.get_inputs()] == ["image"]
        assert [o.name for o in sess.get_outputs()] == ["mask", "logits", "score", "tokens"]
        assert sess.get_inputs()[0].shape[1:] == [8, 8, 3]
        after = sess.run(None, {"image": x.transpose(0, 2, 3, 1)})
        return before, after


def check(opset):
    (mask, logits, score, tokens), (mask_cl, logits_cl, score_cl, tokens_cl) = _run(opset)
    np.testing.assert_allclose(mask_cl, mask.transpose(0, 2, 3, 1), rtol=1e-5, atol=1e-5)
    np.testing.assert_allclose(logits_cl, logits, rtol=1e-5, atol=1e-5)
    np.testing.assert_allclose(score_cl, score[:, None], rtol=1e-5, atol=1e-5)
    np.testing.assert_allclose(tokens_cl, tokens.transpose(0, 2, 1), rtol=1e-5, atol=1e-5)


def test_opset_17():
    check(17)


def test_opset_18():
    check(18)


def test_opset_12_unsqueeze_attribute():
    check(12)
