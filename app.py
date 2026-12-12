"""
app.py — Backend API deteksi fake news (FastAPI, tanpa database).

Prinsip: model dimuat SEKALI saat server menyala, lalu tiap request hanya
memproses satu teks. Tidak ada training, tidak ada dataset yang dibaca saat runtime.

Jalankan lokal:
    uvicorn app:app --reload --port 7860
Dokumentasi interaktif otomatis: http://localhost:7860/docs
"""
import json
import os
import re
import threading
import time
from contextlib import asynccontextmanager

import joblib
import numpy as np
import torch
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sentence_transformers import SentenceTransformer
from transformers import BertTokenizer

from model_def import BRANCH_ORDER, NUM_NUMERICAL, MasterFDHN_Merged

# ----------------------------------------------------------------------------
# Konfigurasi
# ----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ART_DIR = os.path.join(BASE_DIR, "artifacts")
CHECKPOINT_PATH = os.path.join(ART_DIR, "checkpoint_Capstone_FINAL.pt")
META_PATH = os.path.join(ART_DIR, "meta.json")            # dibuat export_artifacts.py
TOPIC_CLF_PATH = os.path.join(ART_DIR, "topic_clf.joblib")  # opsional
DOMAIN_CLF_PATH = os.path.join(ART_DIR, "domain_clf.joblib")  # opsional

MINILM_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
BERT_NAME = "bert-base-uncased"

MIN_CHARS, MAX_CHARS = 20, 5000
# Kolom `topic` di dataset berisi URL/nama, bukan kategori topik, jadi tebakan topik dimatikan.
# Nyalakan lagi dengan environment variable ENABLE_TOPIC=1 kalau sudah punya classifier topik yang bagus.
ENABLE_TOPIC = os.getenv("ENABLE_TOPIC", "0") == "1"
LABELS = {0: "Fake", 1: "Real"}          # di notebook: 0 = Fake, 1 = Legit

# Nama modul yang ramah untuk UI. `informative=False` artinya cabang itu menerima
# input DEFAULT (karena user hanya memasukkan teks), jadi kontribusinya hampir konstan.
BRANCH_INFO = {
    "stmt":  {"label": "Makna teks (MiniLM)",      "informative": True},
    "ctx":   {"label": "Konteks (default)",         "informative": False},
    "num":   {"label": "Riwayat numerik (default)", "informative": False},
    "fuzzy": {"label": "Fuzzy (default)",           "informative": False},
    "just":  {"label": "Justification/TextCNN (default)", "informative": False},
    "hfgnn": {"label": "Penggabung graf HFGNN",     "informative": True},
}

S = {}                       # tempat menyimpan model & artefak yang dimuat sekali
LOCK = threading.Lock()      # satu inferensi pada satu waktu (aman & hemat CPU)


# ----------------------------------------------------------------------------
# Startup: muat semuanya sekali
# ----------------------------------------------------------------------------
def load_checkpoint(path):
    # weights_only=True lebih aman; fallback dipakai karena checkpoint-mu menyimpan
    # angka numpy (f1) yang ditolak mode aman. Hanya pakai fallback untuk file SENDIRI.
    try:
        return torch.load(path, map_location="cpu", weights_only=True)
    except Exception:
        return torch.load(path, map_location="cpu", weights_only=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    t0 = time.time()
    torch.set_num_threads(int(os.getenv("TORCH_THREADS", "2")))

    minilm = SentenceTransformer(MINILM_NAME, device="cpu")
    tok = BertTokenizer.from_pretrained(BERT_NAME)

    with open(META_PATH, encoding="utf-8") as f:
        meta = json.load(f)
    just_len = int(meta["just_len"])   # panjang padding justification saat TRAINING

    model = MasterFDHN_Merged()
    ckpt = load_checkpoint(CHECKPOINT_PATH)
    model.load_state_dict(ckpt["model_state_dict"])
    model.eval()

    # Input default untuk cabang yang tidak diisi user (sama dengan baris TALLIP saat training):
    #   konteks    -> 5 kolom bernilai 'NaN' digabung spasi
    #   justification -> 'NaN', di-padding ke panjang training (kalau tidak, Conv1d kernel 5 error)
    #   numerik    -> 6 angka nol
    ctx_default = minilm.encode(["NaN NaN NaN NaN NaN"], convert_to_tensor=True,
                                show_progress_bar=False).cpu()
    just_default = torch.tensor(
        tok(["NaN"], truncation=True, padding="max_length", max_length=just_len)["input_ids"]
    )
    num_default = torch.zeros(1, NUM_NUMERICAL)

    S.update(minilm=minilm, model=model, ctx=ctx_default, just=just_default, num=num_default,
             topic_clf=joblib.load(TOPIC_CLF_PATH) if os.path.exists(TOPIC_CLF_PATH) else None,
             domain_clf=joblib.load(DOMAIN_CLF_PATH) if os.path.exists(DOMAIN_CLF_PATH) else None,
             meta=meta)
    print(f"[startup] model siap dalam {time.time() - t0:.1f}s")
    yield
    S.clear()


app = FastAPI(title="Fake News Detector API", version="1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("ALLOWED_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)


# ----------------------------------------------------------------------------
# Inti inferensi
# ----------------------------------------------------------------------------
def embed(texts):
    return S["minilm"].encode(texts, batch_size=64, convert_to_tensor=True,
                              show_progress_bar=False).cpu()


@torch.inference_mode()
def run_model(stmt_emb):
    """stmt_emb: [N, 384] -> (dict keluaran cabang, logits [N, 2])."""
    n = stmt_emb.size(0)
    m = S["model"]
    br = m.branches(stmt_emb, S["ctx"].expand(n, -1), S["just"].expand(n, -1),
                    S["num"].expand(n, -1))
    fused = torch.cat([br[k] for k in BRANCH_ORDER], dim=1)
    return br, m.fuse(fused)


@torch.inference_mode()
def module_contributions(br, idx=0):
    """
    Karena lapisan akhir (fuse) adalah Linear, selisih skor Fake-vs-Real terurai EKSAK:
        logit_fake - logit_real = sum_cabang( (W_fake - W_real) . keluaran_cabang ) + bias
    Nilai positif = cabang itu mendorong ke arah Fake, negatif = ke arah Real.
    """
    W, b = S["model"].fuse.weight, S["model"].fuse.bias
    values = {}
    for k, name in enumerate(BRANCH_ORDER):
        sl = slice(2 * k, 2 * k + 2)
        w = W[0, sl] - W[1, sl]
        values[name] = float((w * br[name][idx]).sum())
    total_abs = sum(abs(v) for v in values.values()) or 1.0
    out = []
    for name in BRANCH_ORDER:
        out.append({
            "module": name,
            "label": BRANCH_INFO[name]["label"],
            "informative": BRANCH_INFO[name]["informative"],
            "value": round(values[name], 4),                       # bertanda (+ = ke Fake)
            "share_pct": round(100 * abs(values[name]) / total_abs, 1),
            "direction": "Fake" if values[name] > 0 else "Real",
        })
    return out, float(b[0] - b[1])


_SENT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")
_CLAUSE_RE = re.compile(r"(?<=[,;:])\s+")
_ID_WORDS = {"yang", "dan", "di", "dengan", "untuk", "ini", "itu", "dari", "pada", "adalah",
             "tidak", "akan", "dalam", "juga", "oleh", "atau", "karena", "sudah", "para", "ke",
             "bahwa", "mereka", "kami", "saya", "telah", "ada", "sebelum", "setelah", "mulai",
             "semua", "bisa", "dapat", "lebih", "sebagai", "kepada", "namun", "hingga", "serta"}


def _chunk_words(text, size):
    words = text.split()
    return [" ".join(words[i:i + size]) for i in range(0, len(words), size)]


def split_units(text):
    """
    Pecah teks menjadi unit untuk di-highlight:
      1) per kalimat;
      2) kalimat panjang (>25 kata) dipecah di koma / titik dua / titik koma;
      3) potongan yang masih panjang (>25 kata) dipecah per 15 kata;
      4) teks pendek tanpa tanda baca dipecah per 10 kata.
    """
    units = []
    for sent in (p.strip() for p in _SENT_RE.split(text) if p and p.strip()):
        if len(sent.split()) <= 25:
            units.append(sent)
            continue
        pieces = []
        for c in _CLAUSE_RE.split(sent):
            if pieces and len(c.split()) < 5:        # potongan sangat pendek digabung ke sebelumnya
                pieces[-1] += " " + c
            else:
                pieces.append(c)
        for pc in pieces:
            units.extend(_chunk_words(pc, 15) if len(pc.split()) > 25 else [pc])
    if len(units) < 2:
        units = _chunk_words(text, 10)
    return units


def guess_language(text):
    """Tebakan kasar (kata penghubung umum): 'id' atau 'en'."""
    words = re.findall(r"[a-zA-Z]+", text.lower())
    if not words:
        return "unknown"
    share = sum(w in _ID_WORDS for w in words) / len(words)
    return "id" if share >= 0.05 else "en"


def occlusion_scores(units):
    """
    Highlight lewat 'occlusion': hapus satu kalimat, lihat seberapa berubah P(Fake).
    score > 0  -> kalimat itu MENDORONG ke arah Fake
    score < 0  -> kalimat itu mendorong ke arah Real
    Semua variasi di-encode dalam SATU batch supaya cepat.
    """
    tokenizer = S["minilm"].tokenizer
    limit = S["minilm"].max_seq_length - 2
    seen, cum = [], 0
    for u in units:                       # kalimat mana yang benar-benar "terbaca" model?
        seen.append(cum < limit)
        cum += len(tokenizer(u, add_special_tokens=False)["input_ids"])

    idxs = [i for i, s in enumerate(seen) if s][:40]
    scores = [0.0] * len(units)
    if len(units) >= 2 and idxs:
        texts = [" ".join(units)] + [" ".join(u for j, u in enumerate(units) if j != i)
                                     for i in idxs]
        _, logits = run_model(embed(texts))
        p_fake = torch.softmax(logits, dim=1)[:, 0].tolist()
        for pos, i in enumerate(idxs, start=1):
            scores[i] = p_fake[0] - p_fake[pos]

    peak = max((abs(s) for s in scores), default=0.0)
    return [{
        "text": u,
        "score": round(scores[i], 4),
        "intensity": round(scores[i] / peak, 3) if peak > 1e-9 else 0.0,   # -1..1 untuk warna
        "seen_by_model": seen[i],
    } for i, u in enumerate(units)]


def top_classes(clf, emb_np, k=3):
    if clf is None:
        return None
    probs = clf.predict_proba(emb_np)[0]
    order = np.argsort(probs)[::-1][:k]
    return [{"label": str(clf.classes_[i]), "prob": round(float(probs[i]), 4)} for i in order]


def confidence_level(conf):
    return "tinggi" if conf >= 0.80 else "sedang" if conf >= 0.60 else "rendah"


def build_explanation(label, conf, units, text_signal):
    parts = [f"Model memprediksi teks ini {label} dengan keyakinan {conf * 100:.0f}% "
             f"(tingkat keyakinan {confidence_level(conf)})."]

    kuat = abs(text_signal)
    arah_teks = "Fake" if text_signal > 0 else "Real"
    if kuat < 0.15:
        parts.append("Sinyal dari isi teks tergolong lemah, sehingga hasil ini kurang tegas.")
    else:
        tingkat = "kuat" if kuat >= 1.0 else "sedang" if kuat >= 0.4 else "ringan"
        parts.append(f"Isi teks memberi sinyal {tingkat} ke arah {arah_teks}.")
        if arah_teks != label:
            parts.append(f"Namun kecenderungan bawaan model menggeser hasil akhir ke {label}.")

    if label == "Fake":
        cand = sorted([u for u in units if u["score"] > 0.005], key=lambda u: -u["score"])
    else:
        cand = sorted([u for u in units if u["score"] < -0.005], key=lambda u: u["score"])
    if cand:
        parts.append(f"Bagian teks yang paling mendorong ke arah {label}: \"{cand[0]['text']}\".")

    parts.append("Modul konteks, numerik, fuzzy, dan justification tidak menerima data "
                 "(memakai nilai default), jadi penjelasan utama datang dari modul teks.")
    if conf < 0.60:
        parts.append("Keyakinan model rendah, perlakukan hasil ini hanya sebagai indikasi awal.")
    return " ".join(parts)


# ----------------------------------------------------------------------------
# Endpoint
# ----------------------------------------------------------------------------
class AnalyzeRequest(BaseModel):
    text: str = Field(..., description="Isi berita yang ingin dianalisis")
    explain: bool = Field(True, description="False = lewati highlight kalimat (lebih cepat)")


@app.get("/health")
def health():
    return {"status": "ok", "model_loaded": "model" in S}


@app.post("/analyze")
def analyze(req: AnalyzeRequest):        # `def` biasa -> FastAPI menjalankannya di threadpool
    text = req.text.strip()
    if len(text) < MIN_CHARS:
        raise HTTPException(400, f"Teks terlalu pendek (minimal {MIN_CHARS} karakter).")
    if len(text) > MAX_CHARS:
        raise HTTPException(400, f"Teks terlalu panjang (maksimal {MAX_CHARS} karakter).")
    if "model" not in S:
        raise HTTPException(503, "Model belum siap, coba lagi sebentar.")

    t0 = time.time()
    with LOCK:
        stmt_emb = embed([text])
        br, logits = run_model(stmt_emb)
        probs = torch.softmax(logits, dim=1)[0]
        pred = int(probs.argmax())
        conf = float(probs[pred])
        contribs, bias = module_contributions(br)

        emb_np = stmt_emb.numpy()
        topic = top_classes(S["topic_clf"], emb_np) if ENABLE_TOPIC else None
        domain = top_classes(S["domain_clf"], emb_np)

        units = occlusion_scores(split_units(text)) if req.explain else []

        n_tok = len(S["minilm"].tokenizer(text, add_special_tokens=False)["input_ids"])
        limit = S["minilm"].max_seq_length - 2

    by_module = {c["module"]: c["value"] for c in contribs}
    text_signal = by_module["stmt"] + by_module["hfgnn"]                # bagian yang datang dari teks
    base_offset = sum(by_module[k] for k in ("ctx", "num", "fuzzy", "just")) + bias   # kecenderungan bawaan
    lang = guess_language(text)

    warnings = []
    if lang == "id":
        warnings.append("Teks tampaknya berbahasa Indonesia. Pada uji internal, akurasi model untuk "
                        "bahasa Indonesia masih rendah (sekitar 54%), jadi hasil ini kurang dapat diandalkan.")
    if len(text.split()) < 30:
        warnings.append("Teks pendek (kurang dari 30 kata): hasil model kurang stabil.")
    if n_tok > limit:
        warnings.append(f"Model hanya membaca ±{limit} token pertama dari teks "
                        f"(teks Anda {n_tok} token). Bagian setelahnya tidak memengaruhi hasil.")

    label = LABELS[pred]
    return {
        "prediction": label,
        "confidence": round(conf, 4),
        "confidence_level": confidence_level(conf),
        "probabilities": {"Fake": round(float(probs[0]), 4), "Real": round(float(probs[1]), 4)},
        "module_contributions": contribs,
        "contribution_bias": round(bias, 4),
        "text_signal": round(text_signal, 4),      # + = isi teks condong ke Fake
        "base_offset": round(base_offset, 4),      # kecenderungan bawaan model (tanpa konteks)
        "language_guess": lang,
        "explanation": build_explanation(label, conf, units, text_signal),
        "highlights": units,
        "topic": topic,
        "domain": domain,
        "warnings": warnings,
        "disclaimer": "Hasil ini bukan keputusan final, hanya alat bantu. "
                      "Selalu verifikasi ke sumber tepercaya.",
        "elapsed_ms": int((time.time() - t0) * 1000),
    }