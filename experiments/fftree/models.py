"""FFTree reference models and dense baselines for Phase 0/1 litmus tests.

All sequence models are strictly causal: logits[:, t] depends only on tokens[:, :t+1].
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F


@dataclass
class ModelConfig:
    vocab_size: int = 256
    max_seq_len: int = 512
    d_model: int = 256
    n_layers: int = 4
    n_heads: int = 4
    channel_radix: int = 16
    seq_radix: int = 4
    seq_slots: int = 2
    local_window: int = 0
    num_branches: int = 8
    top_k: int = 2
    fftree_mult: int = 2
    arch: str = "dense_gpt"
    # Supported arch values:
    #   dense_gpt         - Standard RoPE causal attention + dense SwiGLU FFN
    #   fftree_channel    - RoPE causal attention + Radix-B FFTree projections & FFN
    #   fftree_routed     - RoPE causal attention + Coarse-to-fine top-k routed FFTree FFN
    #   fft_conv_seq      - Shift-invariant causal FFT conv (control) + FFTree FFN
    #   fftree_seq_pure   - Persistent Radix-B Sequence FFTree (O(T log T)) + FFTree FFN
    #   fftree_seq_window - Radix-B Sequence FFTree + local window + FFTree FFN


class RMSNorm(nn.Module):
    def __init__(self, dim: int, eps: float = 1e-6):
        super().__init__()
        self.eps = eps
        self.weight = nn.Parameter(torch.ones(dim))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        norm = x.pow(2).mean(dim=-1, keepdim=True).add(self.eps).rsqrt()
        return x * norm * self.weight


def apply_rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    # x: (B, H, T, D)
    d2 = x.shape[-1] // 2
    x1, x2 = x[..., :d2], x[..., d2:]
    return torch.cat([x1 * cos - x2 * sin, x1 * sin + x2 * cos], dim=-1)


def precompute_rope(max_len: int, head_dim: int, device: torch.device) -> tuple[torch.Tensor, torch.Tensor]:
    theta = 10000.0 ** (-torch.arange(0, head_dim, 2, device=device, dtype=torch.float32) / head_dim)
    pos = torch.arange(max_len, device=device, dtype=torch.float32)
    freqs = torch.outer(pos, theta)
    return freqs.cos()[None, None, :, :], freqs.sin()[None, None, :, :]


class RadixButterflyLinear(nn.Module):
    """Learned Radix-B Cooley-Tukey butterfly tree over channel dimension d = B^2.

    Every butterfly node is a B x B matrix tile (native hardware MMA atom),
    separated by a stride/roots-of-unity transpose and optional in-tree SiLU.
    """

    def __init__(self, d_in: int, d_out: int | None = None, radix: int = 16, in_tree_act: bool = True):
        super().__init__()
        d_out = d_in if d_out is None else d_out
        if d_in % radix != 0 or d_out % radix != 0:
            raise ValueError(f"d_in={d_in} and d_out={d_out} must be divisible by radix={radix}")
        self.d_in = d_in
        self.d_out = d_out
        self.radix = radix
        self.groups_in = d_in // radix
        self.groups_out = d_out // radix
        self.in_tree_act = in_tree_act

        # Level 0: G_in independent (radix x radix) tiles
        self.w0 = nn.Parameter(torch.empty(self.groups_in, radix, radix))
        # Level 1: after transpose (radix, G_in) -> map G_in -> G_out per radix lane
        self.w1 = nn.Parameter(torch.empty(radix, self.groups_in, self.groups_out))
        self.reset_parameters()

    def reset_parameters(self) -> None:
        # Exact fan-in variance for 3D batched (G, in, out) radix tiles
        bound0 = 1.0 / math.sqrt(self.radix)
        bound1 = 1.0 / math.sqrt(self.groups_in)
        nn.init.uniform_(self.w0, -bound0, bound0)
        nn.init.uniform_(self.w1, -bound1, bound1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        orig_shape = x.shape[:-1]
        y = x.reshape(*orig_shape, self.groups_in, self.radix)
        y = torch.einsum("...gb,gbo->...go", y, self.w0)
        if self.in_tree_act:
            y = F.silu(y)
        # Stride transpose between radix levels
        y = y.transpose(-2, -1)  # (..., radix, groups_in)
        y = torch.einsum("...rg,rgo->...ro", y, self.w1)  # (..., radix, groups_out)
        y = y.transpose(-2, -1).reshape(*orig_shape, self.d_out)
        return y


class DenseSwiGLU(nn.Module):
    def __init__(self, d_model: int):
        super().__init__()
        hidden = int(round(d_model * 8 / 3 / 16) * 16)
        self.w_gate = nn.Linear(d_model, hidden, bias=False)
        self.w_val = nn.Linear(d_model, hidden, bias=False)
        self.w_out = nn.Linear(hidden, d_model, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.w_out(F.silu(self.w_gate(x)) * self.w_val(x))


class FFTreeChannelFFN(nn.Module):
    """Radix-B FFTree FFN with gated nonlinearity directly at internal tree nodes.

    No round-trip IFFT and zero dense d x d weight matrices.
    """

    def __init__(self, d_model: int, radix: int = 16, mult: int = 2):
        super().__init__()
        if d_model % radix != 0:
            raise ValueError(f"d_model={d_model} must be divisible by radix={radix}")
        self.d_model = d_model
        self.radix = radix
        self.groups = d_model // radix
        self.mid = radix * mult

        # Level 0: G independent tiles mapping radix -> 2*mid (gate + val inside the tree)
        self.w0_gv = nn.Parameter(torch.empty(self.groups, radix, 2 * self.mid))
        # Level 1 (after stride transpose): mix across groups with gated spectral leaf
        self.w1_gv = nn.Parameter(torch.empty(self.mid, self.groups, 2 * self.groups))
        # Level 2 (collapse back to radix per group)
        self.w2 = nn.Parameter(torch.empty(self.groups, self.mid, radix))
        self.reset_parameters()

    def reset_parameters(self) -> None:
        scale0 = 1.0 / math.sqrt(self.radix)
        scale1 = 1.0 / math.sqrt(self.groups)
        scale2 = 1.0 / math.sqrt(self.mid)
        nn.init.uniform_(self.w0_gv, -scale0, scale0)
        nn.init.uniform_(self.w1_gv, -scale1, scale1)
        nn.init.uniform_(self.w2, -scale2, scale2)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        orig_shape = x.shape[:-1]
        h = x.reshape(*orig_shape, self.groups, self.radix)
        gv0 = torch.einsum("...gb,gbm->...gm", h, self.w0_gv)
        g0, v0 = gv0.chunk(2, dim=-1)
        h = F.silu(g0) * v0  # (..., groups, mid)

        # Transpose to mix across groups (level 1 of radix tree)
        h = h.transpose(-2, -1)  # (..., mid, groups)
        gv1 = torch.einsum("...mg,mgo->...mo", h, self.w1_gv)
        g1, v1 = gv1.chunk(2, dim=-1)
        h = F.silu(g1) * v1  # (..., mid, groups)

        # Transpose back and project leaf -> radix
        h = h.transpose(-2, -1)  # (..., groups, mid)
        out = torch.einsum("...gm,gmb->...gb", h, self.w2)
        return out.reshape(*orig_shape, self.d_model)


class FFTreeRoutedFFN(nn.Module):
    """Coarse-to-fine spectral routed FFTree lookup table.

    Shared L2-hot Level-0 butterfly computes coarse node amplitudes; a tiny router
    activates only top-k of E spectral leaf branches per token.
    """

    def __init__(self, d_model: int, radix: int = 16, num_branches: int = 8, top_k: int = 2, mult: int = 2):
        super().__init__()
        self.d_model = d_model
        self.radix = radix
        self.groups = d_model // radix
        self.mid = radix * mult
        self.num_branches = num_branches
        self.top_k = top_k

        # Shared L2-hot coarse stem (Level 0)
        self.w0_gv = nn.Parameter(torch.empty(self.groups, radix, 2 * self.mid))
        # Router inspects coarse node amplitudes (mean across mid per group -> G dims, plus global summary)
        self.router = nn.Linear(self.groups * 2, num_branches, bias=False)
        # Routed spectral leaf branches (E branches, only top_k active per token)
        self.branch_w1 = nn.Parameter(torch.empty(num_branches, self.mid, self.groups, self.groups))
        self.branch_w2 = nn.Parameter(torch.empty(num_branches, self.groups, self.mid, radix))
        self.reset_parameters()

    def reset_parameters(self) -> None:
        nn.init.uniform_(self.w0_gv, -1.0 / math.sqrt(self.radix), 1.0 / math.sqrt(self.radix))
        nn.init.uniform_(self.branch_w1, -1.0 / math.sqrt(self.groups), 1.0 / math.sqrt(self.groups))
        nn.init.uniform_(self.branch_w2, -1.0 / math.sqrt(self.mid), 1.0 / math.sqrt(self.mid))

    def active_param_count(self) -> int:
        shared = self.w0_gv.numel() + self.router.weight.numel()
        per_branch = (self.branch_w1.numel() + self.branch_w2.numel()) // self.num_branches
        return shared + self.top_k * per_branch

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        orig_shape = x.shape[:-1]
        n_tok = x.numel() // self.d_model
        h = x.reshape(n_tok, self.groups, self.radix)
        gv0 = torch.einsum("ngb,gbm->ngm", h, self.w0_gv)
        g0, v0 = gv0.chunk(2, dim=-1)
        h = F.silu(g0) * v0  # (N, G, mid)

        # Coarse spectral node features: mean and L2 energy per group
        node_mean = h.mean(dim=-1)
        node_energy = h.pow(2).mean(dim=-1).add(1e-6).sqrt()
        route_logits = self.router(torch.cat([node_mean, node_energy], dim=-1))
        top_vals, top_idx = torch.topk(route_logits, self.top_k, dim=-1)
        top_weights = F.softmax(top_vals, dim=-1)  # (N, top_k)

        # Execute only top_k branches per token via branch-grouped dispatch (no O(N) weight gather)
        h_t = h.transpose(1, 2)  # (N, mid, G)
        out = torch.zeros(n_tok, self.groups, self.radix, device=x.device, dtype=x.dtype)
        for k_slot in range(self.top_k):
            b_ids = top_idx[:, k_slot]  # (N,)
            w_slot = top_weights[:, k_slot][:, None, None]  # (N, 1, 1)
            for e in range(self.num_branches):
                idx = (b_ids == e).nonzero(as_tuple=False).squeeze(-1)
                if idx.numel() == 0:
                    continue
                y = torch.einsum("nmg,mgo->nmo", h_t[idx], self.branch_w1[e])
                y = F.silu(y).transpose(1, 2)  # (N_e, G, mid)
                y = torch.einsum("ngm,gmb->ngb", y, self.branch_w2[e])
                out.index_add_(0, idx, w_slot[idx] * y)

        return out.reshape(*orig_shape, self.d_model)


class CausalSelfAttention(nn.Module):
    def __init__(self, d_model: int, n_heads: int, use_fftree_proj: bool = False, radix: int = 16):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads
        if use_fftree_proj:
            self.wq = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
            self.wk = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
            self.wv = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
            self.wo = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
        else:
            self.wq = nn.Linear(d_model, d_model, bias=False)
            self.wk = nn.Linear(d_model, d_model, bias=False)
            self.wv = nn.Linear(d_model, d_model, bias=False)
            self.wo = nn.Linear(d_model, d_model, bias=False)

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        bsz, seqlen, _ = x.shape
        q = self.wq(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        k = self.wk(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        v = self.wv(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        q = apply_rope(q, cos[:, :, :seqlen, :], sin[:, :, :seqlen, :])
        k = apply_rope(k, cos[:, :, :seqlen, :], sin[:, :, :seqlen, :])
        y = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        y = y.transpose(1, 2).contiguous().view(bsz, seqlen, self.d_model)
        return self.wo(y)


class CausalFFTConvMixer(nn.Module):
    """Strictly causal shift-invariant FFT convolution control (Hyena/FNet-style).

    Built by zero-padding a causal length-T impulse response to 2T so wrap-around
    aliasing is mathematically impossible.
    """

    def __init__(self, d_model: int, max_seq_len: int, radix: int = 16):
        super().__init__()
        self.d_model = d_model
        self.max_seq_len = max_seq_len
        self.in_proj = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
        self.gate_proj = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
        self.out_proj = RadixButterflyLinear(d_model, d_model, radix=radix, in_tree_act=False)
        # Exponentially decayed causal impulse kernel
        decay = torch.linspace(0.0, -4.0, max_seq_len).exp()[:, None]
        self.kernel = nn.Parameter(torch.randn(max_seq_len, d_model) * 0.02 * decay)

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        _, seqlen, _ = x.shape
        n_fft = 1 << (2 * seqlen - 1).bit_length()
        u = self.in_proj(x)
        g = F.silu(self.gate_proj(x))
        k = self.kernel[:seqlen]  # causal taps 0..seqlen-1
        # FFT runs on float32 cleanly on MPS/CPU
        u_f = torch.fft.rfft(u.float(), n=n_fft, dim=1)
        k_f = torch.fft.rfft(k.float(), n=n_fft, dim=0)[None, :, :]
        y = torch.fft.irfft(u_f * k_f, n=n_fft, dim=1)[:, :seqlen, :].to(x.dtype)
        return self.out_proj(y * g)


class CausalRadixSequenceFFTree(nn.Module):
    """Persistent Strictly-Causal Radix-B Sequence FFTree (O(T * B * log_B T)).

    Bottom-up: groups B children into M-slot content-salient spectral parent summaries.
      Appending 1 leaf token updates only O(log_B T) ancestor nodes.
    Top-down causal read: every position t queries ONLY its strictly earlier left
      siblings at every level 0..log_B(T)-1 — an exact canonical disjoint partition
      of prefix [0, t) into at most (B - 1) * log_B(T) tree nodes, plus optional
      exact local window w.
    """

    def __init__(
        self,
        d_model: int,
        n_heads: int = 4,
        seq_radix: int = 4,
        seq_slots: int = 2,
        channel_radix: int = 16,
        local_window: int = 0,
    ):
        super().__init__()
        self.d_model = d_model
        self.n_heads = n_heads
        self.head_dim = d_model // n_heads
        self.radix = seq_radix
        self.slots = seq_slots
        self.local_window = local_window

        # Tree node projections use Radix-B butterfly linear (zero dense d x d!)
        self.wq = RadixButterflyLinear(d_model, d_model, radix=channel_radix, in_tree_act=False)
        self.wk = RadixButterflyLinear(d_model, d_model, radix=channel_radix, in_tree_act=False)
        self.wv = RadixButterflyLinear(d_model, d_model, radix=channel_radix, in_tree_act=False)
        self.wo = RadixButterflyLinear(d_model, d_model, radix=channel_radix, in_tree_act=False)

        # Learned per-head multi-slot spectral summary queries for bottom-up tree pooling.
        # Each parent node summarizes B children into M=seq_slots salient spectral slots.
        self.slot_queries = nn.Parameter(torch.randn(n_heads, seq_slots, self.head_dim) * (1.0 / math.sqrt(self.head_dim)))
        # Per-position radix twiddle phase (roots-of-unity inspired modulation per child slot 0..B-1)
        self.child_twiddle = nn.Parameter(torch.ones(n_heads, seq_radix, self.head_dim))
        self.level_bias = nn.Parameter(torch.zeros(8, n_heads))  # up to radix^8 sequence length

    def _pool_level(
        self, k_nodes: torch.Tensor, v_nodes: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Pool N nodes of M slots each into N//B parent nodes of M slots each.

        k_nodes, v_nodes: (Bsz, H, N, M_in, D) -> (Bsz, H, N//R, M_out, D)
        """
        bsz, heads, n_nodes, m_in, dim = k_nodes.shape
        r = self.radix
        n_parents = n_nodes // r

        # Reshape into parent groups of R children, applying child twiddle per child slot
        tw = self.child_twiddle[None, :, None, :, None, :]  # (1, H, 1, R, 1, D)
        kg = k_nodes.view(bsz, heads, n_parents, r, m_in, dim) * tw
        vg = v_nodes.view(bsz, heads, n_parents, r, m_in, dim)
        kg_flat = kg.reshape(bsz, heads, n_parents, r * m_in, dim)
        vg_flat = vg.reshape(bsz, heads, n_parents, r * m_in, dim)

        # Content-salient spectral slot pooling: slot_queries attend across R*m_in child slots
        scores = torch.einsum("bhpcd,hsd->bhpsc", kg_flat, self.slot_queries) / math.sqrt(dim)
        weights = F.softmax(scores, dim=-1)  # (Bsz, H, n_parents, M_out, R*m_in)
        k_parent = torch.einsum("bhpsc,bhpcd->bhpsd", weights, kg_flat)
        v_parent = torch.einsum("bhpsc,bhpcd->bhpsd", weights, vg_flat)
        return k_parent, v_parent

    def build_tree(
        self, k_leaf: torch.Tensor, v_leaf: torch.Tensor
    ) -> list[tuple[torch.Tensor, torch.Tensor]]:
        """Build all levels of the Radix-B persistent tree bottom-up."""
        levels: list[tuple[torch.Tensor, torch.Tensor]] = [(k_leaf.unsqueeze(3), v_leaf.unsqueeze(3))]
        k_cur, v_cur = levels[0]
        while k_cur.shape[2] >= self.radix:
            k_cur, v_cur = self._pool_level(k_cur, v_cur)
            levels.append((k_cur, v_cur))
        return levels

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        bsz, seqlen, _ = x.shape
        r = self.radix
        # Pad seqlen up to a power of r
        depth = max(1, math.ceil(math.log(max(seqlen, 2), r)))
        padded_len = r ** depth
        pad = padded_len - seqlen

        q = self.wq(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        k = self.wk(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        v = self.wv(x).view(bsz, seqlen, self.n_heads, self.head_dim).transpose(1, 2)
        q = apply_rope(q, cos[:, :, :seqlen, :], sin[:, :, :seqlen, :])
        k = apply_rope(k, cos[:, :, :seqlen, :], sin[:, :, :seqlen, :])

        if pad > 0:
            k_pad = F.pad(k, (0, 0, 0, pad))
            v_pad = F.pad(v, (0, 0, 0, pad))
        else:
            k_pad, v_pad = k, v

        # Build persistent bottom-up Radix-B summary tree
        levels = self.build_tree(k_pad, v_pad)

        # Gather strictly-causal left-sibling tree nodes for every token position t in 0..seqlen-1
        pos = torch.arange(seqlen, device=x.device)
        all_logits: list[torch.Tensor] = []
        all_vals: list[torch.Tensor] = []
        scale = 1.0 / math.sqrt(self.head_dim)

        # Self token (always causal, distance 0)
        self_logit = (q * k).sum(dim=-1, keepdim=True) * scale  # (Bsz, H, T, 1)
        all_logits.append(self_logit)
        all_vals.append(v.unsqueeze(3))  # (Bsz, H, T, 1, D)

        # Level-by-level strictly earlier left siblings
        for ell in range(depth):
            k_ell, v_ell = levels[ell]  # (Bsz, H, N_ell, M_ell, D)
            m_ell = k_ell.shape[3]
            block_size = r ** ell
            block_idx = pos // block_size  # (T,)
            slot_in_parent = block_idx % r  # (T,) in 0..r-1
            parent_base = (block_idx // r) * r  # (T,)

            # Offsets 0..r-2 represent potential strictly earlier left siblings (at most r-1 of them)
            sib_offsets = torch.arange(r - 1, device=x.device)[None, :]  # (1, r-1)
            valid_mask = sib_offsets < slot_in_parent[:, None]  # (T, r-1) strictly causal!
            sib_idx = (parent_base[:, None] + sib_offsets).clamp(max=k_ell.shape[2] - 1)  # (T, r-1)

            # Gather sibling keys and values: (Bsz, H, T, r-1, M_ell, D)
            flat_idx = sib_idx.reshape(-1)
            k_sib = k_ell[:, :, flat_idx, :, :].view(bsz, self.n_heads, seqlen, (r - 1) * m_ell, self.head_dim)
            v_sib = v_ell[:, :, flat_idx, :, :].view(bsz, self.n_heads, seqlen, (r - 1) * m_ell, self.head_dim)

            logits_ell = torch.einsum("bhtd,bhtsd->bhts", q, k_sib) * scale
            logits_ell = logits_ell + self.level_bias[ell][None, :, None, None]
            # Mask invalid (non-existent left sibling) positions to -inf
            valid_exp = valid_mask.unsqueeze(-1).expand(seqlen, r - 1, m_ell).reshape(1, 1, seqlen, (r - 1) * m_ell)
            logits_ell = logits_ell.masked_fill(~valid_exp, -1e9)
            all_logits.append(logits_ell)
            all_vals.append(v_sib)

        # Optional exact local window at the leaves (tokens t-w .. t-1)
        if self.local_window > 0:
            w = self.local_window
            win_offsets = torch.arange(1, w + 1, device=x.device)[None, :]  # (1, w)
            win_pos = pos[:, None] - win_offsets  # (T, w)
            win_valid = win_pos >= 0
            win_idx = win_pos.clamp(min=0).reshape(-1)
            k_win = k[:, :, win_idx, :].view(bsz, self.n_heads, seqlen, w, self.head_dim)
            v_win = v[:, :, win_idx, :].view(bsz, self.n_heads, seqlen, w, self.head_dim)
            logits_win = torch.einsum("bhtd,bhtwd->bhtw", q, k_win) * scale
            logits_win = logits_win.masked_fill(~win_valid[None, None, :, :], -1e9)
            all_logits.append(logits_win)
            all_vals.append(v_win)

        cat_logits = torch.cat(all_logits, dim=-1)  # (Bsz, H, T, K_tree)
        cat_vals = torch.cat(all_vals, dim=3)       # (Bsz, H, T, K_tree, D)
        attn = F.softmax(cat_logits, dim=-1)
        y = torch.einsum("bhts,bhtsd->bhtd", attn, cat_vals)
        y = y.transpose(1, 2).contiguous().view(bsz, seqlen, self.d_model)
        return self.wo(y)


class Block(nn.Module):
    def __init__(self, cfg: ModelConfig):
        super().__init__()
        self.norm1 = RMSNorm(cfg.d_model)
        self.norm2 = RMSNorm(cfg.d_model)

        if cfg.arch == "dense_gpt":
            self.mixer = CausalSelfAttention(cfg.d_model, cfg.n_heads, use_fftree_proj=False)
            self.ffn = DenseSwiGLU(cfg.d_model)
        elif cfg.arch == "fftree_channel":
            self.mixer = CausalSelfAttention(cfg.d_model, cfg.n_heads, use_fftree_proj=True, radix=cfg.channel_radix)
            self.ffn = FFTreeChannelFFN(cfg.d_model, radix=cfg.channel_radix, mult=cfg.fftree_mult)
        elif cfg.arch == "fftree_routed":
            self.mixer = CausalSelfAttention(cfg.d_model, cfg.n_heads, use_fftree_proj=True, radix=cfg.channel_radix)
            self.ffn = FFTreeRoutedFFN(
                cfg.d_model,
                radix=cfg.channel_radix,
                num_branches=cfg.num_branches,
                top_k=cfg.top_k,
                mult=cfg.fftree_mult,
            )
        elif cfg.arch == "fft_conv_seq":
            self.mixer = CausalFFTConvMixer(cfg.d_model, cfg.max_seq_len, radix=cfg.channel_radix)
            self.ffn = FFTreeChannelFFN(cfg.d_model, radix=cfg.channel_radix, mult=cfg.fftree_mult)
        elif cfg.arch == "fftree_seq_pure":
            self.mixer = CausalRadixSequenceFFTree(
                cfg.d_model,
                n_heads=cfg.n_heads,
                seq_radix=cfg.seq_radix,
                seq_slots=cfg.seq_slots,
                channel_radix=cfg.channel_radix,
                local_window=0,
            )
            self.ffn = FFTreeChannelFFN(cfg.d_model, radix=cfg.channel_radix, mult=cfg.fftree_mult)
        elif cfg.arch == "fftree_seq_window":
            self.mixer = CausalRadixSequenceFFTree(
                cfg.d_model,
                n_heads=cfg.n_heads,
                seq_radix=cfg.seq_radix,
                seq_slots=cfg.seq_slots,
                channel_radix=cfg.channel_radix,
                local_window=cfg.local_window if cfg.local_window > 0 else 32,
            )
            self.ffn = FFTreeChannelFFN(cfg.d_model, radix=cfg.channel_radix, mult=cfg.fftree_mult)
        else:
            raise ValueError(f"Unknown arch: {cfg.arch}")

    def forward(self, x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
        x = x + self.mixer(self.norm1(x), cos, sin)
        x = x + self.ffn(self.norm2(x))
        return x


class LitmusLM(nn.Module):
    def __init__(self, cfg: ModelConfig):
        super().__init__()
        self.cfg = cfg
        self.tok_emb = nn.Embedding(cfg.vocab_size, cfg.d_model)
        nn.init.normal_(self.tok_emb.weight, mean=0.0, std=0.02)
        self.blocks = nn.ModuleList([Block(cfg) for _ in range(cfg.n_layers)])
        self.norm_f = RMSNorm(cfg.d_model)
        self.lm_head = nn.Linear(cfg.d_model, cfg.vocab_size, bias=False)
        # Weight tying
        self.lm_head.weight = self.tok_emb.weight
        self.register_buffer("rope_cos", torch.empty(0), persistent=False)
        self.register_buffer("rope_sin", torch.empty(0), persistent=False)

    def _ensure_rope(self, seqlen: int, device: torch.device) -> tuple[torch.Tensor, torch.Tensor]:
        if self.rope_cos.numel() == 0 or self.rope_cos.shape[2] < seqlen or self.rope_cos.device != device:
            cos, sin = precompute_rope(max(seqlen, self.cfg.max_seq_len), self.cfg.d_model // self.cfg.n_heads, device)
            self.rope_cos = cos
            self.rope_sin = sin
        return self.rope_cos, self.rope_sin

    def block_param_counts(self) -> tuple[int, int]:
        """Returns (total_block_params, active_block_params_per_token)."""
        total = sum(p.numel() for b in self.blocks for p in b.parameters())
        active = 0
        for b in self.blocks:
            active += sum(p.numel() for p in b.norm1.parameters())
            active += sum(p.numel() for p in b.norm2.parameters())
            active += sum(p.numel() for p in b.mixer.parameters())
            if isinstance(b.ffn, FFTreeRoutedFFN):
                active += b.ffn.active_param_count()
            else:
                active += sum(p.numel() for p in b.ffn.parameters())
        return total, active

    def forward(self, idx: torch.Tensor) -> torch.Tensor:
        _, seqlen = idx.shape
        cos, sin = self._ensure_rope(seqlen, idx.device)
        x = self.tok_emb(idx)
        for blk in self.blocks:
            x = blk(x, cos, sin)
        return self.lm_head(self.norm_f(x))
