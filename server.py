import os,re,json,time,sqlite3,asyncio,logging
from pathlib import Path
from datetime import datetime,timezone,timedelta
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo
import httpx
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import HTMLResponse,FileResponse
from pydantic import BaseModel,EmailStr,Field,field_validator

ROOT=Path(__file__).resolve().parent
DB=ROOT/"plumbing.sqlite3"
logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
log=logging.getLogger("plumbing")
# Never log request bodies, headers, credentials, environment values or provider response bodies.
SCHEMA="""CREATE TABLE IF NOT EXISTS inquiries(
id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,name TEXT NOT NULL,email TEXT NOT NULL,
phone TEXT NOT NULL,address TEXT NOT NULL,problem TEXT NOT NULL,hazard TEXT NOT NULL,urgency TEXT NOT NULL,
category TEXT NOT NULL,ai_output TEXT NOT NULL,acknowledgement TEXT NOT NULL,
email_status TEXT NOT NULL DEFAULT 'not_sent',telegram_status TEXT NOT NULL DEFAULT 'not_sent',
customer_ack_status TEXT NOT NULL DEFAULT 'not_sent',summary_sent INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_cat ON inquiries(category,summary_sent);"""
def conn():
    c=sqlite3.connect(DB,timeout=20);c.row_factory=sqlite3.Row;return c
def init_db():
    with conn() as c:c.executescript(SCHEMA)

class Inquiry(BaseModel):
    name:str=Field(min_length=2,max_length=100)
    email:EmailStr
    phone:str=Field(min_length=7,max_length=40)
    address:str=Field(min_length=5,max_length=300)
    problem:str=Field(min_length=5,max_length=3000)
    hazard:str
    urgency:str
    @field_validator("hazard")
    @classmethod
    def vh(cls,v):
        if v not in {"water","gas","both","neither"}:raise ValueError("invalid hazard")
        return v
    @field_validator("urgency")
    @classmethod
    def vu(cls,v):
        if v not in {"emergency","urgent","routine","unsure"}:raise ValueError("invalid urgency")
        return v

URL=re.compile(r"(?:https?://|www\.|\b[a-z0-9.-]+\.(?:com|net|org|io|co|biz|info)\b)",re.I)
SPAM=[re.compile(x,re.I) for x in [r"\b(casino|sportsbook|betting|viagra|crypto giveaway|forex signals)\b",r"\b(SEO services|backlinks for sale|guest post service)\b",r"(.)\1{9,}",r"\b(make money fast|work from home opportunity)\b"]]
BUCKETS={};LOCK=asyncio.Lock()
async def rate(ip):
    now=time.monotonic()
    async with LOCK:
        times=[t for t in BUCKETS.get(ip,[]) if now-t<60]
        if len(times)>=10:BUCKETS[ip]=times;raise HTTPException(429,"rate limit exceeded; try again in one minute")
        times.append(now);BUCKETS[ip]=times
        if len(BUCKETS)>5000:
            for k in list(BUCKETS)[:1000]:BUCKETS.pop(k,None)
def missing(x):
    q=[]
    if len(x.problem.strip())<12:q.append("Please describe exactly what is happening and where.")
    if x.hazard=="neither":q.append("Please confirm whether water or gas is involved.")
    if x.urgency=="unsure":q.append("Is there active damage or immediate danger, or can this wait?")
    return q
def fallback(x):
    s=x.problem.lower()
    emergency=x.hazard in {"gas","both"} or x.urgency=="emergency" or any(t in s for t in ["gas","smell of gas","flood","burst pipe","uncontrolled leak","sewage backup"])
    cat="EMERGENCY" if emergency else "ROUTINE"
    ack=("We received your emergency inquiry and are alerting the on-call responder. If you smell gas, leave immediately and call 911 from outside." if emergency else "We received your plumbing inquiry. Routine requests are queued for next business-day review.")
    return {"category":cat,"reason":"Conservative rule-based fallback; LLM unavailable or invalid.","missing_questions":missing(x),"customer_acknowledgement":ack}
async def ai_triage(x):
    key=os.getenv("LLM_API_KEY")
    if not key:raise RuntimeError("LLM not configured")
    payload={"model":"gpt-4o-mini","temperature":0,"response_format":{"type":"json_object"},"messages":[
    {"role":"system","content":"Classify NYC plumbing web inquiries. Return JSON keys category (EMERGENCY or ROUTINE), reason, missing_questions (array), customer_acknowledgement. Conservative: any gas smell/suspected leak, gas involvement, active flooding, burst pipe, uncontrolled leak, sewage backup, immediate danger or explicit emergency => EMERGENCY. Uncertain => EMERGENCY. Never claim dispatch. For gas advise leave, avoid switches/flames, call 911 from outside. Ask for problem, water/gas, urgency, address, callback if missing."},
    {"role":"user","content":json.dumps(x.model_dump(),ensure_ascii=False)}]}
    async with httpx.AsyncClient(timeout=18) as h:
        r=await h.post("https://api.openai.com/v1/chat/completions",headers={"Authorization":"Bearer "+key},json=payload);r.raise_for_status();d=r.json()
    a=json.loads(d["choices"][0]["message"]["content"])
    if a.get("category") not in {"EMERGENCY","ROUTINE"}:raise ValueError("invalid model category")
    a["reason"]=str(a.get("reason",""))[:500]
    a["missing_questions"]=[str(q)[:250] for q in a.get("missing_questions",[])[:5]]
    a["customer_acknowledgement"]=str(a.get("customer_acknowledgement",""))[:1000]
    s=x.problem.lower()
    if x.hazard in {"gas","both"} or x.urgency=="emergency" or any(t in s for t in ["gas leak","smell of gas","flooding","burst pipe","uncontrolled leak","sewage backup"]):
        a["category"]="EMERGENCY";a["reason"]+=" Safety override applied."
    return a

async def owner_address():
    key=os.getenv("MAIL_API_KEY");iid=os.getenv("MAIL_INBOX_ID")
    if not key or not iid:raise RuntimeError("mail not configured")
    async with httpx.AsyncClient(timeout=15) as h:
        r=await h.get(f"https://api.agentmail.to/v0/inboxes/{iid}",headers={"Authorization":"Bearer "+key});r.raise_for_status();d=r.json()
    addr=d.get("inbox",{}).get("email") or d.get("email") or d.get("address")
    if not addr or "@" not in addr:raise RuntimeError("AgentMail inbox address unavailable")
    return addr
async def mail(to,subject,body):
    key=os.getenv("MAIL_API_KEY");iid=os.getenv("MAIL_INBOX_ID")
    if not key or not iid:raise RuntimeError("mail not configured")
    async with httpx.AsyncClient(timeout=20) as h:
        r=await h.post(f"https://api.agentmail.to/v0/inboxes/{iid}/messages/send",headers={"Authorization":"Bearer "+key},json={"to":to,"subject":subject,"text":body});r.raise_for_status()
async def telegram(body):
    token=os.getenv("TELEGRAM_BOT_TOKEN");chat=os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:raise RuntimeError("telegram not configured")
    async with httpx.AsyncClient(timeout=20) as h:
        r=await h.post(f"https://api.telegram.org/bot{token}/sendMessage",json={"chat_id":chat,"text":body,"disable_web_page_preview":True});r.raise_for_status()
        if not r.json().get("ok"):raise RuntimeError("telegram rejected message")
async def customer_ack(x,ack,i):
    try:
        await mail(str(x.email),f"We received your plumbing inquiry #{i}",ack+f"\\n\\nReference: {i}\\nAutomated acknowledgement; not a dispatch confirmation.")
        with conn() as c:c.execute("UPDATE inquiries SET customer_ack_status='sent' WHERE id=?",(i,))
    except Exception as e:log.warning("Customer acknowledgement failed: %s",type(e).__name__)
async def emergency_alert(rec):
    es=ts="failed"
    body=(f"EMERGENCY PLUMBING INQUIRY #{rec['id']}\\nReceived: {rec['created_at']}\\nCustomer: {rec['name']}\\nPhone: {rec['phone']}\\nEmail: {rec['email']}\\nAddress: {rec['address']}\\nWater/gas: {rec['hazard']}\\nUrgency: {rec['urgency']}\\nProblem: {rec['problem']}\\nAI: {rec['reason']}\\nHuman response required; not a dispatch confirmation.")
    try:await mail(await owner_address(),f"EMERGENCY plumbing inquiry #{rec['id']}",body);es="sent"
    except Exception as e:log.warning("Owner email failed: %s",type(e).__name__)
    try:await telegram("🚨 "+body[:3500]);ts="sent"
    except Exception as e:log.warning("Telegram alert failed: %s",type(e).__name__)
    with conn() as c:c.execute("UPDATE inquiries SET email_status=?,telegram_status=? WHERE id=?",(es,ts,rec["id"]))
async def morning_summary():
    with conn() as c:rows=c.execute("SELECT * FROM inquiries WHERE category='ROUTINE' AND summary_sent=0 ORDER BY created_at").fetchall()
    if not rows:return 0
    lines=["ROUTINE PLUMBING INQUIRIES — MORNING SUMMARY",""]
    for x in rows:lines += [f"#{x['id']} {x['created_at']} {x['name']}",f"Phone: {x['phone']} Email: {x['email']}",f"Address: {x['address']} | Water/gas: {x['hazard']} | Urgency: {x['urgency']}",f"Problem: {x['problem']}",""]
    try:
        await mail(await owner_address(),f"Morning plumbing summary ({len(rows)} routine)","\\n".join(lines))
        with conn() as c:c.executemany("UPDATE inquiries SET summary_sent=1 WHERE id=?",[(x["id"],) for x in rows])
        return len(rows)
    except Exception as e:log.warning("Morning summary failed: %s",type(e).__name__);return 0
async def scheduler():
    while True:
        now=datetime.now(ZoneInfo("America/New_York"));target=now.replace(hour=8,minute=0,second=0,microsecond=0)
        if target<=now:target+=timedelta(days=1)
        await asyncio.sleep(max(1,(target-now).total_seconds()));await morning_summary()
@asynccontextmanager
async def lifespan(app):
    init_db();task=asyncio.create_task(scheduler());yield;task.cancel()
    try:await task
    except asyncio.CancelledError:pass
app=FastAPI(title="NYC Plumbing Inquiry Automation",lifespan=lifespan)
@app.middleware("http")
async def headers(req,call):
    r=await call(req);r.headers["X-Content-Type-Options"]="nosniff";r.headers["Referrer-Policy"]="no-referrer";r.headers["Cache-Control"]="no-store";return r
@app.get("/",include_in_schema=False)
async def home():
    f=ROOT/"index.html"
    return FileResponse(f) if f.exists() else HTMLResponse("index.html missing",500)
@app.get("/health")
async def health():return {"status":"online"}
@app.post("/api/event")
async def event(req:Request,x:Inquiry):
    await rate(req.client.host if req.client else "unknown")
    raw=" ".join(str(v) for v in x.model_dump().values())
    if URL.search(raw):raise HTTPException(400,"submission dropped: contains URLs")
    if any(p.search(raw) for p in SPAM):raise HTTPException(400,"submission dropped: contains spam")
    try:a=await ai_triage(x)
    except Exception as e:log.warning("LLM unavailable; conservative fallback: %s",type(e).__name__);a=fallback(x)
    cat=a["category"];ack=a.get("customer_acknowledgement") or ("We received your emergency inquiry; the on-call responder is being alerted." if cat=="EMERGENCY" else "We received your inquiry; routine requests are queued for morning review.")
    if a.get("missing_questions"):ack+="\\n\\nFollow-up details: "+" ".join(a["missing_questions"])
    stamp=datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Commit AI result and classification before attempting any outbound notification.
    with conn() as c:
        cur=c.execute("INSERT INTO inquiries(created_at,name,email,phone,address,problem,hazard,urgency,category,ai_output,acknowledgement) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (stamp,x.name,str(x.email),x.phone,x.address,x.problem,x.hazard,x.urgency,cat,json.dumps(a,ensure_ascii=False),ack));i=cur.lastrowid
    rec={"id":i,"created_at":stamp,"name":x.name,"email":str(x.email),"phone":x.phone,"address":x.address,"problem":x.problem,"hazard":x.hazard,"urgency":x.urgency,"reason":a.get("reason","")}
    if cat=="EMERGENCY":es,ts=await emergency_alert(rec)
    else:es,ts="queued","queued"
    await customer_ack(x,ack,i)
    return {"id":i,"category":cat,"delivery":{"email":es,"telegram":ts},"acknowledgement":ack,"message":"Inquiry received and classified."}
@app.get("/api/inquiries")
async def inquiries(limit:int=100):
    with conn() as c:rows=c.execute("SELECT id,created_at,name,problem,category,email_status,telegram_status,customer_ack_status,summary_sent FROM inquiries ORDER BY id DESC LIMIT ?",(max(1,min(limit,100)),)).fetchall()
    return {"items":[dict(x) for x in rows]}
@app.get("/api/summary")
async def summary():
    with conn() as c:rows=c.execute("SELECT id,created_at,name,phone,email,address,problem,hazard,urgency FROM inquiries WHERE category='ROUTINE' AND summary_sent=0 ORDER BY created_at").fetchall()
    return {"count":len(rows),"items":[dict(x) for x in rows]}
@app.post("/api/demo/reset")
async def reset(req:Request):
    try:b=await req.json()
    except Exception:b={}
    if b.get("confirm")!="RESET DEMO DATA":raise HTTPException(400,'send JSON {"confirm":"RESET DEMO DATA"}')
    with conn() as c:c.execute("DELETE FROM inquiries");c.execute("DELETE FROM sqlite_sequence WHERE name='inquiries'")
    return {"status":"reset","deleted":"all demo inquiry records"}

TEST=r"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Self-check console</title><style>body{font:15px system-ui;background:#f3f6fa;max-width:850px;margin:25px auto;padding:0 16px;color:#172536}.box{background:white;border:1px solid #d9e2ec;border-radius:12px;padding:15px;margin:12px 0}button{background:#1769aa;color:white;border:0;border-radius:8px;padding:10px;cursor:pointer}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#10243a;color:#dcecff;padding:12px;border-radius:8px}.note{color:#637386;font-size:13px}</style></head><body><h1>Plumbing service self-check</h1><p class="note">Run T1–T5 in order. T4 is last because it consumes the 10/minute IP allowance. No secrets are shown.</p>
<div class="box"><b>T1 — Health</b><p><button onclick="run('T1',t1)">Run T1 health</button></p><pre id="T1">Not run</pre></div>
<div class="box"><b>T2 — Valid capture</b><p><button onclick="run('T2',t2)">Run T2 valid capture</button></p><pre id="T2">Not run</pre></div>
<div class="box"><b>T3 — Spam drop</b><p><button onclick="run('T3',t3)">Run T3 spam drop</button></p><pre id="T3">Not run</pre></div>
<div class="box"><b>T4 — Rate-limit flood (RUN LAST)</b><p><button onclick="run('T4',t4)">Run T4 flood</button></p><pre id="T4">Not run</pre></div>
<div class="box"><b>T5 — View rows</b><p><button onclick="run('T5',t5)">Run T5 view rows</button></p><pre id="T5">Not run</pre></div>
<div class="box"><b>Reset demo records</b><p><button onclick="reset()">Reset SQLite demo data</button></p><pre id="RESET">Not run</pre></div>
<script>
const sample={name:"Demo Customer",email:"demo.customer@example.com",phone:"+1 212 555 0188",address:"123 Example Street, Manhattan, New York, NY 10001",problem:"Water is leaking under the kitchen sink and the cabinet is getting wet.",hazard:"water",urgency:"routine"};
async function req(url,method="GET",data){let r=await fetch(url,{method,headers:data?{"Content-Type":"application/json"}:{},body:data?JSON.stringify(data):undefined});let b=await r.json();return {status:r.status,body:b}}
async function run(id,fn){let el=document.getElementById(id);el.textContent="Running…";try{let r=await fn();el.textContent="HTTP "+r.status+"\n"+JSON.stringify(r.body,null,2)}catch(e){el.textContent="ERROR: "+e.message}}
const t1=()=>req("/health"),t2=()=>req("/api/event","POST",sample),t3=()=>req("/api/event","POST",{...sample,name:"SEO services",problem:"SEO services backlinks for sale, visit https://spam.example"});
const t4=async()=>{let a=[];for(let i=1;i<=11;i++){let r=await req("/api/event","POST",{...sample,name:"Flood test "+i,email:`flood${i}@example.com`});a.push({attempt:i,status:r.status,body:r.body})}return {status:a.some(x=>x.status===429)?429:200,body:a}};
const t5=()=>req("/api/inquiries?limit=20");
async function reset(){let r=await req("/api/demo/reset","POST",{confirm:"RESET DEMO DATA"});document.getElementById("RESET").textContent="HTTP "+r.status+"\n"+JSON.stringify(r.body,null,2)}
</script></body></html>"""
@app.get("/test",response_class=HTMLResponse)
async def test_page():return HTMLResponse(TEST)
