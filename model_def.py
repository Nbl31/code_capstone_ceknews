"""
model_def.py
Definisi model — SALINAN PERSIS dari sel terakhir notebook (MasterFDHN_Merged).
Nama atribut (branch_stmt, fuse, dst) TIDAK BOLEH diubah, karena harus cocok
dengan key di checkpoint (state_dict).

Satu-satunya tambahan: method `branches()` yang mengembalikan keluaran tiap cabang,
dipakai untuk explainability (kontribusi modul).
"""
import torch
import torch.nn as nn
import torch.nn.functional as F

# --- Hyperparameter (sama dengan notebook) ---
NUM_CLASSES   = 2
OUTPUT_DIM    = 2
DROPOUT       = 0.2
VOCAB_SIZE    = 30522
EMBEDDING_DIM = 128
N_FILTERS     = 128
FILTER_SIZES  = [3, 4, 5]
PADDING_IDX   = 0
HIDDEN_DIM    = 64
N_LAYERS      = 1
BIDIRECTIONAL = True
HFGNN_TAU     = 0.5
MINILM_DIM    = 384
NUM_NUMERICAL = 6   # len(NUMERICAL_COLS)

# Urutan cabang pada torch.cat([...]) di forward — jangan diubah
BRANCH_ORDER = ["stmt", "ctx", "num", "fuzzy", "just", "hfgnn"]


class FuzzyLayer(nn.Module):
    def __init__(self, input_dim, membership_num):
        super().__init__()
        self.input_dim, self.membership_num = input_dim, membership_num
        self.miu = nn.Parameter(torch.Tensor(membership_num, input_dim))
        self.sigma = nn.Parameter(torch.Tensor(membership_num, input_dim))
        nn.init.xavier_uniform_(self.miu)
        nn.init.ones_(self.sigma)

    def forward(self, x):
        bs = x.size(0)
        x_e = x.unsqueeze(1).expand(bs, self.membership_num, self.input_dim)
        m_e = self.miu.unsqueeze(0).expand(bs, self.membership_num, self.input_dim)
        s_e = self.sigma.unsqueeze(0).expand(bs, self.membership_num, self.input_dim)
        return torch.mean(torch.exp((-1 / 2) * ((x_e - m_e) / s_e) ** 2), dim=-1)


class TextCNN(nn.Module):
    def __init__(self, vocab_size, emb_dim, n_filters, filter_sizes, out_dim, dropout, pad_idx):
        super().__init__()
        self.embedding = nn.Embedding(vocab_size, emb_dim, padding_idx=pad_idx)
        self.convs = nn.ModuleList([nn.Conv1d(emb_dim, n_filters, fs) for fs in filter_sizes])
        self.fc = nn.Linear(len(filter_sizes) * n_filters, out_dim)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x):
        emb = self.embedding(x).permute(0, 2, 1)
        conved = [F.relu(c(emb)) for c in self.convs]
        pooled = [F.max_pool1d(c, c.shape[2]).squeeze(2) for c in conved]
        return self.fc(self.dropout(torch.cat(pooled, dim=1)))


class MiniLMBranch(nn.Module):
    def __init__(self, input_dim, out_dim, dropout):
        super().__init__()
        self.mlp = nn.Sequential(nn.Linear(input_dim, 128), nn.LayerNorm(128), nn.ReLU(),
                                 nn.Dropout(dropout), nn.Linear(128, out_dim), nn.ReLU())

    def forward(self, x):
        return self.mlp(x)


class CNNBiLSTM(nn.Module):
    def __init__(self, input_dim, emb_dim, hidden_dim, out_dim, n_layers, bidir, dropout):
        super().__init__()
        self.emb_dim = emb_dim
        self.embedding = nn.Linear(input_dim, emb_dim)
        self.conv = nn.Conv1d(emb_dim, 32, kernel_size=1)
        self.rnn = nn.LSTM(32, hidden_dim, num_layers=n_layers, bidirectional=bidir, dropout=0.0)
        self.fc = nn.Linear(hidden_dim * 2, out_dim)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x):
        emb = self.dropout(self.embedding(x))
        emb = emb.reshape(x.size(0), self.emb_dim, 1)
        conved = F.relu(self.conv(emb)).reshape(1, x.size(0), 32)
        out, _ = self.rnn(conved)
        return self.fc(out.squeeze(0))


class HFGNNLayer(nn.Module):
    def __init__(self, feature_dim, tau=0.5):
        super().__init__()
        self.tau = tau
        self.W_msg = nn.Linear(feature_dim, feature_dim, bias=False)
        self.W_out = nn.Linear(feature_dim, feature_dim, bias=False)

    def _score(self, a, b):
        return (F.cosine_similarity(a.float(), b.float(), dim=-1, eps=1e-8) + 1.0) / 2.0

    def forward(self, nodes):
        msgs = [self.W_msg(n.float()) for n in nodes]
        updated = []
        for i, ni in enumerate(nodes):
            agg = torch.zeros_like(ni, dtype=torch.float)
            for j, nj in enumerate(nodes):
                if i == j:
                    continue
                score = self._score(ni, nj)
                mask = (score >= self.tau).float()
                agg += (mask * score).unsqueeze(1) * msgs[j]
            updated.append(ni.float() + agg)
        return self.W_out(torch.stack(updated, dim=1).mean(dim=1))


class MasterFDHN_Merged(nn.Module):
    def __init__(self):
        super().__init__()
        self.branch_stmt = MiniLMBranch(MINILM_DIM, OUTPUT_DIM, DROPOUT)
        self.branch_ctx = MiniLMBranch(MINILM_DIM, OUTPUT_DIM, DROPOUT)
        self.branch_just = TextCNN(VOCAB_SIZE, EMBEDDING_DIM, N_FILTERS, FILTER_SIZES,
                                   OUTPUT_DIM, DROPOUT, PADDING_IDX)
        self.cnnbilstm = CNNBiLSTM(NUM_NUMERICAL, EMBEDDING_DIM, HIDDEN_DIM, OUTPUT_DIM,
                                   N_LAYERS, BIDIRECTIONAL, DROPOUT)
        self.fuzzy = FuzzyLayer(OUTPUT_DIM, OUTPUT_DIM)
        self.hfgnn = HFGNNLayer(OUTPUT_DIM, HFGNN_TAU)
        self.fuse = nn.Linear(OUTPUT_DIM * 6, NUM_CLASSES)

    def branches(self, stmt, ctx, just, num):
        """Keluaran tiap cabang (masing-masing berdimensi [batch, 2])."""
        o_stmt = self.branch_stmt(stmt)
        o_ctx = self.branch_ctx(ctx)
        o_num = self.cnnbilstm(num)
        o_fuz = self.fuzzy(o_num)
        o_just = self.branch_just(just)
        o_graph = self.hfgnn([o_stmt, o_ctx, o_num, o_fuz, o_just])
        return {"stmt": o_stmt, "ctx": o_ctx, "num": o_num,
                "fuzzy": o_fuz, "just": o_just, "hfgnn": o_graph}

    def forward(self, stmt, ctx, just, num):
        b = self.branches(stmt, ctx, just, num)
        fused = torch.cat([b[k] for k in BRANCH_ORDER], dim=1)
        return self.fuse(fused)
