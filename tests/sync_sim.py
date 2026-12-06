"""A small §16 client: durable-state stand-in, real HTTP transport.

Rows/outbox/cursor model one local transaction. Fault injection discards a
request result or a staged page, never half-commits its cursor. No server
implementation helpers are used to reconcile client state.
"""

from copy import deepcopy
from uuid import uuid4

BOOK_FIELDS = {
    "title",
    "authors",
    "series",
    "series_index",
    "tags",
    "removed",
    "language",
    "description",
}
ANNOTATION_FIELDS = {
    "kind",
    "locator",
    "file_sha256",
    "color",
    "style",
    "note",
    "title",
    "client_data",
    "client_created_at",
}
POSITION_FIELDS = {"locator", "file_sha256", "client_time"}


class SyncClient:
    def __init__(self, http, reader):
        self.http, self.reader = http, reader
        self.rows, self.baselines, self.offers = {}, {}, {}
        self.outbox, self.sent, self.files, self.targets = [], {}, {}, {}
        self.cursor = self.epoch = None
        self.recoveries = []
        self.answered_offers = set()

    def key(self, op):
        return self.targets.get(
            op["op_id"], (op["type"], op.get("id", op.get("book_id")))
        )

    def pending(self, key):
        return [op for op in self.outbox if self.key(op) == key]

    def upload(self, data):
        response = self.http.post(
            "/v1/books",
            headers=self.reader.headers,
            files={"file": ("book.epub", data, "application/epub+zip")},
        )
        assert response.status_code in (200, 201), response.text
        book = response.json()["book"]
        self.files[book["file"]["sha256"]] = data
        return book

    def edit(
        self, kind, identity, fields=None, *, book_id=None, delete=False, base=None
    ):
        key = kind, identity
        row = deepcopy(
            self.rows.get(
                key,
                {"type": kind, "id": identity, "rev": 0, "deleted": False, "data": {}},
            )
        )
        row["data"].update(fields or {})
        if book_id:
            row["data"]["book_id"] = book_id
        row["deleted"] = delete
        op = {
            "op_id": str(uuid4()),
            "type": kind,
            "action": "delete"
            if delete
            else "set"
            if kind == "position"
            else "upsert"
            if kind == "annotation"
            else "update",
            "base_rev": self.baselines.get(key, {}).get("rev", 0)
            if base is None
            else base,
            "fields": deepcopy(fields or {}),
        }
        op["book_id" if kind in ("position", "book_state") else "id"] = identity
        if kind == "annotation" and book_id:
            op["book_id"] = book_id
        # This assignment stands in for the local row + outbox transaction.
        self.rows[key], self.outbox = row, [*self.outbox, op]
        self.targets[op["op_id"]] = key
        return op

    def apply(self, row):
        key = row["type"], row["id"]
        self.baselines[key] = deepcopy(row)
        pending = self.pending(key)
        if row["deleted"]:
            self.rows.pop(key, None)
            self.offers.pop(key, None)
            return
        local = deepcopy(row)
        if key[0] == "position" and (pending or key in self.offers):
            old = self.rows.get(key)
            if (
                old
                and old["data"].get("locator") != row["data"]["locator"]
                and row["data"]["device_id"] != str(self.reader.device_id)
            ):
                if (key, row["rev"]) not in self.answered_offers:
                    self.offers[key] = deepcopy(row)
                local = deepcopy(old)
        if pending:
            old = self.rows[key]
            for op in pending:
                for field in op["fields"]:
                    local["data"][field] = deepcopy(old["data"][field])
                if op["action"] == "delete":
                    local["deleted"] = True
        self.rows[key] = local

    def push(self, *, crash=False):
        if not self.outbox:
            return None
        batch = deepcopy(self.outbox)
        for op in batch:
            previous = self.sent.setdefault(op["op_id"], deepcopy(op))
            assert previous == op, "sent operations must never change"
        response = self.http.post(
            "/v1/sync/push",
            headers=self.reader.headers,
            json={"epoch": self.epoch, "ops": batch},
        )
        if response.status_code == 410:
            self.resync(response.json()["reason"])
            return response
        assert response.status_code == 200, response.text
        if crash:
            return response
        for op, result in zip(batch, response.json()["results"], strict=True):
            status = result["status"]
            assert status != "rejected", (op, result)
            if status == "retry":
                continue
            self.outbox = [item for item in self.outbox if item["op_id"] != op["op_id"]]
            key = self.key(op)
            if status == "gone":
                self.rows.pop(key, None)
            elif "entity" in result:
                if key[0] == "position" and status == "conflict":
                    self.offers[key] = deepcopy(result["entity"])
                    self.baselines[key] = deepcopy(result["entity"])
                else:
                    self.apply(result["entity"])
            elif key in self.rows:
                baseline = deepcopy(self.rows[key])
                baseline["rev"] = result.get("rev", 0)
                self.baselines[key] = baseline
        return response

    def pull(self, *, limit=500, crash=False):
        cursor = self.cursor
        while True:
            params = {"limit": limit}
            if cursor is not None:
                params["cursor"] = cursor
            response = self.http.get(
                "/v1/sync/changes", headers=self.reader.headers, params=params
            )
            if response.status_code == 410:
                self.resync(response.json()["reason"], limit=limit)
                return
            assert response.status_code == 200, response.text
            page = response.json()
            # Stage all row changes before the cursor commit. A simulated
            # process death rolls back the whole local transaction.
            previous = self.rows, self.baselines, self.offers
            self.rows, self.baselines, self.offers = deepcopy(previous)
            for row in page["changes"]:
                self.apply(row)
            if crash:
                self.rows, self.baselines, self.offers = previous
                return page
            self.cursor, self.epoch = page["cursor"], page["epoch"]
            cursor = self.cursor
            if not page["has_more"]:
                return page

    def resync(self, reason, *, limit=500):
        self.recoveries.append(reason)
        staged, cursor = {}, None
        while True:
            params = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            response = self.http.get(
                "/v1/sync/changes", headers=self.reader.headers, params=params
            )
            assert response.status_code == 200, response.text
            page = response.json()
            staged.update({(row["type"], row["id"]): row for row in page["changes"]})
            cursor = page["cursor"]
            if not page["has_more"]:
                break
        old_rows, old_baselines, old_ops = (
            deepcopy(self.rows),
            deepcopy(self.baselines),
            deepcopy(self.outbox),
        )
        for row in staged.values():
            self.apply(row)
        if reason == "pruned":
            for key in old_baselines.keys() - staged.keys():
                if not self.pending(key):
                    self.rows.pop(key, None)
                    self.baselines.pop(key, None)
        else:
            assert reason == "epoch_changed"
            self.outbox = []
            # Upload all missing files before rebuilding any referencing ops.
            rebound = {}
            for key, row in old_rows.items():
                if key[0] == "book" and key not in staged and not row["deleted"]:
                    book = self.upload(self.files[row["data"]["file"]["sha256"]])
                    rebound[key[1]] = book["id"]
                    if book["id"] != key[1]:
                        self.rows.pop(key, None)
                        self.baselines.pop(key, None)
                    row["id"] = book["id"]
                    self.rows[("book", book["id"])] = deepcopy(row)
            for key, row in old_rows.items():
                seen = staged.get(key)
                if seen and seen["deleted"]:
                    continue
                pending = [op for op in old_ops if self.key(op) == key]
                if seen and not pending:
                    continue
                identity = (
                    rebound.get(key[1], key[1]) if key[0] != "annotation" else key[1]
                )
                book_id = rebound.get(
                    row["data"].get("book_id"), row["data"].get("book_id")
                )
                if key[0] in ("position", "book_state"):
                    book_id = identity
                if identity != key[1]:
                    self.rows.pop(key, None)
                if row["deleted"]:
                    if pending and key[0] == "annotation":
                        self.edit(key[0], identity, delete=True, base=0)
                    continue
                allowed = (
                    BOOK_FIELDS
                    if key[0] == "book"
                    else ANNOTATION_FIELDS
                    if key[0] == "annotation"
                    else POSITION_FIELDS
                    if key[0] == "position"
                    else {"favorite"}
                )
                names = (
                    set().union(*(op["fields"] for op in pending)) if seen else allowed
                )
                fields = {
                    name: deepcopy(row["data"][name])
                    for name in names & allowed
                    if name in row["data"]
                }
                if key[0] == "annotation":
                    kind_fields = {
                        "highlight": {"color", "style", "note"},
                        "note": {"note"},
                        "bookmark": {"title"},
                    }[row["data"]["kind"]]
                    for field in {"color", "style", "note", "title"} - kind_fields:
                        fields.pop(field, None)
                if seen and key[0] == "annotation":
                    fields.pop("kind", None)
                    fields.pop("client_created_at", None)
                op = self.edit(key[0], identity, fields, book_id=book_id, base=0)
                if key[0] != "book" and book_id:
                    # Hash references survive server-assigned book id changes.
                    book_row = self.rows[("book", book_id)]
                    op.pop("book_id", None)
                    op["book"] = {"sha256": book_row["data"]["file"]["sha256"]}

        self.cursor, self.epoch = cursor, page["epoch"]

    def answer_offers(self, *, go=False):
        for key, offer in list(self.offers.items()):
            row = offer if go else self.rows.get(key)
            if row:
                fields = {
                    name: row["data"][name]
                    for name in POSITION_FIELDS
                    if name in row["data"]
                }
                self.edit("position", key[1], fields, base=offer["rev"])
                self.answered_offers.add((key, offer["rev"]))
            self.offers.pop(key, None)

    def sync(self):
        self.push()
        self.pull()

    def live(self):
        return {key: row for key, row in self.rows.items() if not row["deleted"]}
