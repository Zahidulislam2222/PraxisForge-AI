import uvicorn

from .settings import get_settings

if __name__ == "__main__":
    settings = get_settings()
    # The application writes its own JSON request log (path only, no query string);
    # uvicorn's text access log is disabled so query strings never reach the logs.
    uvicorn.run(
        "praxis.api:app",
        host=settings.api_host,
        port=settings.api_port,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_config=None,
    )
