"""Supabase vocabulary admin panel."""
import os,secrets
from functools import wraps
from flask import Flask,jsonify,request,session,render_template
from dotenv import load_dotenv
from supabase import create_client
load_dotenv()
app=Flask(__name__); app.secret_key=os.getenv("WEB_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True,SESSION_COOKIE_SAMESITE="Lax")
if os.getenv("WEB_HTTPS_ONLY","false").lower()=="true": app.config["SESSION_COOKIE_SECURE"]=True
password=os.getenv("WEB_ADMIN_PASSWORD",""); url,key=os.getenv("SUPABASE_URL",""),os.getenv("SUPABASE_KEY","")
db=create_client(url,key) if url and key else None
def auth(fn):
 @wraps(fn)
 def wrap(*a,**kw):
  if not session.get("auth"): return jsonify(error="unauthorized"),401
  return fn(*a,**kw)
 return wrap
def ready(): return (jsonify(error="Supabase credentials missing"),503) if db is None else None
def csrf():
 t=request.headers.get("X-CSRF-Token",""); return bool(t and session.get("csrf") and secrets.compare_digest(t,session["csrf"]))
@app.get("/")
def home(): return render_template("index.html")
@app.post("/login")
def login():
 if not password: return jsonify(error="Set WEB_ADMIN_PASSWORD in .env"),503
 if not secrets.compare_digest(str((request.json or {}).get("password","")),password): return jsonify(error="Wrong password"),403
 session.clear();session["auth"]=True;session["csrf"]=secrets.token_urlsafe(24);return jsonify(ok=True,csrf=session["csrf"])
@app.get("/api/session")
def status(): return jsonify(logged_in=bool(session.get("auth")),csrf=session.get("csrf"))
@app.post("/logout")
@auth
def logout():
 if not csrf(): return jsonify(error="CSRF check failed"),403
 session.clear();return jsonify(ok=True)
@app.get("/api/words")
@auth
def words():
 e=ready()
 if e:return e
 return jsonify(db.table("words").select("*").order("phrase").execute().data)
@app.post("/api/words")
@auth
def add():
 if not csrf():return jsonify(error="CSRF check failed"),403
 e=ready()
 if e:return e
 d=request.json or {}; required=("phrase","transcription","translation","example")
 if any(not str(d.get(k,"")).strip() for k in required):return jsonify(error="Phrase, pronunciation, translation and example are required"),400
 row={k:str(d.get(k,"")).strip() for k in (*required,"example_translation","category")};row["category"]=row["category"] or "general"
 r=db.table("words").insert(row).execute();return jsonify(r.data[0]),201
@app.put("/api/words/<int:wid>")
@auth
def edit(wid):
 if not csrf():return jsonify(error="CSRF check failed"),403
 e=ready()
 if e:return e
 d=request.json or {};keys=("phrase","transcription","translation","example","example_translation","category");row={k:str(d[k]).strip() for k in keys if k in d}
 if not row.get("phrase") or not row.get("translation"):return jsonify(error="Phrase and translation are required"),400
 r=db.table("words").update(row).eq("id",wid).execute();return jsonify(r.data[0] if r.data else {"ok":True})
@app.delete("/api/words/<int:wid>")
@auth
def delete(wid):
 if not csrf():return jsonify(error="CSRF check failed"),403
 e=ready()
 if e:return e
 db.table("words").delete().eq("id",wid).execute();return jsonify(ok=True)
if __name__=="__main__":
 if not password:print("Set WEB_ADMIN_PASSWORD in .env first")
 app.run(host=os.getenv("WEB_HOST","127.0.0.1"),port=int(os.getenv("WEB_PORT","5050")),debug=False)
