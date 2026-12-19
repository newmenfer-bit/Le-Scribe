#!/usr/bin/env python3
"""
Le Scribe — publie sur Discord les patch notes de Star Citizen dès leur sortie.

Source : le forum officiel « Patch Notes » de Spectrum (canal 190048).
Envoi : un webhook Discord, avec le nom « Le Scribe ».

Usage :
  python le_scribe.py            vérifie une fois et publie les nouveautés
  python le_scribe.py --test     publie la dernière patch note (pour tester le webhook)
  python le_scribe.py --loop 900 tourne en continu (vérification toutes les 900 s)

Variables d'environnement :
  DISCORD_WEBHOOK_URL   (obligatoire) URL du webhook du salon Discord
  DEEPL_API_KEY         (optionnel) clé DeepL pour traduire les notes en français.
                        Sans clé, les notes sont publiées en anglais.
  INCLUDE_PTU           "true" pour publier aussi les builds de test (PTU, Evocati…). Défaut : false
  SCRIBE_AVATAR_URL     (optionnel) image de profil du Scribe
  STATE_FILE            (optionnel) fichier d'état. Défaut : state.json
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

BOT_NAME = "Le Scribe"
CHANNEL_ID = "190048"  # Spectrum > Star Citizen > Patch Notes
RSI = "https://robertsspaceindustries.com"
FORUM_URL = f"{RSI}/spectrum/community/SC/forum/{CHANNEL_ID}"
THREADS_API = f"{RSI}/api/spectrum/forum/channel/threads"
THREAD_API = f"{RSI}/api/spectrum/forum/thread/nested"
USER_AGENT = "LeScribe/1.0 (bot Discord de guilde, lecture des patch notes)"

MAX_AGE_HOURS = 72         # on ignore les vieux sujets remontés par un commentaire
MAX_SEEN = 500             # taille de la mémoire des sujets déjà vus
DESC_LIMIT = 3900          # limite Discord : 4096 caractères par embed

TEST_MARKERS = ("PTU", "EVOCATI", "TECH-PREVIEW", "TECH PREVIEW")

COLOR_LIVE = 0x2ECC71      # vert
COLOR_TEST = 0xE67E22      # orange
COLOR_HOTFIX = 0x3498DB    # bleu


# --------------------------------------------------------------------------- #
# Lecture de Spectrum
# --------------------------------------------------------------------------- #

def new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    # Une première visite du forum fournit le cookie Rsi-Token que l'API attend.
    try:
        s.get(FORUM_URL, timeout=20)
    except requests.RequestException:
        pass
    token = s.cookies.get("Rsi-Token")
    if token:
        s.headers["x-rsi-token"] = token
    return s


def api_post(session: requests.Session, url: str, payload: dict) -> dict:
    r = session.post(url, json=payload, timeout=30)
    r.raise_for_status()
    body = r.json()
    if not body.get("success", True):
        raise RuntimeError(f"Spectrum a refusé la requête : {body.get('msg')}")
    return body.get("data") or {}


def fetch_threads(session: requests.Session) -> list[dict]:
    data = api_post(session, THREADS_API, {
        "channel_id": CHANNEL_ID,
        "page": 1,
        "sort": "newest",
        "label_id": None,
    })
    threads = data.get("threads") or []
    return [t for t in threads if t.get("id") and t.get("slug")]


def fetch_thread(session: requests.Session, slug: str) -> dict:
    return api_post(session, THREAD_API, {
        "slug": slug,
        "sort": "oldest",
        "target_reply_id": None,
    })


# --------------------------------------------------------------------------- #
# Mise en forme
# --------------------------------------------------------------------------- #

def first_post_blocks(thread: dict) -> list[dict]:
    """Blocs de texte du premier message uniquement (jamais les commentaires)."""
    blocks: list[dict] = []
    for cb in thread.get("content_blocks") or []:
        data = cb.get("data") if isinstance(cb, dict) else None
        if isinstance(data, dict) and isinstance(data.get("blocks"), list):
            blocks.extend(b for b in data["blocks"] if isinstance(b, dict))
    return blocks


def blocks_to_lines(blocks: list[dict]) -> list[dict]:
    """Garde le texte de chaque bloc avec son type, pour le traduire avant la mise en forme."""
    lines: list[dict] = []
    for b in blocks:
        text = (b.get("text") or "").strip()
        if not text:
            continue
        kind = b.get("type", "unstyled")
        if kind.startswith("header"):
            kind = "header"
        elif kind in ("unordered-list-item", "ordered-list-item"):
            kind = "item"
        else:
            kind = "text"
        lines.append({"kind": kind, "depth": int(b.get("depth") or 0), "text": text})
    return lines


def select_lines(lines: list[dict], budget: int) -> tuple[list[dict], bool]:
    """Ne garde que ce qui tiendra dans l'embed (inutile de traduire le reste)."""
    kept, used = [], 0
    for line in lines:
        cost = len(line["text"]) + 6
        if used + cost > budget:
            return kept, True
        kept.append(line)
        used += cost
    return kept, False


def lines_to_markdown(lines: list[dict]) -> str:
    out: list[str] = []
    for line in lines:
        if line["kind"] == "header":
            if out:
                out.append("")
            out.append(f"**{line['text']}**")
        elif line["kind"] == "item":
            depth = line["depth"]
            bullet = "•" if depth == 0 else "◦"
            out.append(f"{'  ' * depth}{bullet} {line['text']}")
        else:
            out.append(line["text"])
    return "\n".join(out).strip()


def blocks_to_markdown(blocks: list[dict]) -> str:
    return lines_to_markdown(blocks_to_lines(blocks))


def truncate(text: str, limit: int, url: str, force_notice: bool = False) -> str:
    notice = f"\n\n… *suite dans les [notes complètes]({url})*"
    if len(text) <= limit:
        return text + notice if force_notice else text
    cut = text[: limit - len(notice)]
    cut = cut[: cut.rfind("\n")] if "\n" in cut else cut
    return cut.rstrip() + notice


# --------------------------------------------------------------------------- #
# Traduction (DeepL)
# --------------------------------------------------------------------------- #

def translate_fr(texts: list[str]) -> list[str] | None:
    """Traduit une liste de textes en français. Renvoie None si impossible."""
    key = os.environ.get("DEEPL_API_KEY", "").strip()
    if not key or not texts:
        return None
    host = "https://api-free.deepl.com" if key.endswith(":fx") else "https://api.deepl.com"
    headers = {"Authorization": f"DeepL-Auth-Key {key}", "User-Agent": USER_AGENT}
    result: list[str] = []
    try:
        for i in range(0, len(texts), 50):  # 50 textes max par requête
            r = requests.post(f"{host}/v2/translate", headers=headers, timeout=30, json={
                "text": texts[i:i + 50],
                "source_lang": "EN",
                "target_lang": "FR",
                "preserve_formatting": True,
            })
            if r.status_code == 456:
                print("::warning::Quota DeepL du mois épuisé, publication en anglais.")
                return None
            r.raise_for_status()
            result.extend(t["text"] for t in r.json()["translations"])
    except (requests.RequestException, KeyError, ValueError) as e:
        print(f"::warning::Traduction impossible ({e}), publication en anglais.")
        return None
    return result if len(result) == len(texts) else None


def classify(subject: str) -> tuple[str, int]:
    up = subject.upper()
    if any(m in up for m in TEST_MARKERS):
        return "Build de test", COLOR_TEST
    if "HOTFIX" in up:
        return "Hotfix", COLOR_HOTFIX
    return "Mise à jour LIVE", COLOR_LIVE


def is_test_build(subject: str) -> bool:
    return any(m in subject.upper() for m in TEST_MARKERS)


def build_embed(thread_meta: dict, thread_full: dict | None) -> dict:
    subject = thread_meta.get("subject") or "Nouvelles patch notes"
    url = f"{FORUM_URL}/thread/{thread_meta['slug']}"
    label, color = classify(subject)

    lines, cut = [], False
    if thread_full:
        # Marge de 20 % : le français est plus long que l'anglais.
        lines, cut = select_lines(blocks_to_lines(first_post_blocks(thread_full)), int(DESC_LIMIT * 0.8))

    title = subject
    translated = translate_fr([subject] + [line["text"] for line in lines])
    if translated:
        title = translated[0]
        for line, fr in zip(lines, translated[1:]):
            line["text"] = fr

    body = lines_to_markdown(lines)
    if not body:
        body = "Les notes sont disponibles sur Spectrum."
        cut = False
    footer = "Star Citizen • Spectrum Patch Notes"
    if translated:
        footer += " • Traduction automatique (DeepL)"

    created = thread_meta.get("time_created")
    timestamp = (
        datetime.fromtimestamp(created, tz=timezone.utc).isoformat()
        if isinstance(created, (int, float)) else datetime.now(timezone.utc).isoformat()
    )

    return {
        "title": title[:256],
        "url": url,
        "color": color,
        "author": {"name": f"📜 {label}"},
        "description": truncate(body, DESC_LIMIT, url, force_notice=cut),
        "footer": {"text": footer},
        "timestamp": timestamp,
    }


# --------------------------------------------------------------------------- #
# Discord
# --------------------------------------------------------------------------- #

def post_to_discord(webhook: str, embed: dict) -> None:
    payload = {"username": BOT_NAME, "embeds": [embed], "allowed_mentions": {"parse": []}}
    avatar = os.environ.get("SCRIBE_AVATAR_URL")
    if avatar:
        payload["avatar_url"] = avatar
    for _ in range(3):
        r = requests.post(webhook, params={"wait": "true"}, json=payload, timeout=30)
        if r.status_code == 429:  # Discord demande d'attendre
            time.sleep(float(r.json().get("retry_after", 2)))
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Discord refuse l'envoi (trop de requêtes).")


# --------------------------------------------------------------------------- #
# État (sujets déjà publiés)
# --------------------------------------------------------------------------- #

def load_state(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def save_state(path: Path, seen: list[str]) -> None:
    path.write_text(json.dumps({"seen": seen[-MAX_SEEN:]}, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# Boucle principale
# --------------------------------------------------------------------------- #

def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "oui")


def run_once(webhook: str, state_path: Path, test: bool = False) -> int:
    include_ptu = env_flag("INCLUDE_PTU")
    session = new_session()

    try:
        threads = fetch_threads(session)
    except (requests.RequestException, RuntimeError, ValueError) as e:
        print(f"::warning::Impossible de lire Spectrum : {e}")
        return 0

    if not threads:
        print("::warning::Aucun sujet trouvé sur le forum Patch Notes.")
        return 0

    if test:
        candidates = [t for t in threads if include_ptu or not is_test_build(t.get("subject", ""))]
        target = max(candidates or threads, key=lambda t: t.get("time_created") or 0)
        full = safe_fetch_thread(session, target["slug"])
        post_to_discord(webhook, build_embed(target, full))
        print(f"Test envoyé : {target.get('subject')}")
        return 0

    state = load_state(state_path)
    ids = [str(t["id"]) for t in threads]

    if state is None:
        save_state(state_path, ids)
        print(f"Premier lancement : {len(ids)} sujets existants mémorisés, rien n'est publié.")
        return 0

    seen = [str(x) for x in state.get("seen", [])]
    now = time.time()
    fresh = [
        t for t in threads
        if str(t["id"]) not in seen
        and (not isinstance(t.get("time_created"), (int, float))
             or now - t["time_created"] < MAX_AGE_HOURS * 3600)
    ]
    fresh.sort(key=lambda t: t.get("time_created") or 0)  # le plus ancien d'abord

    for t in fresh:
        subject = t.get("subject", "")
        if is_test_build(subject) and not include_ptu:
            print(f"Ignoré (build de test) : {subject}")
        else:
            full = safe_fetch_thread(session, t["slug"])
            post_to_discord(webhook, build_embed(t, full))
            print(f"Publié : {subject}")
            time.sleep(1)
        seen.append(str(t["id"]))

    # On mémorise aussi les sujets plus vieux que la limite, pour ne jamais y revenir.
    for i in ids:
        if i not in seen:
            seen.append(i)
    save_state(state_path, seen)

    if not fresh:
        print("Rien de nouveau.")
    return 0


def safe_fetch_thread(session: requests.Session, slug: str) -> dict | None:
    try:
        return fetch_thread(session, slug)
    except (requests.RequestException, RuntimeError, ValueError) as e:
        print(f"::warning::Contenu illisible pour {slug} ({e}), envoi du lien seul.")
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Le Scribe — patch notes Star Citizen sur Discord")
    parser.add_argument("--test", action="store_true", help="publie la dernière patch note")
    parser.add_argument("--loop", type=int, metavar="SECONDES", help="tourne en continu")
    args = parser.parse_args()

    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        print("Erreur : la variable DISCORD_WEBHOOK_URL est vide.", file=sys.stderr)
        return 1

    state_path = Path(os.environ.get("STATE_FILE", "state.json"))

    if args.loop:
        interval = max(args.loop, 300)  # pas plus d'une vérification toutes les 5 min
        print(f"{BOT_NAME} veille : vérification toutes les {interval} s.")
        while True:
            try:
                run_once(webhook, state_path, test=args.test)
            except Exception as e:  # ne jamais arrêter la veille sur une erreur
                print(f"Erreur : {e}")
            args.test = False
            time.sleep(interval)

    return run_once(webhook, state_path, test=args.test)


if __name__ == "__main__":
    sys.exit(main())
