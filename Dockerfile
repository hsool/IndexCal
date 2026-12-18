FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data COOKIE_SECURE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml ./
COPY indexcal/ ./indexcal/
RUN chmod -R a+rX /app && pip install --no-cache-dir --no-deps . && mkdir -p /data && chown 99:100 /data
USER 99:100
EXPOSE 8000
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD ["python", "-m", "indexcal.admin", "healthcheck"]
ENTRYPOINT ["python", "-m", "indexcal.admin"]
CMD ["web"]
