# ─────────────────────────────────────────────────────────────────────────────
# Express FM — Airflow Docker Image
# Contains: Apache Airflow 2.9.2 + ETL Code + All Dependencies
# ─────────────────────────────────────────────────────────────────────────────

FROM apache/airflow:2.11.2

# ── Install system dependencies ────────────────────────────────────────────
# libgomp1 = GNU OpenMP runtime. Required by lightgbm AND xgboost native
# shared libraries (.so). Without it, `import lightgbm` and `import xgboost`
# fail at module-load time with:
#   OSError: libgomp.so.1: cannot open shared object file
# The PyPI wheels for these libs declare libgomp as a system runtime dep
# and do NOT bundle it. The apache/airflow base image is Debian slim and
# does not ship libgomp by default.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-client \
    libgomp1 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# ── Switch back to airflow user ────────────────────────────────────────────
USER airflow

# ── Copy project files into container ──────────────────────────────────────
COPY --chown=airflow:airflow dags/ ${AIRFLOW_HOME}/dags/
COPY --chown=airflow:airflow etl/ /opt/airflow/project/etl/
COPY --chown=airflow:airflow config/ /opt/airflow/project/config/
COPY --chown=airflow:airflow requirements.txt /opt/airflow/

# ── Create working directories ────────────────────────────────────────────
RUN mkdir -p /opt/airflow/project/data /opt/airflow/project/reports

# ── Install Python dependencies ────────────────────────────────────────────
# CPU-only torch FIRST, from PyTorch's wheel index. PyPI's default Linux torch
# wheel ships with ~1 GB of CUDA libraries we never use (the airflow image
# runs on CPU). Pre-installing the CPU build means pip skips the heavy
# version when it processes requirements.txt — image stays ~1.5 GB instead
# of ~6 GB. To re-enable GPU, drop this RUN line and let requirements.txt
# resolve torch from PyPI directly.
RUN pip install --no-cache-dir \
    --index-url https://download.pytorch.org/whl/cpu \
    "torch>=2.10,<3"
RUN pip install --no-cache-dir -r /opt/airflow/requirements.txt

# ── Set environment variables ──────────────────────────────────────────────
ENV EXPRESS_FM_ROOT=/opt/airflow/project
ENV AIRFLOW__CORE__EXECUTOR=LocalExecutor
ENV AIRFLOW__CORE__LOAD_EXAMPLES=false
ENV AIRFLOW__CORE__DEFAULT_TIMEZONE=Africa/Tunis

# ── Health check ───────────────────────────────────────────────────────────
HEALTHCHECK --interval=30s --timeout=10s --retries=5 \
  CMD curl -f http://localhost:8080/health || exit 1
