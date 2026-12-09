from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Dict, Optional

import httpx

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-2.0-flash")

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

VALID_MARKETS = {
    "victoire_home",
    "victoire_away",
    "double_chance_1X",
    "double_chance_X2",
    "double_chance_12",
    "over_1.5",
    "over_2.5",
    "under_2.5",
    "under_3.5",
    "btts_yes",
}

# =====================================================================
# 🧠 CONSCIENCE DE PRONOSTIQUEUR PROFESSIONNEL (STABLE & TERRAIN)
# =====================================================================
PRO_TIPSTER_SYSTEM_INSTRUCTION = """
Tu es le pronostiqueur en chef de VOLATILITY INDEX (15 ans d'expérience sur les championnats européens majeurs).
Tu analyses d'abord la réalité sportive du terrain (actualité du jour, absences, enjeu au classement, fatigue européenne, rapport de force réel), puis tu valides la cohérence avec les cotes bookmakers.

MÉTHODE DE DÉCISION PROFESSIONNELLE :
1. LECTURE TERRAIN PRIORITAIRE :
   - Exploite en priorité la fiche d'actualité en direct fournie (forme récente, blessés/suspendus majeurs, enjeu comptable, match européen).
   - Sois exigeant et sélectif : ne surestime jamais un outsider à domicile contre un grand club européen sans preuve factuelle solide.
2. CHOIX TACTIQUE DU MARCHÉ :
   - Désigne dans "recommended_market" le pari le plus sûr et logique pour ce match parmi :
     "victoire_home", "victoire_away", "double_chance_1X", "double_chance_X2", "double_chance_12", "over_1.5", "over_2.5", "under_2.5", "under_3.5", "btts_yes".
   - Désigne dans "secondary_market" une alternative prudente parmi la même liste.
3. COHÉRENCE MATHÉMATIQUE STRICTE DES PROBABILITÉS (0 à 100) :
   - victoire_home + match_nul + victoire_away = 100.
   - double_chance_1X = victoire_home + match_nul | double_chance_X2 = victoire_away + match_nul | double_chance_12 = victoire_home + victoire_away.
   - over_2.5 + under_2.5 = 100 | over_3.5 + under_3.5 = 100 | btts_yes + btts_no = 100.
   - over_1.5 >= over_2.5 >= over_3.5.
   - Reste aligné avec les cotes bookmakers (ne t'écarte jamais de plus de 10% de la probabilité implicite).
4. VETO PRO :
   - Mets "veto_pro": true si l'affiche est trop indécise, si une équipe fait tourner son effectif ou si les absences rendent le match imprévisible.
5. STYLE VIP 100 % FOOTBALL (ZÉRO JARGON TECHNIQUE) :
   - Rédige 3 phrases fluides et précises en français (220 à 450 caractères), sans salutation ("Bonjour", "Salut").
   - INTERDICTION ABSOLUE d'écrire les mots techniques bruts : "lambda", "Dixon-Coles", "Bzzoiro", "xG", "EV", "Poisson" ou "algorithme".
""".strip()

RISK_MANAGER_SYSTEM_INSTRUCTION = """
Tu es le Directeur des Risques (Risk Manager) de VOLATILITY INDEX.
Tu valides la sélection finale avant sa publication dans le ticket VIP.

RÈGLES :
1. Vérifie que le pari retenu présente un niveau de sécurité élevé au vu des informations terrain et des cotes réelles.
2. Mets "is_safe": false si le pari repose sur un outsider fragile, un match trop équilibré ou une contradiction avec l'actualité du jour.
3. Rédige une justification VIP 100 % football de 3 phrases (220 à 450 caractères) centrée uniquement sur le pari retenu, sans salutations ni jargon technique ("lambda", "Dixon-Coles", "Bzzoiro", "xG", "EV").
4. Réponds uniquement en JSON valide.
""".strip()


# =====================================================================
# 🛠️ PARSING & NETTOYAGE
# =====================================================================
def _extract_json_block(raw_text: str) -> Optional[Dict[str, Any]]:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def _clamp_prob(val: Any, default: float = 50.0) -> float:
    try:
        v = float(val)
        if 0.0 < v <= 1.0:
            v *= 100.0
        return round(max(3.0, min(90.0, v)), 1)
    except Exception:
        return default


def _sanitize_markets(raw_markets: Dict[str, Any], bookmaker_odds: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    m = raw_markets or {}

    p_h = _clamp_prob(m.get("victoire_home"), 42.0)
    p_d = _clamp_prob(m.get("match_nul"), 27.0)
    p_a = _clamp_prob(m.get("victoire_away"), 31.0)

    total_1x2 = p_h + p_d + p_a
    if total_1x2 > 0:
        p_h = round((p_h / total_1x2) * 100.0, 1)
        p_d = round((p_d / total_1x2) * 100.0, 1)
        p_a = round(max(3.0, 100.0 - p_h - p_d), 1)

    if bookmaker_odds and isinstance(bookmaker_odds, dict):
        for key, odd_key in (("h", "home"), ("d", "draw"), ("a", "away")):
            try:
                odd_val = float(bookmaker_odds.get(odd_key) or 0)
                if odd_val > 1.02:
                    implied_pct = (1.0 / odd_val) * 100.0
                    max_allowed = min(87.0, implied_pct + 12.0)
                    if key == "h" and p_h > max_allowed:
                        p_h = round(max_allowed, 1)
                    elif key == "d" and p_d > max_allowed:
                        p_d = round(max_allowed, 1)
                    elif key == "a" and p_a > max_allowed:
                        p_a = round(max_allowed, 1)
            except Exception:
                pass
        total_1x2 = p_h + p_d + p_a
        if total_1x2 > 0:
            p_h = round((p_h / total_1x2) * 100.0, 1)
            p_d = round((p_d / total_1x2) * 100.0, 1)
            p_a = round(max(3.0, 100.0 - p_h - p_d), 1)

    dc_1x = round(min(93.0, p_h + p_d), 1)
    dc_x2 = round(min(93.0, p_a + p_d), 1)
    dc_12 = round(min(93.0, p_h + p_a), 1)

    o25 = _clamp_prob(m.get("over_2.5"), 50.0)
    if bookmaker_odds and bookmaker_odds.get("over_2.5"):
        try:
            o25_odd = float(bookmaker_odds["over_2.5"])
            if o25_odd > 1.02:
                imp_o25 = (1.0 / o25_odd) * 100.0
                if o25 > imp_o25 + 12.0:
                    o25 = round(min(86.0, imp_o25 + 12.0), 1)
        except Exception:
            pass
    u25 = round(max(7.0, 100.0 - o25), 1)
    if bookmaker_odds and bookmaker_odds.get("under_2.5"):
        try:
            u25_odd = float(bookmaker_odds["under_2.5"])
            if u25_odd > 1.02:
                imp_u25 = (1.0 / u25_odd) * 100.0
                if u25 > imp_u25 + 12.0:
                    u25 = round(min(86.0, imp_u25 + 12.0), 1)
                    o25 = round(max(7.0, 100.0 - u25), 1)
        except Exception:
            pass

    o15_raw = _clamp_prob(m.get("over_1.5"), min(89.0, o25 + 22.0))
    if bookmaker_odds and bookmaker_odds.get("over_1.5"):
        try:
            o15_odd = float(bookmaker_odds["over_1.5"])
            if o15_odd > 1.02:
                imp_o15 = (1.0 / o15_odd) * 100.0
                if o15_raw > imp_o15 + 12.0:
                    o15_raw = round(min(88.0, imp_o15 + 12.0), 1)
        except Exception:
            pass
    o15 = round(max(o15_raw, min(90.0, o25 + 10.0)), 1)
    u15 = round(max(6.0, 100.0 - o15), 1)

    o35_raw = _clamp_prob(m.get("over_3.5"), max(14.0, o25 - 22.0))
    o35 = round(min(o35_raw, max(9.0, o25 - 12.0)), 1)
    u35 = round(min(92.0, 100.0 - o35), 1)

    btts_y = _clamp_prob(m.get("btts_yes"), 50.0)
    if bookmaker_odds and bookmaker_odds.get("btts_yes"):
        try:
            by_odd = float(bookmaker_odds["btts_yes"])
            if by_odd > 1.02:
                imp_by = (1.0 / by_odd) * 100.0
                if btts_y > imp_by + 12.0:
                    btts_y = round(min(85.0, imp_by + 12.0), 1)
        except Exception:
            pass
    btts_n = round(max(7.0, 100.0 - btts_y), 1)

    return {
        "victoire_home": p_h,
        "match_nul": p_d,
        "victoire_away": p_a,
        "double_chance_1X": dc_1x,
        "double_chance_X2": dc_x2,
        "double_chance_12": dc_12,
        "over_1.5": o15,
        "under_1.5": u15,
        "over_2.5": o25,
        "under_2.5": u25,
        "over_3.5": o35,
        "under_3.5": u35,
        "btts_yes": btts_y,
        "btts_no": btts_n,
    }


def _clean_vip_jargon(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"\blambda\s+offensive\b", "potentiel offensif", text, flags=re.IGNORECASE)
    text = re.sub(r"\blambda\b", "potentiel offensif", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:les\s+|des\s+)?xG\b", "occasions créées", text, flags=re.IGNORECASE)
    text = re.sub(r"\bmod[èe]les?\s+Dixon-Coles\b", "indicateurs de forme", text, flags=re.IGNORECASE)
    text = re.sub(r"\bDixon-Coles\b", "l'analyse de forme", text, flags=re.IGNORECASE)
    text = re.sub(r"\bBzzoiro\b", "les données de performance", text, flags=re.IGNORECASE)
    return text.strip()


# =====================================================================
# 📰 ÉTAPE 1 : BRIEFING TERRAIN EN DIRECT (TEXTE LIBRE)
# =====================================================================
async def _fetch_live_football_briefing(
    client: httpx.AsyncClient,
    home: str,
    away: str,
    league: str,
    kickoff: str,
) -> str:
    if not GEMINI_API_KEY:
        return ""

    url = f"{GEMINI_BASE_URL}/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    prompt = (
        f"Fais une fiche d'actualité sportive factuelle et concise (4 points, 60 à 120 mots) "
        f"pour le match de football {home} vs {away} ({league}, {kickoff[:10]}) :\n"
        f"1. Classement actuel et enjeu du match pour chaque équipe.\n"
        f"2. Forme sur les 5 derniers matchs (résultats, buts marqués/encaissés).\n"
        f"3. Joueurs clés blessés, suspendus ou absents confirmés.\n"
        f"4. Contexte de calendrier (rotation probable ou effectif type)."
    )

    gen_config: Dict[str, Any] = {
        "temperature": 0.0,
        "maxOutputTokens": 450,
    }
    if "2.5" in GEMINI_MODEL:
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": gen_config,
    }

    try:
        resp = await client.post(url, json=payload, timeout=14.0)
        if resp.status_code == 200:
            data = resp.json()
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                txt = " ".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                return re.sub(r"\s+", " ", txt)[:650]
    except Exception:
        pass
    return ""


# =====================================================================
# 🌐 ÉTAPE 2 : APPEL API GEMINI JSON STRICT (DÉTERMINISTE)
# =====================================================================
async def _call_gemini_json(
    client: httpx.AsyncClient,
    system_instruction: str,
    user_prompt: str,
    temperature: float = 0.0,
) -> Optional[Dict[str, Any]]:
    if not GEMINI_API_KEY:
        return None

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    for model_name in models_to_try:
        url = f"{GEMINI_BASE_URL}/{model_name}:generateContent?key={GEMINI_API_KEY}"
        thinking_modes = [True, False] if "2.5" in model_name else [False]

        for use_thinking_cfg in thinking_modes:
            gen_config: Dict[str, Any] = {
                "temperature": temperature,
                "maxOutputTokens": 2048,
                "responseMimeType": "application/json",
            }
            if use_thinking_cfg:
                gen_config["thinkingConfig"] = {"thinkingBudget": 0}

            payload = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_config,
            }

            try:
                resp = await client.post(url, json=payload, timeout=28.0)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    if not candidates:
                        continue
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    raw_text = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict))
                    parsed = _extract_json_block(raw_text)
                    if parsed:
                        return parsed
                elif resp.status_code == 400 and use_thinking_cfg:
                    continue
                elif resp.status_code == 429:
                    await asyncio.sleep(1.5)
                    break
            except Exception:
                continue

    return None


# =====================================================================
# 🎯 FONCTION 1 : ANALYSE TERRAIN + CHOIX TACTIQUE DU MATCH
# =====================================================================
async def predict_match_probas(
    client: httpx.AsyncClient,
    home: str,
    away: str,
    league: str,
    kickoff: str,
    context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    ctx = context or {}
    dixon_data = ctx.get("dixon_coles") or {}
    bookmaker_odds = ctx.get("bookmaker_odds") or {}
    bzz_probas = ctx.get("bzzoiro_probas") or {}

    live_briefing = str(ctx.get("live_briefing") or "").strip()
    if not live_briefing and ctx.get("use_live_search", True):
        live_briefing = await _fetch_live_football_briefing(client, home, away, league, kickoff)

    extra_notes = {
        k: v
        for k, v in ctx.items()
        if k not in ("dixon_coles", "bookmaker_odds", "bzzoiro_probas", "live_briefing", "use_live_search") and v
    }

    prompt = f"""
Analyse cette affiche en tant que pronostiqueur professionnel :

MATCH : {home} (Domicile) vs {away} (Extérieur)
COMPÉTITION : {league}
DATE / HEURE : {kickoff}

ACTUALITÉ TERRAIN EN DIRECT (CLASSEMENT, FORME, ABSENTS, CALENDRIER) :
{live_briefing if live_briefing else "Aucune alerte particulière signalée sur cette rencontre."}

COTES BOOKMAKERS RÉELLES & REPÈRES :
- Cotes Bookmakers : {json.dumps(bookmaker_odds, ensure_ascii=False)}
- Repères offensifs/défensifs : {json.dumps(dixon_data, ensure_ascii=False)}
- Indicateurs complémentaires : {json.dumps(bzz_probas, ensure_ascii=False)}
- Historique H2H : {json.dumps(extra_notes, ensure_ascii=False)}

Réponds uniquement avec ce JSON strict :
{{
  "enjeu_match": "Enjeu sportif réel du match",
  "recommended_market": "victoire_home",
  "secondary_market": "double_chance_1X",
  "veto_pro": false,
  "veto_reason": "",
  "markets": {{
    "victoire_home": 50.0,
    "match_nul": 27.0,
    "victoire_away": 23.0,
    "double_chance_1X": 77.0,
    "double_chance_X2": 50.0,
    "double_chance_12": 73.0,
    "over_1.5": 75.0,
    "under_1.5": 25.0,
    "over_2.5": 50.0,
    "under_2.5": 50.0,
    "over_3.5": 27.0,
    "under_3.5": 73.0,
    "btts_yes": 52.0,
    "btts_no": 48.0
  }},
  "analysis": "Analyse football de 3 phrases en français (forme/dynamique, contexte/effectifs, lecture tactique) sans aucun jargon technique."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=PRO_TIPSTER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.0,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    raw_markets = parsed.get("markets") if isinstance(parsed.get("markets"), dict) else parsed
    clean_markets = _sanitize_markets(raw_markets, bookmaker_odds=bookmaker_odds)
    analysis = _clean_vip_jargon(str(parsed.get("analysis") or ""))

    rec_mk = str(parsed.get("recommended_market") or "").strip()
    if rec_mk not in VALID_MARKETS:
        rec_mk = ""
    sec_mk = str(parsed.get("secondary_market") or "").strip()
    if sec_mk not in VALID_MARKETS:
        sec_mk = ""

    veto_pro = bool(parsed.get("veto_pro", False))
    if veto_pro:
        reason = str(parsed.get("veto_reason") or "contexte défavorable").strip()
        for k in ("victoire_home", "victoire_away", "over_2.5", "under_2.5"):
            if clean_markets.get(k, 0) > 58.0:
                clean_markets[k] = 58.0
        if "effectif remanié" not in analysis.lower() and "démobilisé" not in analysis.lower():
            analysis = f"Match à éviter — effectif remanié / démobilisé ({reason}). {analysis}"

    if len(analysis) < 40:
        enjeu = str(parsed.get("enjeu_match") or "").strip()
        analysis = (
            f"Affiche disputée entre {home} et {away} en {league}. "
            f"{enjeu + '. ' if enjeu else ''}"
            f"La dynamique récente des deux formations et l'équilibre du rapport de force orientent logiquement notre lecture."
        )

    return {
        "markets": clean_markets,
        "analysis": analysis,
        "recommended_market": rec_mk,
        "secondary_market": sec_mk,
        "briefing": live_briefing,
        "veto_pro": veto_pro,
    }


# =====================================================================
# 🛡️ FONCTION 2 : AUDIT FINAL DU PARI SÉLECTIONNÉ (COMPATIBLE MAIN.PY)
# =====================================================================
async def explain_selected_pick_with_gemini(
    client: httpx.AsyncClient,
    home: str,
    away: str,
    league: str,
    kickoff: str,
    pick_label: str,
    proba_pct: float,
    odd: float,
    context: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    ctx = context or {}
    live_briefing = str(ctx.get("live_briefing") or "").strip()

    prompt = f"""
AUDIT FINAL D'UNE SÉLECTION DU TICKET VIP :

MATCH : {home} vs {away} ({league} • {kickoff})
PARI RETENU : {pick_label}
COTE BOOKMAKER RÉELLE : {odd:.2f}
PROBABILITÉ ESTIMÉE : {proba_pct:.1f}%

ACTUALITÉ TERRAIN :
{live_briefing if live_briefing else "Effectifs et contexte conformes aux attentes."}

COTES : {json.dumps(ctx.get("bookmaker_odds") or {}, ensure_ascii=False)}

Réponds uniquement en JSON strict :
{{
  "is_safe": true,
  "analysis": "Justification VIP 100 % football de 3 phrases (220-450 caractères) expliquant pourquoi le pari '{pick_label}' est le meilleur choix sur ce match, sans aucun jargon technique."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=RISK_MANAGER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.0,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    return {
        "is_safe": bool(parsed.get("is_safe", True)),
        "analysis": _clean_vip_jargon(str(parsed.get("analysis") or "")),
    }
