"""Serve editable study previews for one local MCP connection."""

from pathlib import Path
import sys

from flask import abort, send_from_directory
from werkzeug.serving import make_server

from .app import app, local_assistant_request


def serve(directory):
    app.config["LOCAL_ASSISTANTS"] = True

    @app.get("/<uuid:session_id>/review_config")
    def review_config(session_id):
        if not local_assistant_request():
            abort(403)
        response = send_from_directory(directory, f"{session_id.hex}.json")
        response.cache_control.no_store = True
        return response

    with make_server("127.0.0.1", 0, app, threaded=True) as server:
        temporary = directory / "port.tmp"
        temporary.write_text(str(server.server_port))
        temporary.replace(directory / "port")
        server.serve_forever()


if __name__ == "__main__":
    serve(Path(sys.argv[1]).resolve())
