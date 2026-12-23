"""api.location (split from the original main.py)."""

from fastapi import Request, Depends
from fastapi.responses import JSONResponse
import requests
from datetime import timezone
from app.api.privacy import (
    _CoarseCoords,
    _client_ip,
)
from app.core.security import (
    _db,
    require_auth,
)
from app.core.config import (
    _http,
    logger,
)
from app.utils.url_safety import (
    _is_public_ip,
)
from app.services.files import (
    app,
)
from app.core.application import (
    limiter,
)


def _reverse_geocode(lat: float, lng: float) -> dict:
    """
    Convert rounded coordinates to city/region/country/timezone.
    Uses the free Open-Meteo geocoding + timezone API — no key needed.
    Raw coords are discarded after this call completes.
    """
    try:
        # Step 1: Get timezone from coordinates (Open-Meteo)
        tz_url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lng}&timezone=auto&forecast_days=0"
        )
        tz_resp = _http.get(tz_url, timeout=5)
        timezone = "UTC"
        if tz_resp.status_code == 200:
            tz_data = tz_resp.json()
            timezone = tz_data.get("timezone", "UTC")

        # Step 2: Reverse geocode to city/region/country (Nominatim)
        nominatim_url = (
            f"https://nominatim.openstreetmap.org/reverse"
            f"?lat={lat}&lon={lng}&format=json&zoom=10&addressdetails=1"
        )
        headers = {"User-Agent": "CaturaAI/1.0 (privacy-safe location metadata)"}
        geo_resp = _http.get(nominatim_url, timeout=5, headers=headers)

        country, region, city = "", "", ""
        if geo_resp.status_code == 200:
            geo = geo_resp.json()
            addr = geo.get("address", {})
            country = addr.get("country", "")
            region = addr.get("state", addr.get("region", ""))
            city = (
                addr.get("city")
                or addr.get("town")
                or addr.get("village")
                or addr.get("municipality")
                or ""
            )

        # Derive locale from country code (simple mapping for common cases)
        country_code = (
            geo_resp.json().get("address", {}).get("country_code", "").upper()
            if geo_resp.status_code == 200
            else ""
        )
        locale_map = {
            "IN": "en-IN",
            "US": "en-US",
            "GB": "en-GB",
            "AU": "en-AU",
            "CA": "en-CA",
            "DE": "de-DE",
            "FR": "fr-FR",
            "JP": "ja-JP",
            "CN": "zh-CN",
            "BR": "pt-BR",
            "ES": "es-ES",
            "IT": "it-IT",
        }
        locale = locale_map.get(
            country_code, f"en-{country_code}" if country_code else "en"
        )

        # Return ONLY the safe fields — raw coords never leave this function
        return {
            "country": country,
            "region": region,
            "city": city,
            "timezone": timezone,
            "locale": locale,
        }
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        logger.info(f"[Location] Reverse geocode failed: {e}")
        return {"timezone": "UTC", "locale": "en"}


@app.post("/api/location-metadata")
@limiter.limit("20/minute")
async def location_metadata_from_coords(
    request: Request, body: _CoarseCoords, auth: dict = Depends(require_auth)
):
    """
    Accepts coarse (2 d.p.) coordinates from the frontend.
    Returns city/region/timezone. Raw coords are NEVER stored.
    Only called when the user has enabled the location toggle.
    """
    import math

    if not (math.isfinite(body.coarse_lat) and math.isfinite(body.coarse_lng)):
        return JSONResponse({"error": "Invalid coordinates"}, status_code=400)
    # Clamp to valid ranges just in case
    lat = max(-90.0, min(90.0, round(body.coarse_lat, 2)))
    lng = max(-180.0, min(180.0, round(body.coarse_lng, 2)))

    # _reverse_geocode makes two blocking `requests.get` calls (Open-Meteo +
    # Nominatim); run it off the event loop so it doesn't stall other
    # requests for the ~1-2s round trip.
    meta = await _db(_reverse_geocode, lat, lng)
    # lat/lng are now local variables going out of scope — not persisted
    return JSONResponse(content=meta)


@app.get("/api/location-metadata/ip")
@limiter.limit("10/minute")
async def location_metadata_from_ip(
    request: Request, auth: dict = Depends(require_auth)
):
    """
    Fallback: derive approximate location from the client IP (ipapi.co, HTTPS).
    Returns city/region/timezone only. No coordinates returned.
    (Was ip-api.com over plain HTTP — that service only offers HTTPS on its paid
    plan, so the lookup now uses ipapi.co, which the app already relied on.)
    """
    default_meta = {
        "timezone": "Asia/Kolkata",  # safe default for Catura's primary user base
        "locale": "en-IN",
        "country": "India",
        "region": "",
        "city": "",
    }
    try:
        client_ip = _client_ip(request)
        # Skip loopback / private / unknown addresses
        if not client_ip or not _is_public_ip(client_ip):
            return JSONResponse(content=default_meta)

        ip_resp = await _db(_http.get, f"https://ipapi.co/{client_ip}/json/", timeout=5)
        if ip_resp.status_code == 200:
            d = ip_resp.json()
            if not d.get("error"):
                cc = (d.get("country_code") or "").upper()
                locale_map = {"IN": "en-IN", "US": "en-US", "GB": "en-GB"}
                return JSONResponse(
                    content={
                        "country": d.get("country_name", "") or "",
                        "region": d.get("region", "") or "",
                        "city": d.get("city", "") or "",
                        "timezone": d.get("timezone") or "UTC",
                        "locale": locale_map.get(cc, "en"),
                    }
                )
    except (requests.exceptions.RequestException, ValueError, KeyError) as e:
        logger.info(f"[Location] IP fallback failed: {e}")

    return JSONResponse(content={"timezone": "UTC", "locale": "en"})
