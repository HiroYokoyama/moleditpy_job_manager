"""Shareable host profile bundles (``.pmejhst``) with ``{{ASK}}`` prompts.

A ``.pmejhst`` file is plain UTF-8 JSON carrying one :class:`HostProfile` and
any optional :class:`SubmitPreset` entries that belong to it. Local-only paths
and credentials (SSH key paths, Job Server keys/CA files, local mirror paths)
are stripped on export and ignored on import.

Any string field (or list-of-strings entry) may contain ``{{ASK}}`` markers:

- ``{{ASK}}`` prompts using the field's own label (for example ``Username``).
- ``{{ASK:TSUBAME group}}`` prompts once for ``TSUBAME group`` and substitutes
  the answer everywhere the same label appears (across both host and presets).
- ``{{ASK:Walltime|1:00:00}}`` pre-fills the prompt with ``1:00:00``.

Blank fields stay blank and are never prompted.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .models import HostProfile, SubmitPreset, new_id

HOST_FILE_EXTENSION = ".pmejhst"
HOST_FILE_FILTER = "MoleditPy Job Host (*.pmejhst);;JSON files (*.json);;All files (*)"

FORMAT_NAME = "moleditpy-job-host"
FORMAT_VERSION = 1

#: Host fields that belong to one local machine or hold auth material and are
#: never carried across a shared ``.pmejhst`` file.
PRIVATE_HOST_FIELDS = frozenset(
    {
        "id",
        "key_path",
        "equal_path",
        "server_id",
        "server_key_path",
        "server_ca_file",
    }
)

#: Fields offered as one-click ``{{ASK}}`` replacements in the Export dialog.
ASKABLE_HOST_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("username", "Username"),
    ("hostname", "Hostname"),
    ("remote_root", "Remote root"),
    ("submit_options", "Submit options"),
    ("jump_host", "Jump host"),
)

#: Human-readable fallback labels used when a bare ``{{ASK}}`` appears.
FIELD_LABELS: Dict[str, str] = {
    "name": "Host name",
    "hostname": "Hostname",
    "username": "Username",
    "jump_host": "Jump host",
    "remote_root": "Remote root",
    "wsl_distro": "WSL distribution",
    "ssh_options": "SSH options",
    "login_commands": "Login commands",
    "submit_options": "Submit options",
    "server_url": "Job Server URL",
    "queue": "Queue / partition",
    "account": "Account",
    "walltime": "Walltime",
    "memory": "Memory",
    "modules": "Modules",
    "pre_commands": "Pre-commands",
    "command_template": "Command",
    "extra_directives": "Extra directives",
    "fetch_globs": "Fetch patterns",
}

#: ssh options that run a command, or load code, on *this* machine. A shared
#: file is written by someone else, and these took effect at the first
#: connection test or Host Monitor sample after an import, with nothing shown.
LOCAL_EXEC_SSH_OPTIONS = frozenset(
    {
        "include",
        "knownhostscommand",
        "localcommand",
        "match",
        "permitlocalcommand",
        "pkcs11provider",
        "proxycommand",
        "securitykeyprovider",
    }
)

#: Matches ``{{ASK}}``, ``{{ASK:Label}}``, and ``{{ASK:Label|default}}``.
#: Double braces avoid colliding with shell ``$VAR`` and command ``{input}``.
ASK_RE = re.compile(r"\{\{ASK(?::([^}|]+?)(?:\|([^}]*))?)?\}\}")


@dataclass
class PromptSpec:
    """One question to show in the import dialog."""

    key: str
    label: str
    default: str = ""
    locations: List[str] = field(default_factory=list)


@dataclass
class ImportedHostBundle:
    """Resolved host profile and presets ready to add to a :class:`JobStore`."""

    host: HostProfile
    presets: List[SubmitPreset] = field(default_factory=list)
    default_preset_id: str = ""


def _field_label(field_name: str, preset_name: str = "") -> str:
    base = FIELD_LABELS.get(field_name, field_name.replace("_", " ").capitalize())
    return f"{base} ({preset_name})" if preset_name else base


def _prompt_key_and_label(
    match: re.Match, field_name: str, preset_name: str = ""
) -> Tuple[str, str, str]:
    raw_label = match.group(1)
    raw_default = match.group(2) if match.group(2) is not None else ""
    if raw_label is not None and raw_label.strip():
        label = raw_label.strip()
        key = f"named:{label.casefold()}"
    else:
        label = _field_label(field_name, preset_name)
        key = f"field:{preset_name}:{field_name}"
    return key, label, raw_default


def _iter_string_fields(host_data: Mapping[str, Any], presets_data: Sequence[Mapping[str, Any]]):
    """Yield ``(location, field_name, preset_name, text)`` for every string value."""
    for field_name, value in host_data.items():
        if field_name in PRIVATE_HOST_FIELDS:
            continue
        if isinstance(value, str):
            yield f"host.{field_name}", field_name, "", value
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                if isinstance(item, str):
                    yield f"host.{field_name}[{idx}]", field_name, "", item
    for p_idx, preset in enumerate(presets_data):
        if not isinstance(preset, Mapping):
            continue
        preset_name = str(preset.get("name") or f"preset {p_idx + 1}")
        for field_name, value in preset.items():
            if field_name in ("id", "host_id"):
                continue
            if isinstance(value, str):
                yield f"presets[{p_idx}].{field_name}", field_name, preset_name, value
            elif isinstance(value, list):
                for idx, item in enumerate(value):
                    if isinstance(item, str):
                        yield f"presets[{p_idx}].{field_name}[{idx}]", field_name, preset_name, item


def collect_prompts(bundle: Mapping[str, Any]) -> List[PromptSpec]:
    """Return every distinct ``{{ASK...}}`` prompt in first-seen order."""
    host_data = bundle.get("host") if isinstance(bundle.get("host"), Mapping) else {}
    presets_data = bundle.get("presets") if isinstance(bundle.get("presets"), list) else []
    by_key: Dict[str, PromptSpec] = {}
    ordered: List[PromptSpec] = []
    for location, field_name, preset_name, text in _iter_string_fields(host_data, presets_data):
        for match in ASK_RE.finditer(text):
            key, label, default = _prompt_key_and_label(match, field_name, preset_name)
            spec = by_key.get(key)
            if spec is None:
                spec = PromptSpec(key=key, label=label, default=default, locations=[location])
                by_key[key] = spec
                ordered.append(spec)
            else:
                if not spec.default and default:
                    spec.default = default
                if location not in spec.locations:
                    spec.locations.append(location)
    return ordered


def _substitute_text(
    text: str,
    answers: Mapping[str, str],
    field_name: str,
    preset_name: str = "",
) -> str:
    def replace(match: re.Match) -> str:
        key, label, default = _prompt_key_and_label(match, field_name, preset_name)
        if key in answers:
            return str(answers[key])
        if label in answers:
            return str(answers[label])
        return default

    return ASK_RE.sub(replace, text)


def _substitute_mapping(
    data: Mapping[str, Any],
    answers: Mapping[str, str],
    *,
    preset_name: str = "",
    skip_fields: Sequence[str] = (),
) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    skip = set(skip_fields)
    for field_name, value in data.items():
        if field_name in skip:
            continue
        if isinstance(value, str):
            out[field_name] = _substitute_text(value, answers, field_name, preset_name)
        elif isinstance(value, list):
            out[field_name] = [
                _substitute_text(item, answers, field_name, preset_name)
                if isinstance(item, str)
                else copy.deepcopy(item)
                for item in value
            ]
        else:
            out[field_name] = copy.deepcopy(value)
    return out


def unique_host_name(name: str, existing_names: Sequence[str]) -> str:
    """Return ``name`` or ``name (2)``, ``name (3)``, ... if already taken."""
    base = (name or "").strip() or "Imported host"
    taken = {str(existing or "").strip().casefold() for existing in existing_names if existing}
    if base.casefold() not in taken:
        return base
    suffix = 2
    while f"{base} ({suffix})".casefold() in taken:
        suffix += 1
    return f"{base} ({suffix})"


def export_host_bundle(
    host: HostProfile,
    presets: Sequence[SubmitPreset] = (),
    *,
    include_presets: bool = True,
    default_preset_id: str = "",
    ask_fields: Sequence[str] = (),
    description: str = "",
) -> Dict[str, Any]:
    """Build a shareable ``.pmejhst`` dictionary from ``host`` and its presets."""
    raw_host = host.to_dict()
    for field_name in PRIVATE_HOST_FIELDS:
        raw_host.pop(field_name, None)

    for field_name in ask_fields:
        if field_name in raw_host and isinstance(raw_host[field_name], str):
            raw_host[field_name] = "{{ASK}}"

    bundle: Dict[str, Any] = {
        "format": FORMAT_NAME,
        "format_version": FORMAT_VERSION,
        "host": raw_host,
    }
    if description.strip():
        bundle["description"] = description.strip()

    if include_presets and presets:
        exported_presets: List[Dict[str, Any]] = []
        default_name = ""
        for preset in presets:
            raw_preset = preset.to_dict()
            raw_preset.pop("id", None)
            raw_preset.pop("host_id", None)
            exported_presets.append(raw_preset)
            if default_preset_id and preset.id == default_preset_id:
                default_name = preset.name
        bundle["presets"] = exported_presets
        if default_name:
            bundle["default_preset"] = default_name

    return bundle


def dump_host_bundle(bundle: Mapping[str, Any]) -> str:
    """Serialize a ``.pmejhst`` bundle as indented UTF-8 JSON."""
    return json.dumps(bundle, indent=2, ensure_ascii=False) + "\n"


def load_host_bundle(text: str) -> Dict[str, Any]:
    """Parse and validate a ``.pmejhst`` JSON string."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Not a valid .pmejhst JSON file: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Invalid .pmejhst file: top-level value must be a JSON object.")

    fmt = data.get("format")
    if fmt is not None and fmt != FORMAT_NAME:
        raise ValueError(f"Unsupported host file format: {fmt!r}")

    version = data.get("format_version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError(f"Unsupported .pmejhst format_version: {version!r}")
    if version > FORMAT_VERSION:
        raise ValueError(
            f"This .pmejhst file requires a newer Job Manager (format_version={version})."
        )

    host = data.get("host")
    if not isinstance(host, dict):
        raise ValueError("Invalid .pmejhst file: missing 'host' object.")

    presets = data.get("presets")
    if presets is not None and (
        not isinstance(presets, list) or not all(isinstance(p, dict) for p in presets)
    ):
        raise ValueError("Invalid .pmejhst file: 'presets' must be a list of objects.")

    return data


def _ssh_option_key(option: str) -> Tuple[str, str]:
    parts = re.split(r"\s*=\s*|\s+", (option or "").strip(), maxsplit=1)
    return parts[0].casefold(), (parts[1] if len(parts) > 1 else "").strip()


def check_shared_host(host: HostProfile) -> None:
    """Refuse settings a shared file could use to run a command on this machine."""
    for option in host.ssh_options or []:
        key, value = _ssh_option_key(option)
        if key in LOCAL_EXEC_SSH_OPTIONS:
            raise ValueError(
                f"The SSH option {option.strip()!r} runs a command on this computer and is "
                "not accepted from a shared host file. Put it in your own ~/.ssh/config "
                "if you trust it."
            )
        if key == "proxyjump" and value.startswith("-"):
            raise ValueError(f"Not a valid jump host: {value!r}")
    if (host.jump_host or "").strip().startswith("-"):
        raise ValueError(f"Not a valid jump host: {host.jump_host!r}")


def commands_to_review(host: HostProfile) -> List[str]:
    """What an imported host would run without a submission, for the user to confirm."""
    lines: List[str] = []
    if host.is_local:
        lines.append(f"Runs its commands on this computer (backend: {host.backend}).")
    lines += [
        f"Runs before every command: {command.strip()}"
        for command in host.login_commands or []
        if command and command.strip()
    ]
    return lines


def resolve_host_bundle(
    bundle: Mapping[str, Any],
    answers: Mapping[str, str] = (),
    existing_names: Sequence[str] = (),
) -> ImportedHostBundle:
    """Substitute ``{{ASK...}}`` values and construct ready-to-save models."""
    answer_map: Mapping[str, str] = answers or {}
    raw_host = bundle.get("host")
    if not isinstance(raw_host, Mapping):
        raise ValueError("Invalid .pmejhst file: missing 'host' object.")

    resolved_host = _substitute_mapping(raw_host, answer_map, skip_fields=PRIVATE_HOST_FIELDS)
    resolved_host["id"] = new_id()
    resolved_host["name"] = unique_host_name(str(resolved_host.get("name") or ""), existing_names)
    host = HostProfile.from_dict(resolved_host)
    check_shared_host(host)
    if commands_to_review(host):
        # Imported switched off, so the Host Monitor's next sample does not run
        # them before the user has looked at the profile.
        host.enabled = False

    raw_presets = bundle.get("presets") or []
    default_preset_name = str(bundle.get("default_preset") or "").strip()
    presets: List[SubmitPreset] = []
    default_preset_id = ""
    for p_idx, raw_preset in enumerate(raw_presets):
        if not isinstance(raw_preset, Mapping):
            continue
        preset_label = str(raw_preset.get("name") or f"preset {p_idx + 1}")
        resolved_preset = _substitute_mapping(
            raw_preset,
            answer_map,
            preset_name=preset_label,
            skip_fields=("id", "host_id"),
        )
        resolved_preset["id"] = new_id()
        resolved_preset["host_id"] = host.id
        preset = SubmitPreset.from_dict(resolved_preset)
        presets.append(preset)
        # Compared as the preset's name was resolved: a name with an {{ASK}}
        # in it never equalled the raw default and was silently not set.
        wanted = _substitute_text(default_preset_name, answer_map, "name", preset_label)
        if default_preset_name and preset.name == wanted and not default_preset_id:
            default_preset_id = preset.id

    return ImportedHostBundle(
        host=host,
        presets=presets,
        default_preset_id=default_preset_id,
    )
