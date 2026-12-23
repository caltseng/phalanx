"""Versioned owner CLI edits for queued work."""

from .api_client import APIError, quote_segment


LIST_FIELDS = (
    ("context_links", "context", "--add-context"),
    ("acceptance_criteria", "accept", "--add-accept"),
    ("dependencies", "after", "--after"),
)


def configure_edit_parser(parser, prerequisite):
    parser.add_argument("item_id")
    parser.add_argument("--goal", help="replace the goal")
    parser.add_argument("--priority", choices=("low", "normal", "urgent"))
    parser.add_argument("--target", choices=("ready_for_check_in", "checked_in"),
                        help="change the delivery target of a PR item")
    label = parser.add_mutually_exclusive_group()
    label.add_argument("--label")
    label.add_argument("--clear-label", dest="label", action="store_const", const=None,
                       help="remove the label")
    parser.set_defaults(label=...)
    for field, name, add_flag in LIST_FIELDS:
        group = parser.add_mutually_exclusive_group()
        kind = {"type": prerequisite, "metavar": "ITEM[:MILESTONE]"} if field == "dependencies" else {}
        group.add_argument(add_flag, dest=f"add_{field}", action="append", **kind,
                           help="append an entry; repeatable")
        group.add_argument(f"--replace-{name}", dest=f"replace_{field}", action="append", **kind,
                           help="replace the entire list; repeat for each entry to keep")
        group.add_argument(f"--remove-{name}", dest=f"remove_{field}", action="append",
                           metavar="ITEM" if field == "dependencies" else "TEXT",
                           help="remove an exact entry by value (prerequisites by item ID); repeatable")
        group.add_argument(f"--clear-{name}", dest=f"replace_{field}", action="store_const", const=[],
                           help="remove every entry")
    parser.add_argument("--execution", help="pin the edit to an inspected execution; requires --version")
    parser.add_argument("--version", type=int, help="pin the edit to an inspected execution version")
    parser.add_argument("--key", help="override the default edit key for a new intent; reuse on retry")


def _edit_key(scalars, lists):
    from hashlib import sha256
    import json

    # Keep the key stable even if a successful PATCH changed the next GET's version or lists.
    intent = json.dumps([scalars, lists], sort_keys=True, separators=(",", ":"))
    return "cli-edit-" + sha256(intent.encode("utf-8")).hexdigest()


def edit_item(api, item, args):
    if (args.execution is None) != (args.version is None):
        raise ValueError("Specify both --execution and --version to edit an inspected execution")
    scalars = {field: value for field in ("goal", "priority", "target")
               if (value := getattr(args, field)) is not None}
    if args.label is not ...:
        scalars["label"] = args.label
    lists = {}
    for field, _, _ in LIST_FIELDS:
        additions = getattr(args, f"add_{field}")
        replacement = getattr(args, f"replace_{field}")
        removals = getattr(args, f"remove_{field}")
        if additions is not None or replacement is not None or removals is not None:
            lists[field] = (additions, replacement, removals)
    if not scalars and not lists:
        raise ValueError("Specify at least one edit; see phx edit --help")

    item_route = f"/v1/items/{item}"
    current = api(item_route)
    execution = current["execution"]
    execution_id, version = execution["id"], execution["version"]
    inspect_hint = f"Run phx inspect {item} before deciding whether to edit again."
    if args.execution is not None and (args.execution, args.version) != (execution_id, version):
        raise ValueError(f"The execution or version changed; no edit was sent. {inspect_hint}")
    state = execution["state"]
    if state["status"] != "queued":
        raise ValueError(f"Item {item} is {state['status']}, not queued; no edit was sent. "
                         f"{inspect_hint} If the work needs a different scope, consider a replacement item.")

    previous = {field: current.get(field) for field in scalars}
    if "target" in previous:
        previous["target"] = state["target"]
    edits = dict(scalars)
    for field, (additions, replacement, removals) in lists.items():
        old = current[field] or []
        previous[field] = old
        if replacement is not None:
            edits[field] = replacement
        elif removals is not None:
            edits[field] = [entry for entry in old
                            if (entry["upstream_id"] if field == "dependencies" else entry) not in removals]
        else:
            updated = list(old)
            for entry in additions:
                if entry not in updated:
                    updated.append(entry)
            edits[field] = updated
    if "dependencies" in edits:
        edits["dependencies"] = sorted(edits["dependencies"], key=lambda entry: entry["upstream_id"])
    edits = {field: value for field, value in edits.items() if value != previous[field]}
    if not edits:
        return {"id": current["id"], "execution": execution, "changes": {}}

    route = f"{item_route}/executions/{quote_segment(execution_id)}"
    key = args.key or _edit_key(scalars, lists)
    body = {"expected_version": version, **edits}
    for attempt in range(2):
        try:
            result = api(route, method="PATCH", key=key, body=body)
            break
        except APIError as error:
            uncertain = error.status is None or error.status >= 500
            if uncertain and attempt == 0:
                continue
            if uncertain or (attempt and error.status != 409):
                raise ValueError(f"{error}\nEdit outcome is unknown. {inspect_hint} "
                                 f"To retry the original operation, use the same options with "
                                 f"--execution {execution_id} --version {version} --key {key}.") from error
            if error.status == 409:
                raise ValueError(f"{error}\nNo edit was applied by this request. {inspect_hint}") from error
            raise
    changes = {field: {"before": previous[field], "after": result.get(field)}
               for field in edits if previous[field] != result.get(field)}
    return {"id": result["id"], "execution": result["execution"], "changes": changes}
