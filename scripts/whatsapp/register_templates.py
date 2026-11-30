"""
scripts/whatsapp/register_templates.py
--------------------------------------
CLI utility to inspect (`--dry-run`, default) or idempotently register (`--apply`)
all Meta WABA Message Templates marked with `registration: managed` in `src/whatsapp_templates.yaml`.

Usage:
  python scripts/whatsapp/register_templates.py --dry-run
  python scripts/whatsapp/register_templates.py --apply --waba-id <WABA_ID>
"""
import argparse
import json
from pathlib import Path
import sys
from typing import Any, Dict, List
import urllib.error
import urllib.parse
import urllib.request

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.config import settings
from src.core.whatsapp_templates import list_managed_templates, render_meta_creation


def _fetch_existing_template_names(
    api_base_url: str,
    api_version: str,
    waba_id: str,
    access_token: str,
) -> Dict[str, str]:
    """Returns `{template_name: status}` for existing templates on the target WABA."""
    url = f"{api_base_url.rstrip('/')}/{api_version.strip('/')}/{waba_id}/message_templates?limit=200"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": "LTDB-WhatsApp-Template-Registrar/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    existing: Dict[str, str] = {}
    for item in data.get("data") or []:
        if isinstance(item, dict) and item.get("name"):
            existing[str(item["name"])] = str(item.get("status") or "UNKNOWN")
    return existing


def _create_meta_template(
    api_base_url: str,
    api_version: str,
    waba_id: str,
    access_token: str,
    creation_payload: Dict[str, Any],
) -> Dict[str, Any]:
    url = f"{api_base_url.rstrip('/')}/{api_version.strip('/')}/{waba_id}/message_templates"
    body_bytes = json.dumps(creation_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": "LTDB-WhatsApp-Template-Registrar/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate and register LTDB WhatsApp templates from src/whatsapp_templates.yaml."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate and print exact Meta Graph API JSON creation payloads without network calls (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Submit missing managed templates to Meta Graph API POST /{WABA_ID}/message_templates.",
    )
    parser.add_argument(
        "--waba-id",
        type=str,
        default="",
        help="WhatsApp Business Account ID (required with --apply).",
    )
    parser.add_argument(
        "--templates-file",
        type=Path,
        default=None,
        help="Optional custom path to whatsapp_templates.yaml.",
    )

    args = parser.parse_args(argv)
    managed_keys = list_managed_templates(templates_path=args.templates_file)
    payloads_by_key = {
        key: render_meta_creation(key, templates_path=args.templates_file)
        for key in managed_keys
    }

    if not args.apply:
        output = {
            "mode": "dry-run",
            "managed_templates_count": len(payloads_by_key),
            "templates": payloads_by_key,
        }
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0

    waba_id = (args.waba_id or "").strip()
    access_token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
    if not waba_id:
        print("ERRORE: specificare --waba-id <WABA_ID> quando si utilizza --apply.", file=sys.stderr)
        return 2
    if not access_token:
        print("ERRORE: WHATSAPP_ACCESS_TOKEN mancante in configurazione.", file=sys.stderr)
        return 2

    try:
        existing = _fetch_existing_template_names(
            api_base_url=settings.WHATSAPP_API_BASE_URL,
            api_version=settings.WHATSAPP_API_VERSION,
            waba_id=waba_id,
            access_token=access_token,
        )
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"ERRORE HTTP lettura template Meta ({exc.code}): {detail}", file=sys.stderr)
        return 1

    results: List[Dict[str, Any]] = []
    for key, payload in payloads_by_key.items():
        tpl_name = str(payload["name"])
        if tpl_name in existing:
            results.append(
                {
                    "key": key,
                    "name": tpl_name,
                    "action": "skipped_existing",
                    "meta_status": existing[tpl_name],
                }
            )
            continue

        try:
            created = _create_meta_template(
                api_base_url=settings.WHATSAPP_API_BASE_URL,
                api_version=settings.WHATSAPP_API_VERSION,
                waba_id=waba_id,
                access_token=access_token,
                creation_payload=payload,
            )
            results.append(
                {
                    "key": key,
                    "name": tpl_name,
                    "action": "created",
                    "response": created,
                }
            )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            print(
                f"ERRORE HTTP creazione template '{tpl_name}' ({exc.code}): {detail}",
                file=sys.stderr,
            )
            return 1

    print(json.dumps({"mode": "apply", "results": results}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
