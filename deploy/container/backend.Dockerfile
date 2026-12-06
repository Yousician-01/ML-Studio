# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.14-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 HOME=/data \
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 mlstudio \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data mlstudio
WORKDIR /opt/mlstudio
COPY LICENSE ./LICENSE
COPY backend/pyproject.toml ./backend/pyproject.toml
COPY backend/src ./backend/src
# Preserve the existing source-installed resource layout. Do not duplicate the
# independent CLI branch's wheel/resource packaging contract here.
RUN python -m pip install -e ./backend && python -m pip check
COPY backend/alembic.ini ./backend/alembic.ini
COPY backend/alembic ./backend/alembic
COPY cli/bridge.py ./cli/bridge.py
COPY deploy/container/backend_entrypoint.py deploy/container/healthcheck.py ./deploy/container/
RUN mkdir -p /data/workspace && chown -R 10001:10001 /data
ENV MLSTUDIO_HOME=/data/workspace MLSTUDIO_CODE_EXECUTION_ENABLED=false
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=90s --retries=6 \
    CMD ["python", "-I", "-B", "/opt/mlstudio/deploy/container/healthcheck.py"]
ENTRYPOINT ["python", "-B", "/opt/mlstudio/deploy/container/backend_entrypoint.py"]
