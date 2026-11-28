# Hugging Face Spaces version of ../Dockerfile. Upload it to the Space root with start.sh, README.md,
# ../src and ../requirements-api.txt
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf \
    OMP_NUM_THREADS=1

WORKDIR /app

COPY requirements-api.txt .
RUN pip install -r requirements-api.txt

# Bake the embedding model into the image so startup only has to fetch the data
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('all-MiniLM-L6-v2')" \
    && chmod -R a+rX /opt/hf

COPY src ./src
COPY start.sh ./

# Spaces runs the container as uid 1000. /data is filled by start.sh at runtime, so it must be writable
RUN chmod -R a+rX /app && chmod +x start.sh \
    && useradd --uid 1000 --no-create-home app \
    && mkdir /data && chown app /data
USER app

ENV PLACES_DIR=/data/final \
    CACHE_DIR=/data/cache \
    WARMUP=1 \
    REGION_CACHE=4

EXPOSE 8000

CMD ["./start.sh"]
