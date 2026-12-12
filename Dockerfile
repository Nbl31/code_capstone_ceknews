FROM python:3.11-slim

# Hugging Face Spaces menjalankan container sebagai user non-root
RUN useradd -m -u 1000 user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH \
    HF_HOME=/home/user/.cache/huggingface
WORKDIR /home/user/app
USER user

# 1) PyTorch versi CPU (jauh lebih kecil dari versi CUDA)
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 2) Unduh MiniLM & tokenizer SAAT BUILD, supaya server tidak mengunduh tiap menyala
RUN python -c "from sentence_transformers import SentenceTransformer; \
SentenceTransformer('paraphrase-multilingual-MiniLM-L12-v2'); \
from transformers import BertTokenizer; BertTokenizer.from_pretrained('bert-base-uncased')"

# 3) Kode + artefak (checkpoint, meta.json, classifier)
COPY --chown=user . .

EXPOSE 7860
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7860"]
