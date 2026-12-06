ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# Debian security updates on top of the pinned base digest (the base image lags its own fixes).
RUN apt-get update     && apt-get upgrade -y --no-install-recommends     && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir --requirement /app/requirements.lock
COPY hermes-pinned.tar.gz /tmp/hermes-pinned.tar.gz
RUN mkdir /opt/hermes && tar -xzf /tmp/hermes-pinned.tar.gz -C /opt/hermes --strip-components=1 && rm /tmp/hermes-pinned.tar.gz
COPY patches /app/patches
RUN python /app/patches/patch_hermes.py /opt/hermes/pyproject.toml
RUN pip install --no-cache-dir --no-deps --editable /opt/hermes
# The installer is not needed at runtime: pip's vendored libraries and setuptools carried known
# vulnerabilities (Phase 8 E6) and nothing in the service installs packages after the build.
RUN python -m pip uninstall --yes setuptools pip
COPY migrations /app/migrations
COPY praxis /app/praxis
COPY data /app/data
COPY .env.example /app/.env.example
COPY tests /app/tests
# Phase 5 simulator journal: a new named volume copies this ownership, so the non-root service can write it.
RUN useradd --uid 10001 --user-group --create-home --shell /usr/sbin/nologin praxis \
    && install -d -o 10001 -g 10001 -m 0700 /var/lib/praxis-simulator
USER 10001:10001
RUN HERMES_HOME=/tmp/hermes-import-check python -c "from run_agent import AIAgent; from pathlib import Path; assert Path.home().is_dir()"
CMD ["python", "-m", "praxis.serve"]
