"""WineBot-owned CRE sensors, actuators and protectors (SAP) projection.

All endpoints are GET-only and inherit the server's ordinary API key
authorization, including observer-only keys.  They delegate no authority.
"""

from fastapi import APIRouter

from api.core import cre_contract, wininspect

router = APIRouter(prefix="/cre", tags=["cre"])


@router.get("/capabilities")
def capabilities():
    """Finite versioned inventory, explicitly including missing protectors."""
    return cre_contract.capabilities(wininspect.provider_status())


@router.get("/snapshot")
def snapshot():
    """Bounded current process vantage, not a durable or independent witness."""
    return cre_contract.snapshot(wininspect.provider_status())
