#!/usr/bin/env python3
"""
cmdt_bootstrap.py — Bootstrap Solace_AI_Implicit_Schema__mdt CMDT records.

Connects to Salesforce, inspects describe() output for objects in your
Permission Set(s), then uses an LLM to reason about which implicit fields
and objects should be declared in CMDT — and flags gaps in the PS itself.

Usage:
    python cmdt_bootstrap.py \\
        --permission-sets AI_CaseEnrichment \\
        --use-case "Case enrichment: answer questions about account, contact, ownership and SLA" \\
        --output cmdt_records.csv

    # or, after pip install:
    cmdt-bootstrap --permission-sets AI_CaseEnrichment --use-case "..."

Required env vars:
    SALESFORCE_ACCESS_TOKEN    OAuth access token
    SALESFORCE_INSTANCE_URL    e.g. https://solacecorp--jessedev.sandbox.my.salesforce.com
    ANTHROPIC_API_KEY

Optional env vars:
    ANTHROPIC_MODEL            default: claude-sonnet-4-6
"""

import argparse
import csv
import json
import os
import sys
from typing import Any, Dict, List, Optional, Set

from dotenv import load_dotenv
from simple_salesforce import Salesforce, SalesforceError
import anthropic

load_dotenv()

# ── terminal helpers ──────────────────────────────────────────────────────────
BOLD   = "\033[1m"
GREEN  = "\033[32m"
RED    = "\033[31m"
CYAN   = "\033[36m"
YELLOW = "\033[33m"
DIM    = "\033[2m"
RESET  = "\033[0m"

def _h(text: str)   -> None:
    print(f"\n{BOLD}{CYAN}{'─'*62}{RESET}")
    print(f"{BOLD}{CYAN}  {text}{RESET}")
    print(f"{BOLD}{CYAN}{'─'*62}{RESET}")

def _ok(msg: str)   -> None: print(f"  {GREEN}✓{RESET} {msg}")
def _info(msg: str) -> None: print(f"    {msg}")
def _warn(msg: str) -> None: print(f"  {YELLOW}⚠{RESET}  {msg}")
def _err(msg: str)  -> None: print(f"  {RED}✗{RESET} {msg}")
def _dim(msg: str)  -> None: print(f"  {DIM}{msg}{RESET}")


# ── constants ────────────────────────────────────────────────────────────────

# Already hardcoded as defaults in the agent — never suggest these
AGENT_HARDCODED_DEFAULTS = {
    "Id", "Name", "CreatedDate", "LastModifiedDate", "CreatedById", "LastModifiedById"
}

# Pure noise — no use case would need these
ALWAYS_SKIP = AGENT_HARDCODED_DEFAULTS | {
    "SystemModstamp", "IsDeleted", "LastActivityDate",
    "LastViewedDate", "LastReferencedDate",
}


# ── Salesforce helpers ───────────────────────────────────────────────────────

def connect_salesforce() -> Salesforce:
    token = os.environ.get("SALESFORCE_ACCESS_TOKEN")
    instance = os.environ.get("SALESFORCE_INSTANCE_URL", "").rstrip("/")
    if not token or not instance:
        _err("SALESFORCE_ACCESS_TOKEN and SALESFORCE_INSTANCE_URL are required")
        sys.exit(1)
    return Salesforce(instance_url=instance, session_id=token)


def get_permission_set_ids(sf: Salesforce, ps_names: List[str]) -> Dict[str, str]:
    """Returns {ps_name: ps_id} for found permission sets."""
    names_clause = ", ".join(f"'{n}'" for n in ps_names)
    result = sf.query(f"SELECT Id, Name FROM PermissionSet WHERE Name IN ({names_clause})")
    found = {r["Name"]: r["Id"] for r in result.get("records", [])}
    for name in ps_names:
        if name not in found:
            _warn(f"Permission set not found: {name}")
    return found


def get_object_to_fields(sf: Salesforce, ps_ids: List[str]) -> Dict[str, Set[str]]:
    """
    Returns {object_name: set_of_granted_field_names} for all objects
    where any of the given PS IDs grant read access to at least one field.
    """
    ids_clause = ", ".join(f"'{i}'" for i in ps_ids)
    result = sf.query_all(
        f"SELECT SobjectType, Field "
        f"FROM FieldPermissions "
        f"WHERE ParentId IN ({ids_clause}) AND PermissionsRead = true"
    )
    object_to_fields: Dict[str, Set[str]] = {}
    for record in result.get("records", []):
        obj = record["SobjectType"]
        field = record["Field"].split(".")[-1]  # "Case.Status" → "Status"
        object_to_fields.setdefault(obj, set()).add(field)
    return object_to_fields


def get_candidate_fields(
    sf: Salesforce,
    object_name: str,
    explicit_fields: Set[str],
) -> List[Dict[str, Any]]:
    """
    Calls describe() on an object and returns candidate implicit fields:
    those not already granted in the PS and not in the agent's hardcoded
    defaults, but structurally accessible in Salesforce.
    """
    try:
        desc = getattr(sf, object_name).describe()
    except SalesforceError as e:
        _warn(f"describe() failed for {object_name}: {e}")
        return []

    candidates = []
    for field in desc["fields"]:
        name = field["name"]
        if name in ALWAYS_SKIP or name in explicit_fields:
            continue
        signal = _classify_field(field)
        if signal is None:
            continue
        candidates.append({
            "name": name,
            "label": field.get("label", ""),
            "type": field.get("type", ""),
            "signal": signal,
            "reference_to": field.get("referenceTo", []),
            "help_text": (field.get("inlineHelpText") or "").strip(),
        })
    return candidates


def _classify_field(field: Dict[str, Any]) -> Optional[str]:
    """
    Returns a human-readable signal explaining why this field is a candidate,
    or None if it should be ignored entirely.
    """
    if field.get("autoNumber"):
        return "autoNumber — unique identifier, always accessible, not grantable via PS"

    if field.get("calculated") and not field.get("updateable") and not field.get("createable"):
        return "formula/calculated — read-only derived value, not individually grantable via PS"

    if field.get("type") == "reference":
        refs = ", ".join(field.get("referenceTo", []))
        return f"reference → {refs}"

    if (
        not field.get("nillable")
        and field.get("defaultedOnCreate")
        and not field.get("updateable")
    ):
        return "system-set — required field auto-populated by Salesforce, may not be grantable via PS"

    return None


# ── LLM helpers ──────────────────────────────────────────────────────────────

def build_prompt(
    use_case: str,
    ps_names: List[str],
    object_data: Dict[str, Dict[str, Any]],
) -> str:
    sections = []
    for obj_name, data in sorted(object_data.items()):
        explicit = sorted(data["explicit_fields"])
        candidates = data["candidates"]

        lines = [f"### {obj_name}"]
        lines.append(
            f"Explicitly granted: {', '.join(explicit) if explicit else '(none)'}"
        )
        if candidates:
            lines.append("Candidate implicit fields (not in PS, structurally accessible):")
            for c in candidates:
                refs = f" → {', '.join(c['reference_to'])}" if c["reference_to"] else ""
                hint = f' — "{c["help_text"]}"' if c["help_text"] else ""
                lines.append(f"  - {c['name']} [{c['signal']}]{refs}{hint}")
        else:
            lines.append("  (no candidate implicit fields found)")
        sections.append("\n".join(lines))

    objects_block = "\n\n".join(sections)
    ps_list = ", ".join(ps_names)

    return f"""You are a Salesforce architect configuring an AI agent's data schema.

## Use Case
{use_case}

## Background
The AI agent builds its schema from Salesforce Permission Sets ({ps_list}).
Some fields are accessible in Salesforce but CANNOT be included in a Permission
Set — auto-number fields, formula/calculated fields, and certain system-set
fields. These must be declared separately via CMDT.

Reference (lookup) fields CAN technically be added to a PS but are frequently
omitted. Include them as implicit fields when they are useful for the stated
use case.

The agent always includes these fields automatically — do NOT include them in
your output: Id, Name, CreatedDate, LastModifiedDate, CreatedById, LastModifiedById.

## Object Schema

{objects_block}

## Your Task

1. For each object, select which candidate fields to include as implicit CMDT
   fields. Favour fields relevant to the stated use case. Omit noise.

2. If any reference field points to an object NOT already in the Permission Set
   but that seems important for the use case, suggest adding that object.

3. Flag any fields that seem obviously missing from the Permission Set itself
   for the stated use case (likely PS configuration gaps — not CMDT issues).

Return ONLY valid JSON in this exact structure, with no explanation outside it:

{{
  "cmdt_records": [
    {{
      "permission_set": "<ps_name>",
      "object": "<ObjectAPIName>",
      "implicit_fields": ["Field1", "Field2"],
      "reasoning": "<brief explanation>"
    }}
  ],
  "missing_objects": [
    {{
      "object": "<ObjectAPIName>",
      "reason": "<why it should be added to the schema>",
      "suggested_fields": ["Field1", "Field2"]
    }}
  ],
  "ps_gaps": [
    {{
      "object": "<ObjectAPIName>",
      "concern": "<description of the likely missing PS field or misconfiguration>"
    }}
  ]
}}

Use empty arrays for sections with no entries."""


def call_llm(prompt: str) -> Dict[str, Any]:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        _err("ANTHROPIC_API_KEY is required")
        sys.exit(1)

    model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
    _info(f"Calling {model} ...")

    client = anthropic.Anthropic(api_key=api_key)
    message = client.messages.create(
        model=model,
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
    )

    raw = message.content[0].text.strip()

    # Strip markdown code fences if the model wraps the JSON
    if raw.startswith("```"):
        raw = raw.split("```", 2)[1]
        if raw.startswith("json"):
            raw = raw[4:]
        raw = raw.rsplit("```", 1)[0].strip()

    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        _err(f"LLM returned invalid JSON: {e}")
        print(raw)
        sys.exit(1)


# ── output helpers ───────────────────────────────────────────────────────────

def print_results(response: Dict[str, Any]) -> None:
    records = response.get("cmdt_records", [])
    missing = response.get("missing_objects", [])
    gaps    = response.get("ps_gaps", [])

    _h("Proposed CMDT Records")
    if records:
        for rec in records:
            _ok(f"{rec['permission_set']}  →  {rec['object']}")
            _info(f"Fields:  {', '.join(rec['implicit_fields'])}")
            _dim(f"Reason:  {rec['reasoning']}")
    else:
        _info("No CMDT records needed.")

    if missing:
        _h("Suggested Missing Objects (not in any PS)")
        for m in missing:
            _warn(f"{m['object']}: {m['reason']}")
            if m.get("suggested_fields"):
                _info(f"  Suggested fields: {', '.join(m['suggested_fields'])}")

    if gaps:
        _h("Possible Permission Set Gaps")
        for g in gaps:
            _warn(f"{g['object']}: {g['concern']}")


def write_csv(records: List[Dict[str, Any]], output_path: str) -> None:
    """
    Writes CMDT records as CSV for Salesforce Data Loader import.
    DeveloperName is {PS}_{Object}, truncated to 80 chars and sanitised.
    """
    with open(output_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "MasterLabel", "DeveloperName",
            "Permission_Set_API_Name__c",
            "Target_Object_API_Name__c",
            "Implicit_Fields__c",
        ])
        writer.writeheader()
        for rec in records:
            ps  = rec["permission_set"]
            obj = rec["object"]
            dev_name = f"{ps}_{obj}".replace(" ", "_").replace("-", "_")[:80]
            writer.writerow({
                "MasterLabel":                f"{ps} — {obj}",
                "DeveloperName":              dev_name,
                "Permission_Set_API_Name__c": ps,
                "Target_Object_API_Name__c":  obj,
                "Implicit_Fields__c":         ", ".join(rec["implicit_fields"]),
            })


# ── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bootstrap Solace_AI_Implicit_Schema__mdt CMDT records using LLM reasoning."
    )
    parser.add_argument(
        "--permission-sets", required=True,
        help="Comma-separated Permission Set API names (e.g. AI_CaseEnrichment,AI_Base)",
    )
    parser.add_argument(
        "--use-case", required=True,
        help="Description of the AI agent use case (guides LLM reasoning)",
    )
    parser.add_argument(
        "--output", default="cmdt_records.csv",
        help="Output CSV path (default: cmdt_records.csv)",
    )
    args = parser.parse_args()
    ps_names = [p.strip() for p in args.permission_sets.split(",")]

    # ── 1. Connect ───────────────────────────────────────────────────────────
    _h("Connecting to Salesforce")
    sf = connect_salesforce()
    _ok(f"Connected to {os.environ.get('SALESFORCE_INSTANCE_URL', '')}")

    # ── 2. Resolve PS IDs ────────────────────────────────────────────────────
    _h("Resolving Permission Sets")
    ps_id_map = get_permission_set_ids(sf, ps_names)
    if not ps_id_map:
        _err("No permission sets found. Check names and org connection.")
        sys.exit(1)
    for name, pid in ps_id_map.items():
        _ok(f"{name}  →  {pid}")

    # ── 3. Get explicit field permissions ────────────────────────────────────
    _h("Fetching FieldPermissions")
    object_to_fields = get_object_to_fields(sf, list(ps_id_map.values()))
    _ok(f"{len(object_to_fields)} objects found across permission set(s)")
    for obj, fields in sorted(object_to_fields.items()):
        _info(f"{obj}: {len(fields)} explicit fields")

    # ── 4. Describe each object, identify implicit field candidates ──────────
    _h("Inspecting object metadata")
    object_data: Dict[str, Dict[str, Any]] = {}
    for obj_name, explicit_fields in sorted(object_to_fields.items()):
        _info(f"Describing {obj_name} ...")
        candidates = get_candidate_fields(sf, obj_name, explicit_fields)
        object_data[obj_name] = {
            "explicit_fields": explicit_fields,
            "candidates": candidates,
        }
        _dim(f"  {len(explicit_fields)} explicit  |  {len(candidates)} candidates")

    total_candidates = sum(len(d["candidates"]) for d in object_data.values())
    if total_candidates == 0:
        _info("No candidate implicit fields found across any object.")
        sys.exit(0)

    # ── 5. LLM reasoning pass ────────────────────────────────────────────────
    _h("LLM Reasoning Pass")
    prompt = build_prompt(args.use_case, ps_names, object_data)
    response = call_llm(prompt)

    # ── 6. Print results to console ──────────────────────────────────────────
    print_results(response)

    # ── 7. Write CSV ─────────────────────────────────────────────────────────
    records = response.get("cmdt_records", [])
    if records:
        _h("Writing Output")
        write_csv(records, args.output)
        _ok(f"CSV written → {args.output}")
        _info("Import via Salesforce Data Loader or Metadata API.")
    else:
        _info("No CMDT records to write.")


if __name__ == "__main__":
    main()
