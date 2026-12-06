# Built locally and pushed to Artifact Registry (no Cloud Build). Pass PYTHON_IMAGE from config.json.
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
RUN useradd --uid 10001 --no-create-home validator
WORKDIR /app
COPY receipt_check.py server.py ./
USER validator
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
CMD ["python", "server.py"]
