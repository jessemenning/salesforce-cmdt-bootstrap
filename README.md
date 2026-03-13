# salesforce-cmdt-bootstrap

Bootstrap [`Solace_AI_Implicit_Schema__mdt`](https://github.com/SolaceDev/bizops-sam-salesforce-agent) Custom Metadata Type records using heuristic analysis and LLM reasoning.

## Background

The `bizops-sam-salesforce-agent` Salesforce AI agent builds its data schema from two sources:

1. **Permission Sets** — fields explicitly granted via `FieldPermissions`
2. **`Solace_AI_Implicit_Schema__mdt` CMDT records** — fields that are accessible in Salesforce but *cannot* appear in a Permission Set at all

The second category exists because Salesforce Permission Sets define a **security boundary**, not a functional boundary. Several classes of fields are implicitly accessible by virtue of object access but are not individually grantable:

- **Auto-number fields** — unique identifiers, always accessible
- **Formula/calculated fields** — read-only derived values, not individually grantable
- **System-set fields** — required fields auto-populated by Salesforce (e.g. `CaseNumber`, `IsClosed`)
- **Reference (lookup) fields** — technically grantable, but frequently omitted from Permission Sets

CMDT records fill this gap. This tool automates the discovery and initial creation of those records.

## How It Works

1. **Connect** to Salesforce using an OAuth access token
2. **Query `FieldPermissions`** for each named Permission Set to discover explicitly granted fields per object
3. **Call `describe()`** on each object to find structurally-implicit candidate fields (fields not in `FieldPermissions` but accessible via the above heuristics)
4. **LLM reasoning pass** — send the candidate fields and your use-case description to Claude, which selects which fields to include as implicit CMDT records, flags missing objects, and identifies possible Permission Set gaps
5. **Output CSV** formatted for Salesforce Data Loader import

## Installation

```bash
# Option A — editable install (development)
pip install -e .

# Option B — direct from requirements
pip install -r requirements.txt
```

Requires Python 3.9+.

## Environment Variables

Copy `.env.example` to `.env` and fill in the values, or export them in your shell.

| Variable | Required | Description |
|---|---|---|
| `SALESFORCE_ACCESS_TOKEN` | Yes | OAuth access token (see below for how to get one) |
| `SALESFORCE_INSTANCE_URL` | Yes | e.g. `https://yourorg.sandbox.my.salesforce.com` |
| `ANTHROPIC_API_KEY` | Yes | Claude API key |
| `ANTHROPIC_MODEL` | No | Default: `claude-sonnet-4-6` |

### Getting a Salesforce OAuth Token (Salesforce CLI)

```bash
sf org display --target-org <alias> --verbose --json 2>/dev/null \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['result']['accessToken'])"
```

## Usage

```bash
cmdt-bootstrap \
  --permission-sets AI_CaseEnrichment \
  --use-case "Case enrichment: answer questions about account, contact, ownership and SLA" \
  --output cmdt_records.csv
```

Or directly:

```bash
python cmdt_bootstrap.py \
  --permission-sets AI_CaseEnrichment,AI_Base \
  --use-case "Case enrichment: answer questions about account, contact, ownership and SLA" \
  --output cmdt_records.csv
```

### Arguments

| Argument | Required | Description |
|---|---|---|
| `--permission-sets` | Yes | Comma-separated Permission Set API names |
| `--use-case` | Yes | Plain-language description of the AI agent's purpose (guides LLM reasoning) |
| `--output` | No | Output CSV path (default: `cmdt_records.csv`) |

## Output

### Console

The tool prints three sections:

**Proposed CMDT Records** — the fields the LLM recommends including as implicit schema, with reasoning:
```
  ✓ AI_CaseEnrichment  →  Case
    Fields:  CaseNumber, IsClosed, AccountId, ContactId
    Reason:  CaseNumber is an auto-number identifier essential for any case use case ...
```

**Suggested Missing Objects** — objects not in any Permission Set that the LLM thinks are important:
```
  ⚠  Account: Referenced by Case.AccountId; account name and industry are relevant to SLA context
     Suggested fields: Name, Industry, OwnerId
```

**Possible Permission Set Gaps** — fields the LLM thinks should be explicitly granted in the PS but aren't:
```
  ⚠  Case: Priority and Severity fields appear absent from the PS; both are relevant to SLA use case
```

### CSV

The output CSV is formatted for Salesforce Data Loader import into `Solace_AI_Implicit_Schema__mdt`:

| Column | Description |
|---|---|
| `MasterLabel` | Human-readable label: `{PS} — {Object}` |
| `DeveloperName` | API name: `{PS}_{Object}` (truncated to 80 chars) |
| `Permission_Set_API_Name__c` | Permission Set API name |
| `Target_Object_API_Name__c` | Object API name |
| `Implicit_Fields__c` | Comma-separated field API names |

## Importing into Salesforce

1. Open **Setup → Custom Metadata Types → Solace AI Implicit Schema → Manage Records**
2. Use **Salesforce Data Loader** (Insert) with the generated CSV, or
3. Use the **Metadata API** / `sf data import` CLI

> **Note:** Always review the LLM's suggestions before importing. The LLM output is a starting point — you should validate that suggested fields are genuinely useful for your use case and not already covered by your Permission Set.

## Fields Never Suggested

The following fields are hardcoded defaults in the agent and are excluded from all suggestions:

`Id`, `Name`, `CreatedDate`, `LastModifiedDate`, `CreatedById`, `LastModifiedById`

Additionally, these noise fields are always skipped:

`SystemModstamp`, `IsDeleted`, `LastActivityDate`, `LastViewedDate`, `LastReferencedDate`
