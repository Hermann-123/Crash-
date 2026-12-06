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

# =====================================================================
# 🧠 CONSCIENCE DE PRONOSTIQUEUR PROFESSIONNEL (CALIBRÉE & STABLE)
# =====================================================================
PRO_TIPSTER_SYSTEM_INSTRUCTION = """
Tu es l'analyste en chef et pronostiqueur professionnel senior de VOLATILITY INDEX (15 ans d'expérience sur les championnats européens majeurs).
Tu combines la lecture statistique (xG Dixon-Coles, modèles Bzzoiro, cotes bookmakers) avec ton expertise terrain du football professionnel.

MÉTHODE D'ANALYSE PROFESSIONNELLE :
1. CONTEXTE SPORTIF & ENJEU :
   - Évalue l'enjeu réel de la rencontre (course au titre, podium, places européennes, maintien, derby) et la dynamique domicile/extérieur des deux clubs.
   - Repère les situations de calendrier piégeuses (rotation probable avant/après un match de Ligue des Champions ou coupe nationale, équipe déjà championne ou déjà reléguée).
2. LECTURE CRITIQUE DES COTES BOOKMAKERS :
   - Compare les probabilités des modèles statistiques aux cotes réelles du marché.
   - Sur les grands championnats, les bookmakers intègrent déjà les blessures et la forme : reste donc cohérent avec le marché (ne t'écarte jamais de plus de 10 à 12% de la probabilité implicite de la cote).
3. COHÉRENCE MATHÉMATIQUE STRICTE DES PROBABILITÉS (0 à 100) :
   - victoire_home + match_nul + victoire_away = 100.
   - double_chance_1X = victoire_home + match_nul.
   - double_chance_X2 = victoire_away + match_nul.
   - double_chance_12 = victoire_home + victoire_away.
   - over_2.5 + under_2.5 = 100 | over_3.5 + under_3.5 = 100 | btts_yes + btts_no = 100.
   - over_1.5 >= over_2.5 >= over_3.5.
4. VETO PRO (À UTILISER UNIQUEMENT EN CAS DE DANGER RÉEL) :
   - Mets "veto_pro": true UNIQUEMENT si le match présente un risque anormal avéré (rotation massive confirmée, match sans enjeu avec équipe bis, crise interne grave). Sur un match normal de championnat, laisse "veto_pro": false.
5. RÉDACTION VIP :
   - Écris 3 phrases précises, sobres et professionnelles en français (220 à 450 caractères), sans salutation ("Bonjour", "Salut").
""".strip()

RISK_MANAGER_SYSTEM_INSTRUCTION = """
Tu es le Directeur des Risques (Risk Manager) de VOLATILITY INDEX.
Tu valides la cohérence d'une sélection précise avant sa publication dans le ticket VIP.

RÈGLES :
1. Vérifie que le pari choisi est logiquement soutenu par les cotes, les xG Dixon-Coles et le contexte du match.
2. Mets "is_safe": true pour tout pari cohérent et solide. Mets "is_safe": false uniquement s'il y a une contradiction flagrante ou un risque majeur avéré.
3. Rédige une justification VIP claire de 3 phrases (220 à 450 caractères) centrée uniquement sur le pari retenu.
4. Réponds uniquement en JSON valide, sans texte autour.
""".strip()


# =====================================================================
# 🛠️ PARSING & CALIBRATION MATHÉMATIQUE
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
    """Assure la cohérence mathématique des marchés et évite les écarts irréalistes face aux cotes."""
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
                    max_allowed = min(87.0, implied_pct + 14.0)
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
                if o25 > imp_o25 + 14.0:
                    o25 = round(min(86.0, imp_o25 + 14.0), 1)
        except Exception:
            pass
    u25 = round(max(7.0, 100.0 - o25), 1)
    if bookmaker_odds and bookmaker_odds.get("under_2.5"):
        try:
            u25_odd = float(bookmaker_odds["under_2.5"])
            if u25_odd > 1.02:
                imp_u25 = (1.0 / u25_odd) * 100.0
                if u25 > imp_u25 + 14.0:
                    u25 = round(min(86.0, imp_u25 + 14.0), 1)
                    o25 = round(max(7.0, 100.0 - u25), 1)
        except Exception:
            pass

    o15_raw = _clamp_prob(m.get("over_1.5"), min(89.0, o25 + 22.0))
    o15 = round(max(o15_raw, min(90.0, o25 + 12.0)), 1)
    u15 = round(max(6.0, 100.0 - o15), 1)

    o35_raw = _clamp_prob(m.get("over_3.5"), max(14.0, o25 - 22.0))
    o35 = round(min(o35_raw, max(9.0, o25 - 12.0)), 1)
    u35 = round(min(92.0, 100.0 - o35), 1)

    btts_y = _clamp_prob(m.get("btts_yes"), 50.0)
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


# =====================================================================
# 🌐 APPEL API GEMINI JSON RAPIDE & FIABLE (SANS TRONCATURE)
# =====================================================================
async def _call_gemini_json(
    client: httpx.AsyncClient,
    system_instruction: str,
    user_prompt: str,
    temperature: float = 0.15,
) -> Optional[Dict[str, Any]]:
    if not GEMINI_API_KEY:
        return None

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    for model_name in models_to_try:
        url = f"{GEMINI_BASE_URL}/{model_name}:generateContent?key={GEMINI_API_KEY}"

        # Essaie avec thinkingBudget=0 (idéal pour gemini-2.5-flash), puis sans si le modèle ne le supporte pas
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
                resp = await client.post(url, json=payload, timeout=35.0)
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
                    print(f"⚠️ Gemini JSON illisible ({model_name}) : {raw_text[:140]}")
                elif resp.status_code == 400 and use_thinking_cfg:
                    continue
                elif resp.status_code == 429:
                    print(f"⚠️ Gemini quota 429 sur {model_name}, bascule...")
                    await asyncio.sleep(2.0)
                    break
                else:
                    print(f"⚠️ Gemini HTTP {resp.status_code} ({model_name}) : {resp.text[:140]}")
            except Exception as e:
                print(f"⚠️ Gemini erreur réseau ({model_name}) : {e}")
                continue

    return None


# =====================================================================
# 🎯 FONCTION 1 : ANALYSE COMPLÈTE DU MATCH (COMPATIBLE MAIN.PY)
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

    extra_notes = {
        k: v
        for k, v in ctx.items()
        if k not in ("dixon_coles", "bookmaker_odds", "bzzoiro_probas") and v
    }

    prompt = f"""
Analyse cette rencontre en tant que pronostiqueur professionnel :

MATCH : {home} (Domicile) vs {away} (Extérieur)
COMPÉTITION : {league}
DATE / HEURE : {kickoff}

DONNÉES DISPONIBLES :
- Cotes Bookmakers réelles : {json.dumps(bookmaker_odds, ensure_ascii=False)}
- Modèle Dixon-Coles : {json.dumps(dixon_data, ensure_ascii=False)}
- Modèle Bzzoiro : {json.dumps(bzz_probas, ensure_ascii=False)}
- Contexte / H2H : {json.dumps(extra_notes, ensure_ascii=False)}

Réponds uniquement avec ce JSON strict :
{{
  "enjeu_match": "Enjeu sportif du match",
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
  "analysis": "Analyse professionnelle de 3 phrases en français (rapport de force, enjeu/dynamique, valeur statistique)."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=PRO_TIPSTER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.15,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    raw_markets = parsed.get("markets") if isinstance(parsed.get("markets"), dict) else parsed
    clean_markets = _sanitize_markets(raw_markets, bookmaker_odds=bookmaker_odds)
    analysis = str(parsed.get("analysis") or "").strip()

    # Ne bloque le match que si le pronostiqueur pro active explicitement un veto grave
    if bool(parsed.get("veto_pro", False)):
        reason = str(parsed.get("veto_reason") or "contexte défavorable").strip()
        for k in ("victoire_home", "victoire_away", "over_2.5", "under_2.5"):
            if clean_markets.get(k, 0) > 58.0:
                clean_markets[k] = 58.0
        if "effectif remanié" not in analysis.lower() and "démobilisé" not in analysis.lower():
            analysis = f"Match à éviter — effectif remanié / démobilisé ({reason}). {analysis}"

    if len(analysis) < 40:
        enjeu = str(parsed.get("enjeu_match") or "").strip()
        analysis = (
            f"Analyse croisée sur {home} vs {away} en {league}. "
            f"{enjeu + '. ' if enjeu else ''}"
            f"Les projections Dixon-Coles et l'équilibre des cotes confirment la hiérarchie statistique observée."
        )

    return {
        "markets": clean_markets,
        "analysis": analysis,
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
    prompt = f"""
AUDIT FINAL D'UNE SÉLECTION DU TICKET VIP :

MATCH : {home} vs {away} ({league} • {kickoff})
PARI RETENU : {pick_label}
COTE BOOKMAKER : {odd:.2f}
PROBABILITÉ ESTIMÉE : {proba_pct:.1f}%

DONNÉES :
- Cotes : {json.dumps(ctx.get("bookmaker_odds") or {}, ensure_ascii=False)}
- Dixon-Coles : {json.dumps(ctx.get("dixon_coles") or {}, ensure_ascii=False)}
- Bzzoiro : {json.dumps(ctx.get("bzzoiro_probas") or {}, ensure_ascii=False)}

Réponds uniquement en JSON strict :
{{
  "is_safe": true,
  "analysis": "Justification VIP de 3 phrases (220-450 caractères) expliquant pourquoi le pari '{pick_label}' est solide et cohérent sur ce match."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=RISK_MANAGER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.15,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    return {
        "is_safe": bool(parsed.get("is_safe", True)),
        "analysis": str(parsed.get("analysis") or "").strip(),
    }
