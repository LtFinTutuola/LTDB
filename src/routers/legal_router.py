"""
src/routers/legal_router.py
---------------------------
Dedicated public router for GDPR & Meta WhatsApp Business legal documents.
Completely separated from protected API and internal SPA frontend routers:
- Never requires authentication or cookies.
- Never triggers LoginRedirect or HTTP redirects.
- Serves standalone HTML single-page documents directly at HTTP 200 OK.

Public endpoints:
- GET /legal/privacy-policy
- GET /legal/data-deletion
- GET /legal/terms-of-service
"""
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from src.services import legal_service

router = APIRouter(tags=["Public Legal"])

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


@router.get(
    legal_service.PRIVACY_POLICY_PATH,
    response_class=HTMLResponse,
    include_in_schema=False,
)
def privacy_policy_page(request: Request):
    """Public Privacy Policy single page (GDPR Art. 13/14) for Meta App Review and customers."""
    context = legal_service.build_privacy_policy_context()
    return _templates.TemplateResponse(
        request=request,
        name="legal/privacy_policy.html",
        context=context,
        status_code=200,
    )


@router.get(
    legal_service.DATA_DELETION_PATH,
    response_class=HTMLResponse,
    include_in_schema=False,
)
def data_deletion_page(request: Request):
    """Public User Data Deletion instructions single page (GDPR Art. 17) for Meta App Review and customers."""
    context = legal_service.build_data_deletion_context()
    return _templates.TemplateResponse(
        request=request,
        name="legal/data_deletion.html",
        context=context,
        status_code=200,
    )


@router.get(
    legal_service.TERMS_OF_SERVICE_PATH,
    response_class=HTMLResponse,
    include_in_schema=False,
)
def terms_of_service_page(request: Request):
    """Public Terms of Service single page for Meta App Review and Loyalty Program members."""
    context = legal_service.build_terms_of_service_context()
    return _templates.TemplateResponse(
        request=request,
        name="legal/terms_of_service.html",
        context=context,
        status_code=200,
    )

