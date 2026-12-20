"""Interpret a single routing directive in Paseo profile Notes."""

import re

NOTE_PREFIX = "paseo-flow:"


def parse_notes(profile, prefix=NOTE_PREFIX):
    notes = profile.get("notes") or ""
    if not isinstance(notes, str):
        return None
    lines = [
        line.strip()[len(prefix):].split()
        for line in notes.splitlines()
        if line.strip().startswith(prefix)
    ]
    if not lines:
        return {}
    if len(lines) != 1 or not lines[0]:
        return None
    fields = {}
    for token in lines[0]:
        key, _, value = token.partition("=")
        if key in fields or key not in {"role", "priority", "usage"} or not value:
            return None
        if key == "priority" and not re.fullmatch(r"[0-9]{1,4}", value):
            return None
        if key == "usage" and not all(
            re.fullmatch(r"[a-zA-Z0-9_.-]+", s) for s in value.split(",")
        ):
            return None
        fields[key] = value
    return fields


def sources_for(profile, bindings, live_sources, note_prefix=NOTE_PREFIX):
    """Reject malformed directives. Notes may only add checks to a known source."""
    provider, model = profile["provider"], profile["model"]
    fields = parse_notes(profile, prefix=note_prefix)
    if fields is None:
        return None
    hint = fields.get("usage", "")
    extra = hint.split(",") if hint else []
    if "unmetered" in extra:
        return None
    bound = bindings.get(provider + "/" + model, bindings.get(provider + "/*"))
    if bound is not None:
        if bound == "unmetered":
            return extra or bound
        if not isinstance(bound, list) or not bound or not all(isinstance(s, str) for s in bound):
            return None
        sources = bound
    else:
        # Match provider and model namespace. Never guess from display names.
        namespace = model.partition("/")[0] if "/" in model else None
        sources = [s for s in (provider, namespace) if s in live_sources]
        aliases = {
            tuple(v)
            for k, v in bindings.items()
            if k.startswith(provider + "/") and isinstance(v, list) and v
        }
        if len(aliases) == 1 and not namespace:
            alias = next(iter(aliases))
            if not set(alias) <= live_sources:
                return None
            sources.extend(alias)
        elif len(aliases) > 1:
            return None
    if not sources:
        return None
    return list(dict.fromkeys([*sources, *extra])) or None
