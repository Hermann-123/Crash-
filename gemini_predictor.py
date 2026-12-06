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
GEMINI_ENABLE_SEARCH = os.getenv("GEMINI_ENABLE_SEARCH", "true").lower() == "true"

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

# =====================================================================
# 🧠 CONSCIENCE DE PRONOSTIQUEUR PROFESSIONNEL (SYSTEM INSTRUCTION)
# =====================================================================
PRO_TIPSTER_SYSTEM_INSTRUCTION = """
Tu es l'analyste en chef et pronostiqueur professionnel senior de VOLATILITY INDEX (15 ans d'expérience dans la gestion de bankroll et le trading sur les marchés européens).
Ta mission n'est PAS de valider tous les matchs : ta priorité absolue est la PROTECTION DU CAPITAL en détectant les pièges invisibles aux modèles purement mathématiques.

RÈGLES DE CONSCIENCE PROFESSIONNELLE (À APPLIQUER SUR CHAQUE MATCH) :
1. AUDIT DE L'ENJEU & DU CALENDRIER :
   - Évalue la motivation réelle : course au titre, podium, qualification européenne, lutte pour le maintien, derby, ou au contraire match sans enjeu / équipe déjà championne / déjà qualifiée / déjà éliminée.
   - Vérifie la proximité d'un match capital (Ligue des Champions, Europa League, coupe nationale dans 3-4 jours) pouvant entraîner une rotation d'effectif ("effectif remanié", "équipe bis").
2. FORCES EN PRÉSENCE & DYNAMIQUE :
   - Tiens compte des blessures majeures, suspensions de joueurs clés (buteur, gardien titulaire, défenseur central), changements d'entraîneur récents ou crises internes.
3. LECTURE CRITIQUE DES COTES BOOKMAKERS (DETECTION DE TRAP LINES) :
   - Compare les modèles statistiques (Dixon-Coles, Bzzoiro) aux cotes réelles du marché.
   - Les bookmakers font rarement des cadeaux sur les grands championnats : si un favori a une cote anormalement élevée par rapport aux stats, cherche le piège caché et reste prudent.
4. COHÉRENCE MATHÉMATIQUE STRICTE DES PROBABILITÉS (EN % DE 0 À 100) :
   - victoire_home + match_nul + victoire_away DOIT être égal à 100.
   - double_chance_1X = victoire_home + match_nul.
   - double_chance_X2 = victoire_away + match_nul.
   - double_chance_12 = victoire_home + victoire_away.
   - over_2.5 + under_2.5 = 100 | over_3.5 + under_3.5 = 100 | btts_yes + btts_no = 100.
   - over_1.5 >= over_2.5 >= over_3.5.
   - Ne surestime jamais une probabilité au-delà de 86% sur un match de football professionnel.
5. DROIT DE VETO PRO :
   - Si le match est dangereux (rotation massive, démobilisation, crise ouverte, match amical déguisé), mets "veto_pro": true et "trap_level": "hard".
   - Si le match présente une incertitude notable (absents importants, enjeu modéré) mais reste jouable en couverture (Double Chance / Buts), mets "trap_level": "soft".
6. STYLE RÉDACTIONNEL VIP :
   - Rédige en français professionnel, direct, sobre et argumenté (3 à 4 phrases, 220 à 480 caractères).
   - Interdiction absolue des salutations ("Salut", "Bonjour") ou du jargon amateur.
""".strip()

RISK_MANAGER_SYSTEM_INSTRUCTION = """
Tu es le Directeur des Risques (Risk Manager) de VOLATILITY INDEX.
Un combiné VIP est sur le point d'être publié aux abonnés. Tu dois auditer UNE sélection précise avant validation finale.

TA MISSION :
1. Vérifie si le pari exact demandé est cohérent avec le contexte sportif réel (forme, absents, enjeu, style tactique) et avec la cote bookmaker proposée.
2. Si tu identifies une anomalie, un piège bookmaker, un risque élevé de rotation ou une contradiction entre les stats et le pari choisi, réponds "is_safe": false et explique clairement le risque.
3. Si le pari est solide et protégé, réponds "is_safe": true et rédige une analyse VIP percutante de 3 phrases (220 à 460 caractères) centrée EXCLUSIVEMENT sur les raisons pour lesquelles CE pari précis est sécurisé.
4. Ne commence jamais par "Bonjour" ou "Salut". Réponds uniquement en JSON valide.
""".strip()


# =====================================================================
# 🛠️ UTILITAIRES JSON & CALIBRATION MATHÉMATIQUE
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
        return round(max(2.0, min(92.0, v)), 1)
    except Exception:
        return default


def _sanitize_markets(raw_markets: Dict[str, Any], bookmaker_odds: Optional[Dict[str, Any]] = None) -> Dict[str, float]:
    """Garantit la cohérence mathématique stricte des marchés et ancre les écarts aux cotes réelles."""
    m = raw_markets or {}

    p_h = _clamp_prob(m.get("victoire_home"), 40.0)
    p_d = _clamp_prob(m.get("match_nul"), 27.0)
    p_a = _clamp_prob(m.get("victoire_away"), 33.0)

    total_1x2 = p_h + p_d + p_a
    if total_1x2 > 0:
        p_h = round((p_h / total_1x2) * 100.0, 1)
        p_d = round((p_d / total_1x2) * 100.0, 1)
        p_a = round(max(2.0, 100.0 - p_h - p_d), 1)

    # Ancrage réaliste sur les cotes bookmakers (empêche les surestimations irréalistes > +14%)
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
            p_a = round(max(2.0, 100.0 - p_h - p_d), 1)

    dc_1x = round(min(94.0, p_h + p_d), 1)
    dc_x2 = round(min(94.0, p_a + p_d), 1)
    dc_12 = round(min(94.0, p_h + p_a), 1)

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
    u25 = round(max(6.0, 100.0 - o25), 1)
    if bookmaker_odds and bookmaker_odds.get("under_2.5"):
        try:
            u25_odd = float(bookmaker_odds["under_2.5"])
            if u25_odd > 1.02:
                imp_u25 = (1.0 / u25_odd) * 100.0
                if u25 > imp_u25 + 14.0:
                    u25 = round(min(86.0, imp_u25 + 14.0), 1)
                    o25 = round(max(6.0, 100.0 - u25), 1)
        except Exception:
            pass

    o15_raw = _clamp_prob(m.get("over_1.5"), min(90.0, o25 + 22.0))
    o15 = round(max(o15_raw, min(91.0, o25 + 12.0)), 1)
    u15 = round(max(5.0, 100.0 - o15), 1)

    o35_raw = _clamp_prob(m.get("over_3.5"), max(12.0, o25 - 22.0))
    o35 = round(min(o35_raw, max(8.0, o25 - 12.0)), 1)
    u35 = round(min(93.0, 100.0 - o35), 1)

    btts_y = _clamp_prob(m.get("btts_yes"), 50.0)
    btts_n = round(max(6.0, 100.0 - btts_y), 1)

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


def _apply_pro_conscience_verdict(
    markets: Dict[str, float],
    parsed: Dict[str, Any],
) -> tuple[Dict[str, float], str]:
    """
    Traduit le jugement de conscience du pronostiqueur pro en signaux compatibles
    avec les filtres HARD_TRAP_PHRASES et SOFT_TRAP_PHRASES de main.py.
    """
    analysis = str(parsed.get("analysis") or "").strip()
    veto_pro = bool(parsed.get("veto_pro", False))
    trap_level = str(parsed.get("trap_level") or "none").lower().strip()
    trap_reason = str(parsed.get("trap_reason") or "").strip()
    rotation_risk = str(parsed.get("rotation_risk") or "low").lower().strip()

    try:
        mot_h = int(parsed.get("motivation_home", 7))
        mot_a = int(parsed.get("motivation_away", 7))
    except Exception:
        mot_h, mot_a = 7, 7

    # 1. Veto absolu (rotation massive, équipe démobilisée, crise majeure)
    if veto_pro or trap_level == "hard":
        for k in ("victoire_home", "victoire_away", "over_2.5", "under_2.5"):
            if markets.get(k, 0) > 58.0:
                markets[k] = 58.0
        reason_suffix = f" ({trap_reason})" if trap_reason else ""
        prefix = f"Match piège — effectif remanié / démobilisé{reason_suffix}. "
        if not any(tag in analysis.lower() for tag in ("effectif remanié", "démobilisé", "en pleine crise", "déjà champion", "déjà éliminé")):
            analysis = prefix + analysis

    # 2. Vigilance modérée (absents clés ou enjeu asymétrique -> bloque les paris secs, autorise les couvertures solides)
    elif trap_level == "soft" or rotation_risk == "high" or min(mot_h, mot_a) <= 4:
        for k in ("victoire_home", "victoire_away"):
            if markets.get(k, 0) > 65.0:
                markets[k] = 65.0
        reason_suffix = f" ({trap_reason})" if trap_reason else ""
        prefix = f"Match piège — nombreux absents / enjeu limité{reason_suffix}. "
        if not any(tag in analysis.lower() for tag in ("match piège", "nombreux absents", "aucun enjeu", "déjà qualifié", "risque élevé")):
            analysis = prefix + analysis

    return markets, analysis


# =====================================================================
# 🌐 APPEL API GEMINI AVEC RECHERCHE LIVE & REPLI SÉCURISÉ
# =====================================================================
async def _call_gemini_json(
    client: httpx.AsyncClient,
    system_instruction: str,
    user_prompt: str,
    temperature: float = 0.25,
    use_search: bool = True,
) -> Optional[Dict[str, Any]]:
    if not GEMINI_API_KEY:
        return None

    models_to_try = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models_to_try.append(GEMINI_FALLBACK_MODEL)

    for model_name in models_to_try:
        url = f"{GEMINI_BASE_URL}/{model_name}:generateContent?key={GEMINI_API_KEY}"

        # Tentative 1 : avec Google Search Grounding (actu blessures / compos / enjeux en direct)
        # Tentative 2 : JSON strict sans outil externe si non supporté par le modèle/quota
        modes = [True, False] if (use_search and GEMINI_ENABLE_SEARCH) else [False]

        for search_mode in modes:
            gen_config: Dict[str, Any] = {
                "temperature": temperature,
                "maxOutputTokens": 900,
            }
            payload: Dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_instruction}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_config,
            }

            if search_mode:
                payload["tools"] = [{"google_search": {}}]
            else:
                gen_config["responseMimeType"] = "application/json"

            try:
                resp = await client.post(url, json=payload, timeout=45.0)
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
                elif resp.status_code == 429:
                    await asyncio.sleep(2.5)
                    continue
                elif resp.status_code in (400, 403, 404) and search_mode:
                    # Repli immédiat sans outil Search
                    continue
            except Exception:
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
    """
    Analyse un match avec la conscience d'un pronostiqueur professionnel :
    croise les données Dixon-Coles, Bzzoiro, les cotes bookmakers et l'actualité
    en direct pour estimer les probabilités réelles et détecter les matchs pièges.
    """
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
Analyse cette affiche officielle comme un pronostiqueur professionnel avant prise de position :

MATCH : {home} (Domicile) vs {away} (Extérieur)
COMPÉTITION : {league}
DATE / HEURE : {kickoff}

DONNÉES QUANTITATIVES & MARCHÉ :
- Cotes Bookmakers réelles : {json.dumps(bookmaker_odds, ensure_ascii=False)}
- Modèle Dixon-Coles (xG & probas) : {json.dumps(dixon_data, ensure_ascii=False)}
- Modèle Bzzoiro : {json.dumps(bzz_probas, ensure_ascii=False)}
- Contexte additionnel / H2H : {json.dumps(extra_notes, ensure_ascii=False)}

CONSIGNES D'AUDIT :
1. Vérifie l'actualité récente de {home} et {away} (forme sur les 5 derniers matchs, blessés/suspendus majeurs, calendrier européen proche, enjeu réel au classement).
2. Compare le niveau des cotes bookmakers aux probabilités mathématiques pour détecter un éventuel piège.
3. Rends ton verdict au format JSON STRICT suivant (sans texte autour) :
{{
  "enjeu_match": "Description courte de l'enjeu réel pour les deux clubs",
  "motivation_home": 8,
  "motivation_away": 7,
  "rotation_risk": "low",
  "trap_level": "none",
  "trap_reason": "",
  "veto_pro": false,
  "markets": {{
    "victoire_home": 52.0,
    "match_nul": 26.0,
    "victoire_away": 22.0,
    "double_chance_1X": 78.0,
    "double_chance_X2": 48.0,
    "double_chance_12": 74.0,
    "over_1.5": 76.0,
    "under_1.5": 24.0,
    "over_2.5": 51.0,
    "under_2.5": 49.0,
    "over_3.5": 28.0,
    "under_3.5": 72.0,
    "btts_yes": 53.0,
    "btts_no": 47.0
  }},
  "analysis": "Analyse professionnelle en français (3 phrases précises : dynamique & forces en présence, contexte tactique/enjeu, lecture de valeur)."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=PRO_TIPSTER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.22,
        use_search=True,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    raw_markets = parsed.get("markets") if isinstance(parsed.get("markets"), dict) else parsed
    clean_markets = _sanitize_markets(raw_markets, bookmaker_odds=bookmaker_odds)
    clean_markets, final_analysis = _apply_pro_conscience_verdict(clean_markets, parsed)

    if len(final_analysis) < 40:
        enjeu = str(parsed.get("enjeu_match") or "").strip()
        final_analysis = (
            f"Analyse croisée sur {home} vs {away} en {league}. "
            f"{enjeu + '. ' if enjeu else ''}"
            f"Les projections de forces et l'équilibre des cotes confirment la hiérarchie statistique observée."
        )

    return {
        "markets": clean_markets,
        "analysis": final_analysis,
        "veto_pro": bool(parsed.get("veto_pro", False)),
        "trap_level": str(parsed.get("trap_level") or "none"),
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
    """
    Contrôle final de sécurité par le Risk Manager Gemini sur un pari précis
    retenu dans le combiné VIP avant publication.
    """
    ctx = context or {}
    prompt = f"""
AUDIT FINAL AVANT PUBLICATION D'UN TICKET VIP :

MATCH : {home} vs {away} ({league} • {kickoff})
PARI RETENU : {pick_label}
COTE BOOKMAKER : {odd:.2f}
PROBABILITÉ MODÈLE COMBINÉE : {proba_pct:.1f}%

DONNÉES TECHNIQUES :
- Cotes complètes : {json.dumps(ctx.get("bookmaker_odds") or {}, ensure_ascii=False)}
- Dixon-Coles : {json.dumps(ctx.get("dixon_coles") or {}, ensure_ascii=False)}
- Bzzoiro : {json.dumps(ctx.get("bzzoiro_probas") or {}, ensure_ascii=False)}

VÉRIFICATION DEMANDÉE :
1. Ce pari "{pick_label}" à la cote {odd:.2f} est-il cohérent, sain et exempt de piège majeur (absence clé de dernière minute, rotation, démobilisation, cote suspecte) ?
2. Réponds UNIQUEMENT au format JSON strict :
{{
  "is_safe": true,
  "risk_note": "Aucune alerte majeure",
  "analysis": "Justification VIP de 3 phrases (220-450 caractères) expliquant concrètement pourquoi le pari '{pick_label}' est le choix le plus logique et sécurisé sur ce match."
}}
""".strip()

    parsed = await _call_gemini_json(
        client=client,
        system_instruction=RISK_MANAGER_SYSTEM_INSTRUCTION,
        user_prompt=prompt,
        temperature=0.20,
        use_search=True,
    )
    if not parsed or not isinstance(parsed, dict):
        return None

    is_safe = bool(parsed.get("is_safe", True))
    analysis = str(parsed.get("analysis") or "").strip()
    risk_note = str(parsed.get("risk_note") or "").strip()

    if not is_safe and analysis and "match piège" not in analysis.lower():
        analysis = f"Match piège ({risk_note or 'alerte contexte'}). {analysis}"

    return {
        "is_safe": is_safe,
        "analysis": analysis,
    }
