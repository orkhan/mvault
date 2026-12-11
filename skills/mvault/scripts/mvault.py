#!/usr/bin/env python3
"""Small mVault API client for agents and scripts (Python 3.9+, standard library only).

Configuration comes from the environment, so the token never appears on a command line:
  MVAULT_URL    base address of your mVault, e.g. https://vault.example.com
  MVAULT_TOKEN  a personal API token (Settings -> API tokens)

Secret values are read from files or stdin, never from arguments. Output is JSON on stdout.
Run `mvault.py --help` or see docs/api.md.
"""
import argparse
import base64
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _base():
    url, token = os.environ.get("MVAULT_URL", "").rstrip("/"), os.environ.get("MVAULT_TOKEN", "")
    if not url or not token:
        sys.exit("Set MVAULT_URL and MVAULT_TOKEN (Settings -> API tokens in mVault).")
    if not url.startswith(("https://", "http://")):
        sys.exit("MVAULT_URL must start with https:// (or http:// for a local test server).")
    return url + "/api/v1", token


def call(method, path, body=None, query=None, raw=None, content_type="application/json"):
    base, token = _base()
    url = base + path + ("?" + urllib.parse.urlencode(query) if query else "")
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(url, data=data, method=method, headers={  # noqa: S310 - scheme checked in _base
        "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "mvault-skill/1",
        **({"Content-Type": content_type} if data is not None else {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - scheme checked in _base
            payload = response.read()
            kind = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail)
        except ValueError:
            pass
        print(json.dumps({"status": exc.code, "error": detail}, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(1)
    if not payload:
        return None
    return json.loads(payload) if "json" in kind else payload.decode("utf-8", "replace")


def out(value):
    if isinstance(value, str):
        sys.stdout.write(value)
    elif value is not None:
        print(json.dumps(value, ensure_ascii=False, indent=2))


def read_input(source):
    """Read text from a file path, or from stdin with '-'."""
    if source == "-":
        return sys.stdin.read()
    with open(source, encoding="utf-8") as handle:
        return handle.read()


def find_project(name):
    found = call("GET", "/projects/", query={"name": name})["projects"]
    return found[0] if found else None


def find_folder(project_id, name):
    found = call("GET", f"/projects/{project_id}/folders/", query={"name": name})["folders"]
    return found[0] if found else None


def location(args, create=False):
    """Resolve --project/--folder names (creating them with --create) to (project, folder)."""
    project = find_project(args.project)
    if not project and create:
        project = call("POST", "/projects/", {"name": args.project, "type": args.project_type}, query={"upsert": 1})
    if not project:
        sys.exit(f"No project named {args.project!r}.")
    folder = None
    if getattr(args, "folder", None):
        folder = find_folder(project["id"], args.folder)
        if not folder and create:
            body = {"name": args.folder, **({"type": args.folder_type} if args.folder_type else {})}
            folder = call("POST", f"/projects/{project['id']}/folders/", body, query={"upsert": 1})
        if not folder:
            sys.exit(f"No folder named {args.folder!r} in {args.project!r}.")
    return project, folder


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("whoami", help="check the token and show its scope")
    sub.add_parser("tree", help="list projects with their folders")
    s = sub.add_parser("search", help="find projects, folders and records by name (no values)")
    s.add_argument("query")

    def loc(p, create_flags=True):
        p.add_argument("--project", required=True, help="project name")
        p.add_argument("--folder", help="folder name inside the project")
        if create_flags:
            p.add_argument("--create", action="store_true", help="create the project/folder if missing")
            p.add_argument("--project-type", default="secrets", choices=["passwords", "bank_cards", "secrets"], help="type for a new project")
            p.add_argument("--folder-type", choices=["passwords", "bank_cards", "secrets"], help="type for a new folder (default: the project's)")

    e = sub.add_parser("ensure", help="get or create a project (and folder)")
    loc(e, create_flags=False)
    e.add_argument("--project-type", default="secrets", choices=["passwords", "bank_cards", "secrets"])
    e.add_argument("--folder-type", choices=["passwords", "bank_cards", "secrets"])

    p = sub.add_parser("put-env", help="add/update variables in a secrets folder from a .env file or stdin")
    loc(p)
    p.add_argument("--file", default="-", help=".env file, or - for stdin (default)")

    g = sub.add_parser("get-env", help="print a secrets folder as .env (or JSON with --json)")
    loc(g, create_flags=False)
    g.add_argument("--json", action="store_true")

    r = sub.add_parser("put-record", help="create or update a record; its data JSON comes from --data-file or stdin")
    loc(r)
    r.add_argument("--type", required=True, choices=["password", "bank_card", "variable", "json", "file"])
    r.add_argument("--name", required=True)
    r.add_argument("--data-file", default="-", help="JSON object with the record's data fields, or - for stdin")
    r.add_argument("--attach", help="file to upload (for --type file)")

    gr = sub.add_parser("get-record", help="print one record with its values")
    gr.add_argument("--id", type=int, help="record id (or give --project/--folder/--name)")
    gr.add_argument("--project")
    gr.add_argument("--folder")
    gr.add_argument("--name")

    args = parser.parse_args()
    if args.command == "whoami":
        return out(call("GET", "/"))
    if args.command == "tree":
        tree = []
        for project in call("GET", "/projects/")["projects"]:
            detail = call("GET", f"/projects/{project['id']}/")
            tree.append({k: detail[k] for k in ("id", "name", "type", "access", "root_record_count")} | {"folders": [
                {k: f[k] for k in ("id", "name", "type", "record_count")} for f in detail["folders"]]})
        return out(tree)
    if args.command == "search":
        return out(call("GET", "/search/", query={"q": args.query}))
    if args.command == "ensure":
        args.create = True
        project, folder = location(args, create=True)
        return out({"project": project, "folder": folder})
    if args.command == "put-env":
        project, folder = location(args, create=args.create)
        if not folder:
            sys.exit("put-env needs --folder (a secrets folder).")
        return out(call("PUT", f"/folders/{folder['id']}/env/", raw=read_input(args.file).encode(), content_type="text/plain; charset=utf-8"))
    if args.command == "get-env":
        project, folder = location(args)
        if not folder:
            sys.exit("get-env needs --folder.")
        return out(call("GET", f"/folders/{folder['id']}/env/", query={"format": "json"} if args.json else None))
    if args.command == "put-record":
        project, folder = location(args, create=args.create)
        data = {} if args.type == "file" and args.data_file == "-" and sys.stdin.isatty() else json.loads(read_input(args.data_file) or "{}")
        body = {"type": args.type, "name": args.name, "data": data}
        if args.attach:
            with open(args.attach, "rb") as handle:
                body["file"] = {"filename": os.path.basename(args.attach), "content_base64": base64.b64encode(handle.read()).decode(),
                                "content_type": mimetypes.guess_type(args.attach)[0] or "application/octet-stream"}
        path = f"/folders/{folder['id']}/records/" if folder else f"/projects/{project['id']}/records/"
        return out(call("POST", path, body, query={"upsert": 1}))
    if args.command == "get-record":
        record_id = args.id
        if not record_id:
            project, folder = location(args)
            path = f"/folders/{folder['id']}/records/" if folder else f"/projects/{project['id']}/records/"
            found = call("GET", path, query={"name": args.name or ""})["records"]
            if not found:
                sys.exit(f"No record named {args.name!r} there.")
            record_id = found[0]["id"]
        return out(call("GET", f"/records/{record_id}/"))
    return None


if __name__ == "__main__":
    main()
