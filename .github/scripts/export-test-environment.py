"""Export typed, synthetic test settings on an ephemeral GitHub runner only."""

import os
from pathlib import Path
from urllib.parse import quote, urlsplit

from praxis.settings import BootstrapSettings, MigrationSettings, Settings


IMAGE_DATA = "/app/data/"


def main() -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("This fixture exporter is restricted to the ephemeral CI workspace")
    root = Path(__file__).resolve().parents[2]
    values = dict(line.split("=", 1) for line in (root / "backend/.env.public.example").read_text().splitlines() if line and not line.startswith("#"))
    name = os.environ["CI_DB_NAME"]
    host = os.environ["CI_DB_HOST"]
    if name != "praxis_qa" or host != "127.0.0.1":
        raise RuntimeError("Only the disposable loopback QA database is allowed")
    user = quote(os.environ["CI_DB_USER"], safe="")
    password = quote(os.environ["CI_DB_PASSWORD"], safe="")
    port = int(os.environ["CI_DB_PORT"])
    if not 1024 < port < 65536:
        raise RuntimeError("Invalid disposable QA port")
    # The service superuser is the disposable migration identity; the app connects as a data-only role.
    values["PRAXIS_MIGRATION_DATABASE_URL"] = f"postgresql://{user}:{password}@{host}:{port}/{name}"
    runtime_user = quote(os.environ["CI_RUNTIME_DB_USER"], safe="")
    runtime_password = quote(os.environ["CI_RUNTIME_DB_PASSWORD"], safe="")
    values["PRAXIS_DATABASE_URL"] = f"postgresql://{runtime_user}:{runtime_password}@{host}:{port}/{name}"
    values["PRAXIS_DB_RUNTIME_ROLE"] = os.environ["CI_RUNTIME_DB_USER"]
    values["PRAXIS_MODEL_ID"] = os.environ["CI_MODEL_ID"]
    # The executor login from the example, pointed at the same disposable QA database (tests derive the
    # real executor connection from the runtime URL; this only has to be a valid, QA-only value).
    executor = urlsplit(values["PRAXIS_EXECUTOR_DATABASE_URL"])
    values["PRAXIS_EXECUTOR_DATABASE_URL"] = f"postgresql://{executor.username}:{executor.password}@{host}:{port}/{name}"
    # Every PRAXIS_ key of the public example, as the local test stack loads it (env_file): the suite also
    # reads executor, simulator and brain settings, not only the three classes validated below.
    environment = {key: value for key, value in values.items() if key.startswith("PRAXIS_")}
    # Some example paths are the image layout (/app/data, what a release copies into production); on the
    # runner the same files are in the checkout, as the local test stack mounts them at /app/data.
    environment = {key: "backend/data/" + value.removeprefix(IMAGE_DATA) if value.startswith(IMAGE_DATA) else value for key, value in environment.items()}
    # Validate exactly as the services load them: from environment variables, so JSON-valued settings
    # (lists, objects) are parsed by pydantic-settings the same way as in a deployment.
    os.environ.update(environment)
    Settings()
    BootstrapSettings()
    MigrationSettings()
    if any(urlsplit(environment[key]).path != "/praxis_qa" for key in ("PRAXIS_DATABASE_URL", "PRAXIS_MIGRATION_DATABASE_URL", "PRAXIS_EXECUTOR_DATABASE_URL")):
        raise RuntimeError("Production database URLs are forbidden")
    if any("\n" in key + value or "\r" in key + value for key, value in environment.items()):
        raise RuntimeError("CI environment entries must be single-line")
    (root / values["PRAXIS_RUNTIME_DIR"]).mkdir(parents=True, exist_ok=True)
    with Path(os.environ["GITHUB_ENV"]).open("a") as handle:
        handle.write("\n".join(key + "=" + value for key, value in sorted(environment.items())) + "\n")
    print("Typed synthetic CI settings exported; disposable QA database only")


if __name__ == "__main__":
    main()
