"""Shared downloads folder for printer drivers and other teller files.

Admins upload files (or copy them into the server ``downloads`` folder).
Admins and tellers download them from the Downloads page. The Windows,
Android, and Chrome print packages are offered from the copies already
on the server, so they do not have to be placed in that folder.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import views as wager_views

logger = logging.getLogger('SmartWagers.downloads')

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_UPLOAD_MB = MAX_UPLOAD_BYTES // (1024 * 1024)
_FILENAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._\- ()]{0,180}\Z')
ALLOWED_EXTENSIONS = frozenset({
    '.zip', '.exe', '.msi', '.apk', '.pdf', '.txt', '.png', '.jpg', '.jpeg',
    '.inf', '.cab', '.7z', '.doc', '.docx', '.xls', '.xlsx',
})
_BUILTIN_KINDS = {
    'print-agent': 'SmartWagers-PrintAgent.zip',
    'android': 'SmartWagers-PrintCompanion.apk',
    'chrome': 'SmartWagers-ChromePrint.zip',
}


def downloads_dir() -> Path:
    configured = getattr(settings, 'DOWNLOADS_DIR', None)
    path = Path(configured) if configured else Path(settings.BASE_DIR) / 'downloads'
    path.mkdir(parents=True, exist_ok=True)
    return path


def allowed_extensions_label() -> str:
    return ', '.join(sorted(ext.lstrip('.') for ext in ALLOWED_EXTENSIONS))


def sanitize_filename(raw: str) -> str | None:
    """Return a single safe file name, or None when it is not allowed."""
    name = (raw or '').strip().replace('\\', '/')
    if not name or '/' in name or name.startswith('.'):
        return None
    if Path(name).name != name:
        return None
    if not _FILENAME_RE.fullmatch(name):
        return None
    if Path(name).suffix.lower() not in ALLOWED_EXTENSIONS:
        return None
    return name


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    if size < 1024:
        return f'{int(size)} B'
    for unit in ('KB', 'MB', 'GB'):
        size /= 1024
        if size < 1024 or unit == 'GB':
            return f'{size:.1f} {unit}'
    return f'{size:.1f} GB'


def list_download_files() -> list[dict]:
    root = downloads_dir().resolve()
    items = []
    for path in root.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if sanitize_filename(path.name) is None:
            continue
        try:
            path.resolve().relative_to(root)
        except ValueError:
            continue
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.get_current_timezone())
        items.append({
            'name': path.name,
            'size_label': _format_size(stat.st_size),
            'modified': modified,
        })
    items.sort(key=lambda item: item['name'].lower())
    return items


def resolve_download_file(filename: str) -> Path:
    name = sanitize_filename(filename)
    if name is None:
        raise FileNotFoundError(filename)
    root = downloads_dir().resolve()
    candidate = root / name
    if candidate.is_symlink() or not candidate.is_file():
        raise FileNotFoundError(name)
    resolved = candidate.resolve()
    resolved.relative_to(root)
    return resolved


def save_uploaded_file(uploaded) -> str:
    name = sanitize_filename(getattr(uploaded, 'name', '') or '')
    if name is None:
        raise ValueError(
            'That file type is not allowed. Use '
            f'{allowed_extensions_label()}.'
        )
    reported = getattr(uploaded, 'size', None)
    if reported is not None and reported > MAX_UPLOAD_BYTES:
        raise ValueError(f'File is larger than {MAX_UPLOAD_MB} MB.')
    if reported == 0:
        raise ValueError('That file is empty.')

    root = downloads_dir().resolve()
    dest = root / name
    fd, tmp_name = tempfile.mkstemp(prefix='.upload-', dir=root)
    tmp_path = Path(tmp_name)
    written = 0
    try:
        with os.fdopen(fd, 'wb') as handle:
            for chunk in uploaded.chunks():
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise ValueError(f'File is larger than {MAX_UPLOAD_MB} MB.')
                handle.write(chunk)
        if written == 0:
            raise ValueError('That file is empty.')
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return name


def delete_download_file(filename: str) -> str:
    path = resolve_download_file(filename)
    path.unlink()
    return path.name


def builtin_downloads() -> list[dict]:
    """Print packages already stored with the app, ready or not."""
    agent = wager_views._print_agent_runtime_info()
    mobile = wager_views._mobile_print_agent_runtime_info()
    chrome = wager_views._chrome_print_extension_runtime_info()
    return [
        {
            'kind': 'print-agent',
            'name': _BUILTIN_KINDS['print-agent'],
            'ready': agent['agent_dir_exists'],
            'detail': (
                'Windows print agent for teller PCs. Unzip it and run install_print_agent.bat.'
                if agent['agent_dir_exists']
                else 'The local_print_agent folder is missing on this server.'
            ),
        },
        {
            'kind': 'android',
            'name': mobile['android_apk_name'],
            'ready': mobile['android_apk_ready'],
            'detail': (
                'Android Bluetooth print companion.'
                if mobile['android_apk_ready']
                else 'Android APK is not built on this server yet.'
            ),
        },
        {
            'kind': 'chrome',
            'name': chrome['chrome_extension_zip_name'],
            'ready': chrome['chrome_extension_ready'],
            'detail': (
                'Chrome OS USB print extension.'
                if chrome['chrome_extension_ready']
                else 'Chrome print extension is missing on this server.'
            ),
        },
    ]


def _is_admin(user) -> bool:
    return user.groups.filter(name='admin').exists()


def _is_teller(user) -> bool:
    return user.groups.filter(name='teller').exists()


def admin_or_teller_required(view_func):
    @login_required
    def _wrapped_view(request, *args, **kwargs):
        if _is_admin(request.user) or _is_teller(request.user):
            return view_func(request, *args, **kwargs)
        logger.warning(
            'FORBIDDEN: user=%s requires admin or teller method=%s path=%s',
            request.user.username, request.method, request.path,
        )
        if (
            request.headers.get('X-Requested-With') == 'XMLHttpRequest'
            or 'application/json' in request.headers.get('Accept', '')
            or request.method not in ('GET', 'HEAD')
        ):
            return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
        return render(request, '403.html', status=403)
    return _wrapped_view


def _flash(request, key: str) -> str:
    value = (request.GET.get(key) or '').strip()
    if len(value) > 240:
        return ''
    return value


def _redirect_with(message_key: str, message: str):
    query = urlencode({message_key: message})
    return redirect(f"{reverse('downloads')}?{query}")


def _file_response(path: Path, download_name: str, content_type: str) -> FileResponse:
    response = FileResponse(
        path.open('rb'),
        as_attachment=True,
        filename=download_name,
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@admin_or_teller_required
@require_GET
def downloads_page(request):
    is_admin = _is_admin(request.user)
    return render(request, 'SmartWagers/downloads.html', {
        'is_admin': is_admin,
        'files': list_download_files(),
        'builtins': builtin_downloads(),
        'allowed_extensions': allowed_extensions_label(),
        'max_upload_mb': MAX_UPLOAD_MB,
        'success': _flash(request, 'success'),
        'error': _flash(request, 'error'),
        'reports_url_name': 'admin-event-report' if is_admin else 'teller-report',
    })


@admin_or_teller_required
@require_GET
def downloads_file(request, filename):
    try:
        path = resolve_download_file(filename)
    except FileNotFoundError:
        return HttpResponse('File not found.', status=404, content_type='text/plain')
    logger.info(
        'DOWNLOADS_FILE: user=%s file=%s',
        request.user.username, path.name,
    )
    return _file_response(path, path.name, 'application/octet-stream')


@admin_or_teller_required
@require_GET
def downloads_builtin(request, kind):
    if kind not in _BUILTIN_KINDS:
        return HttpResponse('File not found.', status=404, content_type='text/plain')

    if kind == 'print-agent':
        info = wager_views._print_agent_runtime_info()
        if not info['agent_dir_exists']:
            return HttpResponse(
                'local_print_agent folder is missing on the server.',
                status=404,
                content_type='text/plain',
            )
        try:
            payload = wager_views.build_print_agent_zip_bytes()
        except (FileNotFoundError, OSError) as exc:
            logger.exception('DOWNLOADS_PRINT_AGENT failed: %s', exc)
            return HttpResponse(
                'Failed to build print agent zip.',
                status=500,
                content_type='text/plain',
            )
        response = HttpResponse(payload, content_type='application/zip')
        response['Content-Disposition'] = 'attachment; filename="SmartWagers-PrintAgent.zip"'
        response['Content-Length'] = len(payload)
        response['X-Content-Type-Options'] = 'nosniff'
        logger.info(
            'DOWNLOADS_PRINT_AGENT: user=%s bytes=%s',
            request.user.username, len(payload),
        )
        return response

    if kind == 'android':
        info = wager_views._mobile_print_agent_runtime_info()
        apk_path = info.get('android_apk_path')
        if apk_path is None or not Path(apk_path).is_file():
            return HttpResponse(
                'Android companion APK is not available on this server.',
                status=404,
                content_type='text/plain',
            )
        logger.info(
            'DOWNLOADS_ANDROID: user=%s file=%s',
            request.user.username, info['android_apk_name'],
        )
        return _file_response(
            Path(apk_path),
            info['android_apk_name'],
            'application/vnd.android.package-archive',
        )

    info = wager_views._chrome_print_extension_runtime_info()
    if not info['chrome_extension_ready']:
        return HttpResponse(
            'chrome_print_extension folder is missing on the server.',
            status=404,
            content_type='text/plain',
        )
    try:
        payload = wager_views.build_chrome_print_extension_zip_bytes()
    except (FileNotFoundError, OSError) as exc:
        logger.exception('DOWNLOADS_CHROME failed: %s', exc)
        return HttpResponse(
            'Failed to build Chrome print extension zip.',
            status=500,
            content_type='text/plain',
        )
    response = HttpResponse(payload, content_type='application/zip')
    response['Content-Disposition'] = (
        f'attachment; filename="{info["chrome_extension_zip_name"]}"'
    )
    response['Content-Length'] = len(payload)
    response['X-Content-Type-Options'] = 'nosniff'
    logger.info(
        'DOWNLOADS_CHROME: user=%s bytes=%s',
        request.user.username, len(payload),
    )
    return response


@login_required
@require_POST
def downloads_upload(request):
    if not _is_admin(request.user):
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    uploaded = request.FILES.get('file')
    if uploaded is None:
        return _redirect_with('error', 'Choose a file to upload.')
    try:
        name = save_uploaded_file(uploaded)
    except ValueError as exc:
        return _redirect_with('error', str(exc))
    except OSError as exc:
        logger.exception('DOWNLOADS_UPLOAD failed: %s', exc)
        return _redirect_with('error', 'Could not save that file.')
    logger.info(
        'DOWNLOADS_UPLOAD: admin=%s file=%s',
        request.user.username, name,
    )
    return _redirect_with('success', f'Uploaded {name}.')


@login_required
@require_POST
def downloads_delete(request):
    if not _is_admin(request.user):
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    filename = request.POST.get('filename') or ''
    try:
        name = delete_download_file(filename)
    except FileNotFoundError:
        return _redirect_with('error', 'That file is no longer on the server.')
    except OSError as exc:
        logger.exception('DOWNLOADS_DELETE failed: %s', exc)
        return _redirect_with('error', 'Could not remove that file.')
    logger.info(
        'DOWNLOADS_DELETE: admin=%s file=%s',
        request.user.username, name,
    )
    return _redirect_with('success', f'Removed {name}.')
