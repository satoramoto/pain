# FFTree Experiments (Phase 0 & Phase 1)

Reproducible experiments for [satoramoto/pain#7](https://github.com/satoramoto/pain/issues/7): evaluating the **Radix-$B$ FFTree** both as a persistent $O(\log_B T)$ spectral tree data structure and as an L2-SRAM-resident neural architecture trained from scratch.

## Architectures (`models.py`)

| Name | Sequence Mixer | Channel Mixer (Proj + FFN) | Complexity (Seq / Chan) |
|---|---|---|---|
| `dense_gpt` | RoPE Causal Self-Attention | Dense `nn.Linear` + SwiGLU | $O(T^2)$ / $O(d^2)$ |
| `fftree_channel` | RoPE Causal Self-Attention | Radix-16 Butterfly + In-Tree SwiGLU | $O(T^2)$ / $O(d \log_B d)$ |
| `fftree_routed` | RoPE Causal Self-Attention | Coarse-to-Fine Top-$2/8$ Routed Radix-16 FFTree | $O(T^2)$ / $O(d \log_B d)$ active |
| `fft_conv_seq` | Shift-Invariant Causal FFT Conv (control) | Radix-16 FFTree | $O(T \log T)$ / $O(d \log_B d)$ |
| `fftree_seq_pure` | Persistent Causal Radix-4 Sequence FFTree | Radix-16 FFTree | $O(T B \log_B T)$ / $O(d \log_B d)$ |
| `fftree_seq_window` | Persistent Radix-4 Sequence FFTree + Local Window ($w=32$) | Radix-16 FFTree | $O(T (w + B \log_B T))$ / $O(d \log_B d)$ |

## Run

```sh
python3 experiments/fftree/bench.py
```

This runs:
1. **Phase 0**: Strict causality verification (`max |Δlogits| < 1e-4` under future-token perturbation) on all 6 architectures + $O(\log_B T)$ single-path locality check on the persistent Radix-4 bottom-up tree.
2. **Litmus Test 1**: Multi-Query Associative Recall (MQAR).
3. **Litmus Test 2**: Tiny Shakespeare Byte Language Modeling (`T=256`, `d=256`, `L=4`), logging validation loss, BPC, total vs. active block parameters, active INT8 weight footprint (KB), and throughput.

See [`RESULTS.md`](./RESULTS.md) for verified runs and analysis.
