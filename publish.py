"""Instagram auto-publisher (Instagram API with Instagram Login). Runs every 15 min via GitHub Actions.
Env: IG_TOKEN, IG_USER_ID, IMG_BASE (e.g. https://raw.githubusercontent.com/USER/REPO/main/images). DRY_RUN=1 to test."""
import time,json,os,sys,time,datetime as dt,urllib.request,urllib.parse
IST=dt.timezone(dt.timedelta(hours=5,minutes=30))
G="https://graph.instagram.com/v21.0"
DRY=os.environ.get("DRY_RUN")=="1"
MAX_LATE_H=72  # GitHub cron is often delayed by hours; keep a long catch-up window
MAX_PER_RUN=1
def api(path,params=None,post=False):
    p=dict(params or {}); p["access_token"]=os.environ.get("IG_TOKEN","")
    data=urllib.parse.urlencode(p).encode()
    url=G+path if post else G+path+"?"+urllib.parse.urlencode(p)
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data if post else None),timeout=60) as r: return json.load(r)
    except urllib.error.HTTPError as e: raise RuntimeError(e.read().decode())
def wait(cid,n=30):
    for _ in range(n):
        s=api(f"/{cid}",{"fields":"status_code"}).get("status_code")
        if s=="FINISHED": return
        if s in("ERROR","EXPIRED"): raise RuntimeError("container "+s)
        time.sleep(5)
    raise RuntimeError("container timeout")
def publish(p):
    uid=os.environ["IG_USER_ID"]; base=os.environ["IMG_BASE"].rstrip("/")
    if p.get("video"):  # Reel (mp4 in repo)
        r=api(f"/{uid}/media",{"media_type":"REELS","video_url":f"{base}/{p['video']}","caption":p["caption"],"share_to_feed":"true"},True)
        wait(r["id"],72)
        return api(f"/{uid}/media_publish",{"creation_id":r["id"]},True)["id"]
    if p["images"]==1:  # single image post
        r=api(f"/{uid}/media",{"image_url":f"{base}/{p['path']}/01.jpg","caption":p["caption"]},True)
        wait(r["id"])
        return api(f"/{uid}/media_publish",{"creation_id":r["id"]},True)["id"]
    kids=[]
    for k in range(1,p["images"]+1):
        r=api(f"/{uid}/media",{"image_url":f"{base}/{p['path']}/{k:02d}.jpg","is_carousel_item":"true"},True)
        kids.append(r["id"])
    for c in kids: wait(c)
    r=api(f"/{uid}/media",{"media_type":"CAROUSEL","children":",".join(kids),"caption":p["caption"]},True)
    wait(r["id"])
    return api(f"/{uid}/media_publish",{"creation_id":r["id"]},True)["id"]

# ---- Facebook Page Reels mirror (runs only if FB_PAGE_ID + FB_PAGE_TOKEN secrets exist) ----
FBG="https://graph.facebook.com/v21.0"
FB_MAX_PER_RUN=2
FB_LIVE_WINDOW_H=36  # backlog older than this is skipped until backfill is enabled on purpose
def fbcall(url,params=None,headers=None,post=True):
    data=urllib.parse.urlencode(params or {}).encode() if post else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data,headers=headers or {}),timeout=120) as r: return json.load(r)
    except urllib.error.HTTPError as e: raise RuntimeError(e.read().decode())
def fb_publish(p):
    pid=os.environ["FB_PAGE_ID"]; tok=os.environ["FB_PAGE_TOKEN"]; base=os.environ["IMG_BASE"].rstrip("/")
    s=fbcall(f"{FBG}/{pid}/video_reels",{"upload_phase":"start","access_token":tok})
    vid=s["video_id"]
    u=fbcall(s["upload_url"],headers={"Authorization":"OAuth "+tok,"file_url":f"{base}/{p['video']}"})
    if not u.get("success",True): raise RuntimeError("upload failed "+json.dumps(u))
    for _ in range(36):  # wait for FB to fetch the file
        st=fbcall(f"{FBG}/{vid}?fields=status&access_token={urllib.parse.quote(tok)}",post=False).get("status",{})
        ph=st.get("uploading_phase",{}).get("status")
        if ph=="complete": break
        if ph=="error": raise RuntimeError("fb upload error "+json.dumps(st)[:300])
        time.sleep(5)
    f=fbcall(f"{FBG}/{pid}/video_reels",{"upload_phase":"finish","video_id":vid,"video_state":"PUBLISHED","description":p["caption"],"access_token":tok})
    if not f.get("success",True): raise RuntimeError("finish failed "+json.dumps(f))
    return vid
FB_FRESH_PER_DAY=2; FB_BACK_PER_DAY=2; FB_GAP_H=4
def fb_mirror(posts,state):
    if not (os.environ.get("FB_PAGE_ID") and os.environ.get("FB_PAGE_TOKEN")): return False
    now=dt.datetime.now(IST); today=now.date().isoformat(); changed=False
    def age(p): return (now-dt.datetime.fromisoformat(p["publish_at"])).total_seconds()
    ok=[p for p in posts if p.get("video") and str(state.get(p["id"],"")).startswith("posted") and "FB:"+p["id"] not in state]
    kinds={"fresh":sorted([p for p in ok if age(p)<=FB_LIVE_WINDOW_H*3600],key=lambda p:p["publish_at"]),
           "back":sorted([p for p in ok if age(p)>FB_LIVE_WINDOW_H*3600],key=lambda p:p["publish_at"])}
    caps={"fresh":FB_FRESH_PER_DAY,"back":FB_BACK_PER_DAY}
    for k,lst in kinds.items():
        if not lst: continue
        cnt=state.get("FBCNT:"+k,"")
        n=int(cnt.split("|")[1]) if cnt.startswith(today+"|") else 0
        last=state.get("FBLAST:"+k)
        if n>=caps[k]: continue
        if last and (now-dt.datetime.fromisoformat(last)).total_seconds()<FB_GAP_H*3600: continue
        p=lst[0]
        if DRY: print("DRY-RUN FB would publish",k,p["id"]); continue
        try:
            vid=fb_publish(p); state["FB:"+p["id"]]="posted "+vid; print("FB POSTED",k,p["id"],vid)
        except Exception as e:
            if '"code":190' in str(e) or "Error validating access token" in str(e):
                print("FB TOKEN EXPIRED - stopping FB"); return changed
            print("FB FAILED",p["id"],e); state["FB:"+p["id"]]="failed: "+str(e)[:200]
        state["FBCNT:"+k]=f"{today}|{n+1}"; state["FBLAST:"+k]=now.isoformat(); changed=True
        time.sleep(20)
    return changed
def main():
    posts=json.load(open("schedule.json"))   # made by make_schedule.py
    state=json.load(open("state.json")) if os.path.exists("state.json") else {}
    now=dt.datetime.now(IST); changed=False; done=0
    for p in posts:
        if p["id"] in state: continue
        t=dt.datetime.fromisoformat(p["publish_at"])
        if t>now: continue
        if (now-t).total_seconds()>MAX_LATE_H*3600:
            state[p["id"]]="missed (too late)"; changed=True; print("MISSED",p["id"]); continue
        if DRY: print("DRY-RUN would publish",p["id"],p["publish_at"],p["images"],"slides"); continue
        try:
            mid=publish(p); state[p["id"]]="posted "+mid; changed=True; print("POSTED",p["id"],mid)
        except Exception as e:
            if "Error validating access token" in str(e) or '"code":190' in str(e):
                print("TOKEN EXPIRED - keeping posts pending, stopping run. API said:",str(e)[:400]); break
            print("FAILED",p["id"],e); state[p["id"]]="failed: "+str(e)[:200]; changed=True
        done+=1
        if done>=MAX_PER_RUN: break
        time.sleep(60)
    try:
        if fb_mirror(posts,state): changed=True
    except Exception as e: print("FB mirror error",e)
    if changed: json.dump(state,open("state.json","w"),indent=1)
main()
