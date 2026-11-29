"""Optional project-scoped labels for MD avatars used as static accessories."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from . import recovery
from .paths import DATA_DIR


def project_key(path):
    # Exporting a checkpoint can turn its filename into the active project.
    # Follow those manifests back to the user's saved project for label lookup.
    seen = set()
    while path:
        project = Path(path)
        if project.parent != recovery.CHECKPOINTS or project in seen:
            break
        seen.add(project)
        manifest = project.with_suffix(".json")
        if not manifest.is_file():
            break
        path = json.loads(manifest.read_text(encoding="utf-8"))["scene_metadata"]["project"]
    return str(Path(path).resolve()) if path else None


def labels(path, updates=None):
    key = project_key(path)
    if not key:
        if updates:
            raise ValueError("Save the project before attaching persistent accessory roles")
        return {}
    database = DATA_DIR / "avatar-roles.sqlite3"
    if not updates and not database.exists():
        return {}
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS roles (project TEXT, name TEXT, data TEXT, PRIMARY KEY(project,name))"
        )
        if updates:
            db.executemany(
                "INSERT OR REPLACE INTO roles VALUES(?,?,?)",
                [(key, name, json.dumps(data)) for name, data in updates.items()],
            )
        return {
            name: json.loads(data)
            for name, data in db.execute("SELECT name,data FROM roles WHERE project=?", (key,))
        }


def annotate(avatars, metadata):
    names = [v["name"] for v in avatars]
    for item in avatars:
        if names.count(item["name"]) == 1 and item["name"] in metadata:
            item["metadata"] = metadata[item["name"]]
