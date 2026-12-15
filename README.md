# django-fsspec

A Django Storage backend for [fsspec](https://filesystem-spec.readthedocs.io/).
With this package every filesystem that fsspec supports (local, S3, GCS,
Azure, memory, ...) can be used as a Django storage backend.

Alongside the storage implementation, two "composed" fsspec filesystems are
shipped as well:

- **`NestedFileSystem`** — routes paths to different sub-filesystems based
  on a prefix. Useful for sending e.g. `upload/` to bucket A and `video/`
  to bucket B.
- **`TransparentFileSystem`** — lays a writable layer on top of a
  (read-only) base filesystem. Reads go to the transparent layer first,
  then fall through to the base. Useful for local dev caches over a
  remote bucket or for test isolation.

## Installation

```bash
pip install django-fsspec          # core only
pip install django-fsspec[s3]      # with S3 support (pulls in s3fs)
```

## Use case 1a — local filesystem

```python
# settings.py
STORAGES = {
    "default": {
        "BACKEND": "django_fsspec.FsspecStorage",
        "OPTIONS": {
            "base_url": "/media/",
            "storage_config": {
                "protocol": "file",
                "auto_mkdir": True,
                "relative_to_path": "/var/myapp/media",
            },
        },
    },
}
```

## Use case 1b — single S3 bucket

```python
STORAGES = {
    "default": {
        "BACKEND": "django_fsspec.FsspecStorage",
        "OPTIONS": {
            "base_url": "https://cdn.example.com/",
            "storage_config": {
                "protocol": "s3",
                "endpoint_url": "https://s3.eu-central-1.amazonaws.com",
                "key": os.environ["S3_KEY"],
                "secret": os.environ["S3_SECRET"],
                "relative_to_path": "my-bucket",  # bucket as virtual root
            },
        },
    },
}
```

In your Django code (works for both 1a and 1b):

```python
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile

default_storage.save("hello.txt", ContentFile(b"hi"))
# 1a (file) → /var/myapp/media/hello.txt
# 1b (s3)   → s3://my-bucket/hello.txt

default_storage.exists("hello.txt")  # True
default_storage.size("hello.txt")  # 2
with default_storage.open("hello.txt") as f:
    print(f.read())

# Presigned download URL (1 hour TTL) — only meaningful for 1b (S3)
url = default_storage.url_signed("hello.txt", expires=3600)

# Presigned upload URL
upload_url = default_storage.url_signed("hello.txt", method="PUT", expires=600)
```

## Use case 2 — multi-bucket routing with `NestedFileSystem`

Suppose you have multiple buckets and want to route files based on a
prefix in the filename:

| prefix in `file.name` | bucket            |
| --------------------- | ----------------- |
| `upload/...`          | `myapp-upload`    |
| `video/...`           | `myapp-video`     |
| `archive/...`         | `myapp-archive`   |
| (rest)                | local fallback    |

```python
STORAGES = {
    "default": {
        "BACKEND": "django_fsspec.FsspecStorage",
        "OPTIONS": {
            "base_url": "/media/",
            "storage_config": {
                "protocol": "nested",
                "path_storage_configs": {
                    "upload": {
                        "protocol": "s3",
                        "endpoint_url": S3_ENDPOINT,
                        "key": S3_KEY,
                        "secret": S3_SECRET,
                        "relative_to_path": "myapp-upload",
                    },
                    "video": {
                        "protocol": "s3",
                        "endpoint_url": S3_ENDPOINT,
                        "key": S3_KEY,
                        "secret": S3_SECRET,
                        "relative_to_path": "myapp-video",
                    },
                    "archive": {
                        "protocol": "s3",
                        "endpoint_url": S3_ENDPOINT,
                        "key": S3_KEY,
                        "secret": S3_SECRET,
                        "relative_to_path": "myapp-archive",
                    },
                    # Fallback for unmatched prefixes — send to local disk.
                    "default": {
                        "protocol": "file",
                        "auto_mkdir": True,
                    },
                },
            },
        },
    },
}
```

`upload/foo.ribx` → `myapp-upload` bucket; `video/intro.mp4` → `myapp-video`;
`other/file.txt` → local disk.

## Use case 3 — sub-directory of an S3 bucket

There is no `bucket_name` setting — fsspec/s3fs treats the bucket as the
first segment of every path. Use `relative_to_path` to pin a bucket (or a
subdirectory inside one) as the virtual root:

```python
"storage_config": {
    "protocol": "s3",
    "endpoint_url": S3_ENDPOINT,
    "key": S3_KEY, "secret": S3_SECRET,
    # Storage's virtual root → s3://my-bucket/uploads/2026/
    "relative_to_path": "my-bucket/uploads/2026",
},
```

Then `default_storage.save("hello.txt", ...)` writes to
`s3://my-bucket/uploads/2026/hello.txt`. See
[What `relative_to_path` does](#what-relative_to_path-does) below.

## Use case 4 — read-through cache with `TransparentFileSystem`

For local development: use a local writable layer on top of a remote
bucket. Reads go to the local cache first, and fall through to S3 on a
miss. Writes go to the local layer (the remote bucket stays unchanged).

```python
STORAGES = {
    "default": {
        "BACKEND": "django_fsspec.FsspecStorage",
        "OPTIONS": {
            "storage_config": {
                "protocol": "transparent",
                "transparent_fs": {
                    "protocol": "file",
                    "auto_mkdir": True,
                    "relative_to_path": "/tmp/dev-cache",
                },
                "base_fs": {
                    "protocol": "s3",
                    "endpoint_url": S3_ENDPOINT,
                    "key": S3_KEY,
                    "secret": S3_SECRET,
                    "relative_to_path": "production-bucket",
                },
            },
        },
    },
}
```

## Configuration reference

### Top-level `OPTIONS` for `FsspecStorage`

| Key                          | Type     | Default      | Description |
| ---------------------------- | -------- | ------------ | ----------- |
| `storage_config`             | dict     | **required** | Configuration for the underlying fsspec filesystem (see protocol tables below). |
| `base_url`                   | str      | `None`       | Prefix returned by `storage.url(name)`. Required for `url()` to work. |
| `permissions`                | dict     | all `True`   | `{"allow_read": ..., "allow_write": ..., "allow_delete": ...}`. Denied actions raise `PermissionError`. See [Permissions](#permissions-and-on_collision). |
| `on_collision`               | str      | `"overwrite"`| One of `"overwrite"` / `"rename"` / `"raise"` — what `_save` does when the target name already exists. |
| `allow_overwrite`            | bool     | —            | **Deprecated, removed in 0.2.0** — emits `DeprecationWarning` and maps to `on_collision="overwrite"` (`True`) or `"rename"` (`False`). Setting both → `ImproperlyConfigured`. After construction `storage.allow_overwrite` is a derived read-only attribute (Django 5.1+ contract); it is `False` only when `on_collision="rename"`. |
| `verify_checksum`            | bool     | `False`      | After upload, compare `content.checksum` against the backend-reported checksum; mismatch deletes the object and raises `IOError`. |
| `location`                   | str      | `""`         | Only valid when `storage_config["protocol"]` is `"file"` / `"local"` — forwarded as `relative_to_path`. Other protocols (or co-existing with `storage_config["relative_to_path"]`) → `ImproperlyConfigured`. |
| `file_permissions_mode`      | int      | `None`       | **Not applied** — emits `DeprecationWarning` when set. Reserved for future local-fs support. |
| `directory_permissions_mode` | int      | `None`       | **Not applied** — emits `DeprecationWarning` when set. Reserved for future local-fs support. |

### Common keys for every `storage_config`

These work regardless of protocol:

| Key                | Type                  | Description |
| ------------------ | --------------------- | ----------- |
| `protocol`         | str                   | fsspec protocol name (`"file"`, `"s3"`, `"nested"`, `"transparent"`, ...). |
| `fs`               | `AbstractFileSystem`  | Pre-built fsspec filesystem object. Mutually exclusive with `protocol`. |
| `relative_to_path` | str / Path            | Wraps the resulting filesystem in a `DirFileSystem` rooted at this path. See [below](#what-relative_to_path-does). |
| (other keys)       | any                   | Forwarded to `fsspec.filesystem(protocol, **kwargs)` — see per-protocol tables. |

### `protocol="file"` (alias `"local"`) — local filesystem

Backed by `fsspec.implementations.local.LocalFileSystem`.

| Key                | Type       | Default | Description |
| ------------------ | ---------- | ------- | ----------- |
| `auto_mkdir`       | bool       | `False` | Create parent directories on write. Recommended `True` for Django uploads. |
| `relative_to_path` | str / Path | `None`  | Pin every operation under this directory (e.g. `/var/myapp/media`). |

### `protocol="s3"` — Amazon S3 / S3-compatible

Backed by `s3fs.S3FileSystem`. Install with `pip install django-fsspec[s3]`.

| Key                    | Type   | Description |
| ---------------------- | ------ | ----------- |
| `key`                  | str    | Access key ID. |
| `secret`               | str    | Secret access key. |
| `token`                | str    | Optional STS session token. |
| `anon`                 | bool   | `True` for unauthenticated access to public buckets. |
| `endpoint_url`         | str    | Custom endpoint (DigitalOcean Spaces, MinIO, Ceph, ...). Omit for AWS S3. |
| `use_ssl`              | bool   | Default `True`. |
| `client_kwargs`        | dict   | Extra kwargs for the boto3 client, e.g. `{"region_name": "eu-central-1"}`. |
| `config_kwargs`        | dict   | Extra kwargs for `botocore.config.Config`. |
| `s3_additional_kwargs` | dict   | Default kwargs added to every S3 request (e.g. `ACL`, `ServerSideEncryption`). |
| `requester_pays`       | bool   | Default `False`. Set when accessing requester-pays buckets. |
| `version_aware`        | bool   | Default `False`. Enable S3 versioning awareness. |
| `relative_to_path`     | str    | Bucket name, optionally followed by a key prefix (e.g. `"my-bucket"` or `"my-bucket/uploads/2026"`). |

There is **no** `bucket_name` parameter; the bucket lives inside the path
that fsspec sees, so `relative_to_path` is the way to fix it per storage
instance. See the full s3fs option list at
<https://s3fs.readthedocs.io/en/latest/api.html#s3fs.core.S3FileSystem>.

### `protocol="nested"` — `NestedFileSystem`

| Key                    | Type             | Description |
| ---------------------- | ---------------- | ----------- |
| `path_storage_configs` | dict[str, dict]  | Mapping `prefix → storage_config`. The special key `"default"` is the fallback for paths that do not match any prefix. |

Each value in the mapping is itself a `storage_config` (with its own
`protocol`, `relative_to_path`, ...).

### `protocol="transparent"` — `TransparentFileSystem`

| Key              | Type                          | Description |
| ---------------- | ----------------------------- | ----------- |
| `transparent_fs` | dict / `AbstractFileSystem`   | Writable overlay; receives every write and is the primary read source. |
| `base_fs`        | dict / `AbstractFileSystem`   | Read-only base layer queried when the overlay misses. |

Either field may be either a pre-built fsspec object or a
`storage_config` dict.

### What `relative_to_path` does

When you set `relative_to_path` in any `storage_config`,
`get_filesystem` wraps the resulting filesystem in
`fsspec.implementations.dirfs.DirFileSystem` rooted at that path
(`django_fsspec/utils.py:60`). Every path passed to the filesystem
afterwards is silently prefixed with this root.

That transparency is exactly the point — it lets Django code stay
oblivious to the bucket / directory the storage lives in — but it also
explains why "you don't see much happen" when toggling it: the only
visible effect is *where on the backend* objects end up.

For S3 specifically:

```python
# Whole bucket as virtual root → storage.save("hello.txt", ...)
# writes to s3://my-bucket/hello.txt
"relative_to_path": "my-bucket"

# Subdirectory inside a bucket → storage.save("hello.txt", ...)
# writes to s3://my-bucket/uploads/2026/hello.txt
"relative_to_path": "my-bucket/uploads/2026"
```

Without `relative_to_path` you would have to include the bucket (and any
prefix) in every Django `name`, e.g.
`storage.save("my-bucket/hello.txt", ...)` — rarely what you want.

### Permissions and `on_collision`

`FsspecStorage` exposes two layered access controls. Both can be set at
the top-level `OPTIONS` (cover the whole storage) and inside any
`storage_config` entry (cover one sub-fs in a `nested` setup). When both
layers are set, the **most restrictive** combination wins — booleans
combine with `AND`; `on_collision` is ranked
`"raise" > "rename" > "overwrite"`.

#### `permissions`

```python
"permissions": {
    "allow_read":   True,   # _open(read), url_signed(GET), url_direct
    "allow_write":  True,   # _save, _open(write), url_signed(PUT)
    "allow_delete": True,   # delete
}
```

A denied action raises Python's builtin `PermissionError` with a message
that names the action, the path, and which key blocked it.

#### `on_collision`

What `_save` does when the target name already exists:

| Value | Behavior |
| --- | --- |
| `"overwrite"` *(default)* | Replace the existing object. |
| `"rename"` | Django's `Storage.save()` finds an alternative name via `get_available_name`. The original file is kept. |
| `"raise"` | `PermissionError`. |

`url_signed(method="PUT")` cannot enforce `on_collision` after the
URL is handed out, so the check happens at issuance time: when the
target already exists and `on_collision != "overwrite"`, the call
refuses with `PermissionError`.

#### Read-only sub-fs example

```python
"storage_config": {
    "protocol": "nested",
    "path_storage_configs": {
        "upload": {
            "protocol": "s3", ..., "relative_to_path": "uploads",
        },
        "archive": {
            "protocol": "s3", ..., "relative_to_path": "archive",
            "permissions": {"allow_write": False, "allow_delete": False},
            "on_collision": "raise",
        },
    },
}
```

Here `archive/...` paths are read-only and refuse overwrites; `upload/...`
keeps the default permissive setup.

#### Limitations

- **The underlying fsspec filesystem is reachable as `storage.filesystem`.**
  `permissions` gates `FsspecStorage`'s public methods (`_open`, `_save`,
  `delete`, `url_signed`, `url_direct`); code that obtains
  `storage.filesystem` and calls `rm` / `cp_file` / `mv` directly
  bypasses the gate. If you need filesystem-level enforcement, build
  that into the fsspec layer (or wrap `storage.filesystem` yourself).
- **Presigned URLs are opaque after issuance.** `url_signed(method="PUT")`
  refuses upfront when the target already exists and `on_collision`
  forbids the overwrite, but there is a small race window between the
  check and the actual upload. For strict enforcement on multi-writer
  scenarios, use server-side checks too.
- **`storage.delete(name)` raises `FileNotFoundError`** when the path
  does not exist; this differs from Django's `FileSystemStorage`, which
  is silent on missing files.
- **`NestedFileSystem.rm(path, recursive=True)` only removes from the
  matched sub-filesystem.** Removing the conceptual root recursively
  does not walk every sub-filesystem yet.

#### Migrating from `allow_overwrite`

`allow_overwrite` is deprecated. It still works (emits
`DeprecationWarning`) and is mapped onto `on_collision`:

| Old | New |
| --- | --- |
| `allow_overwrite=True` *(default)* | `on_collision="overwrite"` |
| `allow_overwrite=False` | `on_collision="rename"` |

Setting both `allow_overwrite` and `on_collision` together →
`ImproperlyConfigured`.

## Presigned URLs and checksums

`FsspecStorage` exposes extras on top of Django's standard Storage API:

- `storage.url_signed(name, expires=3600, method="GET", response_headers=None)`
  generates a presigned S3 URL. Works through the
  `NestedFileSystem → DirFileSystem → S3FileSystem` stack. Pass
  `method="PUT"` for browser-direct uploads. `response_headers` lets
  callers inject headers such as `ResponseContentDisposition` for
  friendly filenames on download.
- `storage.url_direct(name)` returns a virtual-hosted-style URL without
  a signature — usable only for buckets with a public-read ACL.
- On a `TransparentFileSystem` the layer depends on the use. A presigned
  `PUT` always signs for `transparent_fs` (the writable overlay), never
  for `base_fs`. A presigned `GET` and `url_direct` sign for the layer
  that holds the file: the overlay when the file is there (or was deleted
  through it), otherwise the base. A layer that is not S3 raises
  `NotImplementedError`.
- Need a boto3 client or the bucket name for an operation the storage
  does not offer (bucket CORS, aborting multipart uploads)? Do not parse
  `storage_config` yourself: it may be nested. Use
  `storage._resolve_s3_target(name, mode="write")` together with
  `django_fsspec.utils.make_boto3_client_from_s3fs(s3_fs)`; `mode="write"`
  guarantees the writable layer.
- Pass `verify_checksum=True` in `OPTIONS` to have `_save()` compare
  `content.checksum` (e.g. CRC-64NVME or MD5) against the checksum S3
  reports back; mismatches delete the uploaded object and raise
  `IOError`.

## Important notes

- **`storage.path()` raises `NotImplementedError`** for remote backends —
  that is correct per Django's contract. Code that explicitly needs a
  local filesystem path must go through `storage.open()` or
  `storage.url()`.
- **`_save()` streams** via `content.chunks()` where possible, so large
  uploads (video, archive dumps) do not pressure memory.
- **Parent directories are created automatically** for backends that
  support `makedirs` (`protocol="file"` with `auto_mkdir=True`,
  `NestedFileSystem`, etc.).
- **Presigned URLs use SigV4.** AWS has deprecated SigV2, and
  S3-compatible providers such as DigitalOcean Spaces reject SigV2 for
  PUT presigned URLs. `django-fsspec` forces `signature_version="s3v4"`
  on the internal boto3 client.

## Development

### Install for local development

The recommended workflow uses [pixi](https://pixi.sh) — it provisions the
Python environment, installs the package editable with the `s3` extra,
and exposes every common action as a named task:

```bash
git clone https://github.com/bastiaan-roos/django-fsspec.git
cd django-fsspec
pixi install                              # provisions .pixi/envs/default
                                          # and installs the pre-commit git hook
```

Prefer a plain virtualenv? That works too:

```bash
python -m venv venv
source venv/bin/activate
pip install -e ".[s3]"
pip install pytest pytest-cov pytest-django ruff build twine python-dotenv tox
```

### Run the tests

Single Python/Django combination (fast):

```bash
pixi run tests                            # pytest --cov=django_fsspec
pixi run tests-verbose                    # adds -v
pixi run -- pytest tests/test_nested_fs.py -v
pixi run -- pytest -k presigned
```

Full matrix (every supported Python × Django combination, via tox):

```bash
pixi run tox                              # every env in tox.ini
pixi run -- tox -e py3.12-django5.2       # one env
pixi run -- tox -e ruff                   # the lint-only env
```

The S3 integration tests in `tests/test_with_s3.py` are skipped unless
the following environment variables are set (typically via a
`tests/.env` file that is **not** committed):

```
S3_TEST_ENDPOINT_URL=https://<region>.digitaloceanspaces.com
S3_TEST_ACCESS_KEY=...
S3_TEST_SECRET_KEY=...
S3_TEST_BUCKET_NAME=...
S3_TEST_BUCKET_NAME2=...
# (and the …3 variants for the second-endpoint tests)
```

### Style and lint

```bash
pixi run style                            # sort-imports + fmt
pixi run sort-imports                     # ruff check --select I --fix
pixi run fmt                              # ruff format
pixi run lint                             # ruff check ./django_fsspec
```

CI runs the `ruff` tox env on every push.

### Pre-commit hooks

A `.pre-commit-config.yaml` runs ruff (check + format), trailing-
whitespace, end-of-file, YAML/TOML validity and a large-file guard on
every commit. `pixi install` auto-wires the git hook via a
`postinstall` task; to run the full sweep manually:

```bash
pixi run pre-commit-run                   # run every hook on every file
pixi run pre-commit-install               # re-install the git hook
```

The hook runs inside the pre-commit-managed environment (not the pixi
env), so the ruff version is pinned via the `rev` in
`.pre-commit-config.yaml` — bump it with `pixi run -- pre-commit autoupdate`.

### Build an installable artifact

```bash
pixi run build                            # cleans dist/, builds wheel + sdist
pixi run build-check                      # twine check dist/*
```

## Publishing to PyPI

One-time setup:

1. Register an account on https://pypi.org and on
   https://test.pypi.org (separate accounts).
2. Enable 2FA on both.
3. Create an API token on each site (Account settings → API tokens,
   scope: "Entire account" for the first upload, later narrow to the
   project).

Test the release on Test PyPI first:

```bash
pixi run publish-test
# Username: __token__
# Password: <your Test PyPI token>

# In a clean venv, verify the install works:
pip install --index-url https://test.pypi.org/simple/ \
            --extra-index-url https://pypi.org/simple/ \
            django-fsspec
python -c "from django_fsspec import FsspecStorage; print('ok')"
```

Real release:

```bash
pixi run publish
# Username: __token__
# Password: <your PyPI token>
```

Confirm at https://pypi.org/project/django-fsspec/.

For subsequent releases, **Trusted Publishing** via GitHub Actions OIDC
is strongly recommended — no more tokens to rotate. See
<https://docs.pypi.org/trusted-publishers/> and add a
`.github/workflows/publish.yml` that runs on a release tag.

See `TODO.md` for the full pre-publish checklist (LICENSE, metadata,
name availability, classifiers).

## Status

Beta (`0.1.0b1`). `FsspecStorage`, `NestedFileSystem`, and
`TransparentFileSystem` are working for the commonly used read/write
paths and are test-covered against a real S3-compatible backend.
Presigned URLs (GET and PUT) and optional checksum verification ship
as of `0.1.0b1`. Some edge cases in `walk`, `get`, and `put`
recursion are still marked with TODOs in the source; contributions
welcome.
