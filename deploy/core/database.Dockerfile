# Database image for Phase 4: the official PostgreSQL 18.7 trixie image plus the signed PGDG pgvector
# package for the same Debian release. Live runs 18.6; every PGDG pgvector 0.8.7 build requires
# postgresql-18 (>> 18.7), so the database moves to the 18.7 minor release (same on-disk format).
# glibc stays upstream 2.41 and ICU 76.1 (checked 2026-12-05), so text collation order is unchanged;
# the public pgvector image uses an older Debian/glibc and would need a full REINDEX.
# Pins live in config/core-runtime.json.
ARG POSTGRES_IMAGE
FROM ${POSTGRES_IMAGE}
ARG PGVECTOR_PACKAGE
# Hold every installed PostgreSQL/libpq package at the base image's version: a plain install of
# the extension otherwise upgrades the server binaries (seen 2026-12-05: 18.6 -> 18.7). The build
# fails if the server version or any held package changed.
RUN installed() { dpkg-query -W -f='${db:Status-Abbrev}|${Package}=${Version}\n' 'postgresql-*' 'libpq*' | sed -n 's/^.i *|//p' | sort; } \
 && before="$(installed)" \
 && printf '%s\n' "$before" | cut -d= -f1 | xargs apt-mark hold >/dev/null \
 && apt-get update \
 && apt-get install -y --no-install-recommends "postgresql-18-pgvector=${PGVECTOR_PACKAGE}" \
 && after="$(installed | grep -v '^postgresql-18-pgvector=')" \
 && test "$before" = "$after" \
 && rm -rf /var/lib/apt/lists/*
# The base image's default user (root, dropped by its entrypoint) and entrypoint are unchanged;
# production Compose still runs it as `user: postgres`.
