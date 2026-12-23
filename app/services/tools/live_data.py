"""services.tools.live_data (split from the original main.py)."""
import requests
import re
from datetime import datetime, timezone
from app.core.security import (
    ALPHAVANTAGE_KEY,
    CRICAPI_KEY,
    NEWSDATA_API_KEY,
    OPENWEATHER_API_KEY,
)
from app.core.config import (
    _http,
    _log_unexpected,
    logger,
)
from app.services.tools.search import (
    tool_web_search,
)


# ── Comprehensive location → IANA timezone mapping ──────────────────────────
TIMEZONE_MAP: dict[str, str] = {
    # ── INDIA (default + states/cities) ─────────────────────────────────────
    "india": "Asia/Kolkata",
    "indian": "Asia/Kolkata",
    "ist": "Asia/Kolkata",
    "kolkata": "Asia/Kolkata",
    "calcutta": "Asia/Kolkata",
    "mumbai": "Asia/Kolkata",
    "bombay": "Asia/Kolkata",
    "delhi": "Asia/Kolkata",
    "new delhi": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata",
    "bengaluru": "Asia/Kolkata",
    "chennai": "Asia/Kolkata",
    "madras": "Asia/Kolkata",
    "hyderabad": "Asia/Kolkata",
    "pune": "Asia/Kolkata",
    "ahmedabad": "Asia/Kolkata",
    "jaipur": "Asia/Kolkata",
    "lucknow": "Asia/Kolkata",
    "kanpur": "Asia/Kolkata",
    "nagpur": "Asia/Kolkata",
    "indore": "Asia/Kolkata",
    "bhopal": "Asia/Kolkata",
    "patna": "Asia/Kolkata",
    "vadodara": "Asia/Kolkata",
    "ludhiana": "Asia/Kolkata",
    "agra": "Asia/Kolkata",
    "nashik": "Asia/Kolkata",
    "surat": "Asia/Kolkata",
    "varanasi": "Asia/Kolkata",
    "siliguri": "Asia/Kolkata",
    "guwahati": "Asia/Kolkata",
    "bhubaneswar": "Asia/Kolkata",
    "thiruvananthapuram": "Asia/Kolkata",
    "kochi": "Asia/Kolkata",
    "coimbatore": "Asia/Kolkata",
    "visakhapatnam": "Asia/Kolkata",
    "vijayawada": "Asia/Kolkata",
    "chandigarh": "Asia/Kolkata",
    "amritsar": "Asia/Kolkata",
    "ranchi": "Asia/Kolkata",
    "raipur": "Asia/Kolkata",
    "goa": "Asia/Kolkata",
    "panaji": "Asia/Kolkata",
    "jammu": "Asia/Kolkata",
    "srinagar": "Asia/Kolkata",
    "shimla": "Asia/Kolkata",
    "dehradun": "Asia/Kolkata",
    "imphal": "Asia/Kolkata",
    "aizawl": "Asia/Kolkata",
    "shillong": "Asia/Kolkata",
    "kohima": "Asia/Kolkata",
    "itanagar": "Asia/Kolkata",
    "agartala": "Asia/Kolkata",
    "gangtok": "Asia/Kolkata",
    "dispur": "Asia/Kolkata",
    # Indian states
    "maharashtra": "Asia/Kolkata",
    "karnataka": "Asia/Kolkata",
    "tamil nadu": "Asia/Kolkata",
    "telangana": "Asia/Kolkata",
    "andhra pradesh": "Asia/Kolkata",
    "kerala": "Asia/Kolkata",
    "gujarat": "Asia/Kolkata",
    "rajasthan": "Asia/Kolkata",
    "uttar pradesh": "Asia/Kolkata",
    "madhya pradesh": "Asia/Kolkata",
    "bihar": "Asia/Kolkata",
    "west bengal": "Asia/Kolkata",
    "odisha": "Asia/Kolkata",
    "jharkhand": "Asia/Kolkata",
    "haryana": "Asia/Kolkata",
    "punjab": "Asia/Kolkata",
    "himachal pradesh": "Asia/Kolkata",
    "uttarakhand": "Asia/Kolkata",
    "chhattisgarh": "Asia/Kolkata",
    "assam": "Asia/Kolkata",
    "tripura": "Asia/Kolkata",
    "meghalaya": "Asia/Kolkata",
    "manipur": "Asia/Kolkata",
    "mizoram": "Asia/Kolkata",
    "nagaland": "Asia/Kolkata",
    "arunachal pradesh": "Asia/Kolkata",
    "sikkim": "Asia/Kolkata",
    # ── ASIA ──────────────────────────────────────────────────────────────────
    "pakistan": "Asia/Karachi",
    "karachi": "Asia/Karachi",
    "lahore": "Asia/Karachi",
    "islamabad": "Asia/Karachi",
    "bangladesh": "Asia/Dhaka",
    "dhaka": "Asia/Dhaka",
    "sri lanka": "Asia/Colombo",
    "colombo": "Asia/Colombo",
    "nepal": "Asia/Kathmandu",
    "kathmandu": "Asia/Kathmandu",
    "bhutan": "Asia/Thimphu",
    "thimphu": "Asia/Thimphu",
    "myanmar": "Asia/Yangon",
    "yangon": "Asia/Yangon",
    "rangoon": "Asia/Yangon",
    "thailand": "Asia/Bangkok",
    "bangkok": "Asia/Bangkok",
    "vietnam": "Asia/Ho_Chi_Minh",
    "ho chi minh": "Asia/Ho_Chi_Minh",
    "hanoi": "Asia/Bangkok",
    "cambodia": "Asia/Phnom_Penh",
    "phnom penh": "Asia/Phnom_Penh",
    "laos": "Asia/Vientiane",
    "vientiane": "Asia/Vientiane",
    "malaysia": "Asia/Kuala_Lumpur",
    "kuala lumpur": "Asia/Kuala_Lumpur",
    "singapore": "Asia/Singapore",
    "indonesia": "Asia/Jakarta",
    "jakarta": "Asia/Jakarta",
    "bali": "Asia/Makassar",
    "philippines": "Asia/Manila",
    "manila": "Asia/Manila",
    "china": "Asia/Shanghai",
    "beijing": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai",
    "hong kong": "Asia/Hong_Kong",
    "taiwan": "Asia/Taipei",
    "taipei": "Asia/Taipei",
    "japan": "Asia/Tokyo",
    "tokyo": "Asia/Tokyo",
    "osaka": "Asia/Tokyo",
    "south korea": "Asia/Seoul",
    "korea": "Asia/Seoul",
    "seoul": "Asia/Seoul",
    "north korea": "Asia/Pyongyang",
    "pyongyang": "Asia/Pyongyang",
    "mongolia": "Asia/Ulaanbaatar",
    "ulaanbaatar": "Asia/Ulaanbaatar",
    "afghanistan": "Asia/Kabul",
    "kabul": "Asia/Kabul",
    "iran": "Asia/Tehran",
    "tehran": "Asia/Tehran",
    "iraq": "Asia/Baghdad",
    "baghdad": "Asia/Baghdad",
    "saudi arabia": "Asia/Riyadh",
    "riyadh": "Asia/Riyadh",
    "uae": "Asia/Dubai",
    "dubai": "Asia/Dubai",
    "abu dhabi": "Asia/Dubai",
    "sharjah": "Asia/Dubai",
    "qatar": "Asia/Qatar",
    "doha": "Asia/Qatar",
    "bahrain": "Asia/Bahrain",
    "manama": "Asia/Bahrain",
    "kuwait": "Asia/Kuwait",
    "kuwait city": "Asia/Kuwait",
    "oman": "Asia/Muscat",
    "muscat": "Asia/Muscat",
    "yemen": "Asia/Aden",
    "aden": "Asia/Aden",
    "sanaa": "Asia/Aden",
    "jordan": "Asia/Amman",
    "amman": "Asia/Amman",
    "israel": "Asia/Jerusalem",
    "jerusalem": "Asia/Jerusalem",
    "tel aviv": "Asia/Jerusalem",
    "lebanon": "Asia/Beirut",
    "beirut": "Asia/Beirut",
    "syria": "Asia/Damascus",
    "damascus": "Asia/Damascus",
    "turkey": "Europe/Istanbul",
    "istanbul": "Europe/Istanbul",
    "ankara": "Europe/Istanbul",
    "azerbaijan": "Asia/Baku",
    "baku": "Asia/Baku",
    "georgia": "Asia/Tbilisi",
    "tbilisi": "Asia/Tbilisi",
    "armenia": "Asia/Yerevan",
    "yerevan": "Asia/Yerevan",
    "kazakhstan": "Asia/Almaty",
    "almaty": "Asia/Almaty",
    "uzbekistan": "Asia/Tashkent",
    "tashkent": "Asia/Tashkent",
    "kyrgyzstan": "Asia/Bishkek",
    "bishkek": "Asia/Bishkek",
    "tajikistan": "Asia/Dushanbe",
    "dushanbe": "Asia/Dushanbe",
    "turkmenistan": "Asia/Ashgabat",
    "ashgabat": "Asia/Ashgabat",
    # ── EUROPE ────────────────────────────────────────────────────────────────
    "uk": "Europe/London",
    "united kingdom": "Europe/London",
    "england": "Europe/London",
    "london": "Europe/London",
    "scotland": "Europe/London",
    "wales": "Europe/London",
    "ireland": "Europe/Dublin",
    "dublin": "Europe/Dublin",
    "france": "Europe/Paris",
    "paris": "Europe/Paris",
    "germany": "Europe/Berlin",
    "berlin": "Europe/Berlin",
    "frankfurt": "Europe/Berlin",
    "munich": "Europe/Berlin",
    "italy": "Europe/Rome",
    "rome": "Europe/Rome",
    "milan": "Europe/Rome",
    "spain": "Europe/Madrid",
    "madrid": "Europe/Madrid",
    "barcelona": "Europe/Madrid",
    "portugal": "Europe/Lisbon",
    "lisbon": "Europe/Lisbon",
    "netherlands": "Europe/Amsterdam",
    "amsterdam": "Europe/Amsterdam",
    "belgium": "Europe/Brussels",
    "brussels": "Europe/Brussels",
    "switzerland": "Europe/Zurich",
    "zurich": "Europe/Zurich",
    "geneva": "Europe/Zurich",
    "austria": "Europe/Vienna",
    "vienna": "Europe/Vienna",
    "sweden": "Europe/Stockholm",
    "stockholm": "Europe/Stockholm",
    "norway": "Europe/Oslo",
    "oslo": "Europe/Oslo",
    "denmark": "Europe/Copenhagen",
    "copenhagen": "Europe/Copenhagen",
    "finland": "Europe/Helsinki",
    "helsinki": "Europe/Helsinki",
    "poland": "Europe/Warsaw",
    "warsaw": "Europe/Warsaw",
    "czech republic": "Europe/Prague",
    "czechia": "Europe/Prague",
    "prague": "Europe/Prague",
    "hungary": "Europe/Budapest",
    "budapest": "Europe/Budapest",
    "romania": "Europe/Bucharest",
    "bucharest": "Europe/Bucharest",
    "bulgaria": "Europe/Sofia",
    "sofia": "Europe/Sofia",
    "greece": "Europe/Athens",
    "athens": "Europe/Athens",
    "russia": "Europe/Moscow",
    "moscow": "Europe/Moscow",
    "saint petersburg": "Europe/Moscow",
    "ukraine": "Europe/Kiev",
    "kyiv": "Europe/Kiev",
    "kiev": "Europe/Kiev",
    "serbia": "Europe/Belgrade",
    "belgrade": "Europe/Belgrade",
    "croatia": "Europe/Zagreb",
    "zagreb": "Europe/Zagreb",
    "slovenia": "Europe/Ljubljana",
    "ljubljana": "Europe/Ljubljana",
    "slovakia": "Europe/Bratislava",
    "bratislava": "Europe/Bratislava",
    "estonia": "Europe/Tallinn",
    "tallinn": "Europe/Tallinn",
    "latvia": "Europe/Riga",
    "riga": "Europe/Riga",
    "lithuania": "Europe/Vilnius",
    "vilnius": "Europe/Vilnius",
    "iceland": "Atlantic/Reykjavik",
    "reykjavik": "Atlantic/Reykjavik",
    "luxembourg": "Europe/Luxembourg",
    "malta": "Europe/Malta",
    "cyprus": "Asia/Nicosia",
    "nicosia": "Asia/Nicosia",
    # ── AFRICA ────────────────────────────────────────────────────────────────
    "nigeria": "Africa/Lagos",
    "lagos": "Africa/Lagos",
    "abuja": "Africa/Lagos",
    "egypt": "Africa/Cairo",
    "cairo": "Africa/Cairo",
    "south africa": "Africa/Johannesburg",
    "johannesburg": "Africa/Johannesburg",
    "cape town": "Africa/Johannesburg",
    "kenya": "Africa/Nairobi",
    "nairobi": "Africa/Nairobi",
    "ethiopia": "Africa/Addis_Ababa",
    "addis ababa": "Africa/Addis_Ababa",
    "ghana": "Africa/Accra",
    "accra": "Africa/Accra",
    "tanzania": "Africa/Dar_es_Salaam",
    "dar es salaam": "Africa/Dar_es_Salaam",
    "uganda": "Africa/Kampala",
    "kampala": "Africa/Kampala",
    "morocco": "Africa/Casablanca",
    "casablanca": "Africa/Casablanca",
    "algiers": "Africa/Algiers",
    "algeria": "Africa/Algiers",
    "tunisia": "Africa/Tunis",
    "tunis": "Africa/Tunis",
    "libya": "Africa/Tripoli",
    "tripoli": "Africa/Tripoli",
    "sudan": "Africa/Khartoum",
    "khartoum": "Africa/Khartoum",
    "zimbabwe": "Africa/Harare",
    "harare": "Africa/Harare",
    "zambia": "Africa/Lusaka",
    "lusaka": "Africa/Lusaka",
    "angola": "Africa/Luanda",
    "luanda": "Africa/Luanda",
    "cameroon": "Africa/Douala",
    "douala": "Africa/Douala",
    "senegal": "Africa/Dakar",
    "dakar": "Africa/Dakar",
    # ── AMERICAS ──────────────────────────────────────────────────────────────
    "usa": "America/New_York",
    "us": "America/New_York",
    "united states": "America/New_York",
    "america": "America/New_York",
    "new york": "America/New_York",
    "nyc": "America/New_York",
    "boston": "America/New_York",
    "miami": "America/New_York",
    "washington": "America/New_York",
    "dc": "America/New_York",
    "chicago": "America/Chicago",
    "houston": "America/Chicago",
    "dallas": "America/Chicago",
    "denver": "America/Denver",
    "los angeles": "America/Los_Angeles",
    "la": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles",
    "las vegas": "America/Los_Angeles",
    "phoenix": "America/Phoenix",
    "alaska": "America/Anchorage",
    "anchorage": "America/Anchorage",
    "hawaii": "Pacific/Honolulu",
    "honolulu": "Pacific/Honolulu",
    "canada": "America/Toronto",
    "toronto": "America/Toronto",
    "vancouver": "America/Vancouver",
    "montreal": "America/Toronto",
    "calgary": "America/Edmonton",
    "mexico": "America/Mexico_City",
    "mexico city": "America/Mexico_City",
    "brazil": "America/Sao_Paulo",
    "sao paulo": "America/Sao_Paulo",
    "brasilia": "America/Sao_Paulo",
    "rio": "America/Sao_Paulo",
    "rio de janeiro": "America/Sao_Paulo",
    "argentina": "America/Argentina/Buenos_Aires",
    "buenos aires": "America/Argentina/Buenos_Aires",
    "chile": "America/Santiago",
    "santiago": "America/Santiago",
    "colombia": "America/Bogota",
    "bogota": "America/Bogota",
    "peru": "America/Lima",
    "lima": "America/Lima",
    "venezuela": "America/Caracas",
    "caracas": "America/Caracas",
    "ecuador": "America/Guayaquil",
    "quito": "America/Guayaquil",
    "cuba": "America/Havana",
    "havana": "America/Havana",
    "jamaica": "America/Jamaica",
    "kingston": "America/Jamaica",
    # ── OCEANIA ───────────────────────────────────────────────────────────────
    "australia": "Australia/Sydney",
    "sydney": "Australia/Sydney",
    "melbourne": "Australia/Melbourne",
    "brisbane": "Australia/Brisbane",
    "perth": "Australia/Perth",
    "adelaide": "Australia/Adelaide",
    "new zealand": "Pacific/Auckland",
    "auckland": "Pacific/Auckland",
    "wellington": "Pacific/Auckland",
    "fiji": "Pacific/Fiji",
    "suva": "Pacific/Fiji",
    "papua new guinea": "Pacific/Port_Moresby",
    # ── UTC / GMT ──────────────────────────────────────────────────────────────
    "utc": "UTC",
    "gmt": "UTC",
    "greenwich": "UTC",
}


def tool_clock(prompt: str) -> dict:
    """
    Returns the exact current time (with seconds) for a detected location.
    Default: India (Asia/Kolkata / IST).
    Falls back gracefully if zoneinfo is unavailable.
    """
    from datetime import datetime

    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        try:
            from backports.zoneinfo import ZoneInfo
        except ImportError:
            ZoneInfo = None

    logger.info(f"🕐 [TOOL] clock | prompt_len={len(prompt)}")

    lower = prompt.lower()
    tz_key = "Asia/Kolkata"
    location = "India"

    # Try longest-match first so "new york" beats "york"
    best_match_len = 0
    for key, tz in TIMEZONE_MAP.items():
        if key in lower and len(key) > best_match_len:
            tz_key = tz
            location = key.title()
            best_match_len = len(key)

    try:
        if ZoneInfo:
            tz = ZoneInfo(tz_key)
            now = datetime.now(tz)
        else:
            import pytz

            tz = pytz.timezone(tz_key)
            now = datetime.now(tz)

        # UTC offset string e.g. "+05:30"
        offset_secs = int(now.utcoffset().total_seconds())
        sign = "+" if offset_secs >= 0 else "-"
        offset_secs = abs(offset_secs)
        offset_h, r = divmod(offset_secs, 3600)
        offset_m = r // 60
        utc_offset = f"{sign}{offset_h:02d}:{offset_m:02d}"

        # Abbrev from tzname
        tz_abbrev = now.strftime("%Z") or tz_key.split("/")[-1]

        result = {
            "tool": "clock",
            "location": location,
            "timezone": tz_key,
            "tz_abbrev": tz_abbrev,
            "utc_offset": utc_offset,
            "time_12h": now.strftime("%I:%M:%S %p"),
            "time_24h": now.strftime("%H:%M:%S"),
            "date": now.strftime("%A, %d %B %Y"),
            "day": now.strftime("%A"),
        }
        logger.info(f"✅ [TOOL] clock: {result['time_12h']} — {location} ({tz_key})")
        return result

    except (KeyError, ValueError, AttributeError) as e:
        logger.warning(f"⚠️ [TOOL] clock: unrecognized location/timezone: {e}")
        # Pure UTC fallback
        from datetime import timezone

        now = datetime.now(timezone.utc)
        return {
            "tool": "clock",
            "location": location,
            "timezone": "UTC",
            "tz_abbrev": "UTC",
            "utc_offset": "+00:00",
            "time_12h": now.strftime("%I:%M:%S %p"),
            "time_24h": now.strftime("%H:%M:%S"),
            "date": now.strftime("%A, %d %B %Y"),
            "day": now.strftime("%A"),
        }
    except Exception as e:
        _log_unexpected("TOOL clock", e)
        from datetime import timezone

        now = datetime.now(timezone.utc)
        return {
            "tool": "clock",
            "location": location,
            "timezone": "UTC",
            "tz_abbrev": "UTC",
            "utc_offset": "+00:00",
            "time_12h": now.strftime("%I:%M:%S %p"),
            "time_24h": now.strftime("%H:%M:%S"),
            "date": now.strftime("%A, %d %B %Y"),
            "day": now.strftime("%A"),
        }


# ============================================================
# ✅ TOOL: WEATHER
# Uses OpenWeatherMap free API
# ============================================================
def tool_weather(prompt: str) -> dict:
    """
    Extract city from prompt, call OpenWeatherMap, return formatted data.
    Falls back to DuckDuckGo search if API key not set.
    """
    logger.info(f"🌤️ [TOOL] weather | prompt_len={len(prompt)}")

    # Extract city name — heuristic
    city = None
    patterns = [
        r"weather (?:in|at|for|of) ([a-zA-Z\s]+)",
        r"temperature (?:in|at|of) ([a-zA-Z\s]+)",
        r"(?:in|at) ([A-Z][a-zA-Z\s]+) (?:weather|temperature|today)",
        r"([A-Z][a-zA-Z\s]+) weather",
        r"([A-Z][a-zA-Z]+) temperature",
    ]
    for pat in patterns:
        m = re.search(pat, prompt, re.IGNORECASE)
        if m:
            city = m.group(1).strip().rstrip("?.,!")
            break

    # Default to India if asking "temperature in India" broadly
    if not city:
        lower = prompt.lower()
        if "india" in lower:
            city = "New Delhi"
        elif "kolkata" in lower or "calcutta" in lower:
            city = "Kolkata"
        else:
            city = "Mumbai"  # safe default

    if not OPENWEATHER_API_KEY:
        # Fallback: DuckDuckGo search
        logger.warning("⚠️ [TOOL] weather — no API key, falling back to web search")
        return tool_web_search(f"current weather {city} today temperature")

    try:
        url = f"https://api.openweathermap.org/data/2.5/weather?q={city}&appid={OPENWEATHER_API_KEY}&units=metric"
        resp = _http.get(url, timeout=8)
        data = resp.json()

        if resp.status_code != 200 or data.get("cod") != 200:
            logger.warning(f"⚠️ [TOOL] weather API error: {data.get('message')}")
            return tool_web_search(f"current weather {city} today")

        w = data["weather"][0]
        m = data["main"]
        wind = data.get("wind", {})
        city_name = data.get("name", city)
        country = data.get("sys", {}).get("country", "")

        result = {
            "tool": "weather",
            "city": f"{city_name}, {country}",
            "temperature": m["temp"],
            "feels_like": m["feels_like"],
            "condition": w["description"].title(),
            "humidity": m["humidity"],
            "wind_speed": wind.get("speed", "N/A"),
            "min_temp": m["temp_min"],
            "max_temp": m["temp_max"],
        }
        logger.info(f"✅ [TOOL] weather success: {result}")
        return result

    except (requests.exceptions.RequestException, KeyError, ValueError, TypeError) as e:
        logger.warning(
            f"⚠️ [TOOL] weather: expected failure, falling back to search: {e}"
        )
        return tool_web_search(f"current weather {city} today")
    except Exception as e:
        _log_unexpected("TOOL weather", e)
        return tool_web_search(f"current weather {city} today")


# ── Known Indian company → Yahoo Finance ticker (NSE .NS preferred) ──────────
# Ordered longest-match first to avoid partial hits (e.g. "hdfc bank" before "hdfc")
KNOWN_TICKERS: list[tuple[str, str, str]] = [
    # keyword (lowercase)          yahoo symbol      display name
    # ── Reliance group ──────────────────────────────────────────────────────
    ("reliance power", "RPOWER.NS", "Reliance Power"),
    ("reliance infrastructure", "RELINFRA.NS", "Reliance Infrastructure"),
    ("reliance capital", "RELCAPITAL.NS", "Reliance Capital"),
    ("reliance communications", "RCOM.NS", "Reliance Communications"),
    ("reliance industries", "RELIANCE.NS", "Reliance Industries"),
    ("reliance", "RELIANCE.NS", "Reliance Industries"),
    # ── Tata group ──────────────────────────────────────────────────────────
    ("tata consultancy", "TCS.NS", "Tata Consultancy Services"),
    ("tata steel", "TATASTEEL.NS", "Tata Steel"),
    ("tata motors", "TATAMOTORS.NS", "Tata Motors"),
    ("tata power", "TATAPOWER.NS", "Tata Power"),
    ("tata chemicals", "TATACHEM.NS", "Tata Chemicals"),
    ("tata consumer", "TATACONSUM.NS", "Tata Consumer Products"),
    ("tata elxsi", "TATAELXSI.NS", "Tata Elxsi"),
    ("tcs", "TCS.NS", "TCS"),
    ("tata", "TATAMOTORS.NS", "Tata Motors"),
    # ── Adani group ─────────────────────────────────────────────────────────
    ("adani power", "ADANIPOWER.NS", "Adani Power"),
    ("adani green", "ADANIGREEN.NS", "Adani Green Energy"),
    ("adani enterprises", "ADANIENT.NS", "Adani Enterprises"),
    ("adani ports", "ADANIPORTS.NS", "Adani Ports"),
    ("adani total", "ATGL.NS", "Adani Total Gas"),
    ("adani wilmar", "AWL.NS", "Adani Wilmar"),
    ("adani transmission", "ADANITRANS.NS", "Adani Transmission"),
    ("adani", "ADANIENT.NS", "Adani Enterprises"),
    # ── IT ──────────────────────────────────────────────────────────────────
    ("infosys", "INFY.NS", "Infosys"),
    ("wipro", "WIPRO.NS", "Wipro"),
    ("hcl technologies", "HCLTECH.NS", "HCL Technologies"),
    ("hcl tech", "HCLTECH.NS", "HCL Technologies"),
    ("tech mahindra", "TECHM.NS", "Tech Mahindra"),
    ("mphasis", "MPHASIS.NS", "Mphasis"),
    ("ltimindtree", "LTIM.NS", "LTIMindtree"),
    ("l&t technology", "LTTS.NS", "L&T Technology Services"),
    ("persistent", "PERSISTENT.NS", "Persistent Systems"),
    ("coforge", "COFORGE.NS", "Coforge"),
    ("zensar", "ZENSARTECH.NS", "Zensar Technologies"),
    ("cyient", "CYIENT.NS", "Cyient"),
    # ── Banking ─────────────────────────────────────────────────────────────
    ("hdfc bank", "HDFCBANK.NS", "HDFC Bank"),
    ("hdfc life", "HDFCLIFE.NS", "HDFC Life"),
    ("hdfc amc", "HDFCAMC.NS", "HDFC AMC"),
    ("hdfc", "HDFCBANK.NS", "HDFC Bank"),
    ("icici bank", "ICICIBANK.NS", "ICICI Bank"),
    ("icici lombard", "ICICIGI.NS", "ICICI Lombard"),
    ("icici prudential", "ICICIPRULI.NS", "ICICI Prudential"),
    ("icici", "ICICIBANK.NS", "ICICI Bank"),
    ("state bank", "SBIN.NS", "State Bank of India"),
    ("sbi", "SBIN.NS", "SBI"),
    ("axis bank", "AXISBANK.NS", "Axis Bank"),
    ("kotak mahindra", "KOTAKBANK.NS", "Kotak Mahindra Bank"),
    ("kotak", "KOTAKBANK.NS", "Kotak Mahindra Bank"),
    ("yes bank", "YESBANK.NS", "Yes Bank"),
    ("pnb", "PNB.NS", "Punjab National Bank"),
    ("punjab national", "PNB.NS", "Punjab National Bank"),
    ("bank of baroda", "BANKBARODA.NS", "Bank of Baroda"),
    ("canara bank", "CANBK.NS", "Canara Bank"),
    ("union bank", "UNIONBANK.NS", "Union Bank of India"),
    ("indusind", "INDUSINDBK.NS", "IndusInd Bank"),
    ("bandhan bank", "BANDHANBNK.NS", "Bandhan Bank"),
    ("idfc first", "IDFCFIRSTB.NS", "IDFC First Bank"),
    ("au small", "AUBANK.NS", "AU Small Finance Bank"),
    ("bajaj finance", "BAJFINANCE.NS", "Bajaj Finance"),
    ("bajaj finserv", "BAJAJFINSV.NS", "Bajaj Finserv"),
    ("bajaj auto", "BAJAJ-AUTO.NS", "Bajaj Auto"),
    ("bajaj", "BAJAJ-AUTO.NS", "Bajaj Auto"),
    ("shriram finance", "SHRIRAMFIN.NS", "Shriram Finance"),
    ("muthoot", "MUTHOOTFIN.NS", "Muthoot Finance"),
    ("manappuram", "MANAPPURAM.NS", "Manappuram Finance"),
    ("cholamandalam", "CHOLAFIN.NS", "Cholamandalam Finance"),
    ("lic", "LICI.NS", "LIC India"),
    # ── Energy & Power ──────────────────────────────────────────────────────
    ("ntpc", "NTPC.NS", "NTPC"),
    ("power grid", "POWERGRID.NS", "Power Grid Corp"),
    ("bhel", "BHEL.NS", "BHEL"),
    ("ongc", "ONGC.NS", "ONGC"),
    ("coal india", "COALINDIA.NS", "Coal India"),
    ("indian oil", "IOC.NS", "Indian Oil Corp"),
    ("ioc", "IOC.NS", "Indian Oil Corp"),
    ("bpcl", "BPCL.NS", "BPCL"),
    ("hpcl", "HPCL.NS", "HPCL"),
    ("gail", "GAIL.NS", "GAIL India"),
    ("petronet", "PETRONET.NS", "Petronet LNG"),
    ("torrent power", "TORNTPOWER.NS", "Torrent Power"),
    ("cesc", "CESC.NS", "CESC"),
    ("jsw energy", "JSWENERGY.NS", "JSW Energy"),
    # ── Auto ────────────────────────────────────────────────────────────────
    ("maruti", "MARUTI.NS", "Maruti Suzuki"),
    ("hero motocorp", "HEROMOTOCO.NS", "Hero MotoCorp"),
    ("hero moto", "HEROMOTOCO.NS", "Hero MotoCorp"),
    ("mahindra & mahindra", "M&M.NS", "Mahindra & Mahindra"),
    ("mahindra", "M&M.NS", "Mahindra & Mahindra"),
    ("m&m", "M&M.NS", "Mahindra & Mahindra"),
    ("ashok leyland", "ASHOKLEY.NS", "Ashok Leyland"),
    ("eicher", "EICHERMOT.NS", "Eicher Motors (Royal Enfield)"),
    ("tvs motor", "TVSMOTOR.NS", "TVS Motor"),
    ("tvs", "TVSMOTOR.NS", "TVS Motor"),
    ("bosch", "BOSCHLTD.NS", "Bosch India"),
    ("motherson", "MOTHERSON.NS", "Samvardhana Motherson"),
    ("minda", "MINDAIND.NS", "Minda Industries"),
    ("exide", "EXIDEIND.NS", "Exide Industries"),
    ("amara raja", "AMARAJABAT.NS", "Amara Raja Energy"),
    # ── Pharma ──────────────────────────────────────────────────────────────
    ("sun pharma", "SUNPHARMA.NS", "Sun Pharma"),
    ("sun pharmaceutical", "SUNPHARMA.NS", "Sun Pharma"),
    ("dr reddy", "DRREDDY.NS", "Dr. Reddy's"),
    ("cipla", "CIPLA.NS", "Cipla"),
    ("divi's", "DIVISLAB.NS", "Divi's Laboratories"),
    ("divis", "DIVISLAB.NS", "Divi's Laboratories"),
    ("aurobindo", "AUROPHARMA.NS", "Aurobindo Pharma"),
    ("lupin", "LUPIN.NS", "Lupin"),
    ("torrent pharma", "TORNTPHARM.NS", "Torrent Pharma"),
    ("alkem", "ALKEM.NS", "Alkem Laboratories"),
    ("biocon", "BIOCON.NS", "Biocon"),
    ("abbott india", "ABBOTINDIA.NS", "Abbott India"),
    ("pfizer india", "PFIZER.NS", "Pfizer India"),
    ("gland pharma", "GLAND.NS", "Gland Pharma"),
    ("ipca", "IPCALAB.NS", "IPCA Laboratories"),
    ("laurus", "LAURUSLABS.NS", "Laurus Labs"),
    ("granules", "GRANULES.NS", "Granules India"),
    # ── FMCG ────────────────────────────────────────────────────────────────
    ("hindustan unilever", "HINDUNILVR.NS", "Hindustan Unilever"),
    ("hul", "HINDUNILVR.NS", "HUL"),
    ("itc", "ITC.NS", "ITC"),
    ("nestle india", "NESTLEIND.NS", "Nestlé India"),
    ("nestleind", "NESTLEIND.NS", "Nestlé India"),
    ("nestle", "NESTLEIND.NS", "Nestlé India"),
    ("asian paints", "ASIANPAINT.NS", "Asian Paints"),
    ("pidilite", "PIDILITIND.NS", "Pidilite (Fevicol)"),
    ("dabur", "DABUR.NS", "Dabur"),
    ("marico", "MARICO.NS", "Marico"),
    ("godrej consumer", "GODREJCP.NS", "Godrej Consumer Products"),
    ("godrej industries", "GODREJIND.NS", "Godrej Industries"),
    ("godrej", "GODREJCP.NS", "Godrej Consumer Products"),
    ("emami", "EMAMILTD.NS", "Emami"),
    ("britannia", "BRITANNIA.NS", "Britannia"),
    ("tata consumer", "TATACONSUM.NS", "Tata Consumer Products"),
    ("varun beverages", "VBL.NS", "Varun Beverages (PepsiCo)"),
    ("radico", "RADICO.NS", "Radico Khaitan"),
    ("united spirits", "MCDOWELL-N.NS", "United Spirits"),
    # ── Telecom ─────────────────────────────────────────────────────────────
    ("bharti airtel", "BHARTIARTL.NS", "Bharti Airtel"),
    ("airtel", "BHARTIARTL.NS", "Bharti Airtel"),
    ("vodafone idea", "IDEA.NS", "Vodafone Idea"),
    ("vi ", "IDEA.NS", "Vodafone Idea"),
    ("idea", "IDEA.NS", "Vodafone Idea"),
    ("indus towers", "INDUSTOWER.NS", "Indus Towers"),
    # ── Cement ──────────────────────────────────────────────────────────────
    ("ultratech", "ULTRACEMCO.NS", "UltraTech Cement"),
    ("shree cement", "SHREECEM.NS", "Shree Cement"),
    ("acc", "ACC.NS", "ACC Cement"),
    ("ambuja", "AMBUJACEM.NS", "Ambuja Cement"),
    ("jk cement", "JKCEMENT.NS", "JK Cement"),
    ("dalmia", "DALBHARAT.NS", "Dalmia Bharat"),
    ("birla corporation", "BIRLACORPN.NS", "Birla Corporation"),
    # ── Steel & Metals ──────────────────────────────────────────────────────
    ("jsw steel", "JSWSTEEL.NS", "JSW Steel"),
    ("jsw", "JSWSTEEL.NS", "JSW Steel"),
    ("steel authority", "SAIL.NS", "SAIL"),
    ("sail", "SAIL.NS", "SAIL"),
    ("hindalco", "HINDALCO.NS", "Hindalco"),
    ("vedanta", "VEDL.NS", "Vedanta"),
    ("national aluminium", "NATIONALUM.NS", "NALCO"),
    ("nalco", "NATIONALUM.NS", "NALCO"),
    ("nmdc", "NMDC.NS", "NMDC"),
    ("hindustan zinc", "HINDZINC.NS", "Hindustan Zinc"),
    # ── Consumer & Retail ───────────────────────────────────────────────────
    ("avenue supermarts", "DMART.NS", "D-Mart (Avenue Supermarts)"),
    ("dmart", "DMART.NS", "D-Mart"),
    ("titan", "TITAN.NS", "Titan Company"),
    ("trent", "TRENT.NS", "Trent (Westside/Zudio)"),
    ("kalyan jewellers", "KALYANKJIL.NS", "Kalyan Jewellers"),
    ("senco gold", "SENCO.NS", "Senco Gold"),
    ("pc jeweller", "PCJEWELLER.NS", "PC Jeweller"),
    ("zomato", "ZOMATO.NS", "Zomato"),
    ("swiggy", "SWIGGY.NS", "Swiggy"),
    ("nykaa", "FSN.NS", "Nykaa (FSN E-Commerce)"),
    ("paytm", "PAYTM.NS", "Paytm (One 97 Communications)"),
    ("policybazaar", "POLICYBZR.NS", "PolicyBazaar"),
    ("cartrade", "CARTRADE.NS", "CarTrade Tech"),
    ("irctc", "IRCTC.NS", "IRCTC"),
    ("india mart", "INDIAMART.NS", "IndiaMART InterMESH"),
    ("indiamart", "INDIAMART.NS", "IndiaMART InterMESH"),
    # ── Infrastructure & Real Estate ────────────────────────────────────────
    ("larsen", "LT.NS", "L&T (Larsen & Toubro)"),
    ("l&t", "LT.NS", "L&T"),
    ("dlf", "DLF.NS", "DLF"),
    ("godrej properties", "GODREJPROP.NS", "Godrej Properties"),
    ("oberoi realty", "OBEROIRLTY.NS", "Oberoi Realty"),
    ("prestige", "PRESTIGE.NS", "Prestige Estates"),
    ("macrotech", "LODHA.NS", "Macrotech (Lodha)"),
    ("brigade", "BRIGADE.NS", "Brigade Enterprises"),
    ("irb infra", "IRB.NS", "IRB Infrastructure"),
    ("gmr airports", "GMRAIRPORT.NS", "GMR Airports"),
    ("indian railways", "IRFC.NS", "IRFC"),
    ("irfc", "IRFC.NS", "IRFC"),
    ("rvnl", "RVNL.NS", "Rail Vikas Nigam"),
    # ── Defence & Aerospace ─────────────────────────────────────────────────
    ("hal", "HAL.NS", "HAL"),
    ("hindustan aeronautics", "HAL.NS", "HAL"),
    ("bharat electronics", "BEL.NS", "BEL"),
    ("bel", "BEL.NS", "BEL"),
    ("bharat dynamics", "BDL.NS", "Bharat Dynamics"),
    ("mazagon dock", "MAZDOCK.NS", "Mazagon Dock"),
    ("garden reach", "GRSE.NS", "Garden Reach Shipbuilders"),
    ("cochin shipyard", "COCHINSHIP.NS", "Cochin Shipyard"),
    # ── Indices ─────────────────────────────────────────────────────────────
    ("nifty bank", "^NSEBANK", "Nifty Bank Index"),
    ("nifty 50", "^NSEI", "Nifty 50 Index"),
    ("nifty", "^NSEI", "Nifty 50 Index"),
    ("sensex", "^BSESN", "BSE Sensex Index"),
    # ── Crypto ──────────────────────────────────────────────────────────────
    ("bitcoin", "BTC-USD", "Bitcoin"),
    ("ethereum", "ETH-USD", "Ethereum"),
    ("btc", "BTC-USD", "Bitcoin"),
    ("eth", "ETH-USD", "Ethereum"),
    ("solana", "SOL-USD", "Solana"),
    ("bnb", "BNB-USD", "BNB"),
    ("xrp", "XRP-USD", "XRP"),
    ("dogecoin", "DOGE-USD", "Dogecoin"),
    ("doge", "DOGE-USD", "Dogecoin"),
    ("shiba", "SHIB-USD", "Shiba Inu"),
]


def _yahoo_fetch_price(ticker: str, display_name: str) -> dict | None:
    """
    Fetch live price from Yahoo Finance v8 chart API.
    Returns a finance result dict or None on failure.
    No API key needed. Works for NSE (.NS), BSE (.BO), US, crypto.
    """
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1d"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        resp = _http.get(url, headers=headers, timeout=10)
        if resp.status_code != 200:
            logger.warning(f"⚠️ [Yahoo] HTTP {resp.status_code} for {ticker}")
            return None

        data = resp.json()
        result_list = data.get("chart", {}).get("result")
        if not result_list:
            logger.warning(f"⚠️ [Yahoo] empty result for {ticker}")
            return None

        meta = result_list[0].get("meta", {})
        price = meta.get("regularMarketPrice")
        if not price:
            return None

        prev_close = meta.get("chartPreviousClose") or meta.get("previousClose") or 0
        currency = meta.get("currency", "INR")
        exchange = meta.get("exchangeName", "")
        mkt_state = meta.get("marketState", "UNKNOWN")

        change = round(price - prev_close, 2) if prev_close else 0
        change_pct = (
            f"{round((change / prev_close) * 100, 2)}%" if prev_close else "N/A"
        )
        sign = "+" if change >= 0 else ""

        sym_prefix = "₹" if currency == "INR" else ("$" if currency == "USD" else "")
        fmt = lambda v: f"{sym_prefix}{v:,.2f}" if v else "N/A"

        return {
            "tool": "finance",
            "source": "Yahoo Finance (live)",
            "symbol": ticker,
            "display_name": display_name,
            "price": fmt(price),
            "change": f"{sign}{change}",
            "change_pct": change_pct,
            "prev_close": fmt(prev_close),
            "currency": currency,
            "exchange": exchange,
            "market_state": mkt_state,
            "data_quality": "LIVE — fetched right now from Yahoo Finance",
        }
    except (
        requests.exceptions.RequestException,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
    ) as e:
        logger.warning(f"⚠️ [Yahoo] expected failure for {ticker}: {e}")
        return None
    except Exception as e:
        _log_unexpected(f"Yahoo Finance quote ({ticker})", e)
        return None


def _yahoo_search_ticker(company_name: str) -> tuple[str, str] | tuple[None, None]:
    """
    Use Yahoo Finance search API to find the NSE/BSE ticker for ANY company name.
    Returns (ticker, display_name) or (None, None) on failure.
    Strongly prefers .NS (NSE) tickers for Indian companies.
    """
    try:
        url = "https://query1.finance.yahoo.com/v1/finance/search"
        params = {
            "q": company_name,
            "quotesCount": 10,
            "newsCount": 0,
            "listsCount": 0,
            "enableFuzzyQuery": False,
        }
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
        }
        resp = _http.get(url, params=params, headers=headers, timeout=8)
        if resp.status_code != 200:
            return None, None

        quotes = resp.json().get("quotes", [])
        if not quotes:
            return None, None

        # Priority: NSE equity > BSE equity > other exchanges
        ns_hit = next(
            (
                q
                for q in quotes
                if str(q.get("symbol", "")).endswith(".NS")
                and q.get("quoteType") == "EQUITY"
            ),
            None,
        )
        bo_hit = next(
            (
                q
                for q in quotes
                if str(q.get("symbol", "")).endswith(".BO")
                and q.get("quoteType") == "EQUITY"
            ),
            None,
        )
        any_hit = next((q for q in quotes if q.get("quoteType") == "EQUITY"), None)

        best = ns_hit or bo_hit or any_hit or quotes[0]
        symbol = best.get("symbol", "")
        name = best.get("longname") or best.get("shortname") or company_name.title()
        logger.info(f"🔎 [Yahoo Search] '{company_name}' → {symbol} ({name})")
        return symbol, name

    except (
        requests.exceptions.RequestException,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
    ) as e:
        logger.warning(f"⚠️ [Yahoo Search] expected failure: {e}")
        return None, None
    except Exception as e:
        _log_unexpected("Yahoo Finance search", e)
        return None, None


def tool_finance(prompt: str) -> dict:
    """
    Fetch live stock/share price for ANY company.

    Pipeline:
      1. Check KNOWN_TICKERS map (instant, no network)
      2. If not found → Yahoo Finance Search API (finds ticker by name)
      3. Fetch live quote via Yahoo Finance Chart API (no API key needed)
      4. Alpha Vantage fallback for US stocks (if ALPHAVANTAGE_KEY set)
      5. DuckDuckGo ONLY as absolute last resort (flagged so AI won't hallucinate)
    """
    logger.info(f"💹 [TOOL] finance | prompt_len={len(prompt)}")

    lower = prompt.lower()

    # ── Step 1: Known ticker map (longest match wins) ────────────────────────
    ticker = None
    display_name = None
    for keyword, symbol, name in KNOWN_TICKERS:
        if keyword in lower:
            ticker = symbol
            display_name = name
            logger.info(f"✅ [Finance] known map hit: '{keyword}' → {symbol}")
            break

    # ── Step 2: Yahoo Finance Search (for unknown companies) ─────────────────
    if not ticker:
        # Extract company name from prompt — strip finance keywords
        company_raw = re.sub(
            r"\b(share price|stock price|price today|current price|nse|bse|"
            r"today|live|what is|what\'s|the|of|for|tell me|how much|"
            r"share|stock|market)\b",
            " ",
            lower,
            flags=re.IGNORECASE,
        ).strip()
        # Clean up extra spaces
        company_raw = re.sub(r"\s+", " ", company_raw).strip(" ?.,!")

        if company_raw and len(company_raw) >= 2:
            logger.info(f"🔎 [Finance] searching Yahoo for: '{company_raw}'")
            ticker, display_name = _yahoo_search_ticker(company_raw)

    # ── Step 3: Fetch live price from Yahoo Finance ───────────────────────────
    if ticker:
        result = _yahoo_fetch_price(ticker, display_name or ticker)
        if result:
            logger.info(
                f"✅ [Finance] Yahoo live price: {display_name} ({ticker}) = {result['price']}"
            )
            return result
        # Ticker found but price fetch failed — try .NS variant if we have .BO
        if ticker.endswith(".BO"):
            alt = ticker.replace(".BO", ".NS")
            result = _yahoo_fetch_price(alt, display_name or alt)
            if result:
                return result

    # ── Step 4: Alpha Vantage (US stocks only, if key is set) ────────────────
    if ALPHAVANTAGE_KEY and ticker and not ticker.endswith((".NS", ".BO")):
        try:
            url = (
                f"https://www.alphavantage.co/query"
                f"?function=GLOBAL_QUOTE&symbol={ticker}&apikey={ALPHAVANTAGE_KEY}"
            )
            resp = _http.get(url, timeout=8)
            quote = resp.json().get("Global Quote", {})
            if quote and quote.get("05. price"):
                return {
                    "tool": "finance",
                    "source": "Alpha Vantage (live)",
                    "symbol": quote.get("01. symbol", ticker),
                    "display_name": display_name or ticker,
                    "price": quote.get("05. price", "N/A"),
                    "change": quote.get("09. change", "N/A"),
                    "change_pct": quote.get("10. change percent", "N/A"),
                    "prev_close": quote.get("08. previous close", "N/A"),
                    "data_quality": "LIVE — fetched right now from Alpha Vantage",
                }
        except (
            requests.exceptions.RequestException,
            KeyError,
            ValueError,
            TypeError,
        ) as e:
            logger.warning(f"⚠️ [Finance] Alpha Vantage expected failure: {e}")
        except Exception as e:
            _log_unexpected("Finance Alpha Vantage", e)

    # ── Step 5: Price unavailable — return structured "not found" ─────────────
    # We do NOT do a DDG search here because web snippets contain stale prices
    # that the LLM will hallucinate as live data. Instead, return a clear signal
    # telling the model to refuse to quote any price.
    logger.warning("⚠️ [Finance] all APIs failed — returning price_unavailable")
    searched_name = display_name or (
        company_raw if "company_raw" in locals() else prompt[:60]
    )
    return {
        "tool": "finance",
        "price_unavailable": True,
        "searched_name": searched_name,
    }


# ============================================================
# ✅ TOOL: NEWS
# Uses NewsData.io free tier (100 req/day) or DuckDuckGo fallback
# ============================================================
def tool_news(prompt: str) -> dict:
    """
    Fetch top news headlines. Extracts topic if present.
    """
    logger.info(f"📰 [TOOL] news | prompt_len={len(prompt)}")

    # Extract topic
    topic_match = re.search(
        r"news (?:about|on|regarding|of) (.+?)(?:\?|$)", prompt, re.IGNORECASE
    )
    topic = topic_match.group(1).strip() if topic_match else None

    if not NEWSDATA_API_KEY:
        logger.warning("⚠️ [TOOL] news — no API key, falling back to web search")
        query = f"latest news {topic}" if topic else "top headlines today India"
        return tool_web_search(query)

    try:
        params = {
            "apikey": NEWSDATA_API_KEY,
            "language": "en",
            "country": "in",
            "size": 5,
        }
        if topic:
            params["q"] = topic

        resp = _http.get("https://newsdata.io/api/1/news", params=params, timeout=8)
        data = resp.json()

        if data.get("status") != "success":
            query = f"latest news {topic}" if topic else "top India news today"
            return tool_web_search(query)

        articles = data.get("results", [])[:5]
        headlines = [
            {
                "title": a.get("title", ""),
                "summary": (a.get("description") or "")[:200],
                "source": a.get("source_id", ""),
                "url": a.get("link", ""),
                "published": a.get("pubDate", ""),
            }
            for a in articles
            if a.get("title")
        ]

        result = {
            "tool": "news",
            "topic": topic or "Top Headlines",
            "articles": headlines,
        }
        logger.info(f"✅ [TOOL] news success: {len(headlines)} articles")
        return result

    except (requests.exceptions.RequestException, KeyError, ValueError, TypeError) as e:
        logger.warning(f"⚠️ [TOOL] news: expected failure, falling back to search: {e}")
        query = f"latest news {topic}" if topic else "top news today"
        return tool_web_search(query)
    except Exception as e:
        _log_unexpected("TOOL news", e)
        query = f"latest news {topic}" if topic else "top news today"
        return tool_web_search(query)


# ============================================================
# ✅ TOOL: SPORTS / CRICKET
# Uses CricAPI free tier for cricket; DuckDuckGo fallback for others
# ============================================================
def tool_sports(prompt: str) -> dict:
    """
    Fetch live cricket scores or general sports news via search.
    """
    logger.info(f"🏏 [TOOL] sports | prompt_len={len(prompt)}")

    lower = prompt.lower()
    is_cricket = any(
        k in lower for k in ["cricket", "ipl", "test match", "odi", "t20", "bcci"]
    )

    if is_cricket and CRICAPI_KEY:
        try:
            resp = _http.get(
                f"https://api.cricapi.com/v1/currentMatches?apikey={CRICAPI_KEY}&offset=0",
                timeout=8,
            )
            data = resp.json()

            if data.get("status") == "success":
                matches = data.get("data", [])[:4]
                live_matches = []
                for m in matches:
                    live_matches.append(
                        {
                            "name": m.get("name", ""),
                            "status": m.get("status", ""),
                            "score": m.get("score", []),
                            "teams": m.get("teams", []),
                            "match_type": m.get("matchType", ""),
                            "venue": m.get("venue", ""),
                        }
                    )

                result = {"tool": "sports", "sport": "cricket", "matches": live_matches}
                logger.info(
                    f"✅ [TOOL] sports (cricket) success: {len(live_matches)} matches"
                )
                return result
        except (
            requests.exceptions.RequestException,
            KeyError,
            ValueError,
            TypeError,
        ) as e:
            logger.warning(f"⚠️ [TOOL] cricket API expected failure: {e}")
        except Exception as e:
            _log_unexpected("TOOL sports cricket", e)

    # Fallback: DuckDuckGo search for any sport
    sport_kw = "cricket live score" if is_cricket else "live sports scores today"
    return tool_web_search(f"{sport_kw} {prompt}")
