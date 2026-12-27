FROM python:3.11-slim

WORKDIR /workspace

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/workspace:/workspace/services/research

COPY dependencies/locks/services-research.txt ./requirements.lock
RUN pip install --no-cache-dir --require-hashes -r ./requirements.lock

COPY . .

ENV PORT=8101
EXPOSE 8101

# Run vectorbt's Python kernels in the HTTP process. Cold Numba compilation
# alone can exceed the Broker's 45s budget. Batch workers override this CMD.
# Keep the launcher off PATH so other uvicorn commands use their own settings.
COPY --chmod=755 <<'SH' /opt/research-http/uvicorn
#!/bin/sh
export NUMBA_DISABLE_JIT=1
exec uvicorn "$@"
SH
CMD ["sh", "-c", "exec /opt/research-http/uvicorn main:app --app-dir services/research --host 0.0.0.0 --port ${PORT:-8101}"]
