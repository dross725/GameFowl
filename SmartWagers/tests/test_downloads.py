"""Downloads page: admin uploads, teller downloads, and built-in print packages."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse


@pytest.fixture
def downloads_root(tmp_path, settings):
    settings.DOWNLOADS_DIR = str(tmp_path)
    return tmp_path


@pytest.fixture
def client():
    return Client()


def test_anonymous_downloads_redirects_to_login(client):
    response = client.get(reverse('downloads'))
    assert response.status_code == 302
    assert '/login' in response.url


def test_display_user_is_forbidden(client, display_user, downloads_root):
    client.force_login(display_user)
    response = client.get(reverse('downloads'))
    assert response.status_code == 403


def test_teller_sees_files_and_can_download(client, teller_user, downloads_root):
    (downloads_root / 'epson-driver.exe').write_bytes(b'MZ-driver')
    client.force_login(teller_user)

    page = client.get(reverse('downloads'))
    assert page.status_code == 200
    body = page.content.decode()
    assert 'epson-driver.exe' in body
    assert 'Upload' not in body
    assert 'SmartWagers-PrintAgent.zip' in body

    downloaded = client.get(reverse('downloads-file', args=['epson-driver.exe']))
    assert downloaded.status_code == 200
    assert b''.join(downloaded.streaming_content) == b'MZ-driver'
    assert 'attachment' in downloaded['Content-Disposition']


def test_teller_cannot_upload_or_delete(client, teller_user, downloads_root):
    (downloads_root / 'epson-driver.exe').write_bytes(b'MZ-driver')
    client.force_login(teller_user)

    upload = client.post(reverse('downloads-upload'), {
        'file': SimpleUploadedFile('other.zip', b'PK'),
    })
    assert upload.status_code == 403
    assert not (downloads_root / 'other.zip').exists()

    delete = client.post(reverse('downloads-delete'), {'filename': 'epson-driver.exe'})
    assert delete.status_code == 403
    assert (downloads_root / 'epson-driver.exe').exists()


def test_admin_can_upload_and_delete(client, admin_user, downloads_root):
    client.force_login(admin_user)
    upload = client.post(reverse('downloads-upload'), {
        'file': SimpleUploadedFile('printer-driver.zip', b'PK\x03\x04driver'),
    })
    assert upload.status_code == 302
    assert (downloads_root / 'printer-driver.zip').read_bytes() == b'PK\x03\x04driver'

    page = client.get(reverse('downloads'))
    assert b'printer-driver.zip' in page.content
    assert b'Upload' in page.content

    delete = client.post(reverse('downloads-delete'), {'filename': 'printer-driver.zip'})
    assert delete.status_code == 302
    assert not (downloads_root / 'printer-driver.zip').exists()


def test_admin_upload_rejects_script_and_path(client, admin_user, downloads_root):
    client.force_login(admin_user)
    rejected = client.post(reverse('downloads-upload'), {
        'file': SimpleUploadedFile('../outside.py', b'print(1)'),
    })
    assert rejected.status_code == 302
    assert 'error=' in rejected.url
    assert not (downloads_root / 'outside.py').exists()
    assert not (downloads_root.parent / 'outside.py').exists()


def test_download_rejects_escape_and_hidden_symlink(client, teller_user, downloads_root, tmp_path):
    secret = tmp_path.parent / 'secret.exe'
    secret.write_bytes(b'top-secret')
    (downloads_root / 'linked.exe').symlink_to(secret)
    (downloads_root / 'notes.py').write_bytes(b'print(1)')
    client.force_login(teller_user)

    page = client.get(reverse('downloads'))
    assert b'linked.exe' not in page.content
    assert b'notes.py' not in page.content

    response = client.get(reverse('downloads-file', args=['linked.exe']))
    assert response.status_code == 404
    script = client.get(reverse('downloads-file', args=['notes.py']))
    assert script.status_code == 404


def test_teller_can_download_print_agent_zip(client, teller_user, downloads_root):
    client.force_login(teller_user)
    response = client.get(reverse('downloads-builtin', args=['print-agent']))
    assert response.status_code == 200
    assert response['Content-Type'] == 'application/zip'
    assert response.content.startswith(b'PK')
    assert 'SmartWagers-PrintAgent.zip' in response['Content-Disposition']
