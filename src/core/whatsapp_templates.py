"""
src/core/whatsapp_templates.py
------------------------------
Central repository loader, validator, and renderer for WhatsApp message templates
defined in `src/whatsapp_templates.yaml`.
"""
import copy
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
import yaml

_NAMED_PLACEHOLDER_RE = re.compile(r"\{\{([a-z_][a-z0-9_]*)\}\}")
_DEFAULT_TEMPLATES_PATH = Path(__file__).resolve().parent.parent / "whatsapp_templates.yaml"

_cached_templates_data: Optional[Dict[str, Any]] = None
_cached_templates_path: Optional[Path] = None


class TemplateRenderError(ValueError):
    """Raised when a WhatsApp template definition or render call violates schema or Meta limits."""

    pass


def _validate_template_catalog(data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise TemplateRenderError("Il file whatsapp_templates.yaml deve contenere una mappa YAML.")

    templates = data.get("templates")
    if not isinstance(templates, dict) or not templates:
        raise TemplateRenderError("La sezione 'templates' in whatsapp_templates.yaml è mancante o vuota.")

    for key, spec in templates.items():
        if not isinstance(spec, dict):
            raise TemplateRenderError(f"Definizione template non valida per '{key}'.")
        kind = spec.get("kind")
        if kind not in ("meta_template", "interactive_buttons", "text"):
            raise TemplateRenderError(
                f"Tipo template non supportato per '{key}': '{kind}'."
            )
        params = spec.get("params", [])
        if not isinstance(params, list) or not all(isinstance(p, str) for p in params):
            raise TemplateRenderError(f"Il campo 'params' del template '{key}' deve essere una lista di stringhe.")

        if kind == "text":
            body = spec.get("body")
            if not isinstance(body, str) or not body.strip():
                raise TemplateRenderError(f"Il template testuale '{key}' deve definire un 'body' non vuoto.")
        else:
            send_obj = spec.get("send")
            if not isinstance(send_obj, dict):
                raise TemplateRenderError(f"Il template '{key}' deve definire un oggetto 'send'.")

        if kind == "interactive_buttons":
            btn_tpl = spec.get("button_template")
            if not isinstance(btn_tpl, dict):
                raise TemplateRenderError(
                    f"Il template interattivo '{key}' deve definire 'button_template'."
                )
            max_btns = int(spec.get("max_buttons", 3))
            if not (1 <= max_btns <= 3):
                raise TemplateRenderError(
                    f"Il template '{key}' specifica max_buttons={max_btns} (limite Meta: 1..3)."
                )

        if spec.get("registration") == "managed":
            creation = spec.get("meta_creation")
            if not isinstance(creation, dict) or not creation.get("name") or not creation.get("components"):
                raise TemplateRenderError(
                    f"Il template gestito '{key}' deve definire una sezione 'meta_creation' completa."
                )
            for comp in creation.get("components", []):
                if isinstance(comp, dict) and comp.get("type") == "BODY":
                    txt = str(comp.get("text") or "")
                    if len(txt) > 1024:
                        raise TemplateRenderError(
                            f"Il BODY di meta_creation per '{key}' supera i 1024 caratteri."
                        )
                if isinstance(comp, dict) and comp.get("type") == "BUTTONS":
                    btns = comp.get("buttons") or []
                    if len(btns) > 3:
                        raise TemplateRenderError(
                            f"meta_creation per '{key}' definisce più di 3 pulsanti Quick Reply."
                        )
                    for b in btns:
                        b_txt = str(b.get("text") or "")
                        if not b_txt or len(b_txt) > 20:
                            raise TemplateRenderError(
                                f"Il testo del pulsante '{b_txt}' in '{key}' deve avere tra 1 e 20 caratteri."
                            )

    return data


def load_templates(path: Optional[Path] = None, force_reload: bool = False) -> Dict[str, Any]:
    """Loads, validates, and caches `whatsapp_templates.yaml`."""
    global _cached_templates_data, _cached_templates_path

    target_path = path or _DEFAULT_TEMPLATES_PATH
    if (
        not force_reload
        and _cached_templates_data is not None
        and _cached_templates_path == target_path
    ):
        return _cached_templates_data

    if not target_path.exists():
        raise TemplateRenderError(f"File template WhatsApp non trovato: {target_path}")

    with open(target_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    validated = _validate_template_catalog(raw)
    if path is None:
        _cached_templates_data = validated
        _cached_templates_path = target_path
    return validated


def _substitute_obj(node: Any, context: Dict[str, str], template_key: str) -> Any:
    """Recursively substitutes `{{named_var}}` placeholders without touching positional `{{1}}`."""
    if isinstance(node, str):
        def _repl(match: re.Match) -> str:
            var_name = match.group(1)
            if var_name not in context:
                raise TemplateRenderError(
                    f"Variabile obbligatoria '{{{{{var_name}}}}}' mancante nel rendering del template '{template_key}'."
                )
            val = context[var_name]
            if val is None:
                raise TemplateRenderError(
                    f"Variabile '{{{{{var_name}}}}}' nulla nel rendering del template '{template_key}'."
                )
            return str(val)

        rendered = _NAMED_PLACEHOLDER_RE.sub(_repl, node)
        leftover = _NAMED_PLACEHOLDER_RE.search(rendered)
        if leftover:
            raise TemplateRenderError(
                f"Segnaposto non risolto '{{{{{leftover.group(1)}}}}}' nel template '{template_key}'."
            )
        return rendered

    if isinstance(node, list):
        return [_substitute_obj(item, context, template_key) for item in node]

    if isinstance(node, dict):
        return {k: _substitute_obj(v, context, template_key) for k, v in node.items()}

    return node


def render(
    key: str,
    to: str,
    variables: Optional[Dict[str, Any]] = None,
    dynamic_buttons: Optional[List[Dict[str, Any]]] = None,
    templates_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Renders a WhatsApp Cloud API `/messages` JSON payload from `whatsapp_templates.yaml`
    and validates all Meta structural limits (button count, 20-char titles, body/footer length).
    """
    if not to or not str(to).strip():
        raise TemplateRenderError("Destinatario 'to' mancante per il messaggio WhatsApp.")

    catalog = load_templates(path=templates_path)
    defaults = catalog.get("defaults") or {}
    templates = catalog["templates"]

    if key not in templates:
        raise TemplateRenderError(f"Template WhatsApp sconosciuto: '{key}'.")

    spec = templates[key]
    kind = spec["kind"]
    declared_params = spec.get("params") or []
    vars_dict = dict(variables or {})

    missing = [p for p in declared_params if p not in vars_dict or vars_dict[p] is None]
    if missing:
        raise TemplateRenderError(
            f"Parametri mancanti per il template '{key}': {', '.join(missing)}."
        )

    ctx: Dict[str, str] = {
        "to": str(to).strip(),
        "language": str(vars_dict.get("language") or defaults.get("language") or "it"),
        "business_name": str(defaults.get("business_name") or "La Triestina"),
    }
    if "template_name" in vars_dict and vars_dict["template_name"] is not None:
        ctx["template_name"] = str(vars_dict["template_name"]).strip()

    for k, v in vars_dict.items():
        if v is not None:
            ctx[str(k)] = str(v)

    if kind == "text":
        rendered_body = _substitute_obj(spec["body"], ctx, key)
        if not rendered_body.strip() or len(rendered_body) > 4096:
            raise TemplateRenderError(
                f"Testo del messaggio '{key}' vuoto o oltre il limite di 4096 caratteri."
            )
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": ctx["to"],
            "type": "text",
            "text": {"body": rendered_body},
        }

    if kind == "meta_template":
        payload = _substitute_obj(copy.deepcopy(spec["send"]), ctx, key)
        return payload

    if kind == "interactive_buttons":
        max_buttons = int(spec.get("max_buttons", 3))
        if not dynamic_buttons or not isinstance(dynamic_buttons, list):
            raise TemplateRenderError(
                f"Il template interattivo '{key}' richiede almeno 1 pulsante in dynamic_buttons."
            )
        if len(dynamic_buttons) > max_buttons:
            raise TemplateRenderError(
                f"Il template '{key}' accetta al massimo {max_buttons} pulsanti (ricevuti: {len(dynamic_buttons)})."
            )

        btn_tpl = spec["button_template"]
        rendered_buttons: List[Dict[str, Any]] = []
        seen_titles: set[str] = set()
        seen_ids: set[str] = set()

        for btn_vars in dynamic_buttons:
            if not isinstance(btn_vars, dict):
                raise TemplateRenderError(f"Definizione pulsante non valida in '{key}'.")
            btn_ctx = {**ctx, **{str(bk): str(bv) for bk, bv in btn_vars.items() if bv is not None}}
            btn_obj = _substitute_obj(copy.deepcopy(btn_tpl), btn_ctx, key)
            reply_obj = btn_obj.get("reply") if isinstance(btn_obj, dict) else None
            if not isinstance(reply_obj, dict):
                raise TemplateRenderError(f"Struttura reply non valida nel pulsante di '{key}'.")

            btn_id = str(reply_obj.get("id") or "").strip()
            btn_title = str(reply_obj.get("title") or "").strip()

            if not btn_id or len(btn_id) > 256:
                raise TemplateRenderError(
                    f"ID pulsante non valido o oltre 256 caratteri in '{key}': '{btn_id}'."
                )
            if not btn_title or len(btn_title) > 20:
                raise TemplateRenderError(
                    f"Titolo pulsante '{btn_title}' in '{key}' non rispetta il limite Meta (1..20 caratteri, len={len(btn_title)})."
                )
            if btn_title in seen_titles:
                raise TemplateRenderError(
                    f"Titolo pulsante duplicato '{btn_title}' nel messaggio '{key}'."
                )
            if btn_id in seen_ids:
                raise TemplateRenderError(
                    f"ID pulsante duplicato '{btn_id}' nel messaggio '{key}'."
                )

            seen_titles.add(btn_title)
            seen_ids.add(btn_id)
            rendered_buttons.append(btn_obj)

        send_copy = copy.deepcopy(spec["send"])
        send_copy["interactive"]["action"]["buttons"] = []
        payload = _substitute_obj(send_copy, ctx, key)
        payload["interactive"]["action"]["buttons"] = rendered_buttons

        body_text = str(payload["interactive"].get("body", {}).get("text") or "")
        if not body_text or len(body_text) > 1024:
            raise TemplateRenderError(
                f"Il body interattivo di '{key}' deve avere tra 1 e 1024 caratteri (len={len(body_text)})."
            )
        footer_text = payload["interactive"].get("footer", {}).get("text")
        if footer_text is not None and len(str(footer_text)) > 60:
            raise TemplateRenderError(
                f"Il footer interattivo di '{key}' supera i 60 caratteri."
            )

        return payload

    raise TemplateRenderError(f"Tipo template non gestito: '{kind}'.")


def render_meta_creation(key: str, templates_path: Optional[Path] = None) -> Dict[str, Any]:
    """Returns the validated Meta Graph API `POST /{WABA_ID}/message_templates` creation payload."""
    catalog = load_templates(path=templates_path)
    templates = catalog["templates"]
    if key not in templates:
        raise TemplateRenderError(f"Template WhatsApp sconosciuto: '{key}'.")
    spec = templates[key]
    if spec.get("registration") != "managed" or "meta_creation" not in spec:
        raise TemplateRenderError(
            f"Il template '{key}' non dispone di una sezione 'meta_creation' gestita."
        )
    return copy.deepcopy(spec["meta_creation"])


def list_managed_templates(templates_path: Optional[Path] = None) -> List[str]:
    """Returns the keys of all templates marked with `registration: managed`."""
    catalog = load_templates(path=templates_path)
    return [
        k
        for k, spec in catalog["templates"].items()
        if isinstance(spec, dict) and spec.get("registration") == "managed"
    ]
