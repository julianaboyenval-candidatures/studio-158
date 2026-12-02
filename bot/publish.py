#!/usr/bin/env python3
"""Publication automatique Studio 158 : Instagram + Facebook, via l'API Graph de Meta.

Lancé chaque heure par la routine de publication. Aucun choix créatif ici : le script publie
exactement ce qui a été validé dans le planning, à l'heure prévue (heure de Paris).

Environnement : STUDIO_BOT_EMAIL, STUDIO_BOT_PASSWORD (planning), STUDIO_META_PAGE_TOKEN (jeton de la Page).
Ne jamais afficher ces valeurs.

Usage :
  publish.py            publie ce qui est dû
  publish.py --test     vérifie l'accès Meta et liste ce qui serait publié, sans rien publier ni modifier

Sortie : une ligne JSON par événement ; la dernière ligne est un résumé {"resume": …}.
"""
import datetime, json, os, sys, time, urllib.error, urllib.parse, urllib.request, zoneinfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import studio  # même dossier : accès au planning

GRAPH = "https://graph.facebook.com/v21.0"
PARIS = zoneinfo.ZoneInfo("Europe/Paris")
AVANCE_MIN = 10        # on publie jusqu'à 10 min avant l'heure prévue
RETARD_MAX_H = 26      # au-delà, on ne publie plus un post oublié (il passe en « erreur »)
TEST = "--test" in sys.argv


def log(**kw):
    print(json.dumps(kw, ensure_ascii=False), flush=True)


def graph(method, path, **params):
    tok = os.environ.get("STUDIO_META_PAGE_TOKEN", "").strip()
    if not tok:
        raise RuntimeError("STUDIO_META_PAGE_TOKEN manquant dans l'environnement")
    params["access_token"] = tok
    data = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH}/{path}"
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error", {})
            msg = f"{err.get('message', '')} (code {err.get('code')}/{err.get('error_subcode', '-')})"
        except Exception:
            msg = f"HTTP {e.code}"
        raise RuntimeError("Meta : " + msg) from None


PAGE_ID = "764611113408724"  # Page Facebook Studio 158 (identifiant public, pas un secret)


def compte():
    """Page Facebook et compte Instagram reliés au jeton.

    Accepte un jeton de Page (recommandé) ou un jeton utilisateur : dans ce cas, on récupère
    à la volée le jeton de la Page Studio 158 via me/accounts.
    """
    moi = graph("GET", "me", fields="id,name")  # champs valables pour une Page comme pour un utilisateur
    if moi.get("id") == PAGE_ID:
        page = graph("GET", PAGE_ID, fields="id,name,instagram_business_account{id,username}")
    else:
        comptes = graph("GET", "me/accounts", fields="id,name,access_token,instagram_business_account{id,username}").get("data", [])
        page = next((p for p in comptes if p.get("id") == PAGE_ID), None)
        if not page:
            raise RuntimeError("Ce jeton n'a pas accès à la Page Studio 158.")
        os.environ["STUDIO_META_PAGE_TOKEN"] = page["access_token"]  # la suite utilise le jeton de la Page
    ig = page.get("instagram_business_account") or {}
    if not ig.get("id"):
        raise RuntimeError("Aucun compte Instagram professionnel n'est relié à cette Page Facebook.")
    return page["id"], page["name"], ig["id"], ig.get("username", "")


def quand(p):
    try:
        return datetime.datetime.fromisoformat(f"{p['date']}T{p.get('time') or '20:30'}").replace(tzinfo=PARIS)
    except Exception:
        return None


def prochain_creneau(apres, slots):
    """Premier créneau des réglages strictement après `apres`."""
    for d in range(1, 15):
        jour = (apres + datetime.timedelta(days=d - 1)).date()
        dow = (jour.weekday() + 1) % 7  # 0 = dimanche, comme dans la page
        for s in sorted(slots, key=lambda s: s["time"]):
            if s["dow"] == dow:
                t = datetime.datetime.fromisoformat(f"{jour}T{s['time']}").replace(tzinfo=PARIS)
                if t > apres:
                    return t
    return apres + datetime.timedelta(days=7)


def publier_instagram(ig_id, image, caption):
    c = graph("POST", f"{ig_id}/media", image_url=image, caption=caption)["id"]
    for _ in range(20):  # Instagram prépare l'image avant de pouvoir la publier
        st = graph("GET", c, fields="status_code").get("status_code")
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram a refusé l'image (statut {st})")
        time.sleep(5)
    media = graph("POST", f"{ig_id}/media_publish", creation_id=c)["id"]
    perma = graph("GET", media, fields="permalink").get("permalink", "")
    return media, perma


def publier_facebook(page_id, image, caption):
    r = graph("POST", f"{page_id}/photos", url=image, message=caption, published="true")
    return r.get("post_id") or r.get("id")


def main():
    now = datetime.datetime.now(PARIS)
    tok = studio.login()
    rows = studio.req("GET", "/rest/v1/studio_docs?select=col,id,data&col=in.(posts,meta)&limit=5000", token=tok)
    posts = {r["id"]: r["data"] for r in rows if r["col"] == "posts"}
    settings = next((r["data"] for r in rows if r["col"] == "meta" and r["id"] == "settings"), {}) or {}
    mode = settings.get("mode", "prudent")
    slots = settings.get("slots") or [{"dow": 2, "time": "20:30"}, {"dow": 5, "time": "12:30"}]

    def save(pid, p):
        if TEST:
            return
        studio.req("POST", "/rest/v1/studio_docs?on_conflict=col,id", {"col": "posts", "id": pid, "data": p},
                   token=tok, headers={"Prefer": "resolution=merge-duplicates,return=minimal"})

    def hist(p, action, text=""):
        p["history"] = (p.get("history") or []) + [{"at": now.isoformat(timespec="seconds"), "by": "claude", "action": action, "text": text}]
        p["updatedAt"] = now.isoformat(timespec="seconds")

    try:
        page_id, page_nom, ig_id, ig_nom = compte()
        log(meta="ok", page=page_nom, instagram=ig_nom)
    except Exception as e:
        log(erreur_meta=str(e))
        log(resume={"publies": 0, "erreurs": 1, "decales": 0, "probleme_acces": str(e)})
        return 2

    publies = erreurs = decales = 0
    for pid, p in sorted(posts.items(), key=lambda kv: (kv[1].get("date") or "", kv[1].get("time") or "")):
        t = quand(p) if p.get("date") else None
        if not t or t > now + datetime.timedelta(minutes=AVANCE_MIN):
            continue
        st = p.get("status")
        a_publier = st == "valide" or (st == "a_valider" and mode == "auto")
        if st in ("a_valider", "a_retravailler") and not a_publier:
            # Mode prudent : jamais publié sans validation → décalé au créneau suivant.
            nt = prochain_creneau(max(now, t), slots)
            log(decale=pid, de=t.isoformat(), vers=nt.isoformat(), raison="pas encore validé")
            p["date"], p["time"] = nt.date().isoformat(), nt.strftime("%H:%M")
            hist(p, "decale", f"Pas validé à temps : décalé au {nt.strftime('%d/%m à %H:%M')}")
            save(pid, p)
            decales += 1
            continue
        if not a_publier:
            continue
        if now - t > datetime.timedelta(hours=RETARD_MAX_H):
            p["status"], p["error"] = "erreur", "Heure de publication dépassée depuis plus d'un jour : choisis une nouvelle date puis « Réessayer »."
            hist(p, "erreur", p["error"])
            save(pid, p)
            erreurs += 1
            log(erreur=pid, message=p["error"])
            continue
        if not p.get("image") or not p.get("caption"):
            log(saute=pid, raison="image ou légende manquante")
            continue
        if TEST:
            log(serait_publie=pid, quand=t.isoformat())
            continue
        try:
            if not p.get("igId"):
                p["igId"], p["permalink"] = publier_instagram(ig_id, p["image"], p["caption"])
                save(pid, p)  # mémorise tout de suite : pas de doublon si Facebook échoue ensuite
            if not p.get("fbId"):
                p["fbId"] = publier_facebook(page_id, p["image"], p["caption"])
            p["status"], p["error"] = "publie", ""
            p["publishedAt"] = datetime.datetime.now(PARIS).isoformat(timespec="seconds")
            hist(p, "publie", "Instagram + Facebook")
            save(pid, p)
            publies += 1
            log(publie=pid, permalink=p.get("permalink", ""))
        except Exception as e:
            p["status"], p["error"] = "erreur", str(e)[:400]
            hist(p, "erreur", p["error"])
            save(pid, p)
            erreurs += 1
            log(erreur=pid, message=p["error"])

    log(resume={"publies": publies, "erreurs": erreurs, "decales": decales, "test": TEST})
    return 1 if erreurs else 0


if __name__ == "__main__":
    sys.exit(main())
