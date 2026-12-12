"""
uji_akurasi.py — uji API dengan data test asli (hanya pakai library bawaan Python).

Cara pakai (server harus sedang menyala di terminal lain):
    python uji_akurasi.py LIAR2_TALLIP_Indo-English_Test.csv
Opsional: jumlah sampel per kelas (default 100)
    python uji_akurasi.py LIAR2_TALLIP_Indo-English_Test.csv 50
"""
import csv
import json
import random
import sys
import time
import urllib.request

URL = "http://127.0.0.1:7860/analyze"
TEXT_COL, LABEL_COL, LANG_COL = "text", "MAIN_label_binary", "language"

csv.field_size_limit(10**8)
path = sys.argv[1] if len(sys.argv) > 1 else "LIAR2_TALLIP_Indo-English_Test.csv"
n_per_class = int(sys.argv[2]) if len(sys.argv) > 2 else 100

# ---- baca & ambil sampel seimbang ----
with open(path, encoding="utf-8", newline="") as f:
    rows = [r for r in csv.DictReader(f)
            if r.get(TEXT_COL) and len(r[TEXT_COL].strip()) >= 20 and r.get(LABEL_COL) in ("Fake", "Legit")]
random.seed(42)
by_label = {"Fake": [], "Legit": []}
for r in rows:
    by_label[r[LABEL_COL]].append(r)
sample = []
for lab, items in by_label.items():
    sample += random.sample(items, min(n_per_class, len(items)))
random.shuffle(sample)
print(f"Menguji {len(sample)} teks ({n_per_class} per kelas, acak) ...\n")


def analyze(text):
    body = json.dumps({"text": text[:5000], "explain": False}).encode("utf-8")
    req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---- jalankan ----
results, errors, t0 = [], 0, time.time()
for i, r in enumerate(sample, 1):
    try:
        out = analyze(r[TEXT_COL])
    except Exception as e:
        errors += 1
        if errors <= 3:
            print("Error:", e)
        continue
    contrib = {c["module"]: c["value"] for c in out["module_contributions"]}
    results.append({
        "true": "Fake" if r[LABEL_COL] == "Fake" else "Real",
        "pred": out["prediction"],
        "p_fake": out["probabilities"]["Fake"],
        "text_signal": contrib["stmt"] + contrib["hfgnn"],     # bagian yang benar-benar dari teks
        "default_part": sum(contrib[k] for k in ("ctx", "num", "fuzzy", "just")) + out["contribution_bias"],
        "lang": r.get(LANG_COL, "?"),
    })
    if i % 25 == 0:
        print(f"  ... {i}/{len(sample)}")
elapsed = time.time() - t0
if not results:
    sys.exit("Tidak ada hasil. Pastikan server menyala di http://localhost:7860")


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else float("nan")


# ---- ringkasan ----
tp = sum(r["true"] == "Fake" and r["pred"] == "Fake" for r in results)
fn = sum(r["true"] == "Fake" and r["pred"] == "Real" for r in results)
fp = sum(r["true"] == "Real" and r["pred"] == "Fake" for r in results)
tn = sum(r["true"] == "Real" and r["pred"] == "Real" for r in results)
acc = (tp + tn) / len(results)


def f1(tp_, fp_, fn_):
    return 2 * tp_ / (2 * tp_ + fp_ + fn_) if (2 * tp_ + fp_ + fn_) else 0.0


print("\n" + "=" * 60)
print(f"Sampel dinilai : {len(results)}  (error: {errors})  | rata-rata {elapsed/len(results)*1000:.0f} ms/teks")
print(f"AKURASI        : {acc*100:.1f}%   | F1-macro: {(f1(tp, fp, fn) + f1(tn, fn, fp))/2*100:.1f}%")
print("\nMatriks (baris = benar, kolom = prediksi):")
print(f"              pred Fake   pred Real")
print(f"  true Fake   {tp:>9}   {fn:>9}")
print(f"  true Real   {fp:>9}   {tn:>9}")
print(f"\nProporsi diprediksi Fake : {(tp+fp)/len(results)*100:.1f}%  (idealnya sekitar 50% untuk data seimbang)")
print(f"Rata-rata P(Fake)        : {mean(r['p_fake'] for r in results):.3f}")
print(f"  - untuk teks Fake asli : {mean(r['p_fake'] for r in results if r['true']=='Fake'):.3f}")
print(f"  - untuk teks Real asli : {mean(r['p_fake'] for r in results if r['true']=='Real'):.3f}")
print("\nSumbangan skor (positif = ke Fake):")
print(f"  bagian dari TEKS   (stmt+hfgnn): rata-rata {mean(r['text_signal'] for r in results):+.3f}, "
      f"sebaran min {min(r['text_signal'] for r in results):+.3f} .. maks {max(r['text_signal'] for r in results):+.3f}")
print(f"  bagian DEFAULT (ctx/num/fuzzy/just+bias): rata-rata {mean(r['default_part'] for r in results):+.3f}")
langs = sorted({r["lang"] for r in results})
if len(langs) > 1:
    print("\nAkurasi per bahasa:")
    for lg in langs:
        sub = [r for r in results if r["lang"] == lg]
        print(f"  {lg:<12} {sum(r['true']==r['pred'] for r in sub)/len(sub)*100:5.1f}%  (n={len(sub)})")
print("=" * 60)
print("Salin semua tulisan di atas (dari 'Sampel dinilai') dan kirim ke Claude.")
