"""services.intent (split from the original main.py)."""

import re


# Returns: weather | finance | sports | news | web_search | general
# ============================================================
def detect_intent(text: str) -> str:
    """
    Keyword-based intent classifier.
    Priority order: greeting > identity > weather > finance > sports > news > web_search > general
    """
    lower = text.lower().strip()

    # ── GREETINGS (always general — never search for these) ────────────────
    # Short messages (≤4 words) that are purely social/conversational
    # covers: hi, hello, hey, hii, hiii, bonjour, namaste, salut,
    # kamon acho, ki obostha, kemon acho, kem cho, vanakkam, sat sri akal,
    # kya haal, theek ho, wassup, good morning/afternoon/evening/night, etc.
    _GREETING_EXACT = {
        "hi",
        "hii",
        "hiii",
        "hiiii",
        "hiiiii",
        "hey",
        "heya",
        "hello",
        "helo",
        "hellow",
        "yo",
        "sup",
        "wassup",
        "whatsup",
        "howdy",
        "hola",
        "ola",
        # French / Spanish / Portuguese / common global
        "bonjour",
        "bonsoir",
        "salut",
        "ciao",
        "hallo",
        "hei",
        # Bengali (Roman)
        "kamon acho",
        "kemon acho",
        "ki obostha",
        "ki holo",
        "ভালো আছি",
        "kamon achho",
        "kemon achho",
        "ki korcho",
        "ki korchen",
        "asha kori bhalo acho",
        # Hindi (Roman)
        "kya haal",
        "kya haal hai",
        "kaise ho",
        "kaise hain",
        "kaisa hai",
        "theek ho",
        "theek hain",
        "sab theek",
        "kya chal raha hai",
        # Tamil / Telugu / Kannada / Malayalam (Roman)
        "vanakkam",
        "namaskaram",
        "hege iddira",
        "sukhamano",
        "ela unnaru",
        # Punjabi / Gujarati
        "sat sri akal",
        "kem cho",
        "maja ma",
        # Urdu
        "aadab",
        "adaab",
        "assalamualaikum",
        "salam",
        # Universal
        "namaste",
        "namaskar",
        "pranam",
        "nomoskar",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "thnx",
        "thankyou",
        "bye",
        "goodbye",
        "see ya",
        "cya",
        "see you",
        "alvida",
        "dhonnobad",
        "shukriya",
        "dhanyavaad",
        "nandri",
        "ok",
        "okay",
        "okk",
        "okie",
        "okiee",
        "k",
        "kk",
        "cool",
        "nice",
        "great",
        "awesome",
        "good",
        "bad",
        "yes",
        "no",
        "yep",
        "nope",
        "yeah",
        "nah",
        "sure",
        "hmm",
        "hm",
        "ohh",
        "oh",
        "aha",
        "ah",
    }

    # Check exact match first
    if lower in _GREETING_EXACT:
        return "general"

    # Check greeting-style short messages (≤ 5 words, no question about facts)
    words = lower.split()
    if len(words) <= 5:
        _GREETING_STARTERS = (
            "hi ",
            "hii",
            "hey ",
            "hello",
            "good morning",
            "good afternoon",
            "good evening",
            "good night",
            "good day",
            "greetings",
            "how are you",
            "how r u",
            "how are u",
            "how ru",
            "how have you",
            "what's up",
            "whats up",
            "sup ",
            "yo ",
            "hola ",
            "bonjour",
            "namaste",
            "namaskar",
            "nomoskar",
            "pranam",
            "kamon",
            "kemon",
            "kaise ho",
            "kya haal",
            "kem cho",
            "sat sri",
            "vanakkam",
            "sukha",
            "ela un",
            "thanks",
            "thank ",
            "thx ",
            "thnx",
            "bye",
            "goodbye",
            "see ya",
            "cya",
            "nice ",
            "cool ",
            "great ",
            "awesome ",
            "good job",
        )
        if any(lower.startswith(g) for g in _GREETING_STARTERS):
            return "general"

    # ── IDENTITY (always general — never run a tool for these) ─────────────
    identity_patterns = [
        r"which model",
        r"what model",
        r"what ai",
        r"which ai",
        r"which version",
        r"what version",
        r"are you",
        r"who are you",
        r"what are you",
        r"your model",
        r"current model",
        r"using.*model",
        r"model.*right now",
        r"model.*using",
        r"what.*running",
        r"who (made|created|built|developed) you",
        r"your (creator|developer|maker)",
    ]
    if any(re.search(p, lower) for p in identity_patterns):
        return "general"

    # ── REAL-TIME OVERRIDE — must run BEFORE wikipedia check ───────────────
    # If the query has real-time signals (now, new, current, latest, today,
    # currently, recently) combined with an information-seeking phrase,
    # always force web_search — never Wikipedia.
    realtime_signals = [
        r"\bnow\b",
        r"\bnew\b",
        r"\bcurrent(ly)?\b",
        r"\blatest\b",
        r"\btoday\b",
        r"\brecent(ly)?\b",
        r"\bright now\b",
        r"\bat (the )?moment\b",
        r"\bthis (year|month|week|day)\b",
        r"\b2024\b",
        r"\b2025\b",
        r"\bjust (happened|announced|elected|appointed|named|won|became)\b",
        r"\bwho (is|are) (the |now |currently |now the )?(new |current )?(cm|pm|president|minister|governor|ceo|chief|head|leader|director|chairman)\b",
        r"\bwho (won|became|is leading|got elected|was elected|was appointed|was named)\b",
        r"\bwho (is|are) (in charge|running|leading|governing|heading)\b",
        r"\b(cm|chief minister|prime minister|president|governor) of\b",
        r"\b(current|new|latest|now) (cm|pm|president|minister|governor|ceo|chief|leader|head)\b",
        r"\belection result\b",
        r"\belected\b",
        r"\bappointed\b",
        r"\blatest\b",
        r"\bnewest\b",
        r"\bmost recent\b",
        r"\btoday\b",
        r"\btonight\b",
        r"\bthis (week|month|year|morning|evening)\b",
        r"\bcurrent(ly)?\b",
        r"\bright now\b",
        r"\bat (the )?moment\b",
        r"\brecently?\b",
        r"\bjust (announced|launched|happened|released|came out)\b",
        r"\b(202[4-9])\b",
        r"\b(203[0-9])\b",
        r"\bbreaking\b",
        r"\bupdate(s|d)?\b.*\btoday\b",
        r"\bnow available\b",
        r"\bjust released\b",
    ]
    # If ANY real-time signal is present AND it looks like an info-seeking query → web_search
    info_seeking = any(
        re.search(p, lower)
        for p in [
            r"\bwho\b",
            r"\bwhat\b",
            r"\bwhich\b",
            r"\bwhere\b",
            r"\bwhen\b",
            r"\bwho is\b",
            r"\bwho are\b",
            r"\btell me\b",
            r"\bfind\b",
        ]
    )
    if info_seeking and any(re.search(p, lower) for p in realtime_signals):
        return "web_search"

    # ── CLOCK / TIME ────────────────────────────────────────────────────────
    clock_patterns = [
        r"\btime\b",
        r"\bclock\b",
        r"\bwhat time\b",
        r"\bcurrent time\b",
        r"\btime (in|at|of|now)\b",
        r"\btime (is it|right now)\b",
        r"\bwhat.*(time|hour|clock)\b",
        r"\b(hour|minute|second)s?\b",
        r"\bam\b.*\bpm\b",
        r"\bist\b",
        r"\butc\b",
        r"\bgmt\b",
        r"\btimezone\b",
        r"\btime zone\b",
        r"\b(morning|afternoon|evening|night)\b.*\bthere\b",
        r"\bwhat\s+(time|hour|day|date)\s+(is\s+it|is\s+it\s+now|now)\b",
        r"\bcurrent\s+(time|date|day|hour)\b",
        r"\btime\s+(in|at|of)\s+\w+",
        r"\bwhat\s+time\b.*\b(now|right now|currently)\b",
        r"\btoday'?s?\s+date\b",
        r"\bwhat.{0,8}date.{0,8}(today|now)\b",
        r"\b(time|clock)\s+(right )?now\b",
        r"^\s*time\??\s*$",
        r"^\s*date\??\s*$",
        r"^\s*what time\??\s*$",
        r"^\s*what date\??\s*$",
        r"\bcurrent\s+(ist|utc|gmt|pst|est)\b",
        r"\btimezone\s+(in|of|for)\b",
    ]
    if any(re.search(p, lower) for p in clock_patterns):
        return "clock"
    weather_patterns = [
        r"\bweather\b",
        r"\btemperature\b",
        r"\bhumidity\b",
        r"\brain\b",
        r"\bsnow\b",
        r"\bwind\b",
        r"\bforecast\b",
        r"\bclimate\b",
        r"\bsunny\b",
        r"\bcloudy\b",
        r"\bhot\b.*\boutside\b",
        r"\bcold\b.*\boutside\b",
        r"\bwill it rain\b",
        r"\bfeels like\b",
        r"\bdegrees (celsius|fahrenheit|today)\b",
        r"\bweather\s+(in|at|of|today|tomorrow|now|right now)\b",
        r"\btemperature\s+(in|at|of|today|tomorrow|now|right now|outside)\b",
        r"\bhumidity\s+(in|at|of|today|now)\b",
        r"\b(will|is)\s+it\s+(rain|snow|hot|cold|sunny|cloudy)\b",
        r"\bforecast\s+(for|in|today|tomorrow|this week)\b",
        r"\bfeels\s+like\b.*\b(today|now|outside)\b",
        r"\bhow\s+(hot|cold|warm)\s+is\s+it\b",
        r"\bclimate\s+(today|now|in)\b",
        r"\b(rain|snow|wind|storm)\s+(today|tomorrow|now|in)\b",
        r"\btoday'?s?\s+weather\b",
        r"^\s*weather\??\s*$",
    ]
    if any(re.search(p, lower) for p in weather_patterns):
        return "weather"

    # ── FINANCE ────────────────────────────────────────────────────────────
    finance_patterns = [
        r"\bshare price\b",
        r"\bstock price\b",
        r"\bstock market\b",
        r"\bnse\b",
        r"\bbse\b",
        r"\bnifty\b",
        r"\bsensex\b",
        r"\bcrypto\b",
        r"\bbitcoin\b",
        r"\bethereum\b",
        r"\bcoin\b",
        r"\binr\b",
        r"\busd\b",
        r"\bexchange rate\b",
        r"\brupee\b",
        r"\bmarketcap\b",
        r"\bmarket cap\b",
        r"\bdividend\b",
        r"\btrade(d|ing)?\b.*\bstock\b",
        r"\bprice of\b.*\bshare\b",
        r"\bstock\b.*\btoday\b",
        r"\bshares?\b.*\bprice\b",
        r"\bprice.*\b(tata|reliance|infosys|wipro|hdfc|icici|bajaj|sbi)\b",
        r"\b(tata|reliance|infosys|wipro|hdfc|icici|bajaj|sbi)\b.*\bprice\b",
    ]
    if any(re.search(p, lower) for p in finance_patterns):
        return "finance"

    # ── SPORTS ─────────────────────────────────────────────────────────────
    sports_patterns = [
        r"\bcricket\b",
        r"\bipl\b",
        r"\btest match\b",
        r"\bodi\b",
        r"\bt20\b",
        r"\bfootball\b",
        r"\bsoccer\b",
        r"\bfifa\b",
        r"\bpremier league\b",
        r"\bnba\b",
        r"\bnfl\b",
        r"\btennis\b",
        r"\bwimbledon\b",
        r"\bmatch score\b",
        r"\blive score\b",
        r"\bscore(card)?\b",
        r"\bwho (won|is winning|is playing)\b",
        r"\bmatch today\b",
        r"\bfinal score\b",
        r"\btournament\b",
        r"\b(live|today\'?s?|current)\s+(score|match)\b",
        r"\bscore\s+(of|today|now|live|right now)\b",
        r"\b(ipl|test match|odi|t20|world cup|champions league|epl|la liga)\s+(today|score|match|live|now|result)\b",
        r"\bwho\s+(won|is winning|is playing|is leading)\s+(today|now|the match)\b",
        r"\bmatch\s+(today|now|live|score|result)\b",
        r"\bcricket\s+(score|match|live|today|now)\b",
        r"\bfootball\s+(score|match|live|today|now)\b",
        r"\bfinal\s+score\b",
        r"\btournament\s+(today|now|live|result)\b",
    ]
    if any(re.search(p, lower) for p in sports_patterns):
        return "sports"

    # ── NEWS ───────────────────────────────────────────────────────────────
    news_patterns = [
        r"\bnews\b",
        r"\bheadlines\b",
        r"\bbreaking\b",
        r"\blatest (news|update|development)\b",
        r"\bwhat('s| is) happening\b",
        r"\bwhat happened\b",
        r"\bcurrent events\b",
        r"\btoday'?s news\b",
        r"\brecent news\b",
        r"\bannouncement\b",
        r"\b(latest|todays?|recent|breaking|current)\s+news\b",
        r"\bnews\s+(today|now|about|on|regarding)\b",
        r"\bheadlines\s+(today|now)\b",
        r"\bbreaking\s+(news|story)\b",
        r"\bwhat'?s?\s+(happening|in the news)\s+(today|now|currently)\b",
        r"\bwhat\s+happened\s+(today|yesterday|recently)\b",
        r"\bcurrent\s+events\b",
        r"\bnews\s+about\s+\w+",
        r"^\s*news\??\s*$",
    ]
    if any(re.search(p, lower) for p in news_patterns):
        return "news"

    # ── WIKIPEDIA (educational / informational / GK / concept / biography) ──
    # Triggered when the question is clearly knowledge-based and NOT real-time.
    # wiki.py has its own internal skip-check so real-time questions routed here
    # by mistake will still fall through to web_search automatically.
    wikipedia_patterns = [
        # Definition / explanation
        r"\bwhat is\b",
        r"\bwhat are\b",
        r"\bwhat was\b",
        r"\bwhat were\b",
        r"\bwho was\b",
        r"\bwho were\b",
        r"\bwhere was\b",
        r"\bwhen (was|did|were|is) (the|a|an)\b",
        r"\bhow (does|do|did|was|were|is|are)\b",
        r"\bwhy (is|are|was|were|did|does)\b",
        r"\bexplain\b",
        r"\bdescribe\b",
        r"\bdefine\b",
        r"\bdefinition\b",
        r"\bmeaning of\b",
        r"\bmeant by\b",
        # Knowledge domains
        r"\bhistory of\b",
        r"\bhistorical\b",
        r"\borigin of\b",
        r"\borigins of\b",
        r"\bbiography\b",
        r"\bborn in\b",
        r"\bfounded by\b",
        r"\binvented by\b",
        r"\bdiscovered by\b",
        r"\bcreated by\b",
        r"\bcountry\b",
        r"\bcapital of\b",
        r"\bpopulation of\b",
        r"\bplanet\b",
        r"\bgalaxy\b",
        r"\bstar\b",
        r"\buniverse\b",
        r"\bsolar system\b",
        r"\bscience\b",
        r"\bphysics\b",
        r"\bchemistry\b",
        r"\bbiology\b",
        r"\bmathematics?\b",
        r"\bformula\b",
        r"\bequation\b",
        r"\btheorem\b",
        r"\blanguage\b",
        r"\balphabet\b",
        r"\bliterature\b",
        r"\bauthor of\b",
        r"\bmovie\b",
        r"\bfilm\b",
        r"\bdirected by\b",
        r"\breligion\b",
        r"\bphilosophy\b",
        r"\bmythology\b",
        r"\bwar\b",
        r"\bempire\b",
        r"\bcivilization\b",
        r"\bdynasty\b",  # FIX: "dinasty" → "dynasty"
        r"\btechnology\b",
        r"\binvention\b",
        r"\bdiscovery\b",
        r"\beconomics?\b",
        r"\btheory\b",
        r"\bconcept\b",
        r"\bprinciple\b",
        r"\bfamous\b",
        r"\blegendary\b",
        r"\bnotable\b",
        r"\bknown for\b",
        r"\btell me about\b",
        r"\blearn about\b",
        r"\binformation (about|on)\b",
        r"\bfacts? about\b",
        r"\bwhat do you know about\b",
        r"\bhow (many|much|far|long|tall|big|old|deep|high)\b",
        r"\blocation of\b",
        r"\bsituated\b",
        r"\blocated\b",
    ]
    if any(re.search(p, lower) for p in wikipedia_patterns):
        return "wikipedia"

    # ── WEB SEARCH (general real-time lookup) ──────────────────────────────
    # FIX: was overwriting the initial web_search_patterns list entirely.
    # Now all pattern groups are combined correctly from the start.
    currentposition_signals = [
        r"\bwho is (the )?(current|new|now|present)\s+(cm|chief minister|pm|prime minister|president|governor|mayor|minister|ceo|chairman)\b",
        r"\b(current|new|now|present)\s+(cm|chief minister|pm|prime minister|president|governor|mayor|minister|ceo|chairman)\b",
        r"\bwho (won|became|got elected|was elected|was appointed|was named)\b.*\b(202[4-9]|today|this year|recently)\b",
        r"\bwho is leading\b",
        r"\bwho is in charge\b",
    ]
    techlaunch_signals = [
        r"\blatest version of\b",
        r"\bnew(est)? (version|update|release|feature)\b",
        r"\bjust (launched|released|announced)\b",
        r"\bthis (week|month).{0,10}(launch|release|announce)\b",
        r"\bwhat.{0,15}(launched|released|announced).{0,15}(this week|today|recently)\b",
        r"\b(reddit|twitter|x|hackernews|hn)\s+(saying|discussion|trending)\b",
        r"\bgithub trending\b",
        r"\bproducthunt\b",
        r"\b(hugging\s*face|huggingface)\s+.{0,30}(latest|new|recent|2024|2025|2026)\b",
        r"\bfind.{0,20}(launched|released|new|latest).{0,20}(202[4-9]|this (week|month|year))\b",
    ]
    status_signals = [
        r"\bis\s+\w+\s+(down|up|working|running|having issues|offline|online)\s+(right now|today|currently)\b",
        r"\bstatus of\b.*\btoday\b",
        r"\bwhich (websites?|domains?|sites?).{0,20}(rank|indexed|blocked|currently)\b",
        r"\bcurrently rank\b",
        r"\bnow ranking\b",
        r"\b(seo|search ranking).{0,15}(update|new|latest|today|this (week|month))\b",
    ]
    base_web_search_patterns = [
        r"\blatest\b",
        r"\bcurrently?\b",
        r"\bright now\b",
        r"\btoday\b",
        r"\brecently?\b",
        r"\bwho is\b",
        r"\bwhen (is|was|did)\b",
        r"\bwhere is\b",
        r"\bprice of\b",
        r"\bhow much (is|does|did)\b",
        r"\bwhat is the (current|latest|new)\b",
        r"\bfind (me|out|information)\b",
        r"\bsearch (for|about)\b",
        r"\blook up\b",
        r"\b\d{4}\b",
    ]
    all_web_search_patterns = (
        base_web_search_patterns
        + realtime_signals
        + currentposition_signals
        + techlaunch_signals
        + status_signals
    )
    if any(re.search(p, lower) for p in all_web_search_patterns):
        return "web_search"

    # ══════════════════════════════════════════════════════════════════════
    # DEFAULT: GENERAL — trust the LLM's training
    # Handles: explanations, definitions, code, math, opinions, casual chat,
    # "what is DNS", "explain quantum computing", "how does X work", etc.
    # ══════════════════════════════════════════════════════════════════════
    return "general"
