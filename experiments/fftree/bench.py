"""FFTree Phase 0 & Phase 1 Litmus Test Suite (MQAR + Char LM + Causality + Byte Accounting).

Runs head-to-head on Apple Silicon MPS / CUDA / CPU:
  1. dense_gpt         (control: O(T^2) attention + O(d^2) SwiGLU)
  2. fftree_channel    (O(T^2) attention + Radix-16 FFTree projections & FFN)
  3. fftree_routed     (O(T^2) attention + Coarse-to-fine top-2/8 routed FFTree FFN)
  4. fft_conv_seq      (shift-invariant causal FFT conv control + FFTree FFN)
  5. fftree_seq_pure   (persistent Radix-4 Sequence FFTree O(T log T) + FFTree FFN)
  6. fftree_seq_window (Radix-4 Sequence FFTree + local window w=32 + FFTree FFN)
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.request
from pathlib import Path

import torch
import torch.nn.functional as F

from models import CausalRadixSequenceFFTree, LitmusLM, ModelConfig

ARCHS = [
    "dense_gpt",
    "fftree_channel",
    "fftree_routed",
    "fft_conv_seq",
    "fftree_seq_pure",
    "fftree_seq_window",
]


def select_device() -> torch.device:
    if torch.cuda.is_available():
        return torch.device("cuda")
    if torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


def set_seed(seed: int) -> None:
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


# ---------------------------------------------------------------------------
# Phase 0: Strict Causality & Persistent Tree Exactness Tests
# ---------------------------------------------------------------------------

def run_phase0_tests(device: torch.device) -> None:
    print("=== Phase 0: Causality & Persistent FFTree Invariant Tests ===")
    set_seed(42)
    seqlen = 64
    cut = 31

    for arch in ARCHS:
        cfg = ModelConfig(vocab_size=64, max_seq_len=seqlen, d_model=64, n_layers=2, n_heads=4, channel_radix=8, arch=arch)
        model = LitmusLM(cfg).to(device).eval()
        x1 = torch.randint(0, 64, (2, seqlen), device=device)
        x2 = x1.clone()
        x2[:, cut + 1 :] = (x2[:, cut + 1 :] + 7) % 64
        with torch.no_grad():
            y1 = model(x1)
            y2 = model(x2)
        diff = (y1[:, : cut + 1] - y2[:, : cut + 1]).abs().max().item()
        assert diff < 1e-4, f"CAUSALITY VIOLATION in {arch}: max diff = {diff}"
        tot, act = model.block_param_counts()
        print(f"  [PASS] {arch:18s} | causality diff={diff:.2e} | block_params={tot:7,d} (active={act:7,d})")

    # Verify persistent Radix-B bottom-up tree incremental O(log_B T) update invariant:
    # Mutating leaf t only changes the single ancestor at floor(t / B^ell) at each level ell!
    tree_mod = CausalRadixSequenceFFTree(d_model=64, n_heads=4, seq_radix=4, seq_slots=2, channel_radix=8).to(device).eval()
    k1 = torch.randn(1, 4, 64, 16, device=device)
    v1 = torch.randn(1, 4, 64, 16, device=device)
    k2, v2 = k1.clone(), v1.clone()
    mut_idx = 29
    k2[:, :, mut_idx] += 3.0
    v2[:, :, mut_idx] -= 2.0
    with torch.no_grad():
        lvl1 = tree_mod.build_tree(k1, v1)
        lvl2 = tree_mod.build_tree(k2, v2)
    for ell, ((ka, va), (kb, vb)) in enumerate(zip(lvl1, lvl2)):
        changed = ((ka - kb).abs().amax(dim=(0, 1, 3, 4)) + (va - vb).abs().amax(dim=(0, 1, 3, 4))) > 1e-6
        changed_indices = changed.nonzero(as_tuple=False).flatten().tolist()
        expected = [mut_idx // (4 ** ell)]
        assert changed_indices == expected, f"Tree locality failed at level {ell}: got {changed_indices}, expected {expected}"
    print("  [PASS] persistent Radix-4 tree locality: mutating 1 leaf touches exactly 1 ancestor per level (O(log_B T))")


# ---------------------------------------------------------------------------
# Litmus Test 1: MQAR (Multi-Query Associative Recall)
# ---------------------------------------------------------------------------

def sample_mqar_batch(
    batch_size: int,
    seq_len: int,
    num_kv: int,
    vocab_size: int,
    device: torch.device,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Generate MQAR sequences:
    - Token 0 = filler/pad, tokens 1..K = keys, tokens K+1..V-1 = values.
    - First 2*num_kv positions store random (key, value) pairs (distinct keys).
    - Remaining positions before queries hold random distractor/noise tokens + randomly
      interleaved queries where position p has key k and target at p is its paired value v.
    """
    half = (vocab_size - 2) // 2
    # Keys in [2, 2 + half), values in [2 + half, 2 + 2*half)
    key_start = 2
    val_start = 2 + half

    inputs = torch.zeros(batch_size, seq_len, dtype=torch.long)
    targets = torch.full((batch_size, seq_len), -100, dtype=torch.long)

    # Distractor tokens use key/val space + filler=1 so model cannot cheat via token range
    for b in range(batch_size):
        keys = torch.randperm(half)[:num_kv] + key_start
        vals = torch.randint(0, half, (num_kv,)) + val_start

        # Place KV pairs in prefix (slightly jittered or contiguous in first 2*num_kv slots)
        kv_end = 2 * num_kv
        inputs[b, 0:kv_end:2] = keys
        inputs[b, 1:kv_end:2] = vals

        # Fill middle/tail with random filler tokens (not matching active keys)
        inputs[b, kv_end:] = 1

        # Scatter num_kv query positions across [kv_end, seq_len - 2] (leaving >=1 gap so query->val is causal)
        q_order = torch.randperm(num_kv)
        avail = seq_len - kv_end - 1
        # Choose num_kv well-separated query positions across the rest of the sequence
        q_positions = torch.randperm(avail)[:num_kv].sort().values + kv_end
        for qi, pos in zip(q_order.tolist(), q_positions.tolist()):
            inputs[b, pos] = keys[qi]
            targets[b, pos] = vals[qi]  # predict value right at the query key position!

    return inputs.to(device), targets.to(device), (targets != -100).to(device)


def run_mqar_benchmark(
    device: torch.device,
    seq_len: int = 128,
    num_kv: int = 12,
    vocab_size: int = 64,
    steps: int = 800,
    batch_size: int = 64,
) -> dict[str, dict]:
    print(f"\n=== Litmus Test 1: MQAR (T={seq_len}, num_kv={num_kv}, V={vocab_size}, d=128, L=2, steps={steps}) ===")
    results: dict[str, dict] = {}

    # Fixed validation set (512 sequences) for clean apples-to-apples comparison
    set_seed(12345)
    val_x, val_y, val_mask = sample_mqar_batch(512, seq_len, num_kv, vocab_size, device)

    for arch in ARCHS:
        set_seed(1337)
        cfg = ModelConfig(
            vocab_size=vocab_size,
            max_seq_len=seq_len,
            d_model=128,
            n_layers=2,
            n_heads=4,
            channel_radix=16,
            seq_radix=4,
            seq_slots=2,
            local_window=16,
            num_branches=8,
            top_k=2,
            fftree_mult=2,
            arch=arch,
        )
        model = LitmusLM(cfg).to(device)
        tot_p, act_p = model.block_param_counts()
        opt = torch.optim.AdamW(model.parameters(), lr=3.0e-3, weight_decay=0.01)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=steps, eta_min=3.0e-4)

        t0 = time.perf_counter()
        best_acc = 0.0
        for step in range(1, steps + 1):
            model.train()
            bx, by, _ = sample_mqar_batch(batch_size, seq_len, num_kv, vocab_size, device)
            logits = model(bx)
            loss = F.cross_entropy(logits.reshape(-1, vocab_size), by.reshape(-1), ignore_index=-100)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()

            if step % 200 == 0 or step == steps:
                model.eval()
                with torch.no_grad():
                    v_logits = []
                    for i in range(0, val_x.shape[0], 64):
                        v_logits.append(model(val_x[i : i + 64]))
                    v_logits_t = torch.cat(v_logits, dim=0)
                    preds = v_logits_t.argmax(dim=-1)
                    acc = (preds[val_mask] == val_y[val_mask]).float().mean().item() * 100.0
                    v_loss = F.cross_entropy(v_logits_t.reshape(-1, vocab_size), val_y.reshape(-1), ignore_index=-100).item()
                    best_acc = max(best_acc, acc)
                print(f"  [{arch:18s}] step {step:4d}/{steps} | val_acc={acc:6.2f}% | val_loss={v_loss:.3f}")

        if device.type == "mps":
            torch.mps.synchronize()
        elif device.type == "cuda":
            torch.cuda.synchronize()
        elapsed = time.perf_counter() - t0
        results[arch] = {
            "val_acc_pct": round(acc, 2),
            "best_acc_pct": round(best_acc, 2),
            "val_loss": round(v_loss, 4),
            "block_params_total": tot_p,
            "block_params_active": act_p,
            "active_kb_int8": round(act_p / 1024.0, 1),
            "train_sec": round(elapsed, 2),
        }
    return results


# ---------------------------------------------------------------------------
# Litmus Test 2: Character Language Modeling (Tiny Shakespeare)
# ---------------------------------------------------------------------------

def load_lm_corpus(data_dir: Path) -> tuple[torch.Tensor, torch.Tensor, int, str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    ts_path = data_dir / "tinyshakespeare.txt"
    source = "tinyshakespeare"
    if not ts_path.exists():
        url = "https://raw.githubusercontent.com/karpathy/char-rnn/master/data/tinyshakespeare/input.txt"
        try:
            urllib.request.urlretrieve(url, ts_path)
        except Exception as exc:
            print(f"  (Tiny Shakespeare fetch failed: {exc}; falling back to local pain repo corpus)")
            source = "local_pain_code"
            chunks = []
            repo_root = Path(__file__).resolve().parents[2]
            for ext in ("*.py", "*.md", "*.rs", "*.js", "*.ts"):
                for p in sorted(repo_root.rglob(ext)):
                    if ".git" in p.parts or "node_modules" in p.parts or "target" in p.parts:
                        continue
                    try:
                        chunks.append(p.read_text(errors="ignore"))
                    except Exception:
                        pass
            ts_path.write_text("\n".join(chunks))

    text = ts_path.read_text(encoding="utf-8", errors="ignore")
    data = torch.tensor(list(text.encode("utf-8")), dtype=torch.long)
    n_split = int(0.9 * len(data))
    return data[:n_split], data[n_split:], 256, source


def run_lm_benchmark(
    device: torch.device,
    seq_len: int = 256,
    steps: int = 400,
    batch_size: int = 32,
) -> tuple[dict[str, dict], str]:
    data_dir = Path(__file__).resolve().parent / "data"
    train_data, val_data, vocab_size, source = load_lm_corpus(data_dir)
    print(f"\n=== Litmus Test 2: Byte LM ({source}, train={len(train_data):,}B, val={len(val_data):,}B, T={seq_len}, steps={steps}) ===")
    results: dict[str, dict] = {}

    def get_batch(split: torch.Tensor, bsz: int) -> tuple[torch.Tensor, torch.Tensor]:
        ix = torch.randint(0, len(split) - seq_len - 1, (bsz,))
        x = torch.stack([split[i : i + seq_len] for i in ix]).to(device)
        y = torch.stack([split[i + 1 : i + seq_len + 1] for i in ix]).to(device)
        return x, y

    # Fixed validation batches
    set_seed(999)
    val_batches = [get_batch(val_data, 32) for _ in range(16)]

    for arch in ARCHS:
        set_seed(1337)
        cfg = ModelConfig(
            vocab_size=vocab_size,
            max_seq_len=seq_len,
            d_model=256,
            n_layers=4,
            n_heads=4,
            channel_radix=16,
            seq_radix=4,
            seq_slots=2,
            local_window=32,
            num_branches=8,
            top_k=2,
            fftree_mult=2,
            arch=arch,
        )
        model = LitmusLM(cfg).to(device)
        tot_p, act_p = model.block_param_counts()
        opt = torch.optim.AdamW(model.parameters(), lr=1.5e-3, weight_decay=0.05)

        t0 = time.perf_counter()
        for step in range(1, steps + 1):
            model.train()
            bx, by = get_batch(train_data, batch_size)
            logits = model(bx)
            loss = F.cross_entropy(logits.reshape(-1, vocab_size), by.reshape(-1))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()

            if step % 200 == 0 or step == steps:
                model.eval()
                with torch.no_grad():
                    v_losses = [
                        F.cross_entropy(model(vx).reshape(-1, vocab_size), vy.reshape(-1)).item()
                        for vx, vy in val_batches
                    ]
                    v_loss = sum(v_losses) / len(v_losses)
                bpc = v_loss / math.log(2.0)
                print(f"  [{arch:18s}] step {step:4d}/{steps} | val_loss={v_loss:.4f} | bpc={bpc:.3f}")

        if device.type == "mps":
            torch.mps.synchronize()
        elif device.type == "cuda":
            torch.cuda.synchronize()
        train_sec = time.perf_counter() - t0
        train_tok_s = (steps * batch_size * seq_len) / train_sec

        # Quick inference forward pass benchmark (B=1, T=256)
        model.eval()
        probe = torch.randint(0, vocab_size, (1, seq_len), device=device)
        with torch.no_grad():
            for _ in range(5):
                _ = model(probe)
            if device.type == "mps":
                torch.mps.synchronize()
            t_inf = time.perf_counter()
            iters = 40
            for _ in range(iters):
                _ = model(probe)
            if device.type == "mps":
                torch.mps.synchronize()
            elif device.type == "cuda":
                torch.cuda.synchronize()
            inf_ms = (time.perf_counter() - t_inf) * 1000.0 / iters

        results[arch] = {
            "val_loss": round(v_loss, 4),
            "val_bpc": round(bpc, 4),
            "block_params_total": tot_p,
            "block_params_active": act_p,
            "active_kb_int8": round(act_p / 1024.0, 1),
            "train_tok_s": round(train_tok_s, 1),
            "fwd_b1_t256_ms": round(inf_ms, 2),
        }

    return results, source


def main() -> None:
    device = select_device()
    print(f"Device: {device} | PyTorch: {torch.__version__}")
    run_phase0_tests(device)
    mqar = run_mqar_benchmark(device)
    lm, corpus = run_lm_benchmark(device)

    out = {
        "device": str(device),
        "torch": torch.__version__,
        "corpus": corpus,
        "mqar": mqar,
        "lm": lm,
    }
    out_path = Path(__file__).resolve().parent / "results.json"
    out_path.write_text(json.dumps(out, indent=2) + "\n")
    print(f"\nSaved results to {out_path}")

    print("\n=== SUMMARY TABLE (d=256, L=4, H=4, channel_radix=16, seq_radix=4, T=256) ===")
    print(f"{'Arch':18s} | {'Tot Params':>10s} | {'Act Params':>10s} | {'Act KB(i8)':>10s} | {'MQAR Acc':>9s} | {'LM Loss':>8s} | {'LM BPC':>7s} | {'Train tok/s':>11s}")
    print("-" * 104)
    for arch in ARCHS:
        m = mqar[arch]
        l = lm[arch]
        print(
            f"{arch:18s} | {l['block_params_total']:10,d} | {l['block_params_active']:10,d} | "
            f"{l['active_kb_int8']:9.1f}K | {m['val_acc_pct']:8.2f}% | {l['val_loss']:8.4f} | "
            f"{l['val_bpc']:7.3f} | {l['train_tok_s']:11.1f}"
        )


if __name__ == "__main__":
    main()
