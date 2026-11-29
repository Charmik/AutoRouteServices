#!/usr/bin/env python3
""" Fast CPU inference for a fine-tuned SUSformer checkpoint (gis_train.py), a drop-in for gis_eval.py
    without TTA.

    Why it is faster than gis_eval.py on this 4-core / 8-thread AVX2 box:
      - the ViT encoder (all the compute) runs in ONNX Runtime, exported once from the checkpoint and
        cached next to the data (models/<ckpt-hash>.onnx); the tiny head (pool + classifier) stays in torch;
      - each batch is split over --sessions sessions of --threads-per-session threads (default 2 x 2 =
        the 4 physical cores; hyper-threads only slow a compute-bound model down);
      - optional --cascade T: score each road on its middle patch first and keep that answer when it is
        confident (p < T or p > 1 - T); only the other roads get their full bag (the first patch is reused).
        Not bit-identical: T=0.1 is ~1.9x fewer patches, 3 of 1,500 Cyprus test calls change.

    Without --cascade the output matches gis_eval.py to ~1e-4 (check with check_reference.py).

    Usage: infer.py ckpt windows_dir roads.csv out.csv [--patch-m 30] [--cascade 0.1]
                    [--sessions 2] [--threads-per-session 2] [--workers 2] [--batch 32]
    Output: osm_id, y_true (1 = unpaved; placeholder when roads are unlabelled), p_unpaved, n_patches
"""
import argparse
import hashlib
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import torch
from torch.utils.data import DataLoader

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from paths import DATA     # noqa: E402
from gis_train import BagDataset, collate     # noqa: E402  (also puts giscience/src on sys.path)
from road_surface_classifier.model import MILModel     # noqa: E402

MODELS = DATA / 'area' / 'models'


class _Encoder(torch.nn.Module):
    def __init__(self, m):
        super().__init__()
        self.m = m

    def forward(self, x):
        return self.m.feature_maps(x)


def onnx_path(ckpt: str) -> pathlib.Path:
    p = pathlib.Path(ckpt)
    h = hashlib.sha1(f'{p.resolve()}:{p.stat().st_size}:{p.stat().st_mtime_ns}'.encode()).hexdigest()[:12]
    return MODELS / f'{p.stem}.{h}.onnx'


class Predictor:
    def __init__(self, ckpt, patch_px=128, sessions=2, threads_per_session=2, cascade=None):
        import onnxruntime as ort
        torch.set_num_threads(1)     # torch only runs the head; ORT owns the cores
        self.model = MILModel.load_from_checkpoint(ckpt, map_location='cpu', pretrained=False).eval()
        path = onnx_path(ckpt)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            torch.onnx.export(_Encoder(self.model), torch.zeros(4, 3, patch_px, patch_px), str(tmp),
                              input_names=['x'], output_names=['f'], dynamic_axes={'x': {0: 'n'}, 'f': {0: 'n'}},
                              opset_version=17, dynamo=False)
            tmp.replace(path)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads_per_session
        opts.inter_op_num_threads = 1
        self.sess = [ort.InferenceSession(str(path), opts, providers=['CPUExecutionProvider']) for _ in range(sessions)]
        self.pool = ThreadPoolExecutor(sessions)
        self.cascade = cascade
        self.patches_run = 0

    def features(self, images: torch.Tensor) -> torch.Tensor:
        """ encoder output for a stack of patches, split across the sessions in parallel """
        if len(images) == 0:
            return torch.zeros(0)
        x = images.numpy()
        chunks = [c for c in np.array_split(x, min(len(self.sess), len(x))) if len(c)]
        outs = self.pool.map(lambda a: a[0].run(None, {'x': a[1]})[0], zip(self.sess, chunks))
        self.patches_run += len(x)
        return torch.from_numpy(np.concatenate(list(outs)))

    def head(self, feats, sizes) -> np.ndarray:
        with torch.inference_mode():
            return self.model.classify(feats, sizes)[0].softmax(1)[:, 0].numpy()     # class 0 = unpaved

    def predict(self, images: torch.Tensor, sizes: list) -> np.ndarray:
        """ p_unpaved per bag """
        if not self.cascade:
            return self.head(self.features(images), sizes)
        starts = np.concatenate(([0], np.cumsum(sizes)[:-1]))
        mid = starts + np.array([int(round((n - 1) / 2)) for n in sizes])     # middle patch along the road
        f1 = self.features(images[mid])
        p = self.head(f1, [1] * len(sizes))
        t = self.cascade
        redo = [i for i, n in enumerate(sizes) if n > 1 and t <= p[i] <= 1 - t]
        if redo:
            rest = np.concatenate([[j for j in range(starts[i], starts[i] + sizes[i]) if j != mid[i]] for i in redo])
            fr = self.features(images[rest])
            bags, k = [], 0
            for i in redo:     # rebuild each bag in its original patch order
                n = sizes[i]
                fb = torch.empty((n, *f1.shape[1:]), dtype=f1.dtype)
                others = [j for j in range(n) if j != mid[i] - starts[i]]
                fb[mid[i] - starts[i]] = f1[i]
                fb[others] = fr[k:k + n - 1]
                k += n - 1
                bags.append(fb)
            p[redo] = self.head(torch.cat(bags), [sizes[i] for i in redo])
        return p


def run(ckpt, windows_dir, roads_csv, patch_m=30.0, patch_px=128, cascade=None, sessions=2,
        threads_per_session=2, workers=2, batch=32, log=print):
    ds = BagDataset(windows_dir, roads_csv, patch_m, patch_px, train=False)
    pred = Predictor(ckpt, patch_px, sessions, threads_per_session, cascade)
    dl = DataLoader(ds, batch_size=batch, collate_fn=collate, num_workers=workers,
                    persistent_workers=False, prefetch_factor=4 if workers else None)
    probs, ys, ns = [], [], []
    t0, last = time.time(), time.time()
    for images, sizes, labels in dl:
        probs.append(pred.predict(images, sizes))
        ys.append(1 - labels.numpy())
        ns += sizes
        if time.time() - last > 60:
            done = len(ns)
            log(f'{done}/{len(ds)} roads, {done / (time.time() - t0):.1f} roads/s')
            last = time.time()
    dt = time.time() - t0
    out = pd.DataFrame(dict(osm_id=ds.osm_ids, y_true=np.concatenate(ys) if ys else [],
                            p_unpaved=np.concatenate(probs) if probs else [], n_patches=ns))
    stats = dict(roads=len(out), seconds=round(dt, 1), roads_per_s=round(len(out) / max(dt, 1e-9), 1),
                 patches_total=int(sum(ns)), patches_run=pred.patches_run)
    return out, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('ckpt')
    ap.add_argument('windows_dir')
    ap.add_argument('roads_csv')
    ap.add_argument('out_csv')
    ap.add_argument('--patch-m', type=float, default=30.0)
    ap.add_argument('--patch-px', type=int, default=128)
    ap.add_argument('--cascade', type=float, default=None)
    ap.add_argument('--sessions', type=int, default=2)
    ap.add_argument('--threads-per-session', type=int, default=2)
    ap.add_argument('--workers', type=int, default=2)
    ap.add_argument('--batch', type=int, default=32)
    a = ap.parse_args()
    out, stats = run(a.ckpt, a.windows_dir, a.roads_csv, a.patch_m, a.patch_px, a.cascade, a.sessions,
                     a.threads_per_session, a.workers, a.batch, log=lambda s: print(s, flush=True))
    tmp = pathlib.Path(a.out_csv + '.tmp')
    out.to_csv(tmp, index=False)
    tmp.replace(a.out_csv)
    print(stats, flush=True)


if __name__ == '__main__':
    main()
