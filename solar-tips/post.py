"""Publish the next solar tip to Instagram (Instagram API with Facebook Login / Unified login).

Run by GitHub Actions. Environment variables:
  IG_TOKEN      60-day Meta system-user access token (secret)
  IG_USER_ID    Instagram professional account ID (optional; defaults to verified Circa100 ID)
  IMAGE_BASE    public base URL where cards/ is served, e.g.
                https://raw.githubusercontent.com/<user>/circa100-web/main/solar-tips/
  MODE          "render" = only create the next card and write next.json
                "publish" = publish the card described in next.json
  DRY_RUN       "1" = print what would be posted, don't call Instagram
  RECONCILE_ONLY "1" = record an already published tip; never create or publish media
"""
import json, os, sys, time, datetime, urllib.request, urllib.parse, subprocess
import make_card

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://graph.facebook.com/v24.0"
EXPECTED_IG_ID = "17841462817581915"
EXPECTED_USERNAME = "circa.100"
STATE = os.path.join(HERE, "posted.json")
NEXT = os.path.join(HERE, "next.json")


def load(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(p, obj):
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def call(method, path, params):
    token = os.environ.get("IG_TOKEN", "").strip()
    if not token:
        sys.exit("IG_TOKEN is missing. Configure the repository secret before retrying.")
    data = urllib.parse.urlencode(params).encode()
    url = f"{API}/{path}"
    headers = {"Authorization": f"Bearer {token}"}
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode(), headers=headers)
    else:
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            error = json.loads(e.read()).get("error", {})
        except (ValueError, AttributeError):
            error = {}
        # Do not print arbitrary API responses, URLs, or access tokens.
        code = error.get("code")
        subcode = error.get("error_subcode")
        hint = " Reauthorize the Instagram account and update IG_TOKEN." if code == 190 else ""
        sys.exit(f"Instagram API {method} {path.split('/')[-1]}: HTTP {e.code}, "
                 f"code={code}, subcode={subcode}.{hint}")
    except (urllib.error.URLError, TimeoutError):
        sys.exit(f"Instagram API {method} {path.split('/')[-1]}: network error; verify outcome before retrying.")


def pick_next(tips, state):
    """Alternate everyday / technical, never repeat until the library is exhausted."""
    done = {p["id"] for p in state["posts"] if p.get("round", 1) == state.get("round", 1)}
    last = state["posts"][-1]["audience"] if state["posts"] else "technical"
    want = "everyday" if last == "technical" else "technical"
    pool = [t for t in tips if t["id"] not in done]
    if not pool:  # library exhausted: start a new round
        state["round"] = state.get("round", 1) + 1
        done = {p["id"] for p in state["posts"] if p.get("round", 1) == state["round"]}
        pool = [t for t in tips if t["id"] not in done]
    pref = [t for t in pool if t["audience"] == want]
    return (pref or pool)[0]


def caption(tip, data, number):
    tags = data["hashtags_technical"] if tip["audience"] == "technical" else data["hashtags_everyday"]
    who = "For the technical crowd" if tip["audience"] == "technical" else "For every home"
    return (f"☀️ Solar tip #{number:03d} · {who}\n\n"
            f"{tip['title']}\n\n{tip['body']}\n\n{tip['more']}\n\n"
            "Questions about your own system? DM @circa.100 or visit circa100.com for a free solar assessment.\n\n" + tags)


def render():
    data = load(os.path.join(HERE, "tips.json"), None)
    state = load(STATE, {"posts": [], "round": 1})
    # Preserve the pending card on retry; its caption and URL identify the post.
    pending = load(NEXT, None)
    if pending and os.path.isfile(os.path.join(HERE, pending["file"])):
        print("Reusing pending card", pending["file"])
        return
    tip = pick_next(data["tips"], state)
    number = len(state["posts"]) + 1
    fname = f"cards/{datetime.date.today():%Y%m%d}-{tip['id']}.jpg"
    os.makedirs(os.path.join(HERE, "cards"), exist_ok=True)
    make_card.render(tip, os.path.join(HERE, fname), number)
    save(NEXT, {"id": tip["id"], "audience": tip["audience"], "number": number,
                "file": fname, "caption": caption(tip, data, number), "round": state.get("round", 1)})
    print("Rendered", fname)


def publish():
    nxt = load(NEXT, None)
    if not nxt:
        sys.exit("next.json missing: run MODE=render first")
    image_url = os.environ["IMAGE_BASE"].rstrip("/") + "/" + nxt["file"]
    if os.environ.get("DRY_RUN") == "1":
        print("DRY RUN\n", image_url, "\n", nxt["caption"])
        return
    ig = verify_account()
    # Confirm the pending card has not already been published. Fail closed if
    # the account feed cannot be read. Check the numbered tip and title, not
    # just the caption's exact whitespace.
    recent = call("GET", f"{ig}/media", {"fields": "id,caption,permalink,timestamp", "limit": "100"})
    if not isinstance(recent.get("data"), list):
        sys.exit("Could not verify recent Instagram posts.")
    signature = "\n\n".join(nxt["caption"].split("\n\n")[:2])
    matches = [m for m in recent["data"] if
               "\n\n".join((m.get("caption") or "").split("\n\n")[:2]) == signature]
    if len(matches) > 1:
        sys.exit("Multiple matching posts: reconcile manually before retrying.")
    if matches:
        if not matches[0].get("permalink"):
            sys.exit("Matching post found, but permalink is unavailable: reconcile manually.")
        record_published(nxt, matches[0]["permalink"], publication_date(matches[0]))
        return
    if os.environ.get("RECONCILE_ONLY") == "1":
        sys.exit("Reconcile-only mode: no matching Instagram post; nothing published.")
    if nxt.get("publish_attempted"):
        sys.exit("Previous publish outcome is uncertain: audit the feed before another attempt.")
    if recent.get("paging", {}).get("next") and not load(STATE, {"posts": []})["posts"]:
        sys.exit("Initial posting log is empty and feed spans multiple pages: reconcile first.")
    # Wait until the freshly pushed image is publicly reachable
    for _ in range(12):
        try:
            urllib.request.urlopen(urllib.request.Request(image_url, method="HEAD"), timeout=20)
            break
        except Exception:
            time.sleep(10)
    else:
        sys.exit("Card image did not become publicly reachable.")
    c = call("POST", f"{ig}/media", {"image_url": image_url, "caption": nxt["caption"],
                                     "alt_text": nxt["caption"].split("\n\n")[1][:1000]})
    for _ in range(20):
        st = call("GET", c["id"], {"fields": "status_code"}).get("status_code")
        if st == "FINISHED":
            break
        if st in ("ERROR", "EXPIRED"):
            sys.exit(f"Container failed: {st}")
        time.sleep(6)
    else:
        sys.exit("Container did not reach FINISHED; refusing to publish.")
    # Persist the attempt before the non-idempotent publish call. If this
    # checkpoint cannot be pushed, no publishing occurs. An ambiguous response
    # can only be reconciled against the feed; never automatically publish again.
    nxt["publish_attempted"] = True
    save(NEXT, nxt)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for args in (["git", "add", "next.json"],
                     ["git", "commit", "-m", "Checkpoint Instagram publish attempt"],
                     ["git", "push"]):
            subprocess.run(args, cwd=HERE, check=True)
    else:
        sys.exit("Live publishing is only permitted from the scheduled workflow.")
    media = call("POST", f"{ig}/media_publish", {"creation_id": c["id"]})
    link = call("GET", media["id"], {"fields": "permalink"}).get("permalink", "")
    if not link:
        sys.exit("Publish returned but permalink unavailable; reconcile before retrying.")
    record_published(nxt, link)


def publication_date(media):
    # Reconciliation must retain the actual original publication date.
    try:
        return datetime.datetime.fromisoformat(media["timestamp"].replace("Z", "+00:00")).date().isoformat()
    except (KeyError, TypeError, AttributeError, ValueError):
        sys.exit("Matching post publication date unavailable: reconcile manually.")


def record_published(nxt, link, published_date=None):
    state = load(STATE, {"posts": [], "round": 1})
    if any(p["id"] == nxt["id"] and p.get("round", 1) == nxt.get("round", 1)
           for p in state["posts"]):
        sys.exit("Posting log already contains this tip; reconcile pending state.")
    state["round"] = nxt.get("round", 1)
    state["posts"].append({"id": nxt["id"], "audience": nxt["audience"], "number": nxt["number"],
                           "date": published_date or datetime.date.today().isoformat(), "image": nxt["file"],
                           "permalink": link, "round": state["round"]})
    save(STATE, state)
    os.remove(NEXT)
    print("Published", nxt["id"], link)


def verify_account():
    # Unified login returns a system-user token, so /me is not the Instagram
    # profile. Pin the authorized Instagram business asset and verify identity.
    configured = os.environ.get("IG_USER_ID", "").strip() or EXPECTED_IG_ID
    if configured != EXPECTED_IG_ID:
        sys.exit("IG_USER_ID does not match the authorized Circa100 Instagram asset.")
    account = call("GET", configured, {"fields": "id,username"})
    if (str(account.get("id")) != configured or
            account.get("username", "").lower() != EXPECTED_USERNAME):
        sys.exit("Instagram token is not associated with @circa.100.")
    return configured


def healthcheck():
    ig = verify_account()
    recent = call("GET", f"{ig}/media", {"fields": "id,caption,permalink,timestamp", "limit": "100"})
    if not isinstance(recent.get("data"), list):
        sys.exit("Could not verify recent Instagram posts.")
    pending = load(NEXT, None)
    signature = "\n\n".join(pending["caption"].split("\n\n")[:2]) if pending else None
    matches = [m for m in recent["data"] if signature and
               "\n\n".join((m.get("caption") or "").split("\n\n")[:2]) == signature]
    print("Authorized account @circa.100; recent feed read successful.")
    print("Pending tip matches:", len(matches), "; additional feed pages:",
          bool(recent.get("paging", {}).get("next")))
    for match in matches:
        print("Matching post:", match.get("permalink", "unavailable"), "; original timestamp:", match.get("timestamp", "unavailable"))


if __name__ == "__main__":
    mode = os.environ.get("MODE", "render")
    {"render": render, "publish": publish, "healthcheck": healthcheck}[mode]()
