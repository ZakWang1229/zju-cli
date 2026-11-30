"""Course material listing, download, and synchronization."""
import json
import os
from pathlib import Path
import tempfile

from zju_cli.shared.errors import (
    InputError,
    LocalFileError,
    RemoteError,
    SessionExpired,
)
from zju_cli.shared.storage import staged_output

from .adapter import (
    COURSES,
    CoursesHttpClient,
    _download_file,
    course_lock,
    digest,
    identifier,
    required_list,
    safe_name,
)


class MaterialsAdapter:
    def __init__(self, session):
        self.http = CoursesHttpClient(session)

    def list(self, course_id):
        course_id = identifier(course_id)
        activities = []
        for page in range(1, 1001):
            _, data = self.http.json(
                f"/api/courses/{course_id}/activities"
                f"?page={page}&page_size=50",
            )
            activities.extend(required_list(data, "activities"))
            try:
                pages = int(data.get("pages", 1))
                if pages < 1:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise RemoteError(
                    "Invalid pagination metadata in list response"
                ) from exc
            if page >= pages:
                break
        else:
            raise RemoteError(
                "Pagination exceeded 1000 pages; stopped reading")
        files = []
        seen = set()
        for activity in activities:
            if activity.get("type") != "material":
                continue
            for upload in required_list(activity, "uploads"):
                try:
                    file_id = identifier(upload.get("id"))
                except InputError as exc:
                    raise RemoteError(
                        "Invalid attachment ID") from exc
                if file_id in seen:
                    continue
                if not isinstance(upload.get("name"), str) or (
                    upload.get("size") is not None
                    and (
                        isinstance(upload["size"], bool)
                        or not isinstance(upload["size"], int)
                        or upload["size"] < 0
                    )
                ):
                    raise RemoteError(
                        "Invalid attachment name or size")
                seen.add(file_id)
                files.append({
                    "id": file_id,
                    "name": upload.get("name") or "",
                    "size": upload.get("size"),
                    "activity_id": activity.get("id"),
                    "activity_title": activity.get("title") or "",
                    "created_at": upload.get("created_at"),
                    "updated_at": upload.get("updated_at"),
                    "activity_created_at": activity.get("created_at"),
                    "activity_updated_at": activity.get("updated_at"),
                    "activity_start_time": activity.get("start_time"),
                    "activity_end_time": activity.get("end_time"),
                    "remote_id": (
                        upload.get("key")
                        or upload.get("file_id")
                        or upload.get("etag")
                    ),
                })
        return {
            "course_id": course_id,
            "count": len(files),
            "files": files,
        }


class MaterialsService:
    def __init__(self, settings, read, check=None):
        self.settings = settings
        self.read = read
        self.check = check or (lambda: None)

    def list(self, course_id):
        return self.read(
            lambda session: MaterialsAdapter(session).list(course_id))

    def transfer(
        self,
        course_id,
        out,
        file_ids=None,
        overwrite=False,
        sync=False,
    ):
        course_id = identifier(course_id)
        selected = (
            None
            if file_ids is None
            else {identifier(value) for value in file_ids}
        )
        directory = (
            Path(out).expanduser().absolute() / ("course_" + course_id)
        )
        try:
            with course_lock(directory):
                return self._transfer(
                    course_id,
                    directory,
                    selected,
                    overwrite,
                    sync,
                )
        except OSError as exc:
            raise LocalFileError(
                f"Cannot access course directory: {directory}") from exc

    def _transfer(self, course_id, directory, selected, overwrite, sync):
        manifest_path = directory / ".materials.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(
                    manifest_path.read_text(encoding="utf-8"))
                if (
                    not isinstance(manifest, dict)
                    or manifest.get("version") != 1
                    or manifest.get("username") != self.settings.username
                    or manifest.get("course_id") != course_id
                    or not isinstance(manifest.get("files"), dict)
                ):
                    raise ValueError
            except (OSError, ValueError) as exc:
                raise LocalFileError(
                    "Sync manifest is invalid or belongs to another "
                    "account or course"
                ) from exc
        else:
            manifest = {
                "version": 1,
                "username": self.settings.username,
                "course_id": course_id,
                "files": {},
            }
        remote = self.list(course_id)["files"]
        result = {
            "ok": True,
            "course_id": course_id,
            "downloaded": [],
            "skipped": [],
            "failed": [],
            "conflicts": [],
        }
        if selected is not None:
            for missing in sorted(
                selected - {item["id"] for item in remote}
            ):
                result["failed"].append({
                    "id": missing,
                    "path": None,
                    "error": (
                        "Attachment does not belong to this course "
                        "or does not exist"
                    ),
                })
        for item in remote:
            self.check()
            file_id = item["id"]
            if selected is not None and file_id not in selected:
                continue
            old = manifest["files"].get(file_id)
            if old is not None and not isinstance(old, dict):
                raise LocalFileError(
                    "Sync manifest contains an invalid attachment record")
            filename = (
                old.get("path")
                if old
                else f"{file_id}_{safe_name(item['name'])}"
            )
            if (
                not isinstance(filename, str)
                or not filename.startswith(file_id + "_")
                or Path(filename).name != filename
                or Path(filename).drive
                or filename in (".", "..")
                or "/" in filename
                or "\\" in filename
                or ":" in filename
            ):
                raise LocalFileError(
                    "Sync manifest contains an invalid path")
            target = directory / filename
            entry = {"id": file_id, "path": str(target)}
            try:
                exists = os.path.lexists(target)
                if sync and exists:
                    if (
                        not old
                        or target.is_symlink()
                        or not target.is_file()
                        or digest(target) != old.get("sha256")
                    ):
                        result["conflicts"].append({
                            **entry,
                            "reason": (
                                "Local file was modified or is not "
                                "tracked by the manifest"
                            ),
                        })
                        continue
                    if all(
                        old.get("remote", {}).get(key) == item.get(key)
                        for key in ("id", "size", "remote_id")
                    ):
                        result["skipped"].append(entry)
                        continue
                elif exists and not overwrite:
                    result["skipped"].append(entry)
                    continue
                backup = None
                if exists:
                    descriptor, backup_name = tempfile.mkstemp(
                        prefix=".materials-backup-", dir=directory)
                    os.close(descriptor)
                    backup = Path(backup_name)
                    backup.unlink()
                    os.link(target, backup, follow_symlinks=False)

                def fetch(session):
                    with staged_output(
                        target,
                        overwrite=bool(overwrite or (sync and exists)),
                    ) as temporary:
                        with temporary.open("wb") as stream:
                            size = _download_file(
                                session,
                                f"{COURSES}/api/uploads/{file_id}/blob",
                                stream,
                                check=self.check,
                            )
                        if (
                            isinstance(item.get("size"), int)
                            and size != item["size"]
                        ):
                            raise RemoteError(
                                "Downloaded size does not match "
                                "remote metadata")
                        checksum = digest(temporary)
                        if (
                            sync
                            and exists
                            and (
                                target.is_symlink()
                                or not target.is_file()
                                or digest(target) != old.get("sha256")
                            )
                        ):
                            raise LocalFileError(
                                "Local file changed during download "
                                "and was preserved")
                    return size, checksum

                published = False
                try:
                    size, checksum = self.read(fetch)
                    published = True
                    record = {
                        "remote": item,
                        "path": filename,
                        "size": size,
                        "sha256": checksum,
                    }
                    updated = {
                        **manifest,
                        "files": {
                            **manifest["files"],
                            file_id: record,
                        },
                    }
                    self._save(manifest_path, updated)
                    manifest = updated
                except Exception:
                    if published:
                        if backup is not None:
                            os.replace(backup, target)
                        else:
                            target.unlink(missing_ok=True)
                    raise
                finally:
                    if backup is not None:
                        backup.unlink(missing_ok=True)
                result["downloaded"].append(entry)
            except (
                OSError,
                LocalFileError,
                RemoteError,
                SessionExpired,
            ) as exc:
                result["failed"].append({**entry, "error": str(exc)})
        result["ok"] = (
            not result["failed"] and not result["conflicts"])
        return result

    @staticmethod
    def _save(path, manifest):
        temporary = None
        try:
            descriptor, name = tempfile.mkstemp(
                prefix=".materials-",
                suffix=".tmp",
                dir=path.parent,
            )
            temporary = Path(name)
            with os.fdopen(
                descriptor, "w", encoding="utf-8"
            ) as stream:
                json.dump(
                    manifest,
                    stream,
                    ensure_ascii=False,
                    indent=2,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
