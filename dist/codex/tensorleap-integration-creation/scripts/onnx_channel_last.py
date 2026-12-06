#!/usr/bin/env python3
"""Wrap an ONNX model so it keeps the layout `leap push --transform-input` used to give it.

Tensorleap used to convert a pushed ONNX model and, with --transform-input, moved axis 1 to the
end on every model input and output of rank 3 or more (batch included): NCHW -> NHWC,
(N, 84, 8400) -> (N, 8400, 84). A rank-1 output (N,) became (N, 1). Rank-2 tensors were unchanged.
Tensorleap now runs the uploaded ONNX as it is, so an integration written for those layouts gets
the exported layouts instead.

This script writes a copy of the model with the same layouts the old conversion produced:
a Transpose after each such input and before each such output, and an Unsqueeze on each rank-1
output. Input and output names and their order stay the same. The original file is not changed.

Usage:  python onnx_channel_last.py model.onnx model_channel_last.onnx [--dry-run]
"""
import argparse
import sys

import onnx
from onnx import helper, shape_inference


def _rank(value_info):
    t = value_info.type.tensor_type
    return len(t.shape.dim) if t.HasField("shape") else None


def _rename_everywhere(graph, old, new):
    for node in graph.node:
        node.input[:] = [new if n == old else n for n in node.input]
        node.output[:] = [new if n == old else n for n in node.output]
    for vi in graph.value_info:
        if vi.name == old:
            vi.name = new


def _permute_dims(value_info, perm):
    dims = list(value_info.type.tensor_type.shape.dim)
    copies = [onnx.TensorShapeProto.Dimension() for _ in dims]
    for dst, src in zip(copies, (dims[p] for p in perm)):
        dst.CopyFrom(src)
    del value_info.type.tensor_type.shape.dim[:]
    value_info.type.tensor_type.shape.dim.extend(copies)


def _opset(model):
    for imp in model.opset_import:
        if imp.domain in ("", "ai.onnx"):
            return imp.version
    return 1


def wrap(model):
    """Return (model, changes). changes lists what was done to each input and output."""
    graph = model.graph
    initializers = {i.name for i in graph.initializer}
    out_ranks = {o.name: _rank(o) for o in graph.output}
    if any(r is None for r in out_ranks.values()):
        inferred = shape_inference.infer_shapes(model).graph
        known = {v.name: v for v in list(inferred.value_info) + list(inferred.output) if _rank(v) is not None}
        for out in graph.output:
            if out_ranks[out.name] is None and out.name in known:
                out.type.CopyFrom(known[out.name].type)   # an output declared without a shape
                out_ranks[out.name] = _rank(out)
    changes, head, tail = [], [], []

    for inp in graph.input:
        if inp.name in initializers:
            continue
        r = _rank(inp)
        if r is None or r < 3:
            changes.append("input  %-24s rank %s: unchanged" % (inp.name, r))
            continue
        to_first = [0, r - 1] + list(range(1, r - 1))   # what the model sees: back to channel-first
        to_last = [0] + list(range(2, r)) + [1]          # what the encoder now returns
        inner = inp.name + "__channel_first"
        _rename_everywhere(graph, inp.name, inner)
        _permute_dims(inp, to_last)
        head.append(helper.make_node("Transpose", [inp.name], [inner], perm=to_first,
                                     name=inp.name + "__to_channel_first"))
        changes.append("input  %-24s rank %d: now takes axis 1 last (perm %s)" % (inp.name, r, to_last))

    for out in graph.output:
        r = out_ranks.get(out.name)
        if r is None:
            sys.exit("cannot tell the rank of output %r; run shape inference or export with static "
                     "ranks first" % out.name)
        if r == 2:
            changes.append("output %-24s rank 2: unchanged" % out.name)
            continue
        inner = out.name + "__channel_first"
        _rename_everywhere(graph, out.name, inner)
        if r == 1:
            if _opset(model) >= 13:
                axes = out.name + "__axes"
                tail.append(helper.make_node("Constant", [], [axes], name=axes,
                                             value=helper.make_tensor(axes, onnx.TensorProto.INT64, [1], [1])))
                tail.append(helper.make_node("Unsqueeze", [inner, axes], [out.name], name=out.name + "__to_n1"))
            else:
                tail.append(helper.make_node("Unsqueeze", [inner], [out.name], axes=[1], name=out.name + "__to_n1"))
            if out.type.tensor_type.HasField("shape"):
                out.type.tensor_type.shape.dim.add().dim_value = 1
            changes.append("output %-24s rank 1: now (N, 1)" % out.name)
            continue
        to_last = [0] + list(range(2, r)) + [1]
        tail.append(helper.make_node("Transpose", [inner], [out.name], perm=to_last,
                                     name=out.name + "__to_channel_last"))
        if out.type.tensor_type.HasField("shape") and len(out.type.tensor_type.shape.dim) == r:
            _permute_dims(out, to_last)
        changes.append("output %-24s rank %d: now axis 1 last (perm %s)" % (out.name, r, to_last))

    nodes = head + list(graph.node) + tail
    del graph.node[:]
    graph.node.extend(nodes)
    return model, changes


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("src")
    ap.add_argument("dst", nargs="?")
    ap.add_argument("--dry-run", action="store_true", help="print the changes, write nothing")
    a = ap.parse_args()
    model = onnx.load(a.src)
    model, changes = wrap(model)
    print("\n".join(changes))
    if a.dry_run:
        return
    if not a.dst:
        sys.exit("give an output path")
    onnx.checker.check_model(model)
    large = model.ByteSize() > 1_800_000_000
    onnx.save(model, a.dst, save_as_external_data=large)
    print("wrote %s%s" % (a.dst, " (+ external data: push the .onnx and its data file together as a "
                                 ".tar.gz)" if large else ""))


if __name__ == "__main__":
    main()
