FROM python:3.12-slim
# Hugging Face Spaces runs the container as user 1000, so the app and its SQLite folder belong to that user
RUN useradd -m -u 1000 user
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user . .
# the look-alike picture model (app/lookalike.py), so the first shopper's photo doesn't wait for a 45 MB download
# (if Hugging Face doesn't answer now, the server downloads it on first use)
RUN mkdir -p data && (python -m app.lookalike || echo "look-alike model not fetched") && chown -R user data
USER user
# glibc gives each of the 24 worker threads its own memory arena by default: memory freed in one isn't reused by the
# others and the process only grows (the free server has 512 MB). Two arenas keep it compact.
ENV MALLOC_ARENA_MAX=2
# a segfault in C code (Render: "Exited with status 139") prints every thread's Python stack to the log
ENV PYTHONFAULTHANDLER=1
# 7860 = Hugging Face Spaces default port; Render/Koyeb pass $PORT
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
