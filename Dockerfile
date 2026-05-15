# ─────────────────────────────────────────────────────────────────────────────
# Express FM — Airflow Docker Image
# Contains: Apache Airflow 2.9.2 + ETL Code + All Dependencies
# ─────────────────────────────────────────────────────────────────────────────

FROM apache/airflow:2.9.2

# ── Install system dependencies ────────────────────────────────────────────
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-client \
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
RUN pip install --no-cache-dir -r /opt/airflow/requirements.txt

# ── Set environment variables ──────────────────────────────────────────────
ENV EXPRESS_FM_ROOT=/opt/airflow/project
ENV AIRFLOW__CORE__EXECUTOR=LocalExecutor
ENV AIRFLOW__CORE__LOAD_EXAMPLES=false
ENV AIRFLOW__CORE__DEFAULT_TIMEZONE=Africa/Tunis

# ── Health check ───────────────────────────────────────────────────────────
HEALTHCHECK --interval=30s --timeout=10s --retries=5 \
  CMD curl -f http://localhost:8080/health || exit 1
