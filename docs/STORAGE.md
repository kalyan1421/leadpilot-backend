# Audio storage

Every call has at most one audio object. `app/storage/` owns where it lives;
nothing else in the app should know the difference between a file on disk and
an object in Supabase Storage.

## The protocol

`app/storage/protocol.py` defines `Storage`:

| Method | Purpose |
|---|---|
| `put(call_id, data, *, ext, content_type) -> url` | Store bytes / a stream as the call's audio; returns a storage URL. |
| `open(url) -> BinaryIO` | Readable stream. Raises `AudioNotFound`. |
| `resolve_to_path(url) -> str` | A local filesystem path (the STT SDK needs one). Local: the durable file. Remote: a temp copy **the caller must unlink** — or use `resolved_path(url)` as a context manager and it is handled. |
| `signed_url(url, expires_seconds=600) -> str \| None` | Short-lived direct URL, or `None` when the backend cannot sign (local) or signing failed (logged as a warning, never raised). |
| `delete(url)` | Idempotent. |
| `exists(url) -> bool` | |
| `find(call_id) -> url \| None` | The call's audio, whatever extension it was stored under. |

Attributes: `scheme` (the URL prefix the backend owns) and `is_remote`
(whether `resolve_to_path` returns a temp copy).

Errors are all `StorageError` subclasses: `AudioNotFound`, `UnsupportedScheme`,
`StorageBackendRemoved` (S3), `StorageNotConfigured` (Supabase without keys).

Format detection lives in one place, `app/storage/formats.py`
(`detect_audio_format(header)`, `content_type_for(ext)`), covering mp3, wav,
m4a/mp4 (`ftyp` at offset 4), 3gp, ogg/opus, flac, amr, webm and aac.

## URL schemes

The scheme is stored in `audio_calls.audio_file_url`, so a row says where its
bytes are independently of the server's `STORAGE_MODE`.

| Form | Backend | Notes |
|---|---|---|
| `local://{call_id}/audio.{ext}` | `LocalStorage` | File at `{LOCAL_STORAGE_PATH}/calls/{call_id}/audio.{ext}`. Path-traversal in `call_id` is rejected. |
| `supabase://calls/{call_id}/audio.{ext}` | `SupabaseStorage` | Everything after the scheme is the object key in `SUPABASE_STORAGE_BUCKET`. |
| `/absolute/path.ext` | `LocalStorage` | Rows that predate the `local://` scheme. Read-only. |
| `http(s)://…` | — | Pre-storage rows. `GET /api/calls/{id}/audio` ingests them once into the configured backend and repoints the row. |
| `s3://…`, `https://*.amazonaws.com/…` | — | Raise `StorageBackendRemoved`. The S3 backend was deleted in Phase 4; `git log -- app/utils/s3.py` has it. |

## Entry points

```python
from app.storage import get_storage, resolve, resolved_path

url = get_storage().put(call_id, data, ext="m4a", content_type="audio/mp4")  # writes: STORAGE_MODE
audio = resolve(row.audio_file_url)      # reads: dispatch on the URL's scheme
audio.open(); audio.signed_url(); audio.content_type
with resolved_path(row.audio_file_url) as path:   # temp copy cleaned up if remote
    transcribe_file(path)
```

`get_storage()` is chosen by `settings.storage_mode` (`local` | `supabase`).
Backends are process-wide singletons per scheme (`backend_for_scheme`), so
tests can redirect the local one by setting its `storage_path`, or install a
fake Supabase one with `monkeypatch.setitem(app.storage._backends, "supabase", SupabaseStorage(client=fake))`.

Importing `app.storage` runs `validate_configuration()`, which refuses to
boot in `supabase` mode without `SUPABASE_URL`/`SUPABASE_SERVICE_ROLE_KEY`
(a silently local-writing production server would lose every recording).

## Serving audio

`GET /api/calls/{call_id}/audio` streams the bytes through the API by default,
which is what the Flutter and web players consume today. With `?redirect=1`
and a backend that can sign, it answers `302` to a signed URL (10 minutes).
`GET /api/calls/{call_id}/header` carries `audio_url` — the signed URL, or
`null` when the backend cannot sign; clients should fall back to the
streaming endpoint when it is null.

## Legacy surface

`app/storage/legacy.py` keeps the pre-Phase-4 manager API
(`save_audio_file`, `get_audio_file_path`, `download_audio_file`, …) as a thin
adapter, and `app/utils/{local_storage,supabase_storage,s3}.py` are
deprecated re-export shims over it. They exist only so
`upload_recording`/`_process_uploaded_recording` in `app/api/calls.py` and
`scripts/{import_audio,retranscribe_all}.py` run unchanged; delete them when
those call sites move to the protocol.

## Adding a backend

1. Implement the seven methods plus `scheme` / `is_remote` in
   `app/storage/<name>.py`. Translate the client library's errors into
   `StorageError` subclasses; `signed_url` returns `None` on failure.
2. Register it in `app/storage/__init__.py::_SCHEMES` under its URL scheme
   (which is also its `STORAGE_MODE` value).
3. Run the conformance test in `tests/test_phase4_storage.py::_conformance`
   against it with a fake client.
4. Document the URL form above.

## Where this is going

- Signed URLs by default: once the Flutter and web players read `audio_url`
  from the header/detail payloads (and fall back to the streaming endpoint
  only when it is null), flip `download_audio` to redirect by default. Audio
  bytes then never pass through an API worker.
- `upload_recording` and `_process_uploaded_recording` switch from the legacy
  managers to `get_storage().put(...)` and `resolved_path(...)`; the latter
  also closes the temp-file leak the audit flagged. Then `legacy.py` and the
  three `app/utils` shims go.
- `boto3` can be dropped from `requirements.txt` (nothing imports it now).
