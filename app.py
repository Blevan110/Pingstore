"""Pingstore : place de marché, messagerie et factures, avec publicité (gratuit) et abonnement."""
import io, os, secrets, sqlite3, time
from datetime import date, datetime, timedelta
from functools import lru_cache, wraps
from pathlib import Path

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from jinja2 import DictLoader
from PIL import Image, ImageDraw, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

# ============ À MODIFIER AVANT DE PUBLIER ============
NOM_APP = "Pingstore"
PRIX_MENSUEL = 1000                       # FCFA pour 30 jours
NUMERO_PAIEMENT = "VOTRE NUMERO ORANGE/MOOV MONEY"
CONTACT = "VOTRE NUMERO DE TELEPHONE"
MOT_DE_PASSE_ADMIN = ""                   # 10 caractères minimum
FACTURES_GRATUITES = 5                    # par mois
CENTRE_CARTE = [12.582, -1.297]           # Ziniaré ; Ouagadougou : [12.3714, -1.5197]
INDICATIF_PAYS = "226"                    # ajouté aux numéros à 8 chiffres (WhatsApp)
PUB_TEXTE = ""                            # annonce d'un commerçant (vide = pas d'encart)
PUB_LIEN = ""                             # site de l'annonceur (facultatif)
ADSENSE_CLIENT = ""                       # "ca-pub-..." après accord de Google
# =====================================================

NUMERO_PAIEMENT = os.environ.get("NUMERO_PAIEMENT", NUMERO_PAIEMENT)
CONTACT = os.environ.get("CONTACT", CONTACT)
MOT_DE_PASSE_ADMIN = os.environ.get("MOT_DE_PASSE_ADMIN", MOT_DE_PASSE_ADMIN)
DOSSIER = Path(__file__).resolve().parent
BASE = os.environ.get("BASE_DONNEES", str(DOSSIER / "donnees.db"))
DONNEES = Path(BASE).resolve().parent
DONNEES.mkdir(parents=True, exist_ok=True)
CLE = DONNEES / "cle_secrete.txt"
if not CLE.exists():
    CLE.write_text(secrets.token_hex(32))

PHOTOS = DONNEES / "photos"
PHOTOS.mkdir(exist_ok=True)
CATEGORIES = ["Alimentation", "Mode", "Beauté", "Électronique", "Maison", "Autres"]
ICONES = dict(zip(CATEGORIES, ["🍚", "👗", "💄", "📱", "🏠", "🎁"]))

app = Flask(__name__)
app.config.update(SECRET_KEY=CLE.read_text(), SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1", MAX_CONTENT_LENGTH=8_000_000)
essais = {}
envois = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, tel TEXT UNIQUE, boutique TEXT,
  mdp TEXT, fin_abo TEXT, suspendu INTEGER DEFAULT 0,
  verifie INTEGER DEFAULT 0,
  lat REAL, lng REAL);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, de INTEGER, a INTEGER,
  texte TEXT, quand TEXT, lu INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS blocages(user_id INTEGER, bloque INTEGER, UNIQUE(user_id, bloque));
CREATE TABLE IF NOT EXISTS signalements(id INTEGER PRIMARY KEY, auteur INTEGER, cible INTEGER,
  motif TEXT, jour TEXT);
CREATE TABLE IF NOT EXISTS factures(id INTEGER PRIMARY KEY, user_id INTEGER, client TEXT,
  jour TEXT, total INTEGER, payee INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS lignes(facture_id INTEGER, article TEXT, qte INTEGER, prix INTEGER);
CREATE TABLE IF NOT EXISTS produits(id INTEGER PRIMARY KEY, user_id INTEGER, nom TEXT,
  prix INTEGER, categorie TEXT DEFAULT 'Autres', photo TEXT,
  dispo INTEGER DEFAULT 1, UNIQUE(user_id, nom));
CREATE TABLE IF NOT EXISTS paiements(id INTEGER PRIMARY KEY, user_id INTEGER,
  reference TEXT UNIQUE, jour TEXT, statut TEXT DEFAULT 'attente');
"""

def db():
    if "db" not in g:
        g.db = sqlite3.connect(BASE, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def fermer(_):
    if "db" in g:
        g.db.close()

with sqlite3.connect(BASE) as c:
    c.executescript(SCHEMA)
    if "suspendu" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]:
        c.execute("ALTER TABLE users ADD COLUMN suspendu INTEGER DEFAULT 0")
    if "verifie" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]:
        c.execute("ALTER TABLE users ADD COLUMN verifie INTEGER DEFAULT 0")
    existantes = [r[1] for r in c.execute("PRAGMA table_info(users)")]
    for colonne in ("lat", "lng"):
        if colonne not in existantes:
            c.execute(f"ALTER TABLE users ADD COLUMN {colonne} REAL")
    for table, colonne in (("factures", "payee"), ("produits", "dispo")):
        if colonne not in [r[1] for r in c.execute(f"PRAGMA table_info({table})")]:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {colonne} INTEGER DEFAULT 1")
    colonnes = [r[1] for r in c.execute("PRAGMA table_info(produits)")]
    if "categorie" not in colonnes:
        c.execute("ALTER TABLE produits ADD COLUMN categorie TEXT DEFAULT 'Autres'")
    if "photo" not in colonnes:
        c.execute("ALTER TABLE produits ADD COLUMN photo TEXT")

def utilisateur():
    uid = session.get("uid")
    return db().execute("SELECT * FROM users WHERE id=? AND NOT suspendu", (uid,)).fetchone() if uid else None

def premium(u):
    return bool(u and u["fin_abo"] and u["fin_abo"] >= date.today().isoformat())

def nb_ce_mois(uid):
    return db().execute("SELECT COUNT(*) FROM factures WHERE user_id=? AND jour LIKE ?",
                        (uid, date.today().strftime("%Y-%m") + "%")).fetchone()[0]

def connecte(f):
    @wraps(f)
    def interne(*a, **k):
        g.u = utilisateur()
        if g.u:
            return f(*a, **k)
        session["apres"] = request.path if request.method == "GET" else "/panier"
        flash("Connectez-vous ou créez un compte pour continuer.")
        return redirect(url_for("connexion"))
    return interne

def trop_d_essais(cle):
    recents = [t for t in essais.get(cle, []) if time.time() - t < 600]
    essais[cle] = recents + [time.time()]
    return len(recents) >= 8

@app.before_request
def anti_csrf():
    session.setdefault("csrf", secrets.token_hex(16))
    if request.method == "POST" and not secrets.compare_digest(
            request.form.get("csrf", "").encode(), session["csrf"].encode()):
        abort(400)

@app.context_processor
def commun():
    u = utilisateur()
    nonlus = db().execute("SELECT COUNT(*) FROM messages WHERE a=? AND NOT lu",
                          (u["id"],)).fetchone()[0] if u else 0
    reste = (date.fromisoformat(u["fin_abo"]) - date.today()).days if u and u["fin_abo"] else None
    return dict(expire_dans=reste if reste is not None and 0 <= reste <= 3 else None, nonlus=nonlus, u=u, premium=premium(u), NOM=NOM_APP, PRIX=PRIX_MENSUEL,
                NUMERO=NUMERO_PAIEMENT, CONTACT=CONTACT, PUB_TEXTE=PUB_TEXTE,
                PUB_LIEN=PUB_LIEN, CATEGORIES=CATEGORIES, CENTRE=CENTRE_CARTE, ICONES=ICONES, ADSENSE=ADSENSE_CLIENT, GRATUIT=FACTURES_GRATUITES)

@app.template_filter("fcfa")
def fcfa(n):
    return f"{n:,}".replace(",", " ") + " FCFA"

PAGES = {}
PAGES["base.html"] = """<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{{NOM}}</title>
<link rel="manifest" href="/manifest.json"><meta name="theme-color" content="#00B87C">
<link rel="icon" type="image/png" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png">
<meta property="og:image" content="{{url_for('icon', _external=True)}}">
{% if ADSENSE and not premium %}<script async crossorigin="anonymous"
src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client={{ADSENSE}}"></script>{% endif %}
<style>
:root{color-scheme:light;--vert:#00B87C;--orange:#FF6B35;--texte:#111827;--bord:#E2E8F0}
body{font-family:system-ui,sans-serif;max-width:600px;margin:auto;padding:16px;color:var(--texte);background:#F8FAFC}
h2{font-size:26px;margin-bottom:8px}
a{color:var(--vert);font-weight:600}
nav{display:flex;flex-wrap:wrap;align-items:center;gap:14px;padding:10px 0;border-bottom:1px solid var(--bord)}
nav a,footer a{text-decoration:none}
footer{text-align:center;padding:24px 0;font-size:13px}
input,button,.bouton,select,textarea{font:inherit;font-size:16px;padding:12px;margin:4px 0;box-sizing:border-box;width:100%;border-radius:12px}
input,select,textarea{background:#fff;border:1px solid var(--bord);color:var(--texte);min-width:0}
input[type=checkbox]{width:auto;margin-right:8px}
input:focus,select:focus,textarea:focus{outline:2px solid var(--vert)}
button,.bouton{display:block;text-align:center;text-decoration:none;border:0;font-weight:700;cursor:pointer;
 background:var(--vert);color:#06291d}
.second{background:var(--orange);color:#2b0f03}
.carte,form,table{background:#fff;border:1px solid var(--bord);border-radius:16px;padding:12px;margin:10px 0}
table{width:100%;box-sizing:border-box;border-collapse:separate;border-spacing:0}
td,th{border-bottom:1px solid var(--bord);padding:8px 4px;text-align:left}
form.mini{border:0;padding:0;margin:0;background:none}
.mini button{padding:6px 8px;font-size:13px;width:auto}
.etat{display:inline-block;border-radius:8px;padding:2px 8px;font-size:13px;font-weight:700;background:#e6f8f2}
.etat.non{background:#fff0e9}
.alerte{background:#fff0e9;border:1px solid var(--orange);border-radius:12px;padding:12px;margin:0 0 10px}
.ligne{display:grid;grid-template-columns:3fr 1fr 2fr;gap:4px}
.ligne input{padding:12px 6px}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.stats b{display:block;font-size:22px;color:var(--vert)}
#total{font-size:24px;text-align:right}
.pub{display:block;background:#fff;border:1px dashed var(--orange);border-radius:16px;padding:12px;margin:16px 0;text-align:center;text-decoration:none;color:var(--texte)}
.carte-geo{height:320px;border-radius:16px;border:1px solid var(--bord);margin:10px 0;z-index:0}
.leaflet-container a.bouton{color:#06291d;margin:6px 0;padding:8px}
[hidden]{display:none!important}
#installer{width:auto;margin:10px 0 0 auto;padding:8px 14px;font-size:14px}
#aide-installer{position:fixed;inset:0;background:#0008;display:flex;align-items:center;justify-content:center;padding:20px;z-index:2000}
#aide-installer div{background:#fff;border-radius:16px;padding:20px;max-width:340px}
.msg{background:#e6f8f2;border-radius:12px;padding:12px}
.badge:not(:empty){background:var(--orange);color:#2b0f03;border-radius:10px;padding:0 7px;font-weight:700}
.bulle{max-width:80%;width:fit-content;padding:8px 12px;border-radius:14px;margin:6px 0;background:#fff;
 border:1px solid var(--bord);white-space:pre-wrap;overflow-wrap:anywhere}
.bulle.moi{margin-left:auto;background:#d9f5ea;border-color:#b5ead6}
.bulle small{display:block;opacity:.6;font-size:11px;text-align:right}
.envoi{display:flex;gap:6px;position:sticky;bottom:0}
.envoi button{width:auto}
.hero{text-align:center;padding:30px 16px;border-radius:24px;margin:14px 0;color:var(--texte);
 background:linear-gradient(135deg,#d9f7ec,#fff 55%,#ffe7dc);border:1px solid var(--bord)}
.hero h1{font-size:34px;line-height:1.15;margin:0 0 10px}
.hero p{margin:0 0 16px}
.hero a.lien{display:inline-block;margin-top:8px}
.puces{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:12px 0}
.puces a{background:#fff;border:1px solid var(--bord);border-radius:16px;padding:12px 4px;text-align:center;
 text-decoration:none;color:var(--texte);font-size:13px}
.puces a span{display:block;font-size:28px}
.grille{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.grille .carte{margin:0;display:flex;flex-direction:column;transition:transform .2s,border-color .2s}
.grille .carte:hover{transform:translateY(-4px);border-color:var(--vert)}
.grille img,.vide{width:100%;aspect-ratio:1;object-fit:cover;border-radius:10px}
.vide{display:flex;align-items:center;justify-content:center;font-size:56px;background:linear-gradient(135deg,#d9f7ec,#ffe7dc)}
.prix{font-size:19px;font-weight:800;color:var(--vert)}
.carte button{margin-top:auto}
@media print{nav,footer,.pub,.msg,.alerte,.cache,button,.bouton{display:none}
 body{background:#fff;color:#000;padding:0}.carte,table{border-color:#ccc}td,th{border-color:#ccc}}
</style></head><body>
{% if expire_dans is not none %}<p class="alerte">⏰ Votre abonnement expire {% if expire_dans == 0 %}aujourd'hui{% else %}dans {{expire_dans}} jour{{'s' if expire_dans > 1}}{% endif %}.
<a href="/abonnement">Renouveler</a></p>{% endif %}
<nav><a href="/marche"><b>{{NOM}}</b></a><a href="/panier">🛒 Panier <span id="nbp"></span></a>
{% if not u %}<a href="/connexion">Connexion</a>{% else %}<a href="/messages">💬 Messages <span id="nl" class="badge">{{nonlus or ''}}</span></a>{% endif %}{% if u %}<a href="/">Mon espace</a><a href="/produits">Mes produits</a><a href="/abonnement">Abonnement</a>
<a href="/deconnexion">Quitter</a>{% endif %}</nav>
<button type="button" id="installer" class="cache" hidden>📲 Installer l'appli</button>
<div id="aide-installer" class="cache" role="dialog" aria-modal="true" aria-label="Aide à l'installation" hidden><div>
<p>Pour installer Pingstore sur ton téléphone : appuie sur le menu (⋮ ou Partager) de ton navigateur puis
choisis 'Ajouter à l'écran d'accueil'</p><button type="button" id="fermer-aide">Compris</button></div></div>
{% for m in get_flashed_messages() %}<p class="msg">{{m}}</p>{% endfor %}
{% block contenu %}{% endblock %}
{% if not premium and PUB_TEXTE %}<a class="pub" {% if PUB_LIEN %}href="{{PUB_LIEN}}" rel="sponsored"{% endif %}>
<small>Publicité</small><br>{{PUB_TEXTE}}</a>{% endif %}
<footer><a href="/conditions">Conditions d'utilisation</a> · <a href="/confidentialite">Confidentialité</a></footer>
<script>
const lire=()=>{try{return JSON.parse(localStorage.getItem('panier'))||[]}catch(e){return []}};
const garder=p=>{try{localStorage.setItem('panier',JSON.stringify(p))}catch(e){}compter()};
function compter(){const n=lire().reduce((t,a)=>t+a.qte,0);document.getElementById('nbp').textContent=n?'('+n+')':''}
document.addEventListener('click',e=>{const b=e.target.closest('[data-ajout]');if(!b)return;
 const d=b.dataset,p=lire(),a=p.find(a=>a.id===d.ajout);
 if(a){a.qte++;a.numero=d.numero;}else p.push({id:d.ajout,nom:d.nom,prix:+d.prix,boutique:d.boutique,vendeur:d.vendeur,numero:d.numero,qte:1});
 garder(p);b.textContent='✅ Ajouté';});
compter();
function partager(b){const t=b.dataset.lien;
 if(navigator.share)navigator.share({text:t}).catch(()=>{});else prompt('Copiez ce message',t)}
{% if u %}setInterval(()=>{if(!document.hidden)fetch('/nonlus').then(r=>r.json()).then(d=>{
 document.getElementById('nl').textContent=d.n||''}).catch(()=>{})},15000);{% endif %}
</script><script>
(()=>{const bouton=document.getElementById('installer'),aide=document.getElementById('aide-installer');
 const installee=matchMedia('(display-mode: standalone)').matches||navigator.standalone===true;
 let invite=null;
 bouton.hidden=installee;
 addEventListener('beforeinstallprompt',e=>{e.preventDefault();invite=e});
 addEventListener('appinstalled',()=>{bouton.hidden=true;aide.hidden=true});
 bouton.onclick=async()=>{if(!invite){aide.hidden=false;return}
  const e=invite;invite=null;e.prompt();const choix=await e.userChoice;
  if(choix.outcome==='accepted')bouton.hidden=true};
 document.getElementById('fermer-aide').onclick=()=>{aide.hidden=true};
 if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js').catch(()=>{});
})();
</script>
</body></html>"""

CSRF = '<input type="hidden" name="csrf" value="{{session.csrf}}">'

LEAFLET = """<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css"
 integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="anonymous">
<script src="https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js"
 integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin="anonymous"></script>
<script>
function nouvelleCarte(id,centre,zoom){const c=L.map(id).setView(centre,zoom);
 L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,
  attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'}).addTo(c);return c}
</script>"""

def page(nom, contenu):
    PAGES[nom] = '{% extends "base.html" %}{% block contenu %}' + contenu + '{% endblock %}'

page("connexion.html", """<h2>🚀 Achetez, vendez, discutez</h2>
<p>{{GRATUIT}} factures gratuites par mois. Illimité et sans pub : {{PRIX|fcfa}} / 30 jours.</p>
<h3>Se connecter</h3><form method="post">""" + CSRF + """
<input name="tel" placeholder="Téléphone" required inputmode="tel">
<input name="mdp" type="password" placeholder="Mot de passe" required>
<button>Connexion</button></form>
<h3>Créer un compte</h3><form method="post" action="/inscription">""" + CSRF + """
<input name="boutique" placeholder="Votre nom ou celui de la boutique" required maxlength="60">
<input name="tel" placeholder="Téléphone" required inputmode="tel" maxlength="20">
<input name="mdp" type="password" placeholder="Mot de passe (6 caractères min.)" required minlength="6">
<label><input type="checkbox" name="cgu" value="1" required>J'accepte les <a href="/conditions" target="_blank">conditions d'utilisation</a></label>
<button>S'inscrire</button></form>""")

page("accueil.html", """<h2>Bonjour, {{u.boutique}} 👋</h2>
<div class="stats"><div class="carte">Encaissé ce mois<b>{{encaisse|fcfa}}</b></div>
<div class="carte">Factures du mois<b>{{nb}}{% if not premium %}/{{GRATUIT}}{% endif %}</b></div></div>
{% if premium %}<p>⭐ Abonné jusqu'au {{u.fin_abo}}</p>{% endif %}
{% if top %}<p class="carte">🏆 Meilleure vente du mois : <b>{{top.article}}</b> ({{top.qte}} vendu{{'s' if top.qte > 1}})</p>{% endif %}
<p>💡 Remplissez le client et les articles : le total se calcule tout seul.</p>
<h3>Nouvelle facture</h3><form method="post" action="/facture">""" + CSRF + """
<input name="client" placeholder="Nom du client" required maxlength="60">
{% for i in range(6) %}<div class="ligne">
<input name="article" placeholder="Article" maxlength="60" list="catalogue" {% if i==0 %}required{% endif %}>
<input name="qte" type="number" min="1" max="100000" placeholder="Qté" {% if i==0 %}required{% endif %}>
<input name="prix" type="number" min="0" max="100000000" placeholder="Prix unit." {% if i==0 %}required{% endif %}>
</div>{% endfor %}<datalist id="catalogue">{% for p in produits %}<option value="{{p.nom}}" data-prix="{{p.prix}}">{% endfor %}</datalist>
<p id="total">Total : <b>0 FCFA</b></p><label><input type="checkbox" name="payee" value="1" checked>Facture déjà payée</label>
<button>⚡ Créer la facture</button></form>
<script>
const form=document.querySelector('form[action="/facture"]');
form.addEventListener('input',e=>{let t=0;
 if(e.target.name==='article'){const o=[...document.querySelectorAll('#catalogue option')].find(o=>o.value===e.target.value);
  if(o){const c=e.target.parentElement.children;c[2].value=o.dataset.prix;if(!c[1].value)c[1].value=1;}}
 form.querySelectorAll('.ligne').forEach(l=>{t+=(+l.children[1].value||0)*(+l.children[2].value||0)});
 document.querySelector('#total b').textContent=t.toLocaleString('fr-FR')+' FCFA';});
</script>
<h3>Mes factures</h3><table>{% for f in factures %}<tr>
<td><a href="/facture/{{f.id}}">{{f.client}}</a><br><small>{{f.jour}}</small></td><td>{{f.total|fcfa}}</td>
<td><span class="etat {{'' if f.payee else 'non'}}">{{'Payée ✅' if f.payee else 'Crédit ⏳'}}</span>
<form class="mini" method="post" action="/facture/{{f.id}}/statut">""" + CSRF + """
<button>{{'Mettre en crédit' if f.payee else 'Marquer payée'}}</button></form></td></tr>
{% else %}<tr><td>Aucune pour le moment.</td></tr>{% endfor %}</table>""")

page("facture.html", """<h2>{{u.boutique}}</h2><p>Tél : {{u.tel}}</p>
<p><b>Facture n° {{f.id}}</b> du {{f.jour}}<br>Client : {{f.client}}</p>
<table><tr><th>Article</th><th>Qté</th><th>P.U.</th><th>Montant</th></tr>
{% for l in lignes %}<tr><td>{{l.article}}</td><td>{{l.qte}}</td><td>{{l.prix|fcfa}}</td>
<td>{{(l.qte*l.prix)|fcfa}}</td></tr>{% endfor %}</table>
<h3>Total : {{f.total|fcfa}}</h3><p>Merci pour votre confiance !</p>
<form class="cache" method="post" action="/facture/{{f.id}}/envoyer">""" + CSRF + """
<input name="tel" placeholder="Téléphone du client (compte Pingstore)" required inputmode="tel">
<button>💬 Envoyer au client</button></form>
<button onclick="print()">🖨️ Imprimer / enregistrer en PDF</button>""")

page("abonnement.html", """<h2>Abonnement : {{PRIX|fcfa}} / 30 jours</h2>
<p>Factures illimitées, sans publicité.</p>
<ol><li>Envoyez {{PRIX|fcfa}} au <b>{{NUMERO}}</b></li>
<li>Saisissez l'identifiant de la transaction reçu par SMS</li>
<li>Activation après vérification. Aide : {{CONTACT}}</li></ol>
<form method="post">""" + CSRF + """<input name="reference" placeholder="Identifiant de transaction" required maxlength="60">
<button>Envoyer</button></form>""")

page("admin.html", """<h2>Administration</h2>
{% if not session.admin %}<form method="post">""" + CSRF + """
<input name="mdp" type="password" placeholder="Mot de passe admin"><button>Entrer</button></form>
{% else %}<p>Vérifiez le SMS et le montant reçu avant de valider.</p>
{% for p in attente %}<form method="post">""" + CSRF + """<input type="hidden" name="id" value="{{p.id}}">
<p>{{p.boutique}} ({{p.tel}}) : <b>{{p.reference}}</b>, {{p.jour}}</p>
<button name="action" value="valide">Valider</button>
<button name="action" value="refuse">Refuser</button></form>
{% else %}<p>Aucun paiement en attente.</p>{% endfor %}
<h3>Annonces (retirez celles qui sont interdites ou trompeuses)</h3>
{% for p in annonces %}<form method="post">""" + CSRF + """<p>{{p.nom}}, {{p.boutique}} ({{p.tel}})</p>
{% if p.photo %}<img src="/photo/{{p.photo}}" alt="" width="80">{% endif %}
<button name="retirer" value="{{p.id}}">Retirer</button></form>{% endfor %}
<h3>Gérer un compte</h3><p>Avant un nouveau mot de passe ou une suppression, rappelez le numéro.</p>
<form method="post" action="/admin/compte">""" + CSRF + """<input name="tel" placeholder="Téléphone du compte" required>
<select name="action"><option value="verifier">Donner le badge vérifié</option><option value="deverifier">Retirer le badge</option>
<option value="suspendre">Suspendre</option><option value="reactiver">Réactiver</option>
<option value="motdepasse">Nouveau mot de passe</option><option value="supprimer">Supprimer définitivement</option></select>
<button>Appliquer</button></form>
<h3>Signalements</h3>{% for s in signalements %}<form method="post">""" + CSRF + """
<p>{{s.boutique}} ({{s.tel}}) : {{s.motif}}, {{s.jour}}</p>
<button name="suspendre" value="{{s.cible}}">Suspendre ce compte</button>
<button name="classer" value="{{s.id}}">Classer</button></form>{% else %}<p>Aucun.</p>{% endfor %}{% endif %}""")

page("produits.html", """<h2>Mes produits</h2>
<p>💡 Ces produits apparaissent sur le marché et sur votre page boutique, avec votre numéro, pour que les clients commandent.</p>
{% if produits %}<a class="bouton" href="/boutique/{{u.id}}">🛍️ Voir ma boutique</a>
<button type="button" class="second" data-lien="{{partage}}" onclick="partager(this)">📲 Partager ma boutique</button>{% endif %}
<form method="post" enctype="multipart/form-data">""" + CSRF + """<input name="nom" placeholder="Nom du produit" required maxlength="60">
<input name="prix" type="number" min="0" max="100000000" placeholder="Prix (FCFA)" required>
<select name="categorie">{% for c in CATEGORIES %}<option>{{c}}</option>{% endfor %}</select>
<label>Photo (facultatif)<input name="photo" type="file" accept="image/*"></label>
<button>Ajouter ou modifier</button></form>
<h3>📍 Localisation de ma boutique</h3>
<p>Touchez la carte ou déplacez le marqueur, puis enregistrez. La position sera <b>publique</b> :
n'indiquez pas votre domicile si vous ne voulez pas qu'on le connaisse.</p>
<div id="geo" class="carte-geo" data-lat="{{u.lat if u.lat is not none else ''}}" data-lng="{{u.lng if u.lng is not none else ''}}" data-centre="{{CENTRE|tojson|forceescape}}"></div>
<button type="button" class="second" id="gps">Utiliser ma position GPS actuelle</button>
<form method="post" action="/localisation">""" + CSRF + """<input type="hidden" name="lat" id="lat"><input type="hidden" name="lng" id="lng">
<p id="etat-geo">{{'Position enregistrée.' if u.lat is not none else 'Aucune position enregistrée.'}}</p>
<button id="garder" disabled>Enregistrer la position</button>
{% if u.lat is not none %}<button name="effacer" value="1" class="second">Retirer ma position</button>{% endif %}</form>
""" + LEAFLET + """<script>
(()=>{const z=document.getElementById('geo'),etat=document.getElementById('etat-geo');
 if(!window.L){etat.textContent='La carte n’a pas pu se charger. Vérifiez la connexion.';}
 const deja=z.dataset.lat!=='',depart=deja?[+z.dataset.lat,+z.dataset.lng]:JSON.parse(z.dataset.centre);
 let carte=null,marque=null;
 function choisir(lat,lng){lng=((lng+180)%360+360)%360-180;
  document.getElementById('lat').value=lat.toFixed(6);document.getElementById('lng').value=lng.toFixed(6);
  document.getElementById('garder').disabled=false;etat.textContent='Position choisie : pensez à enregistrer.';
  if(marque)marque.setLatLng([lat,lng])}
 if(window.L){carte=nouvelleCarte('geo',depart,deja?16:13);marque=L.marker(depart,{draggable:true}).addTo(carte);
  marque.on('dragend',()=>{const p=marque.getLatLng();choisir(p.lat,p.lng)});
  carte.on('click',e=>choisir(e.latlng.lat,e.latlng.lng))}
 document.getElementById('gps').onclick=()=>{
  if(!navigator.geolocation){etat.textContent='GPS non disponible sur cet appareil.';return}
  etat.textContent='Recherche de votre position…';
  navigator.geolocation.getCurrentPosition(p=>{const {latitude:a,longitude:o}=p.coords;choisir(a,o);
   if(carte)carte.setView([a,o],17)},
   ()=>{etat.textContent='Position refusée ou introuvable. Placez le marqueur à la main.'},
   {enableHighAccuracy:true,timeout:15000})}
})();
</script>
<h3>Mes articles</h3>
{% for p in produits %}<div class="carte"><p>{{p.nom}} : <span class="prix">{{p.prix|fcfa}}</span>
<span class="etat {{'' if p.dispo else 'non'}}">{{'En stock' if p.dispo else 'Épuisé'}}</span></p>
<button type="button" class="second" data-lien="{{p.nom}} à {{p.prix|fcfa}} : {{lien}}" onclick="partager(this)">📲 Partager</button>
<form class="mini" method="post">""" + CSRF + """
<button name="basculer" value="{{p.id}}">{{'Marquer épuisé' if p.dispo else 'Remettre en stock'}}</button>
<button name="supprimer" value="{{p.id}}">Supprimer</button></form></div>{% endfor %}""")

CARTES = """<div class="grille">{% for p in produits %}<div class="carte">
{% if p.photo %}<img src="/photo/{{p.photo}}" alt="{{p.nom}}" loading="lazy">{% else %}<div class="vide">{{ICONES.get(p.categorie, "🎁")}}</div>{% endif %}
<b>{{p.nom}}</b><span class="prix">{{p.prix|fcfa}}</span><a href="/boutique/{{p.user_id}}">{{p.boutique}}</a>{% if p.verifie %}<span class="etat">✔ Vendeur vérifié</span>{% endif %}
<button data-ajout="{{p.id}}" data-nom="{{p.nom}}" data-prix="{{p.prix}}" data-boutique="{{p.boutique}}"
 data-vendeur="{{p.user_id}}" data-numero="{{p.tel|whatsapp}}">🛒 Ajouter</button>
<a href="/messages/{{p.user_id}}">💬 Discuter</a></div>
{% endfor %}</div>
{% if not produits and boutique_vendeur %}<p class="carte">Tous les produits sont épuisés pour le moment.</p>
{% elif not produits %}<div class="carte" style="text-align:center"><p style="font-size:44px;margin:0">🚀</p>
<p><b>Rien ici pour le moment.</b><br>Soyez le premier à proposer vos produits.</p>
<a class="bouton" href="{{'/produits' if u else '/connexion'}}">Ajouter mes produits</a></div>{% endif %}"""

VUE_CARTE = """<p id="info-carte">Autorisez la position pour voir les distances.</p>
<div id="proches" class="carte-geo" data-centre="{{CENTRE|tojson|forceescape}}"></div>
<p>{{boutiques|length}} boutique(s) sur la carte.</p>
""" + LEAFLET + """<script>
(()=>{const boutiques={{boutiques|tojson}},z=document.getElementById('proches'),info=document.getElementById('info-carte');
 if(!window.L){info.textContent='La carte n’a pas pu se charger. Vérifiez la connexion.';return}
 const carte=nouvelleCarte('proches',JSON.parse(z.dataset.centre),13);let moi=null;
 const el=(t,texte,classe)=>{const e=document.createElement(t);e.textContent=texte||'';if(classe)e.className=classe;return e};
 function distance(b){if(!moi)return 'Distance inconnue (position non partagée)';
  const m=carte.distance(moi,[b.lat,b.lng]);
  return 'À '+(m<1000?Math.round(m)+' m':(m/1000).toFixed(1).replace('.',',')+' km')+' à vol d’oiseau'}
 function bulle(b){const d=el('div');d.append(el('b',b.nom+(b.verifie?' ✔':'')));
  b.produits.slice(0,5).forEach(p=>d.append(el('div',p.nom+' : '+p.prix.toLocaleString('fr-FR')+' FCFA')));
  if(b.produits.length>5)d.append(el('div','+ '+(b.produits.length-5)+' autre(s)'));
  d.append(el('p',distance(b)));
  const v=el('a','🛍️ Voir la boutique','bouton');v.href='/boutique/'+b.id;d.append(v);
  const i=el('a','🧭 Itinéraire');i.target='_blank';i.rel='noopener';
  i.href='https://www.google.com/maps/dir/?api=1&destination='+b.lat+','+b.lng;d.append(i);return d}
 boutiques.forEach(b=>L.marker([b.lat,b.lng],{title:b.nom}).addTo(carte).bindPopup(()=>bulle(b),{minWidth:200}));
 function cadrer(){if(!moi&&boutiques.length)carte.fitBounds(boutiques.map(b=>[b.lat,b.lng]),{maxZoom:15,padding:[30,30]})}
 function repli(){info.textContent='Position indisponible : carte centrée par défaut.';cadrer()}
 if(!navigator.geolocation)return repli();
 navigator.geolocation.getCurrentPosition(p=>{moi=[p.coords.latitude,p.coords.longitude];
  info.textContent='Le point bleu indique votre position.';carte.closePopup();carte.setView(moi,14);
  L.circleMarker(moi,{radius:8,color:'#2563eb',fillOpacity:.9}).addTo(carte).bindTooltip('Vous')},repli,{timeout:10000})
})();
</script>"""

page("marche.html", """{% set vitrine = not q and not cat and numero_page == 1 and not vue_carte %}
{% if vitrine %}<section class="hero"><h1>Trouvez.<br>Discutez.<br>Commandez. ⚡</h1>
<p>Les boutiques près de chez vous, dans une seule appli. Regardez librement, sans compte.</p>
<a class="bouton" href="#produits">🛍️ Explorer les produits</a>
{% if not u %}<a class="lien" href="/connexion">Vous vendez ? Ouvrez votre boutique →</a>{% endif %}</section>
<div class="puces">{% for c in CATEGORIES %}<a href="{{url_for('marche', cat=c)}}"><span>{{ICONES[c]}}</span>{{c}}</a>{% endfor %}</div>
<h2 id="produits">✨ Nouveautés</h2>{% else %}<h2>{{cat or 'Résultats'}}</h2><p><a href="/marche">← Accueil</a></p>{% endif %}
<form method="get">{% if vue_carte %}<input type="hidden" name="vue" value="carte">{% endif %}<input name="q" placeholder="🔎 Produit ou boutique" value="{{q}}" maxlength="60">
<select name="cat"><option value="">Toutes les catégories</option>
{% for c in CATEGORIES %}<option {% if c==cat %}selected{% endif %}>{{c}}</option>{% endfor %}</select>
<button>Chercher</button></form>
<a class="bouton second" href="{{url_for('marche', q=q, cat=cat, vue=none if vue_carte else 'carte')}}">{{'📋 Vue Liste' if vue_carte else '🗺️ Vue Carte'}}</a>
{% if vue_carte %}""" + VUE_CARTE + """{% else %}""" + CARTES + """
{% if numero_page > 1 %}<a class="bouton" href="{{url_for('marche', q=q, cat=cat, page=numero_page-1)}}">Page précédente</a>{% endif %}
{% if suite %}<a class="bouton" href="{{url_for('marche', q=q, cat=cat, page=numero_page+1)}}">Page suivante</a>{% endif %}{% endif %}
<p>Une annonce suspecte ? Ouvrez « Discuter » avec le vendeur, puis « Signaler ».</p>""")

page("boutique.html", """{% set boutique_vendeur = true %}<h2>🛍️ {{vendeur}}</h2>""" + CARTES)

page("panier.html", """<h2>🛒 Mon panier</h2><p class="alerte">⚠️ <b>Ne payez jamais à l'avance.</b> Payez quand vous recevez et vérifiez le produit.</p><div id="panier" data-csrf="{{session.csrf}}"></div>
<p>La commande est envoyée au vendeur dans la messagerie. Convenez du paiement avec lui.</p>
<script>
function el(t,texte,classe){const e=document.createElement(t);e.textContent=texte||'';if(classe)e.className=classe;return e}
const argent=n=>n.toLocaleString('fr-FR')+' FCFA';
function champ(n,v){const i=el('input');i.type='hidden';i.name=n;i.value=v;return i}
function afficher(){const z=document.getElementById('panier'),p=lire().filter(a=>a.vendeur);z.replaceChildren();
 if(!p.length){z.append(el('p','Votre panier est vide.'));return}
 [...new Set(p.map(a=>a.vendeur))].forEach(v=>{const l=p.filter(a=>a.vendeur===v),c=el('div','','carte');
  c.append(el('h3',l[0].boutique));let total=0;
  l.forEach(a=>{total+=a.qte*a.prix;c.append(el('p',a.qte+' x '+a.nom+' : '+argent(a.qte*a.prix)));
   const r=el('button','Retirer un');r.onclick=()=>{const x=lire();const i=x.find(y=>y.id===a.id);
    if(i&&--i.qte<1)x.splice(x.indexOf(i),1);garder(x);afficher()};c.append(r)});
  c.append(el('h3','Total : '+argent(total)));
  const f=el('form');f.method='post';f.action='/commander/'+v;
  f.append(champ('csrf',z.dataset.csrf),champ('articles',l.map(a=>a.id+':'+a.qte).join(',')),el('button','💬 Commander sur Pingstore'));
  c.append(f);
  const num=(l.find(a=>a.numero)||{}).numero;
  if(num){const w=el('a','Commander via WhatsApp','bouton second');w.target='_blank';w.rel='noopener';
   w.href='https://wa.me/'+num+'?text='+encodeURIComponent('Bonjour, je voudrais commander :\\n'+
    l.map(a=>'- '+a.qte+' x '+a.nom+' : '+argent(a.qte*a.prix)).join('\\n')+'\\nTotal : '+argent(total));
   c.append(w)}
  z.append(c)})}
document.addEventListener('DOMContentLoaded',afficher);
</script>""")

page("messages.html", """<h2>💬 Messages</h2>
{% for c in discussions %}<a class="carte" style="display:block;text-decoration:none" href="/messages/{{c.id}}">
<b>{{c.boutique}}</b> {% if c.nonlus %}<span class="badge">{{c.nonlus}}</span>{% endif %}<br>
<span style="color:#b6c2e0">{{c.texte[:60]}}</span></a>
{% else %}<p>Aucune discussion. Touchez « Discuter » sur un produit.</p>{% endfor %}""")

page("discussion.html", """<h2>{{autre.boutique}}</h2>{% if autre.verifie %}<span class="etat">✔ Vendeur vérifié</span>{% endif %}
<p class="alerte">⚠️ Ne payez jamais à l'avance. Payez quand vous recevez et vérifiez le produit.</p><div id="fil" data-autre="{{autre.id}}">
{% for m in fil %}<div class="bulle {% if m.de==u.id %}moi{% endif %}" data-id="{{m.id}}">{{m.texte}}<small>{{m.quand}}</small></div>{% endfor %}</div>
<form class="envoi" method="post">""" + CSRF + """
<textarea name="texte" rows="2" maxlength="1000" placeholder="Écrire un message" required></textarea><button>➤</button></form>
<form method="post" action="/bloquer/{{autre.id}}">""" + CSRF + """<button>{{'Débloquer' if bloque else 'Bloquer'}}</button></form>
<form method="post" action="/signaler/{{autre.id}}">""" + CSRF + """
<select name="motif" required><option value="">Signaler un problème…</option>
<option>J'ai payé, je n'ai rien reçu</option><option>Produit non conforme</option>
<option>Annonce interdite ou trompeuse</option><option>Harcèlement</option><option>Autre</option></select>
<input name="detail" placeholder="Détails (date, montant…)" maxlength="300"><button>Signaler</button></form>
<script>
const fil=document.getElementById('fil');
let dernier=Math.max(0,...[...fil.children].map(e=>+e.dataset.id));
if(location.search.includes('commande'))document.addEventListener('DOMContentLoaded',()=>{
 garder(lire().filter(a=>a.vendeur!==fil.dataset.autre));history.replaceState(null,'',location.pathname)});
let occupe=false;
setInterval(()=>{if(document.hidden||occupe)return;occupe=true;
 fetch(location.pathname+'/nouveaux?apres='+dernier).then(r=>r.json()).then(l=>{l.forEach(m=>{
  const d=document.createElement('div');d.className='bulle'+(m.moi?' moi':'');d.textContent=m.texte;
  const q=document.createElement('small');q.textContent=m.quand;d.append(q);fil.append(d);dernier=m.id;
  d.scrollIntoView()})}).catch(()=>{}).finally(()=>occupe=false)},4000);
window.addEventListener('load',()=>fil.lastElementChild&&fil.lastElementChild.scrollIntoView({block:'center'}));
</script>""")

page("conditions.html", """<h2>Conditions d'utilisation</h2>
<p><b>Le service.</b> {{NOM}} met en relation acheteurs et vendeurs et propose un outil de factures.
{{NOM}} ne vend pas les produits, n'encaisse pas le prix des achats et ne garantit pas leur remise.</p>
<p><b>Vendeurs.</b> Vous publiez des informations exactes, vous remettez les produits convenus et vous
respectez la loi. Sont interdits : produits illégaux ou volés, contrefaçons, médicaments, armes,
drogues, contenus trompeurs ou choquants.</p>
<p><b>Acheteurs.</b> Ne payez pas à l'avance. Vérifiez le produit avant de payer et rencontrez le
vendeur dans un lieu sûr.</p>
<p><b>Abonnement.</b> {{PRIX|fcfa}} pour 30 jours, activé après vérification du paiement.</p>
<p><b>Sanctions.</b> Une annonce peut être retirée et un compte suspendu en cas de non-respect ou de
signalement fondé. Le badge « Vendeur vérifié » indique un contrôle d'identité, pas une garantie.</p>
<p><b>Contact :</b> {{CONTACT}}</p>""")

page("confidentialite.html", """<h2>Confidentialité</h2>
<p>Nous enregistrons votre téléphone, le nom de votre boutique, vos produits, vos factures, vos messages et vos références de
paiement, uniquement pour faire fonctionner le service. Un cookie garde votre session ouverte.
La position d'une boutique, si le vendeur l'enregistre, est publique. La position d'un acheteur reste dans son
navigateur et ne nous est pas envoyée ; les fonds de carte sont fournis par OpenStreetMap.
Si la publicité Google est active, Google et ses partenaires utilisent des cookies pour diffuser
des annonces ; réglages sur adssettings.google.com.</p>
<p>Les messages sont conservés sur notre serveur et ne sont pas chiffrés de bout en bout.</p>
<p>Si vous ajoutez des produits, le nom de votre boutique, votre numéro et ces produits sont publics.</p>
<p>Pour supprimer votre compte ou changer un mot de passe oublié : {{CONTACT}}</p>""")

app.jinja_loader = DictLoader(PAGES)

@app.template_filter("whatsapp")
def whatsapp(tel):
    n = "".join(ch for ch in tel if ch.isdigit()).removeprefix("00")
    return INDICATIF_PAYS + n if len(n) == 8 else n

def annonces(condition="1", valeurs=(), limite=200, debut=0):
    return db().execute(f"""SELECT p.*, u.boutique, u.tel, u.verifie, u.lat, u.lng FROM produits p JOIN users u ON u.id=p.user_id
        WHERE NOT u.suspendu AND ({condition}) ORDER BY p.id DESC LIMIT ? OFFSET ?""", (*valeurs, limite, debut)).fetchall()

def enregistrer_photo(fichier):
    if not fichier or not fichier.filename:
        return None
    try:
        img = ImageOps.exif_transpose(Image.open(fichier.stream)).convert("RGB")
        img.thumbnail((600, 600))
        nom = secrets.token_hex(8) + ".jpg"
        img.save(PHOTOS / nom, quality=75)
        return nom
    except Exception:
        flash("Photo illisible : essayez une image JPG ou PNG.")
        return None

def bloque_entre(a, b):
    return db().execute("SELECT 1 FROM blocages WHERE (user_id=? AND bloque=?) OR (user_id=? AND bloque=?)",
                        (a, b, b, a)).fetchone() is not None

def envoyer_message(de, a, texte):
    texte = texte.strip()[:2000]
    if not texte or bloque_entre(de, a):
        flash("Message non envoyé.")
        return False
    if trop_d_envois(de):
        flash("Trop de messages. Patientez une minute.")
        return False
    with db() as c:
        c.execute("INSERT INTO messages(de,a,texte,quand) VALUES(?,?,?,?)",
                  (de, a, texte, datetime.now().strftime("%d/%m %H:%M")))
    return True

def trop_d_envois(uid):
    recents = [t for t in envois.get(uid, []) if time.time() - t < 60]
    envois[uid] = recents + [time.time()]
    return len(recents) >= 30

def interlocuteur(uid):
    """Autorisé : un vendeur (il a des produits) ou quelqu'un avec qui on discute déjà."""
    autre = db().execute("SELECT id, boutique, verifie FROM users WHERE id=? AND NOT suspendu", (uid,)).fetchone()
    permis = autre and uid != g.u["id"] and db().execute(
        """SELECT 1 FROM produits WHERE user_id=? UNION ALL SELECT 1 FROM messages
           WHERE (de=? AND a=?) OR (de=? AND a=?) LIMIT 1""",
        (uid, uid, g.u["id"], g.u["id"], uid)).fetchone()
    if not permis:
        abort(404)
    return autre

def effacer_photo(nom):
    if nom:
        (PHOTOS / nom).unlink(missing_ok=True)

def supprimer_produit(c, pid, uid=None):
    p = c.execute("SELECT * FROM produits WHERE id=?", (pid,)).fetchone()
    if p and (uid is None or p["user_id"] == uid):
        c.execute("DELETE FROM produits WHERE id=?", (pid,))
        effacer_photo(p["photo"])

def catalogue(uid):
    return db().execute("SELECT * FROM produits WHERE user_id=? ORDER BY nom", (uid,)).fetchall()

@app.route("/")
def accueil():
    g.u = utilisateur()
    if not g.u:
        return redirect(url_for("marche"))
    fs = db().execute("SELECT * FROM factures WHERE user_id=? ORDER BY id DESC LIMIT 50",
                      (g.u["id"],)).fetchall()
    mois = date.today().strftime("%Y-%m") + "%"
    encaisse = db().execute("SELECT COALESCE(SUM(total),0) FROM factures WHERE user_id=? AND jour LIKE ? AND payee=1",
                            (g.u["id"], mois)).fetchone()[0]
    top = db().execute("""SELECT l.article, SUM(l.qte) AS qte FROM lignes l JOIN factures f ON f.id=l.facture_id
        WHERE f.user_id=? AND f.jour LIKE ? GROUP BY LOWER(l.article) ORDER BY qte DESC, l.article LIMIT 1""",
                       (g.u["id"], mois)).fetchone()
    return render_template("accueil.html", factures=fs, produits=catalogue(g.u["id"]), encaisse=encaisse, top=top, nb=nb_ce_mois(g.u["id"]))

@app.route("/inscription", methods=["POST"])
def inscription():
    tel = request.form["tel"].replace(" ", "")
    boutique, mdp = request.form["boutique"].strip()[:60], request.form["mdp"]
    if request.form.get("cgu") != "1":
        flash("Acceptez les conditions d'utilisation pour créer un compte.")
        return redirect(url_for("connexion"))
    if not tel or not boutique or len(mdp) < 6:
        flash("Remplissez tous les champs (mot de passe : 6 caractères minimum).")
        return redirect(url_for("connexion"))
    try:
        with db() as c:
            cur = c.execute("INSERT INTO users(tel,boutique,mdp) VALUES(?,?,?)",
                            (tel[:20], boutique, generate_password_hash(mdp)))
    except sqlite3.IntegrityError:
        flash("Ce numéro a déjà un compte.")
        return redirect(url_for("connexion"))
    session["uid"] = cur.lastrowid
    return redirect(session.pop("apres", None) or url_for("accueil"))

@app.route("/connexion", methods=["GET", "POST"])
def connexion():
    if request.method == "POST":
        tel = request.form["tel"].replace(" ", "")
        if trop_d_essais(tel):
            flash("Trop d'essais. Réessayez dans 10 minutes.")
        else:
            u = db().execute("SELECT * FROM users WHERE tel=?", (tel,)).fetchone()
            if u and not u["suspendu"] and check_password_hash(u["mdp"], request.form["mdp"]):
                session["uid"] = u["id"]
                return redirect(session.pop("apres", None) or url_for("accueil"))
            flash("Numéro ou mot de passe incorrect.")
    return render_template("connexion.html")

@app.route("/deconnexion")
def deconnexion():
    session.clear()
    return redirect(url_for("connexion"))

@app.route("/facture", methods=["POST"])
@connecte
def creer():
    if not premium(g.u) and nb_ce_mois(g.u["id"]) >= FACTURES_GRATUITES:
        flash("Limite gratuite atteinte. Abonnez-vous pour continuer.")
        return redirect(url_for("abonnement"))
    client = request.form["client"].strip()[:60]
    lignes = []
    try:
        for a, q, p in zip(*(request.form.getlist(n) for n in ("article", "qte", "prix"))):
            if not (a.strip() or q or p):
                continue
            q, p = int(q), int(p)
            if not a.strip() or not 1 <= q <= 100000 or not 0 <= p <= 100000000:
                raise ValueError
            lignes.append((a.strip()[:60], q, p))
        if not client or not lignes:
            raise ValueError
    except ValueError:
        flash("Vérifiez le client, les articles, les quantités et les prix.")
        return redirect(url_for("accueil"))
    with db() as c:
        fid = c.execute("INSERT INTO factures(user_id,client,jour,total,payee) VALUES(?,?,?,?,?)",
                        (g.u["id"], client, date.today().isoformat(),
                         sum(q * p for _, q, p in lignes), int(request.form.get("payee") == "1"))).lastrowid
        c.executemany("INSERT INTO lignes VALUES(?,?,?,?)", [(fid, *l) for l in lignes])
    return redirect(url_for("voir", fid=fid))

@app.route("/facture/<int:fid>")
@connecte
def voir(fid):
    f = db().execute("SELECT * FROM factures WHERE id=? AND user_id=?", (fid, g.u["id"])).fetchone()
    if not f:
        abort(404)
    ls = db().execute("SELECT * FROM lignes WHERE facture_id=?", (fid,)).fetchall()
    return render_template("facture.html", f=f, lignes=ls)

@app.route("/facture/<int:fid>/statut", methods=["POST"])
@connecte
def statut_facture(fid):
    with db() as c:
        if not c.execute("UPDATE factures SET payee = 1 - payee WHERE id=? AND user_id=?",
                         (fid, g.u["id"])).rowcount:
            abort(404)
    return redirect(url_for("accueil"))

@app.route("/facture/<int:fid>/envoyer", methods=["POST"])
@connecte
def envoyer_facture(fid):
    f = db().execute("SELECT * FROM factures WHERE id=? AND user_id=?", (fid, g.u["id"])).fetchone()
    if not f:
        abort(404)
    client = db().execute("SELECT id FROM users WHERE tel=? AND NOT suspendu",
                          (request.form["tel"].replace(" ", ""),)).fetchone()
    if not client or client["id"] == g.u["id"]:
        flash("Aucun autre compte Pingstore avec ce numéro.")
        return redirect(url_for("voir", fid=fid))
    ls = db().execute("SELECT * FROM lignes WHERE facture_id=?", (fid,)).fetchall()
    texte = "\n".join([f"🧾 Facture n° {f['id']} du {f['jour']}"]
        + [f"- {l['qte']} x {l['article']} : {fcfa(l['qte'] * l['prix'])}" for l in ls]
        + [f"Total : {fcfa(f['total'])}"])
    if envoyer_message(g.u["id"], client["id"], texte):
        return redirect(url_for("discussion", uid=client["id"]))
    return redirect(url_for("voir", fid=fid))

@app.route("/abonnement", methods=["GET", "POST"])
@connecte
def abonnement():
    if request.method == "POST":
        ref = request.form["reference"].strip().upper()[:60]
        if ref:
            try:
                with db() as c:
                    c.execute("INSERT INTO paiements(user_id,reference,jour) VALUES(?,?,?)",
                              (g.u["id"], ref, date.today().isoformat()))
                flash("Reçu ! Activation après vérification.")
            except sqlite3.IntegrityError:
                flash("Cette référence a déjà été envoyée.")
    return render_template("abonnement.html")

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        if not session.get("admin"):
            if (not trop_d_essais("admin") and len(MOT_DE_PASSE_ADMIN) >= 10 and
                    secrets.compare_digest(request.form.get("mdp", "").encode(),
                                           MOT_DE_PASSE_ADMIN.encode())):
                session["admin"] = True
        else:
            action = request.form.get("action")
            with db() as c:
                if request.form.get("retirer"):
                    supprimer_produit(c, request.form["retirer"])
                if request.form.get("suspendre"):
                    c.execute("UPDATE users SET suspendu=1 WHERE id=?", (request.form["suspendre"],))
                    c.execute("DELETE FROM signalements WHERE cible=?", (request.form["suspendre"],))
                if request.form.get("classer"):
                    c.execute("DELETE FROM signalements WHERE id=?", (request.form["classer"],))
                p = c.execute("SELECT * FROM paiements WHERE id=? AND statut='attente'",
                              (request.form.get("id"),)).fetchone()
                if p and action in ("valide", "refuse"):
                    c.execute("UPDATE paiements SET statut=? WHERE id=?", (action, p["id"]))
                    if action == "valide":
                        u = c.execute("SELECT fin_abo FROM users WHERE id=?", (p["user_id"],)).fetchone()
                        depart = max(date.today(), date.fromisoformat(u["fin_abo"] or "2000-01-01"))
                        c.execute("UPDATE users SET fin_abo=? WHERE id=?",
                                  ((depart + timedelta(days=30)).isoformat(), p["user_id"]))
        return redirect(url_for("admin"))
    attente = db().execute("""SELECT p.*, u.tel, u.boutique FROM paiements p JOIN users u
        ON u.id=p.user_id WHERE statut='attente'""").fetchall() if session.get("admin") else []
    return render_template("admin.html", attente=attente,
                           annonces=annonces() if session.get("admin") else [],
                           signalements=db().execute("""SELECT s.*, u.boutique, u.tel FROM signalements s
                               JOIN users u ON u.id=s.cible""").fetchall() if session.get("admin") else [])

@app.route("/produits", methods=["GET", "POST"])
@connecte
def produits():
    if request.method == "POST":
        with db() as c:
            if request.form.get("basculer"):
                c.execute("UPDATE produits SET dispo = 1 - dispo WHERE id=? AND user_id=?",
                          (request.form["basculer"], g.u["id"]))
            elif request.form.get("supprimer"):
                supprimer_produit(c, request.form["supprimer"], g.u["id"])
            else:
                nom = request.form.get("nom", "").strip()[:60]
                prix = request.form.get("prix", type=int)
                if nom and prix is not None and 0 <= prix <= 100000000:
                    cat = request.form.get("categorie")
                    cat = cat if cat in CATEGORIES else "Autres"
                    photo = enregistrer_photo(request.files.get("photo"))
                    ancien = c.execute("SELECT photo FROM produits WHERE user_id=? AND nom=?",
                                       (g.u["id"], nom)).fetchone()
                    c.execute("""INSERT INTO produits(user_id,nom,prix,categorie,photo) VALUES(?,?,?,?,?)
                        ON CONFLICT(user_id,nom) DO UPDATE SET prix=excluded.prix,
                        categorie=excluded.categorie, photo=COALESCE(excluded.photo, photo)""",
                              (g.u["id"], nom, prix, cat, photo))
                    if photo and ancien:
                        effacer_photo(ancien["photo"])
                else:
                    flash("Vérifiez le nom et le prix.")
        return redirect(url_for("produits"))
    lien = url_for("boutique", uid=g.u["id"], _external=True)
    return render_template("produits.html", produits=catalogue(g.u["id"]), lien=lien,
                           partage=f"Découvrez ma boutique {g.u['boutique']} : {lien}")

@app.route("/localisation", methods=["POST"])
@connecte
def localisation():
    if request.form.get("effacer"):
        lat = lng = None
    else:
        lat = request.form.get("lat", type=float)
        lng = request.form.get("lng", type=float)
        if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
            flash("Position invalide.")
            return redirect(url_for("produits"))
    with db() as c:
        c.execute("UPDATE users SET lat=?, lng=? WHERE id=?", (lat, lng, g.u["id"]))
    flash("Position retirée." if lat is None else "Position enregistrée.")
    return redirect(url_for("produits"))

@app.route("/boutique/<int:uid>")
def boutique(uid):
    tous = annonces("p.user_id=?", (uid,))
    if not tous:
        abort(404)
    return render_template("boutique.html", vendeur=tous[0]["boutique"],
                           produits=[p for p in tous if p["dispo"]])

@app.route("/marche")
def marche():
    q = request.args.get("q", "").strip()[:60]
    cat = request.args.get("cat", "")
    n = max(request.args.get("page", 1, type=int), 1)
    n = min(n, 10000)
    conditions, valeurs = ["p.dispo=1"], []
    if q:
        conditions.append("(p.nom LIKE ? OR u.boutique LIKE ?)")
        valeurs += [f"%{q}%", f"%{q}%"]
    if cat in CATEGORIES:
        conditions.append("p.categorie=?")
        valeurs.append(cat)
    vue_carte = request.args.get("vue") == "carte"
    boutiques = {}
    if vue_carte:
        filtre = " AND ".join(conditions + ["u.lat IS NOT NULL", "u.lng IS NOT NULL"])
        for p in annonces(filtre, valeurs, 500):
            b = boutiques.setdefault(p["user_id"], dict(id=p["user_id"], nom=p["boutique"],
                lat=p["lat"], lng=p["lng"], verifie=bool(p["verifie"]), produits=[]))
            b["produits"].append(dict(nom=p["nom"], prix=p["prix"]))
    liste = annonces(" AND ".join(conditions), valeurs, 41, (n - 1) * 40)
    return render_template("marche.html", produits=liste[:40], suite=len(liste) > 40,
                           numero_page=n, q=q, cat=cat,
                           vue_carte=vue_carte, boutiques=list(boutiques.values()))

@app.route("/panier")
def panier():
    return render_template("panier.html")

@app.route("/messages")
@connecte
def messages():
    moi = g.u["id"]
    discussions = db().execute("""SELECT u.id, u.boutique, m.texte,
        (SELECT COUNT(*) FROM messages n WHERE n.de=u.id AND n.a=? AND NOT n.lu) AS nonlus
        FROM messages m JOIN users u ON u.id = CASE WHEN m.de=? THEN m.a ELSE m.de END
        WHERE m.id IN (SELECT MAX(id) FROM messages WHERE de=? OR a=?
                       GROUP BY CASE WHEN de=? THEN a ELSE de END)
        ORDER BY m.id DESC""", (moi,) * 5).fetchall()
    return render_template("messages.html", discussions=discussions)

def lire_fil(uid, apres=0):
    moi = g.u["id"]
    lignes = db().execute("""SELECT * FROM (SELECT * FROM messages
        WHERE ((de=? AND a=?) OR (de=? AND a=?)) AND id>? ORDER BY id DESC LIMIT 100) ORDER BY id""",
        (moi, uid, uid, moi, apres)).fetchall()
    if any(m["a"] == moi and not m["lu"] for m in lignes):
        with db() as c:
            c.execute("UPDATE messages SET lu=1 WHERE de=? AND a=?", (uid, moi))
    return lignes

@app.route("/messages/<int:uid>", methods=["GET", "POST"])
@connecte
def discussion(uid):
    autre = interlocuteur(uid)
    if request.method == "POST":
        envoyer_message(g.u["id"], uid, request.form.get("texte", ""))
        return redirect(url_for("discussion", uid=uid))
    bloque = db().execute("SELECT 1 FROM blocages WHERE user_id=? AND bloque=?",
                          (g.u["id"], uid)).fetchone()
    return render_template("discussion.html", autre=autre, fil=lire_fil(uid), bloque=bloque)

@app.route("/messages/<int:uid>/nouveaux")
@connecte
def nouveaux(uid):
    interlocuteur(uid)
    return jsonify([dict(id=m["id"], texte=m["texte"], quand=m["quand"], moi=m["de"] == g.u["id"])
                    for m in lire_fil(uid, request.args.get("apres", 0, type=int))])

@app.route("/nonlus")
def nonlus():
    u = utilisateur()
    n = db().execute("SELECT COUNT(*) FROM messages WHERE a=? AND NOT lu", (u["id"],)).fetchone()[0] if u else 0
    return jsonify(n=n)

@app.route("/commander/<int:uid>", methods=["POST"])
@connecte
def commander(uid):
    interlocuteur(uid)
    lignes, total = [], 0
    for morceau in request.form.get("articles", "").split(",")[:50]:
        try:
            pid, qte = map(int, morceau.split(":"))
            p = db().execute("SELECT * FROM produits WHERE id=? AND user_id=? AND dispo=1", (pid, uid)).fetchone()
        except (ValueError, OverflowError):
            continue
        if p and 1 <= qte <= 1000:
            lignes.append(f"- {qte} x {p['nom']} : {fcfa(qte * p['prix'])}")
            total += qte * p["prix"]
    if not lignes:
        flash("Ces produits ne sont plus disponibles.")
        return redirect(url_for("panier"))
    texte = "\n".join(["🛒 Nouvelle commande", *lignes, f"Total : {fcfa(total)}"])
    if not envoyer_message(g.u["id"], uid, texte):
        return redirect(url_for("panier"))
    return redirect(url_for("discussion", uid=uid, commande=1))

@app.route("/bloquer/<int:uid>", methods=["POST"])
@connecte
def bloquer(uid):
    interlocuteur(uid)
    with db() as c:
        if not c.execute("DELETE FROM blocages WHERE user_id=? AND bloque=?", (g.u["id"], uid)).rowcount:
            c.execute("INSERT INTO blocages VALUES(?,?)", (g.u["id"], uid))
    return redirect(url_for("discussion", uid=uid))

@app.route("/signaler/<int:uid>", methods=["POST"])
@connecte
def signaler(uid):
    interlocuteur(uid)
    with db() as c:
        c.execute("INSERT INTO signalements(auteur,cible,motif,jour) VALUES(?,?,?,?)",
                  (g.u["id"], uid, " : ".join(x for x in (request.form.get("motif", "")[:100],
                                           request.form.get("detail", "").strip()[:300]) if x),
                   date.today().isoformat()))
    flash("Signalement envoyé. Merci.")
    return redirect(url_for("discussion", uid=uid))

@app.route("/photo/<nom>")
def photo(nom):
    return send_from_directory(PHOTOS, nom)

@app.route("/admin/compte", methods=["POST"])
def admin_compte():
    if not session.get("admin"):
        abort(403)
    action = request.form.get("action")
    with db() as c:
        u = c.execute("SELECT id FROM users WHERE tel=?",
                      (request.form.get("tel", "").replace(" ", ""),)).fetchone()
        if not u:
            flash("Aucun compte avec ce numéro.")
            return redirect(url_for("admin"))
        uid = u["id"]
        simples = {"verifier": "verifie=1", "deverifier": "verifie=0",
                   "suspendre": "suspendu=1", "reactiver": "suspendu=0"}
        if action in simples:
            c.execute(f"UPDATE users SET {simples[action]} WHERE id=?", (uid,))
            flash("C'est fait.")
        elif action == "motdepasse":
            nouveau = secrets.token_hex(4)
            c.execute("UPDATE users SET mdp=? WHERE id=?", (generate_password_hash(nouveau), uid))
            flash(f"Nouveau mot de passe à transmettre : {nouveau}")
        elif action == "supprimer":
            for p in c.execute("SELECT id FROM produits WHERE user_id=?", (uid,)).fetchall():
                supprimer_produit(c, p["id"])
            c.execute("DELETE FROM lignes WHERE facture_id IN (SELECT id FROM factures WHERE user_id=?)", (uid,))
            for sql in ("DELETE FROM factures WHERE user_id=?", "DELETE FROM paiements WHERE user_id=?",
                        "DELETE FROM users WHERE id=?"):
                c.execute(sql, (uid,))
            for table, a, b in (("messages", "de", "a"), ("blocages", "user_id", "bloque"),
                                ("signalements", "auteur", "cible")):
                c.execute(f"DELETE FROM {table} WHERE {a}=? OR {b}=?", (uid, uid))
            flash("Compte supprimé.")
    return redirect(url_for("admin"))

@lru_cache(maxsize=1)
def dessiner_icone():
    """Icône 512x512, dessinée en 4 fois plus grand puis réduite pour des bords lisses."""
    k = 4
    img = Image.new("RGBA", (512 * k, 512 * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    e = lambda *v: [x * k for x in v]
    vert, blanc, orange = "#00B87C", "#FFFFFF", "#FF6B35"
    d.rounded_rectangle(e(0, 0, 511.75, 511.75), radius=110 * k, fill=vert)
    # bulle et sa pointe en bas à gauche
    d.rounded_rectangle(e(86, 118, 426, 386), radius=96 * k, fill=blanc)
    d.polygon(e(120, 320, 92, 448, 222, 380), fill=blanc)
    # éclair
    d.polygon(e(280, 150, 184, 268, 246, 268, 226, 356, 328, 230, 264, 230), fill=vert)
    # notification « Ping » avec contour blanc (et liseré vert pour le détacher de la bulle)
    for rayon, couleur in ((76, vert), (64, blanc), (48, orange)):
        d.ellipse(e(400 - rayon, 134 - rayon, 400 + rayon, 134 + rayon), fill=couleur)
    buf = io.BytesIO()
    img.resize((512, 512), Image.LANCZOS).save(buf, "PNG", optimize=True)
    return buf.getvalue()

@app.route("/icon.png")
def icon():
    buf = io.BytesIO(dessiner_icone())
    return send_file(buf, mimetype="image/png", max_age=86400)

@app.route("/manifest.json")
def manifest():
    return jsonify(name="Pingstore", short_name="Pingstore", start_url="/marche", scope="/",
                   display="standalone", background_color="#F8FAFC", theme_color="#00B87C", lang="fr",
                   icons=[dict(src="/icon.png", sizes="512x512", type="image/png", purpose="any")])

SERVICE_WORKER = r"""
const CACHE='pingstore-v2', ACCUEIL=['/marche','/panier','/confidentialite','/icon.png'], MAXIMUM=120;
// Seules les pages publiques sont gardées sur le téléphone : jamais les messages, factures ou l'admin.
const PUBLIC=/^\/(marche|panier|confidentialite|conditions|icon\.png|boutique\/\d+|photo\/[\w.-]+)$/;

self.addEventListener('install',e=>{
  e.waitUntil(caches.open(CACHE).then(c=>Promise.allSettled(ACCUEIL.map(u=>c.add(u)))).then(()=>self.skipWaiting()));
});
self.addEventListener('activate',e=>{
  e.waitUntil(caches.keys().then(noms=>Promise.all(noms.filter(n=>n!==CACHE).map(n=>caches.delete(n))))
    .then(()=>self.clients.claim()));
});

async function garder(requete,reponse){
  const c=await caches.open(CACHE);
  await c.put(requete,reponse);
  const cles=(await c.keys()).filter(r=>!ACCUEIL.includes(new URL(r.url).pathname));
  for(const vieille of cles.slice(0,Math.max(0,cles.length-MAXIMUM))) await c.delete(vieille);
}

async function reseauPuisCache(e){
  try{
    const reponse=await fetch(e.request);
    if(reponse.ok && !reponse.redirected) e.waitUntil(garder(e.request,reponse.clone()).catch(()=>{}));
    return reponse;
  }catch(erreur){
    const copie=await caches.match(e.request);
    return copie || horsLigne();
  }
}

function horsLigne(){
  return new Response('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'+
    '<body style="font-family:system-ui;text-align:center;padding:40px 20px;background:#F8FAFC">'+
    '<h2>Pas de connexion</h2><p>Cette page n\'a pas encore été chargée sur ce téléphone.</p>'+
    '<p><a href="/marche">Voir le marché</a></p>',
    {status:503,headers:{'Content-Type':'text/html; charset=utf-8'}});
}

self.addEventListener('fetch',e=>{
  const url=new URL(e.request.url);
  if(e.request.method!=='GET' || url.origin!==location.origin) return;
  if(url.pathname==='/deconnexion'){ e.waitUntil(caches.delete(CACHE)); return; }
  if(PUBLIC.test(url.pathname)) e.respondWith(reseauPuisCache(e));
  else if(e.request.mode==='navigate') e.respondWith(fetch(e.request).catch(horsLigne));
});
"""

@app.route("/sw.js")
def service_worker():
    return SERVICE_WORKER, 200, {"Content-Type": "application/javascript; charset=utf-8",
                                 "Cache-Control": "no-cache"}

@app.route("/conditions")
def conditions():
    return render_template("conditions.html")

@app.route("/confidentialite")
def confidentialite():
    return render_template("confidentialite.html")

@app.route("/ads.txt")
def ads_txt():
    if not ADSENSE_CLIENT:
        abort(404)
    ligne = f"google.com, {ADSENSE_CLIENT.removeprefix('ca-')}, DIRECT, f08c47fec0942fa0\n"
    return ligne, 200, {"Content-Type": "text/plain"}

if __name__ == "__main__":
    app.run()
