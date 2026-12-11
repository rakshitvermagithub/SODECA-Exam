"""
Create the Semester -> Branch -> Section folder tree in Google Drive.

Strategy
--------
1. Build a unique tree from the DB rows.
2. For each level (semester, branch, section):
     a. List existing child folders of every parent at that level (batched).
     b. Create only the missing folders (batched).
3. Use the IDs from one level as the parents of the next.

Drive listings are the source of truth, so re-running never creates duplicates.
Any unrecoverable failure raises, so a folder is never created under a wrong
(or missing) parent.
"""

import time
from collections import defaultdict

from googleapiclient.errors import HttpError

FOLDER_MIME = "application/vnd.google-apps.folder"
BATCH_SIZE = 100                       # Drive batch limit
RETRYABLE_STATUS = {403, 429, 500, 502, 503, 504}

# Create drive folder if not exist, return folder id
def get_or_create_folder(service, name, parent_id):
    """
    Single-folder get-or-create, used for the master folder.
    Raises on failure (never returns None), so callers can't accidentally
    create things at the Drive root.

    Use parent_id = "root" to create folder in My Drive
    """
    safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
    resp = service.files().list(
        q=(f"'{parent_id}' in parents and mimeType = '{FOLDER_MIME}' "
           f"and name = '{safe_name}' and trashed = false"),
        fields="files(id)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
        corpora="allDrives",
    ).execute()
    files = resp.get("files", [])
    if files:
        return files[0]["id"]

    folder = service.files().create(
        body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
        fields="id",
        supportsAllDrives=True,
    ).execute()
    return folder["id"]

def build_tree(rows):
    """rows -> {sem: {branch: {section, ...}}}  (duplicates collapse)."""
    tree = defaultdict(lambda: defaultdict(set))
    for r in rows:
        tree[r["sem"]][r["branch"]].add(r["section"])
    return tree

# Create multiple folders in a single http request, retrying transient errors. Returns a dict of responses.
def run_batch(service, requests, retries=5):
    """
    requests: {key: googleapiclient request object}
    returns:  {key: response dict}

    Retries only transient errors (rate limit / 5xx) with exponential backoff.
    Any other error, or exhausting retries, raises.
    """
    responses = {}
    pending = dict(requests)

    for attempt in range(retries):
        failed = {}
        fatal = []

        items = list(pending.items())
        for i in range(0, len(items), BATCH_SIZE):
            chunk = items[i:i + BATCH_SIZE]
            batch = service.new_batch_http_request()

            def make_cb(key, req):
                def cb(request_id, response, exception):
                    if exception is None:
                        responses[key] = response
                    elif (isinstance(exception, HttpError)
                          and exception.resp.status in RETRYABLE_STATUS):
                        failed[key] = req
                    else:
                        fatal.append((key, exception))
                return cb

            for n, (key, req) in enumerate(chunk):
                batch.add(req, callback=make_cb(key, req), request_id=str(n))
            batch.execute()

        if fatal:
            key, exc = fatal[0]
            raise RuntimeError(f"Drive request failed for {key!r}: {exc}")
        if not failed:
            return responses

        pending = failed
        time.sleep(2 ** attempt)

    raise RuntimeError(f"{len(pending)} Drive requests still failing after {retries} retries")

# --------------------------------------------------------------------------
# Listing existing children (with pagination)
# --------------------------------------------------------------------------
def list_child_folders(service, parent_ids):
    """
    returns {(parent_id, name): (folder_id, web_link)} for every non-trashed
    folder directly inside any of the given parents.
    If duplicates exist in Drive, the first one returned wins.
    """
    found = {}
    page_tokens = {pid: None for pid in set(parent_ids)}

    while page_tokens:
        requests = {
            pid: service.files().list(
                q=(f"'{pid}' in parents and mimeType = '{FOLDER_MIME}' "
                   f"and trashed = false"),
                fields="nextPageToken, files(id, name, webViewLink)",
                pageSize=1000,
                pageToken=token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                corpora="allDrives",
            )
            for pid, token in page_tokens.items()
        }
        responses = run_batch(service, requests)

        next_tokens = {}
        for pid, resp in responses.items():
            for f in resp.get("files", []):
                found.setdefault((pid, f["name"]), (f["id"], f["webViewLink"]))
            if resp.get("nextPageToken"):
                next_tokens[pid] = resp["nextPageToken"]
        page_tokens = next_tokens

    return found


# One level: reuse what exists, create what's missing
def ensure_level(service, items):
    """
    items: list of (key, name, parent_id)
    returns {key: {"id": ..., "link": ..., "created": bool}}
    """
    if not items:
        return {}

    existing = list_child_folders(service, [parent for _, _, parent in items])

    result, to_create = {}, {}
    for key, name, parent in items:
        hit = existing.get((parent, name))
        if hit:
            result[key] = {"id": hit[0], "link": hit[1], "created": False}
        else:
            to_create[key] = service.files().create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent]},
                fields="id, webViewLink",
                supportsAllDrives=True,
            )

    created = run_batch(service, to_create)
    for key, resp in created.items():
        result[key] = {"id": resp["id"], "link": resp["webViewLink"], "created": True}

    return result


def sync_structure(service, rows, master_id, form_dict):
    """
    returns {
        "semesters": {sem: {...}},
        "branches":  {(sem, branch): {...}},
        "sections":  {(sem, branch, section): {...}},
        "forms":     {(sem, branch, section, form_name): {...}},
    }
    where each {...} is {"id", "link", "created"}.
    """
    tree = build_tree(rows)

    # Level 1: semesters
    sems = ensure_level(service, [
        (sem, str(sem), master_id) for sem in sorted(tree)
    ])

    # Level 2: branches
    branches = ensure_level(service, [
        ((sem, br), br, sems[sem]["id"])
        for sem in sorted(tree) for br in sorted(tree[sem])
    ])

    # Level 3: sections
    sections = ensure_level(service, [
        ((sem, br, sec), sec, branches[(sem, br)]["id"])
        for sem in sorted(tree)
        for br in sorted(tree[sem])
        for sec in sorted(tree[sem][br])
    ])

    form_folders = ensure_level(service, [
        ((sem, br, sec, form_name), form_title, sections[(sem, br, sec)]["id"])
        for sem in sorted(tree)
        for br in sorted(tree[sem])
        for sec in sorted(tree[sem][br])
        for form_name, form_title in form_dict.items()
    ])

    forms = {}
    for (sem, br, sec, form_name), folder in form_folders.items():
        form = {
            **folder,
            "sem": sem,
            "branch": br,
            "section": sec,
            "form_name": form_name,
        }
        print("New form added" + form_name)
        forms[(sem, br, sec, form_name)] = form
        sections[(sem, br, sec)].setdefault("forms", []).append(form)

    return {
        "semesters": sems,
        "branches": branches,
        "sections": sections,
        "forms": forms,
    }

# --------------------------------------------------------------------------
# Flask usage example
# --------------------------------------------------------------------------
# rows = db.execute(
#     "SELECT sem, branch, section FROM batch_structure "
#     "WHERE academic_session = ? AND academic_term = ?",
#     (session_name, term_name),
# ).fetchall()
# rows = [dict(r) for r in rows]
#
# master_id = get_or_create_folder(service, f"{session_name} {term_name}", parent_id=ROOT_ID)
# if not master_id:
#     raise RuntimeError("Could not resolve master folder")
#
# tree_result = sync_structure(service, rows, master_id, form_dict)
#
# new_count = sum(v["created"] for lvl in tree_result.values() for v in lvl.values())
# flash(f"Done. {new_count} new folders created.")