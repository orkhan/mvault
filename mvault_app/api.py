"""REST API for scripts and agents, authenticated with personal API tokens (``Authorization: Bearer mvt_…``).

The session cookie is never used here, so these views are CSRF-exempt. Every request runs the same ownership and
share checks as the web views, writes go through ``RecordForm`` validation, revisions and the audit log, and record
values are only returned by the single-record and ``.env`` endpoints (each read is audited). See docs/api.md.
"""
import base64
import binascii
import json
from functools import wraps
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from . import storage, throttle
from .forms import FolderForm, RecordForm
from .models import ApiToken, Folder, Project, ProjectShare, Record, record_audit
from .utils import env_value_type, export_env, parse_env, save_revision

VAULT_TYPES = {"passwords": "password_vault", "bank_cards": "bank_cards_vault", "secrets": "secret_vault", "json": "json_vault", "files": "file_vault"}
VAULT_NAMES = {value: key for key, value in VAULT_TYPES.items()}
CREATABLE_TYPES = {"password_vault", "bank_cards_vault", "secret_vault"}
RECORD_TYPES = {kind for kind, _ in Record.TYPES}
DATA_KEYS = {"password": ["username", "password", "website", "notes"], "bank_card": ["cardholder", "number", "expiration", "cvv", "issuer", "pin", "notes"],
             "variable": ["value", "value_type"], "json": ["value", "notes"], "file": ["notes"]}
ICONS = {value for value, _ in Project.ICON_CHOICES}


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def _json(payload, status=200):
    response = JsonResponse(payload, status=status, json_dumps_params={"ensure_ascii": False})
    response["Cache-Control"] = "no-store"
    return response


def _error(status, message, **extra):
    response = _json({"error": message, **extra}, status=status)
    if status == 401:
        response["WWW-Authenticate"] = 'Bearer realm="mvault"'
    return response


def _authenticate(request):
    header = request.META.get("HTTP_AUTHORIZATION", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "Send an API token: Authorization: Bearer <token>.")
    ip = throttle.client_ip(request)
    if throttle.is_blocked("api-token", ip):
        raise ApiError(429, "Too many failed attempts. Try again later.")
    api_token = ApiToken.objects.select_related("user").filter(token_hash=ApiToken.hash(token.strip())).first()
    if not api_token or not api_token.is_active or not api_token.user.is_active or api_token.user.is_admin:
        throttle.record_failure("api-token", ip)
        raise ApiError(401, "The API token is invalid, expired or revoked.")
    if api_token.user.must_change_password:
        raise ApiError(403, "Change your password in mVault before using the API.")
    now = timezone.now()
    if not api_token.last_used_at or (now - api_token.last_used_at).total_seconds() > 60:
        ApiToken.objects.filter(pk=api_token.pk).update(last_used_at=now)
    return api_token


def api_view(methods):
    """Authenticate the token, enforce its scope for writes and turn ApiError into a JSON response."""
    def decorator(view):
        @csrf_exempt
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            try:
                if request.method not in methods:
                    raise ApiError(405, f"Method not allowed. Use {', '.join(methods)}.")
                token = _authenticate(request)
                if request.method not in ("GET", "HEAD") and token.scope != "write":
                    raise ApiError(403, "This token is read-only.")
                request.user, request.api_token = token.user, token
                return view(request, *args, **kwargs)
            except ApiError as exc:
                return _error(exc.status, exc.message, **exc.extra)
        return wrapped
    return decorator


def _body(request):
    if request.content_type == "multipart/form-data":
        return request.POST.dict()
    try:
        data = json.loads(request.body or b"{}")
    except ValueError as exc:
        raise ApiError(400, "The request body must be JSON.") from exc
    if not isinstance(data, dict):
        raise ApiError(400, "The request body must be a JSON object.")
    return data


def _flag(request, name):
    return request.GET.get(name, "").lower() in ("1", "true", "yes")


def _audit(request, owner, action, **kwargs):
    details = {"via": "api", "token": request.api_token.hint, **kwargs.pop("details", {})}
    record_audit(request.user, owner, action, details=details, **kwargs)


def _vault_type(value, field="type", default=None):
    if value in (None, "") and default:
        return default
    kind = VAULT_TYPES.get(str(value), str(value))
    if kind not in CREATABLE_TYPES:
        raise ApiError(400, f"Unknown {field}. Use passwords, bank_cards or secrets.", field=field)
    return kind


def _icon(value, default):
    if value in (None, ""):
        return default
    if value not in ICONS:
        raise ApiError(400, "Unknown icon.", field="icon", choices=sorted(ICONS))
    return value


def _name(data, limit):
    name = str(data.get("name") or "").strip()
    if not name or len(name) > limit:
        raise ApiError(400, f"name is required (at most {limit} characters).", field="name")
    return name


# ---- Serialisation ---------------------------------------------------------------------------------------------

def _stamp(value):
    return value.isoformat() if value else None


def project_json(project, user):
    payload = {"id": project.pk, "name": project.name, "type": VAULT_NAMES.get(project.project_type, project.project_type), "icon": project.icon,
               "access": "owner" if project.owner_id == user.pk else "shared", "created_at": _stamp(project.created_at), "updated_at": _stamp(project.updated_at)}
    if project.owner_id != user.pk:
        payload["owner"] = project.owner.email
    return payload


def folder_json(folder):
    payload = {"id": folder.pk, "project_id": folder.project_id, "name": folder.name, "type": VAULT_NAMES.get(folder.folder_type, folder.folder_type),
               "icon": folder.icon, "created_at": _stamp(folder.created_at)}
    if hasattr(folder, "record_count"):
        payload["record_count"] = folder.record_count
    return payload


def record_json(record, with_values=False):
    payload = {"id": record.pk, "project_id": record.project_id, "folder_id": record.folder_id, "type": record.record_type, "name": record.name,
               "created_at": _stamp(record.created_at), "updated_at": _stamp(record.updated_at)}
    if with_values:
        data = dict(record.data)
        if record.record_type == "json":
            try:
                data["value"] = json.loads(data.get("value") or "null")
            except ValueError:
                pass
        payload["data"] = data
        if record.record_type == "file":
            current = record.attachment
            payload["file"] = {"name": current.name, "size": current.size, "content_type": current.content_type, "sha256": current.sha256,
                               "download_url": reverse("api_record_file", args=[record.pk])} if current else None
    return payload


# ---- Access ----------------------------------------------------------------------------------------------------

def _project(request, project_id, write=False):
    project = Project.objects.select_related("owner").filter(pk=project_id, is_deleted=False).first()
    if project and project.owner_id == request.user.pk:
        return project
    if project and ProjectShare.objects.filter(project=project, recipient=request.user, revoked_at__isnull=True, project__owner__is_active=True).exists():
        if write:
            raise ApiError(403, "This project is shared with you read-only.")
        return project
    raise ApiError(404, "Project not found.")


def _folder(request, folder_id, write=False):
    folder = Folder.objects.select_related("project").filter(pk=folder_id, is_deleted=False, project__is_deleted=False).first()
    if not folder:
        raise ApiError(404, "Folder not found.")
    _project(request, folder.project_id, write)
    return folder


def _record(request, record_id, write=False):
    from .views import record_accessible
    record = Record.objects.select_related("project", "folder", "owner").filter(pk=record_id, is_deleted=False, project__is_deleted=False).exclude(folder__is_deleted=True).first()
    if record and record.owner_id == request.user.pk:
        return record
    if record and not write and record_accessible(request.user, record)[0]:
        return record
    raise ApiError(404, "Record not found.")


def _visible_projects(user):
    shared = ProjectShare.objects.filter(recipient=user, revoked_at__isnull=True, project__owner__is_active=True).values("project_id")
    return Project.objects.filter(Q(owner=user) | Q(pk__in=shared), is_deleted=False).select_related("owner")


# ---- Records: validation shared with the web form --------------------------------------------------------------

def _upload(data, files):
    if "file" in files:
        return files["file"]
    spec = data.get("file")
    if spec is None:
        return None
    if not isinstance(spec, dict) or not spec.get("filename") or not isinstance(spec.get("content_base64"), str):
        raise ApiError(400, "file must be an object with filename and content_base64, or a multipart upload.", field="file")
    try:
        content = base64.b64decode(spec["content_base64"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(400, "file.content_base64 is not valid base64.", field="file") from exc
    return SimpleUploadedFile(str(spec["filename"])[:240], content, content_type=str(spec.get("content_type") or "application/octet-stream"))


def _validated(kind, name, values, vault_type, fixed=False, upload=None, has_file=False):
    """Run RecordForm over API values; returns (name, payload, upload)."""
    if kind == "file" and not settings.S3_CONFIGURED:
        raise ApiError(400, "File records need object storage, which this mVault does not have configured.")
    unknown = set(values) - set(DATA_KEYS[kind])
    if unknown:
        raise ApiError(400, f"Unknown data fields for {kind}: {', '.join(sorted(unknown))}.", allowed=DATA_KEYS[kind])
    form_data = {"record_type": kind, "name": name, **{key: "" if value is None else str(value) for key, value in values.items() if key != "value"}}
    if kind == "variable":
        form_data["value"] = "" if values.get("value") is None else str(values["value"])
        form_data.setdefault("value_type", env_value_type(name))
    elif kind == "json":
        value = values.get("value")
        form_data["json_value"] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    form = RecordForm(form_data, {"file": upload} if upload else {}, project_type=vault_type, record_type=kind if fixed else None, has_file=has_file)
    if not form.is_valid():
        raise ApiError(400, "Validation failed.", fields={field: [str(e) for e in errors] for field, errors in form.errors.items()})
    if not fixed and kind not in RecordForm.allowed_types(vault_type):
        raise ApiError(400, f"A {VAULT_NAMES.get(vault_type, vault_type)} location does not take {kind} records.", allowed=RecordForm.allowed_types(vault_type))
    payload = form.payload()
    if kind == "json":
        payload["notes"] = form.cleaned_data.get("notes", "")
    return form.cleaned_data["name"].strip(), payload, form.cleaned_data.get("file")


def _save_values(request, record, payload, upload, created):
    from .views import attach_file
    try:
        with transaction.atomic():
            if not created:
                save_revision(record, request.user)
            record.data = payload
            record.save()
            if upload:
                attach_file(record, upload, request.user)
            if created:
                save_revision(record, request.user)
    except storage.StorageError as exc:
        raise ApiError(502, str(exc)) from exc
    _audit(request, request.user, "record_created" if created else "record_updated", record=record)


def _values(request, data, kind):
    """Record values: the ``data`` object of a JSON body, or the matching fields of a multipart form."""
    if request.content_type == "multipart/form-data":
        return {key: value for key, value in data.items() if key in DATA_KEYS[kind]}
    values = data.get("data") or {}
    if not isinstance(values, dict):
        raise ApiError(400, "data must be an object.", field="data")
    return values


def _create_record(request, project, folder):
    if project.project_type == "secret_vault" and folder is None:
        raise ApiError(400, "Records in a secrets project live in a folder (environment). Create one first.")
    data = _body(request)
    kind = str(data.get("type") or "")
    if kind not in RECORD_TYPES:
        raise ApiError(400, "type must be one of password, bank_card, variable, json, file.", field="type")
    values = _values(request, data, kind)
    vault_type = folder.folder_type if folder else project.project_type
    existing = Record.objects.filter(project=project, folder=folder, name__iexact=str(data.get("name") or "").strip(), is_deleted=False).first()
    if existing and _flag(request, "upsert"):
        if existing.record_type != kind or existing.owner_id != request.user.pk:
            raise ApiError(409, "A record with this name but another type already exists here.", id=existing.pk)
        return _update_record(request, existing, {"data": values, **({"file": data["file"]} if "file" in data else {})})
    if existing:
        raise ApiError(409, "An active record with this name already exists in this location. Add ?upsert=1 to update it.", id=existing.pk)
    upload = _upload(data, request.FILES)
    name, payload, upload = _validated(kind, str(data.get("name") or ""), values, vault_type, upload=upload)
    record = Record(owner=request.user, project=project, folder=folder, record_type=kind, name=name)
    _save_values(request, record, payload, upload, created=True)
    return _json(record_json(record, with_values=False), status=201)


def _update_record(request, record, data=None):
    data = _body(request) if data is None else data
    values = _values(request, data, record.record_type)
    if "type" in data and data["type"] != record.record_type:
        raise ApiError(400, "The record type cannot be changed.", field="type")
    name = str(data.get("name") or record.name)
    if name.strip().lower() != record.name.lower() and Record.objects.filter(project=record.project, folder=record.folder, name__iexact=name.strip(), is_deleted=False).exclude(pk=record.pk).exists():
        raise ApiError(409, "An active record with this name already exists in this location.")
    merged = {**{key: record.data.get(key, "") for key in DATA_KEYS[record.record_type]}, **values}
    upload = _upload(data, request.FILES)
    name, payload, upload = _validated(record.record_type, name, merged, record.vault_type, fixed=True, upload=upload, has_file=record.attachment is not None)
    record.name = name
    _save_values(request, record, payload, upload, created=False)
    return _json(record_json(record, with_values=False))


def _record_list(request, queryset):
    queryset = queryset.filter(is_deleted=False).exclude(folder__is_deleted=True)
    if request.GET.get("type"):
        queryset = queryset.filter(record_type=request.GET["type"])
    if request.GET.get("name"):
        queryset = queryset.filter(name__iexact=request.GET["name"])
    if request.GET.get("q"):
        queryset = queryset.filter(name__icontains=request.GET["q"])
    return _json({"records": [record_json(record) for record in queryset.order_by("name", "pk")]})


# ---- Views -----------------------------------------------------------------------------------------------------

@api_view(["GET"])
def root(request):
    token = request.api_token
    return _json({"api": "mvault", "version": 1, "app_version": settings.APP_VERSION,
                  "user": {"email": request.user.email, "name": request.user.full_name},
                  "token": {"name": token.name, "scope": token.scope, "expires_at": _stamp(token.expires_at)}})


@api_view(["GET", "POST"])
def projects(request):
    if request.method == "GET":
        queryset = _visible_projects(request.user)
        if request.GET.get("name"):
            queryset = queryset.filter(name__iexact=request.GET["name"])
        if request.GET.get("q"):
            queryset = queryset.filter(name__icontains=request.GET["q"])
        return _json({"projects": [project_json(p, request.user) for p in queryset.order_by("name", "pk")]})
    data = _body(request)
    name = _name(data, 120)
    existing = Project.objects.filter(owner=request.user, name__iexact=name, is_deleted=False).first()
    if existing:
        if _flag(request, "upsert"):
            return _json(project_json(existing, request.user))
        raise ApiError(409, "An active project with this name already exists. Add ?upsert=1 to get it instead.", id=existing.pk)
    project = Project.objects.create(owner=request.user, name=name, project_type=_vault_type(data.get("type")), icon=_icon(data.get("icon"), "shield"))
    _audit(request, request.user, "project_created", project=project)
    return _json(project_json(project, request.user), status=201)


@api_view(["GET", "PATCH", "DELETE"])
def project_detail(request, project_id):
    project = _project(request, project_id, write=request.method != "GET")
    if request.method == "GET":
        folders = project.folders.filter(is_deleted=False).annotate(record_count=Count("records", filter=Q(records__is_deleted=False)))
        return _json({**project_json(project, request.user), "folders": [folder_json(f) for f in folders],
                      "root_record_count": project.records.filter(folder__isnull=True, is_deleted=False).count()})
    if request.method == "DELETE":
        from .views import purge_record_files
        file_ids = list(project.records.filter(is_deleted=False, record_type="file").values_list("pk", flat=True))
        with transaction.atomic():
            project.is_deleted = True
            project.save(update_fields=["is_deleted"])
            project.folders.filter(is_deleted=False).update(is_deleted=True)
            project.records.filter(is_deleted=False).update(is_deleted=True)
            ProjectShare.objects.filter(project=project, revoked_at__isnull=True).update(revoked_at=timezone.now())
        purge_record_files(file_ids)
        _audit(request, request.user, "project_deleted", project=project)
        return HttpResponse(status=204)
    data = _body(request)
    if "type" in data:
        raise ApiError(400, "The project type cannot be changed.", field="type")
    if "name" in data:
        name = _name(data, 120)
        if Project.objects.filter(owner=request.user, name__iexact=name, is_deleted=False).exclude(pk=project.pk).exists():
            raise ApiError(409, "An active project with this name already exists.")
        project.name = name
    project.icon = _icon(data.get("icon"), project.icon)
    project.save()
    _audit(request, request.user, "project_updated", project=project)
    return _json(project_json(project, request.user))


@api_view(["GET", "POST"])
def project_folders(request, project_id):
    project = _project(request, project_id, write=request.method == "POST")
    if request.method == "GET":
        folders = project.folders.filter(is_deleted=False).annotate(record_count=Count("records", filter=Q(records__is_deleted=False)))
        if request.GET.get("name"):
            folders = folders.filter(name__iexact=request.GET["name"])
        return _json({"folders": [folder_json(f) for f in folders]})
    data = _body(request)
    name = _name(data, 120)
    existing = Folder.objects.filter(project=project, name__iexact=name, is_deleted=False).first()
    if existing:
        if _flag(request, "upsert"):
            return _json(folder_json(existing))
        raise ApiError(409, "An active folder with this name already exists in the project. Add ?upsert=1 to get it instead.", id=existing.pk)
    folder_type = project.project_type if data.get("type") in (None, "") and project.project_type not in dict(FolderForm.TYPE_CHOICES) else _vault_type(data.get("type"), default=project.project_type)
    folder = Folder.objects.create(project=project, name=name, folder_type=folder_type, icon=_icon(data.get("icon"), "folder"))
    _audit(request, request.user, "folder_created", project=project, folder=folder, details={"folder_type": folder.folder_type})
    return _json(folder_json(folder), status=201)


@api_view(["GET", "PATCH", "DELETE"])
def folder_detail(request, folder_id):
    folder = _folder(request, folder_id, write=request.method != "GET")
    if request.method == "GET":
        return _json({**folder_json(folder), "record_count": folder.records.filter(is_deleted=False).count()})
    if request.method == "DELETE":
        from .views import purge_record_files
        file_ids = list(folder.records.filter(is_deleted=False, record_type="file").values_list("pk", flat=True))
        with transaction.atomic():
            folder.is_deleted = True
            folder.save(update_fields=["is_deleted"])
            folder.records.filter(is_deleted=False).update(is_deleted=True)
        purge_record_files(file_ids)
        _audit(request, request.user, "folder_deleted", project=folder.project, folder=folder)
        return HttpResponse(status=204)
    data = _body(request)
    if "type" in data:
        raise ApiError(400, "The folder type cannot be changed.", field="type")
    if "name" in data:
        name = _name(data, 120)
        if Folder.objects.filter(project=folder.project, name__iexact=name, is_deleted=False).exclude(pk=folder.pk).exists():
            raise ApiError(409, "An active folder with this name already exists.")
        folder.name = name
    folder.icon = _icon(data.get("icon"), folder.icon)
    folder.save(update_fields=["name", "icon"])
    _audit(request, request.user, "folder_updated", project=folder.project, folder=folder)
    return _json(folder_json(folder))


@api_view(["GET", "POST"])
def project_records(request, project_id):
    project = _project(request, project_id, write=request.method == "POST")
    if request.method == "POST":
        return _create_record(request, project, None)
    queryset = project.records.all() if _flag(request, "all") else project.records.filter(folder__isnull=True)
    return _record_list(request, queryset)


@api_view(["GET", "POST"])
def folder_records(request, folder_id):
    folder = _folder(request, folder_id, write=request.method == "POST")
    if request.method == "POST":
        return _create_record(request, folder.project, folder)
    return _record_list(request, folder.records.all())


@api_view(["GET", "PATCH", "DELETE"])
def record_detail(request, record_id):
    record = _record(request, record_id, write=request.method != "GET")
    if request.method == "GET":
        _audit(request, record.owner, "api_record_read", record=record)
        return _json(record_json(record, with_values=True))
    if request.method == "DELETE":
        from .views import purge_record_files
        save_revision(record, request.user)
        record.is_deleted = True
        record.save(update_fields=["is_deleted", "updated_at"])
        if record.record_type == "file":
            purge_record_files([record.pk])
        _audit(request, request.user, "record_deleted", record=record)
        return HttpResponse(status=204)
    return _update_record(request, record)


@api_view(["GET"])
def record_file(request, record_id):
    record = _record(request, record_id)
    attachment = record.attachment if record.record_type == "file" else None
    if attachment is None:
        raise ApiError(404, "This record has no file.")
    try:
        body, length = storage.get_storage().open(settings.S3_ATTACHMENTS_BUCKET, attachment.object_key)
    except Exception as exc:
        raise ApiError(502, "The file could not be retrieved from storage.") from exc
    _audit(request, record.owner, "file_downloaded", record=record, details={"attachment_id": attachment.pk})
    response = StreamingHttpResponse(body.iter_chunks(64 * 1024), content_type=attachment.content_type)
    response["Content-Length"] = str(length)
    response["Content-Disposition"] = content_disposition_header(True, attachment.name)
    response["Cache-Control"] = "no-store"
    return response


@api_view(["GET", "PUT", "POST"])
def folder_env(request, folder_id):
    """GET: the folder's variables as .env text (or JSON with ?format=json). PUT/POST: add or update variables."""
    folder = _folder(request, folder_id, write=request.method != "GET")
    if folder.folder_type != "secret_vault":
        raise ApiError(400, "Only secrets folders hold environment variables.")
    if request.method == "GET":
        records = folder.records.filter(is_deleted=False, record_type="variable").order_by("name", "pk")
        _audit(request, folder.project.owner, "env_exported", project=folder.project, folder=folder)
        if request.GET.get("format") == "json":
            return _json({"variables": {r.name: r.data.get("value", "") for r in records}})
        response = HttpResponse(export_env(records), content_type="text/plain; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{slugify(folder.name) or "environment"}.env"'
        response["Cache-Control"] = "no-store"
        return response
    if request.content_type.startswith("text/"):
        try:
            values, value_type = parse_env(request.body.decode("utf-8-sig")), None
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, f"Could not parse the .env body: {exc}") from exc
    else:
        data = _body(request)
        values, value_type = data.get("variables"), data.get("value_type")
        if not isinstance(values, dict) or not values:
            raise ApiError(400, "variables must be a non-empty object of KEY: value.", field="variables")
        if value_type not in (None, "secret", "plain"):
            raise ApiError(400, "value_type must be secret or plain.", field="value_type")
    created, updated = [], []
    with transaction.atomic():
        for key, value in values.items():
            key = str(key).strip()
            name, payload, _upload_unused = _validated("variable", key, {"value": value, "value_type": value_type or env_value_type(key)}, "secret_vault")
            record = Record.objects.filter(project=folder.project, folder=folder, name__iexact=name, is_deleted=False).first()
            if record and (record.record_type != "variable" or record.owner_id != request.user.pk):
                raise ApiError(409, f"{name}: a record that is not a variable already uses this name.")
            if record:
                if value_type is None:
                    payload["value_type"] = record.data.get("value_type", payload["value_type"])
                save_revision(record, request.user)
                record.data = payload
                record.save(update_fields=["data", "updated_at"])
                updated.append(name)
                _audit(request, request.user, "record_import_updated", record=record)
            else:
                record = Record.objects.create(owner=request.user, project=folder.project, folder=folder, record_type="variable", name=name, data=payload)
                save_revision(record, request.user)
                created.append(name)
                _audit(request, request.user, "record_imported", record=record)
    return _json({"created": created, "updated": updated})


@api_view(["GET"])
def search(request):
    """Find projects, folders and records by name. Returns metadata only, never values."""
    query = request.GET.get("q", "").strip()
    if not query:
        raise ApiError(400, "Pass a search term: ?q=…")
    projects = _visible_projects(request.user)
    project_ids = list(projects.values_list("pk", flat=True))
    folders = Folder.objects.filter(project_id__in=project_ids, is_deleted=False, name__icontains=query)
    records = Record.objects.filter(is_deleted=False, project__is_deleted=False, name__icontains=query).exclude(folder__is_deleted=True).filter(
        Q(owner=request.user) | Q(project_id__in=project_ids) | Q(shares__recipient=request.user, shares__revoked_at__isnull=True, owner__is_active=True)).distinct()
    return _json({"projects": [project_json(p, request.user) for p in projects.filter(name__icontains=query)],
                  "folders": [folder_json(f) for f in folders.order_by("name", "pk")[:200]],
                  "records": [record_json(r) for r in records.order_by("name", "pk")[:200]]})


urlpatterns = [
    path("", root, name="api_root"),
    path("search/", search, name="api_search"),
    path("projects/", projects, name="api_projects"),
    path("projects/<int:project_id>/", project_detail, name="api_project"),
    path("projects/<int:project_id>/folders/", project_folders, name="api_project_folders"),
    path("projects/<int:project_id>/records/", project_records, name="api_project_records"),
    path("folders/<int:folder_id>/", folder_detail, name="api_folder"),
    path("folders/<int:folder_id>/records/", folder_records, name="api_folder_records"),
    path("folders/<int:folder_id>/env/", folder_env, name="api_folder_env"),
    path("records/<int:record_id>/", record_detail, name="api_record"),
    path("records/<int:record_id>/file/", record_file, name="api_record_file"),
]
